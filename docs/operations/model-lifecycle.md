# Model lifecycle operations

This guide explains how to prepare the Taskly dataset, train and evaluate a model, promote it to staging, release it to production, and roll production back to an existing model version.

It covers the GitHub Actions workflows and Kubernetes workloads used for the model lifecycle. AWS and EKS provisioning are covered separately in [`foundation-deployment.md`](foundation-deployment.md).

## How the lifecycle is managed

Argo CD reconciles persistent Kubernetes resources from Git. GitHub Actions creates the short-lived data, training, promotion, smoke-test, verification and rollback Jobs from the manifests under `jobs/manifests/`. Do not install these workloads separately with Helm or use `kubectl apply` to create a second copy of resources managed by Argo CD.

| Workflow | Trigger | Purpose |
|---|---|---|
| `CI security` | Pull request, push to `main`, or manual dispatch | Runs tests and repository validation. On `main`, calls `Image release` when image-relevant files change. |
| `Image release` | Called by `CI security` | Builds the `mlflow`, `ml-jobs` and `serving` images, scans them, pushes Git-SHA tags to ECR and updates the Helm image-tag files. |
| `ML jobs` | Manual dispatch from `main` | Seeds the starter dataset or appends synthetic data. It does not train or promote a model. |
| `ML lifecycle` | Successful `CI security` push to `main`, daily at 02:00 UTC, or manual dispatch from `main` | Resolves a pending challenger on shared new rows, trains the next challenger, promotes an accepted model to staging and optionally releases it to production. |
| `Production rollback` | Manual dispatch from `main` | Moves `@production` to an explicitly selected registered model version, restarts production serving and verifies the public prediction route. |

The `ML jobs`, `ML lifecycle` and `Production rollback` workflows share the `taskly-mlflow-training` concurrency group. Their data and model-alias operations are serialized. Do not bypass these workflows to run concurrent Jobs or change aliases manually.

### Serving Applications

The committed values in [`deploy/argocd/values.yaml`](../../deploy/argocd/values.yaml) enable both `servingStaging` and `servingProduction`. Argo CD therefore renders and manages both serving Applications; production Application creation is not, by itself, gated by the model-release workflow.

The production workflow protects the change to the MLflow `@production` alias and the subsequent serving rollout through the GitHub `production` Environment. When the production model alias is not yet available, the serving process cannot load a model and its `/ready` endpoint remains unavailable. After the alias is set, the release workflow either waits for the first Deployment to be created or restarts the existing Deployment so the process loads the selected version.

## Before running a workflow

The AWS/EKS foundation, MLflow tracking server, database credentials and Argo CD Applications must be deployed and reachable.

From an operator workstation with the correct AWS and Kubernetes contexts:

```bash
scripts/verify-foundation.sh
kubectl -n argocd get applications
kubectl -n mlflow get deployment,service
kubectl -n ml-jobs get serviceaccount,externalsecret
kubectl -n staging get deployment,service
kubectl -n production get deployment,service,gateway,httproute
```

Resolve failed foundation checks before proceeding. Check that the MLflow tracking server is available and that the `mlflow-db-credentials` ExternalSecret in `mlflow` and `tasks-db-credentials` ExternalSecret in `ml-jobs` are Ready. Do not display Secret values.

GitHub Actions requires:

- Repository variable `AWS_REGION` set to the deployment region.
- Secret `AWS_ROLE_ARN` containing the GitHub OIDC role ARN. The production jobs must be able to read this secret after entering the `production` Environment, so it must be available at repository or Environment scope.
- The `production` GitHub Environment configured with the intended protection rules. The workflows target this Environment; whether a reviewer approval is enforced depends on its GitHub settings.

Dispatch manual workflows from `main`. The workflows reject other branches because AWS OIDC trust is restricted to the approved ref and Environment subjects. Do not configure long-lived AWS access keys.

## Image delivery

The ML workflows use images already published to ECR; they do not build images themselves.

On `main`, `CI security` calls `Image release` when the changed paths match the image-relevant filter in [`ci-security.yml`](../../.github/workflows/ci-security.yml). The reusable workflow builds all three images and tags them with the full 40-character source commit SHA. It writes that same tag to:

- `deploy/charts/mlflow/values-image.yaml`
- `deploy/charts/ml-jobs/values-image.yaml`
- `deploy/charts/serving/values-image.yaml`

