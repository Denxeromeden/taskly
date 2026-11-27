#!/usr/bin/env bash
# Remove Kubernetes resources that create AWS dependencies. This script never destroys Terraform stacks.
set -euo pipefail
CLUSTER="${CLUSTER_NAME:-mlflowops-demo}"
TIMEOUT="${TEARDOWN_TIMEOUT:-180s}"

# kubectl delete can otherwise wait forever on a resource whose finalizer never
# clears (for example a Gateway waiting on an AWS security group, or a PVC still
# mounted by a running pod). Bound every wait and continue with a warning.
delete_k8s() {
  local what="$1"; shift
  echo "  ${what}"
  kubectl delete "$@" --wait=true --timeout="${TIMEOUT}" \
    || echo "WARNING: ${what} did not finish within ${TIMEOUT}" >&2
}

# Deleting a Gateway removes the controller-created target groups, but the AWS
# Gateway API controller can be in exponential backoff after earlier "still in
# use" errors and miss the parent deletion. Nudge it with a metadata update so
# the TargetGroupConfiguration/ListenerRuleConfiguration finalizer is released.
delete_extension_configs() {
  local kind="$1"
  local count
  kubectl delete "$kind" --all --all-namespaces --wait=false >/dev/null 2>&1 || true
  for attempt in $(seq 1 24); do
    count="$(kubectl get "$kind" --all-namespaces --no-headers 2>/dev/null | wc -l | tr -d ' ')"
    [[ "$count" == "0" ]] && return 0
    if (( attempt % 4 == 0 )); then
      kubectl get "$kind" --all-namespaces \
        -o jsonpath='{range .items[*]}{.metadata.namespace}{" "}{.metadata.name}{"\n"}{end}' 2>/dev/null |
        while read -r namespace name; do
          [[ -z "$namespace" ]] && continue
          kubectl -n "$namespace" annotate "$kind" "$name" \
            teardown.taskly/retry="$(date +%s)" --overwrite >/dev/null 2>&1 || true
        done || true
    fi
    sleep 5
  done
  echo "WARNING: ${kind} still terminating; inspect finalizers before Terraform destroy." >&2
  return 1
}

# kubectl rejects --all together with --field-selector, so list the matching
# Services first and delete them one by one.
delete_load_balancer_services() {
  local found=0 namespace name
  while read -r namespace name; do
    [[ -z "$namespace" ]] && continue
    found=1
    kubectl -n "$namespace" delete service "$name" --wait=true --timeout="${TIMEOUT}" \
      || echo "WARNING: LoadBalancer Service ${namespace}/${name} did not finish within ${TIMEOUT}" >&2
  done < <(kubectl get service --all-namespaces --field-selector spec.type=LoadBalancer \
              -o jsonpath='{range .items[*]}{.metadata.namespace}{" "}{.metadata.name}{"\n"}{end}' 2>/dev/null || true)
  if (( found == 0 )); then
    echo "  none found"
  fi
}

echo "Removing Argo CD Applications first so self-heal cannot recreate resources..."
# Deleting an Application without Argo CD's resources finalizer orphans every
# resource it owns, and controllers such as the Prometheus operator then keep
# recreating workloads (and their PVCs) behind our back. Add the finalizer so
# the Application deletion prunes the resources it manages.
while IFS= read -r app; do
  [[ -z "$app" ]] && continue
  kubectl -n argocd patch "$app" --type merge \
    -p '{"metadata":{"finalizers":["resources-finalizer.argocd.argoproj.io"]}}' \
    >/dev/null 2>&1 || true
done < <(kubectl -n argocd get applications.argoproj.io -o name 2>/dev/null || true)
kubectl -n argocd delete applications.argoproj.io --all --wait=false >/dev/null 2>&1 || true

echo "Removing Gateway API routes and Gateways from cluster ${CLUSTER}..."
delete_k8s 'HTTPRoutes' httproutes.gateway.networking.k8s.io --all --all-namespaces
delete_k8s 'GRPCRoutes' grpcroutes.gateway.networking.k8s.io --all --all-namespaces
delete_k8s 'Gateways' gateways.gateway.networking.k8s.io --all --all-namespaces

# Argo CD prunes the Application's resources asynchronously. Give it a bounded
# chance to remove the Gateways before deleting the extension configuration
# objects, which the controller refuses to release while a Gateway still uses them.
for _ in $(seq 1 12); do
  APP_COUNT="$(kubectl -n argocd get applications.argoproj.io --no-headers 2>/dev/null | wc -l | tr -d ' ')"
  [[ "$APP_COUNT" == "0" ]] && break
  sleep 10
done

echo "Removing AWS Gateway extension configuration objects..."
delete_extension_configs listenerruleconfigurations.gateway.k8s.aws || true
delete_extension_configs targetgroupconfigurations.gateway.k8s.aws || true
delete_extension_configs loadbalancerconfigurations.gateway.k8s.aws || true

echo "Removing LoadBalancer Services..."
delete_load_balancer_services

echo "Removing PVCs (this deletes dynamically provisioned EBS volumes)..."
delete_k8s 'PVCs' pvc --all --all-namespaces
if kubectl get pvc --all-namespaces --no-headers 2>/dev/null | grep -q .; then
  echo "WARNING: PVCs remain; pods that mount them keep the pvc-protection finalizer set." >&2
  kubectl get pvc --all-namespaces >&2 || true
fi

echo "Removing Karpenter NodePools..."
delete_k8s 'NodePools' nodepool --all

echo "Waiting for Karpenter-provisioned nodes to drain and terminate..."
for _ in $(seq 1 60); do
  COUNT="$(kubectl get nodes -l karpenter.sh/nodepool --no-headers 2>/dev/null | wc -l | tr -d ' ')"
  [[ "$COUNT" == "0" ]] && break
  sleep 10
done

REMAINING="$(kubectl get nodes -l karpenter.sh/nodepool --no-headers 2>/dev/null | wc -l | tr -d ' ')"
if [[ "$REMAINING" != "0" ]]; then
  echo "WARNING: ${REMAINING} Karpenter node(s) remain; inspect them before Terraform destroy." >&2
  exit 1
fi

APP_COUNT="$(kubectl -n argocd get applications.argoproj.io --no-headers 2>/dev/null | wc -l | tr -d ' ')"
if [[ "$APP_COUNT" != "0" ]]; then
  echo "WARNING: ${APP_COUNT} Argo CD Application(s) still terminating; inspect them before Terraform destroy." >&2
fi

echo "Kubernetes cleanup complete. Next, review and explicitly approve:"
echo "  terraform -chdir=terraform/platform destroy"
echo "  terraform -chdir=terraform/infra destroy"
echo "Keep terraform/bootstrap and ECR repositories unless a full cleanup is intended."
