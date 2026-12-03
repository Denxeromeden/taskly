# Foundation teardown runbook

Run `scripts/teardown.sh` first. It deletes the Argo CD Applications with Argo CD's
resources finalizer so their workloads and PVCs are pruned instead of orphaned, then
removes Gateway API HTTPRoutes/GRPCRoutes, Gateways, AWS Gateway extension configuration
objects, LoadBalancer Services, leftover PVCs and Karpenter NodePools so controller-created
AWS resources can be released. Each wait is bounded by `TEARDOWN_TIMEOUT` (default 180s);
treat a warning about a still-terminating resource as something to inspect before
proceeding. The script does not invoke Terraform destroy. Review and explicitly approve
destruction of `terraform/platform`, then `terraform/infra`. Keep `terraform/bootstrap`
and ECR repositories for a rebuild unless a full account cleanup has been approved. Confirm
ALBs, target groups, Karpenter EC2 instances, EBS volumes, NAT gateway and RDS charges are
gone before considering teardown complete.

After Terraform teardown, run `scripts/verify-clean.sh`. It checks tagged resources; also review the AWS console/CLI for untagged EBS volumes and ENIs before considering the account clean.

If `terraform destroy` reports `RepositoryNotEmptyException` or `BucketNotEmpty`, the infra stack owns
versioned S3 buckets and ECR repositories that Terraform cannot delete while they contain data. For a
full cleanup, delete all object versions plus delete markers and all ECR images first, then rerun the
destroy. To keep that data instead, remove the ECR repositories, S3 buckets and their KMS keys from
state before destroying the rest. Destroyed KMS keys enter a scheduled-deletion window and are not
immediately reusable.