The push-triggered `ML lifecycle` run uses the SHA from the successful `CI security` push and checks that the tag exists in all three ECR repositories. Scheduled and manual runs read the committed MLflow and serving image tags, require them to match, and check that the selected tag exists in all three ECR repositories.

A successful `CI security` run does not necessarily publish images. For example, a documentation-only change does not match the image path filter. If the push-triggered lifecycle run cannot find the SHA from that push in ECR, it records a skip and does not start training.

The image Trivy scan currently uses `exit-code: "0"` in [`image-release.yml`](../../.github/workflows/image-release.yml). Critical image vulnerability findings are reported but do not block publication. A successful image-release workflow is therefore not proof that the images are free of critical vulnerabilities.

Do not use `latest`, substitute an image from a separate build, or edit the image-tag files to work around a missing ECR image.

## Prepare the dataset

Use **Actions → ML jobs → Run workflow** and select `main`. The workflow accepts these inputs:

| Input | Allowed values | Default |
|---|---|---|
| `operation` | `seed`, `add-data` | `seed` |
| `mode` | `normal`, `drift` (used only by `add-data`) | `normal` |
| `rows` | Integer from 1 to 5,000 (used only by `add-data`) | `150` |
| `label_noise` | Decimal from 0.0 to 0.5 (used only by `add-data`) | `0.0` |
| `seed` | Optional integer (used only by `add-data`) | Empty |

The workflow validates the inputs before creating a Job. A supplied integer seed makes an `add-data` batch reproducible.

### Seed the starter dataset

Select `operation: seed`. The Job checks the `tasks` table for rows with a non-null `priority`:

- If labeled rows already exist, it succeeds and reports that seeding was skipped.
- If no labeled rows exist, it invokes [`model/generate_data.py`](../../model/generate_data.py) to insert the starter dataset.

The seed operation can be repeated safely after labeled rows have been inserted; it does not add another starter dataset. The other data-generation inputs do not affect this operation.

### Append synthetic data

Select `operation: add-data` and choose `mode: normal` or `mode: drift`. The Job invokes [`model/simulate_data.py`](../../model/simulate_data.py) and appends the requested number of rows.

`normal` generates a roughly even distribution across the three priority labels using the normal examples. `drift` generates a shifted distribution (60% high, 25% medium and 15% low) using a different set of examples. `label_noise` flips the labels of the selected fraction of generated rows. The operation only appends data; it does not start training. Run `ML lifecycle` separately when the dataset is ready.

## Train and promote a candidate to staging

### Start training

Use **Actions → ML lifecycle → Run workflow** and select `main`. The `full_release` input defaults to `false`; leave it false to run training and staging without requesting a production release.

The workflow also runs after a successful `CI security` push to `main` and daily at **02:00 UTC**. The scheduled run and a manual run reuse the image tags already committed to the Helm values; they do not build or publish images.

### Training workflow

The `ML lifecycle` workflow:

1. Validates the trigger and checks that the selected immutable image tag exists in all three ECR repositories.
2. Creates a uniquely named promotion Job in `ml-jobs` from [`jobs/manifests/promote.yaml`](../../jobs/manifests/promote.yaml). The Job resolves the oldest pending challenger on shared new labeled rows. A fail-closed decision stops the run before training.
3. If promotion is accepted, restarts staging serving and runs the in-cluster staging smoke-test Job.
4. Creates a training Job from [`jobs/manifests/train.yaml`](../../jobs/manifests/train.yaml), unless promotion was deferred or failed closed. The training Pod runs only on the `training-spot` Karpenter NodePool, using the `workload=training` node selector and matching `NoSchedule` toleration. There is no on-demand fallback. The Job has a 1,200-second active deadline.
5. Runs [`model/train.py`](../../model/train.py) through the `ml-jobs` image. It reads all labeled rows from the Tasks PostgreSQL database, trains the TF-IDF/logistic-regression pipeline, logs `accuracy` and `f1_macro` to MLflow, records the exact `train_max_id` and a dataset hash, and registers a new `task-priority-classifier` model version tagged `pending`.

The training cutoff is the highest `id` in the labeled snapshot read before the train/test split. Every row at or below that ID is in-sample for the version, including the 20% holdout. The run's own `f1_macro` is diagnostic only; it is not used by the promotion gate.

A newly trained challenger is evaluated on the next lifecycle run, not in the same run. If too few new labeled rows have arrived by then, the challenger remains pending and training is skipped until a later run has enough evaluation data.

The training Pod uses the `training` Kubernetes service account and the `tasks-db-credentials` Secret. Database connections require TLS. Training and serving clients access MLflow through its internal tracking URI; they do not receive AWS Pod Identity or direct S3 artifact permissions. The MLflow tracking server writes proxied artifacts to the `mlflow/` prefix in S3.

### Staging promotion decision

[`jobs/promote.py`](../../jobs/promote.py) resolves the oldest registered version tagged `pending` for `task-priority-classifier`. It does not select the newest version automatically, and it does not use a training run's logged `f1_macro` for the gate.

| Condition | Decision | Result |
|---|---|---|
| No pending challenger | `NO_PENDING_CANDIDATE` | No alias change; training continues. |
| No `@production` alias exists | `INITIAL_STAGING_CANDIDATE` | The candidate initializes `@staging` without a comparison; production is not changed. |
| Candidate is already the production version | `NOOP_ALREADY_PRODUCTION` | The candidate tag is repaired; training continues. |
| Shared evaluation rows are below `PROMOTION_MIN_EVAL_ROWS` | `DEFERRED_INSUFFICIENT_NEW_DATA` | The candidate stays `pending`, staging is unchanged, and training is skipped. |
| `candidate_f1 >= production_f1` | `PROMOTED_TO_STAGING` | The candidate becomes `@staging`; staging is restarted and smoke-tested. |
| `candidate_f1 < production_f1` | `REJECTED_METRIC_REGRESSION` | The candidate is tagged `rejected`; staging is unchanged and training continues. |
| Candidate `train_max_id` is missing | `FAIL_CLOSED_MISSING_TRAIN_BOUNDARY` | No alias change; the workflow fails before training. |
| Database, model load or scoring error | fail closed | No alias change; the workflow fails before training. |

The comparison is against the current `@production` version, not the previous `@staging` version. Promotion requires `candidate_f1 >= production_f1` with no tolerance and never changes `@production`.

#### Evaluation window

`model/train.py` records `train_max_id` from the exact labeled DataFrame it read. At promotion time, `T_now` is the highest labeled task ID. The evaluation rows are the labeled rows satisfying:

```sql
max(candidate.train_max_id, production.train_max_id) < id <= T_now
```

The rows are ordered by `id`. Both models are scored on the identical rows in the same order, and the row hash is logged for audit. Older rows are never added: they are in-sample for the challenger and mostly in-sample for the champion, so they would dilute the comparison.

`PROMOTION_MIN_EVAL_ROWS` defaults to `100` and is set explicitly in the promotion manifest. If fewer shared rows are available, promotion is deferred rather than decided on a noisy sample. This is not a rejection or a regression; append more labeled data and run `ML lifecycle` again.

At most one challenger is pending at a time. The workflow resolves a pending challenger before training the next one. A deferred challenger remains pending and blocks training, so a slow trickle of data cannot cause it to be silently replaced. The first run after a deployment normally reports `NO_PENDING_CANDIDATE` and trains a challenger; the following run evaluates it. This one-cycle lag is intentional.

A Spot interruption can leave a registered version that was not fully tagged. Promotion ignores versions without `promotion_status=pending`, and the next successful training run registers a fresh challenger. If more than one pending version exists, the oldest is resolved first.

### Staging rollout and smoke test

When the candidate is accepted, the workflow:

1. Restarts `staging/serving-api` so the process loads the model version behind `@staging`.
2. Waits for the Deployment rollout.
3. Creates a short-lived Job from [`jobs/manifests/staging-smoke.yaml`](../../jobs/manifests/staging-smoke.yaml).
4. Waits for `/ready`, sends a synthetic `POST /predict`, and checks that the returned model version matches the concrete version behind `@staging`. It also checks that the priority is `low`, `medium` or `high`.

The smoke-test request body is not logged. If the candidate is rejected or promotion is deferred, staging is not restarted and production release is not requested. If promotion succeeds but the staging Deployment is absent, the workflow fails; reconcile the `serving-staging` Application before retrying.

Staging has no public Gateway. For manual inspection, use a local port-forward:

```bash
kubectl -n staging port-forward service/serving-api 8000:8000
```

In another terminal:

```bash
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/ready
curl -fsS -X POST http://127.0.0.1:8000/predict \
  -H 'Content-Type: application/json' \
  -d '{"title":"Prepare release notes","description":"Summarise the deployment changes"}'
curl -fsS http://127.0.0.1:8000/metrics
```

`/health` reports process liveness. `/ready` remains unavailable until a model has loaded. `/metrics` exposes prediction counts, request duration and the loaded model version. The workflow's in-cluster smoke Job is the automated staging check; the port-forward commands are for operator inspection.

## Release the staged model to production

The production-release stage is part of `ML lifecycle`. It runs only after the lifecycle job finishes with a trained model and a staged version that passed the smoke test, and only when production release was requested.

Production release is requested automatically for a qualifying successful `CI security` push to `main`. For a manual run, set `full_release: true`. The daily scheduled run and manual runs with the default `full_release: false` stop after staging.

### Production promotion

The release Job targets the GitHub `production` Environment. Any required reviewer approval comes from the Environment's configured protection rules.

After the Environment gate, the workflow creates a Job from [`jobs/manifests/promote-production.yaml`](../../jobs/manifests/promote-production.yaml). [`jobs/promote_production.py`](../../jobs/promote_production.py) promotes the **exact model version currently behind `@staging`**; it does not select a newer registry version. It re-runs the shared-row comparison against the current `@production` version using the cumulative window `max(staging.train_max_id, production.train_max_id) < id <= T_now`. Both models receive the identical rows in the same order, and the row hash is logged. It never reuses the staging decision or a training run's logged `f1_macro`.

- If production has no alias, it initializes `@production` from staging.
- If staging already points to the production version, it succeeds as a no-op.
- If fewer than `PROMOTION_MIN_EVAL_ROWS` shared rows are available, it fails closed with `FAIL_CLOSED_INSUFFICIENT_EVAL_DATA` without moving `@production`. Append labeled data and retry the release.
- If `staging_f1 >= production_f1`, it moves `@production` to the exact staging version.
- If `staging_f1 < production_f1`, it reports `REJECTED_METRIC_REGRESSION` and leaves `@production` unchanged.
- A missing `train_max_id`, model-load error, database error or scoring error fails closed without moving `@production`.

For compatibility, an older `@production` version without `train_max_id` uses the staging cutoff only when its version number is lower than staging; otherwise the release fails closed.

A successful staging promotion does not guarantee that the later production promotion will pass: more labeled rows may have arrived, and the production Job performs a fresh comparison against the current champion at release time.

### Production rollout and verification

After the production alias is updated, the workflow:

1. Checks for `production/serving-api`. If it is absent, the workflow ensures `applications.servingProduction.enabled: true` is committed in `deploy/argocd/values.yaml` and waits for Argo CD to create the Deployment. If the Deployment already exists, it restarts it so the process loads the new `@production` version.
2. Waits for the Deployment rollout and verifies that the Deployment uses the immutable serving image tag selected for the release.
3. Waits for the `serving-public` Gateway to publish its address.
4. Creates a verification Job from [`jobs/manifests/production-verify.yaml`](../../jobs/manifests/production-verify.yaml).
5. The verification Job checks that the registry's `@production` alias matches the approved version, sends a synthetic request through the public HTTPS `POST /predict` route, and checks that the response reports the same model version and a supported priority.

The production Gateway exposes the exact `POST /predict` route. Health, readiness, metrics and management interfaces are not public. The production chart receives its ACM certificate and public-subnet CIDR inputs from the Terraform-managed configuration.

The production verification Job sets `TLS_VERIFY=false`. It therefore checks the public route and model response but does **not** validate the TLS certificate or hostname. The project’s self-signed showcase certificate is the reason for this setting; use a trusted certificate and enable verification before treating the endpoint as production-grade TLS.

## Roll back production

Use **Actions → Production rollback → Run workflow** from `main`. Supply `model_version` as a positive integer identifying an existing version of `task-priority-classifier`.

The workflow targets the GitHub `production` Environment and shares the lifecycle concurrency group. After any configured Environment protection rules are satisfied, it:

1. Checks that the requested version exists for the registered model.
2. Moves `@production` to that exact version. Rollback does not select the newest version or apply the normal shared-row promotion check; it restores the operator-selected registered version.
3. Restarts `production/serving-api` and waits for the rollout.
4. Verifies that the Deployment uses the currently committed serving image tag.
5. Runs the public production verification Job and checks that the prediction response reports the requested model version.

This workflow rolls back the **model version**, not the serving container image or the infrastructure. Do not change the MLflow alias or restart the Deployment manually as a substitute for the workflow.

## MLflow and workload inspection

MLflow is internal-only. To inspect the tracking UI, experiment and Model Registry, use a local port-forward:

```bash
kubectl -n mlflow port-forward service/mlflow 5000:5000
```

Open `http://127.0.0.1:5000`. The experiment and registered model are named `task-priority-classifier`. Inspect runs, `accuracy` and `f1_macro`, registered versions, version tags (`train_max_id`, `dataset_hash`, `promotion_status`), and the `staging` and `production` aliases.

Useful status checks:

```bash
kubectl -n argocd get applications
kubectl -n mlflow get pods,services
kubectl -n ml-jobs get jobs --sort-by=.metadata.creationTimestamp
kubectl -n ml-jobs get pods
kubectl -n staging get deployment,service,pods
kubectl -n production get deployment,service,gateway,httproute
```

For a failed Job, use its name from the GitHub Actions log:

```bash
kubectl -n ml-jobs describe job <job-name>
kubectl -n ml-jobs get pods -l job-name=<job-name> -o wide
kubectl -n ml-jobs logs job/<job-name> --all-containers=true
```

The GitHub deployer role is restricted: it can create and inspect the documented Jobs and read Pod logs, but it is not granted Secret reads, `exec`, port-forward or RBAC modification. Use an appropriately authorized operator identity for interactive access; do not broaden the workflow role to make troubleshooting easier.

For dashboards, Prometheus targets, alerts and Loki queries, see [`monitoring.md`](monitoring.md). For scheduled drift detection, reports and Pushgateway metrics, see [`drift-detection.md`](drift-detection.md). For RDS credential rotation, see [`database-credentials.md`](database-credentials.md).

## Troubleshooting and safety

- **Lifecycle run skipped after a main push:** check whether the changed paths triggered image release, whether `Image release` completed, and whether the same full Git SHA exists in all three ECR repositories. A successful CI run does not always publish images.
- **Manual or scheduled run cannot resolve images:** confirm the committed MLflow and serving image tags match and that the selected SHA exists in all three ECR repositories.
- **Training Pod remains Pending:** inspect Pod events and Spot capacity for `training-spot`. There is no on-demand fallback; do not remove the node selector or toleration to force training onto another pool.
- **Training fails because there is no usable data:** run `ML jobs` with `operation: seed` if no labeled rows exist, or append data with `add-data`, then retry `ML lifecycle`.
- **Staging promotion is deferred:** the shared evaluation window has fewer than `PROMOTION_MIN_EVAL_ROWS` labeled rows. The challenger remains pending and training is skipped. Append data with `ML jobs` and run `ML lifecycle` again; do not lower the threshold or change aliases manually.
- **Staging promotion fails:** inspect `eval_rows`, `candidate_f1_macro`, `production_f1_macro`, `eval_hash` and the promotion Job logs. Missing training boundaries, database errors, model-load errors and scoring errors fail closed; do not move aliases manually to bypass the decision.
- **Staging does not become Ready:** verify that `@staging` exists, the serving Application is Synced/Healthy, the Deployment rollout completed and the serving logs show a successful model load.
- **Production release waits for approval:** check the GitHub `production` Environment protection settings and the pending deployment status.
- **Production promotion fails after approval:** inspect `eval_rows`, `staging_f1_macro`, `production_f1_macro`, `eval_hash` and the production promotion Job logs. Insufficient evaluation rows fail closed; append labeled data and retry. Staging can also lose to the current production version at release time; in either case `@production` remains unchanged.
- **Production verification fails:** check the Deployment image tag, Gateway address and status, production alias, and model version returned by the public prediction response. The verification Job does not validate TLS certificates.

Never print database passwords, Kubernetes Secret values, database URLs containing credentials or request payloads into terminal transcripts, GitHub logs, tickets or evidence files. Use the workflows for model-alias changes and serving restarts so promotion, rollout and verification remain tied together.
