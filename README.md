# Taskly MLFlowOps

An end-to-end MLOps platform that automates container delivery, model training, evaluation,
promotion and production serving on AWS EKS.

Terraform provisions the AWS foundation, GitHub Actions builds and scans immutable container
images and orchestrates the ML lifecycle, and Argo CD manages persistent Kubernetes workloads.
MLflow provides experiment tracking and model versioning; a registry-backed FastAPI service serves
approved model versions.

The example model predicts task priority from a task's title and description. Its algorithm is
intentionally simple (TF-IDF + logistic regression): the focus is the infrastructure and automation
around the model lifecycle, not model complexity.

## Architecture

```mermaid
flowchart TD
    SRC[GitHub commit] --> CI[CI security]
    CI -->|image-relevant changes on main| BUILD[Build and scan images]
    BUILD --> ECR[(ECR: immutable Git SHA tags)]
    BUILD -->|update image tags| GIT[Git-managed Helm values]
    GIT --> ARGO[Argo CD]
    TF[Terraform] --> AWS[AWS: VPC, EKS, RDS, S3, ECR, IAM]
    AWS --> EKS[EKS platform]
    ARGO --> EKS
    EKS --> NODES[Managed base node group + Karpenter pools]
    ECR -->|Pulled by kubelet / container runtime| NODES

    TRIGGER[ML lifecycle workflow] --> TRAIN[Training Job]
    DB[(RDS PostgreSQL: tasks + mlflow databases)] --> TRAIN
    MLFLOW --> DB
    MLFLOW --> S3[(S3: MLflow artifacts)]
    DRIFT --> S3
    SPOT[Karpenter training Spot NodePool] --> TRAIN
    TRAIN -->|model and metrics| MLFLOW[MLflow tracking and registry]
    MLFLOW --> CHECK{Candidate metric >= production?}
    TRIGGER[ML lifecycle workflow] --> PROMOTE[Promotion Job]
    DB[(RDS: labelled task data)] --> PROMOTE
    MLFLOW[MLflow tracking and registry] --> PROMOTE
    PROMOTE -->|No pending challenger or no-op| TRAIN[Training Job]
    PROMOTE --> CHECK{Candidate F1 >= production F1<br/>on shared new rows?}
    CHECK -->|Rejected| KEEP[Keep current staging unchanged]
    CHECK -->|Deferred| HOLD[Keep challenger pending<br/>skip training]
    CHECK -->|Accepted| STAGE[Set staging alias]
    STAGE --> SMOKE[Restart staging and run smoke test]
    SMOKE --> TRAIN
    KEEP --> TRAIN
    DB --> TRAIN
    SPOT[Karpenter training Spot NodePool] --> TRAIN
    TRAIN -->|model, cutoff and pending tag| MLFLOW
    SMOKE --> APPROVAL[Protected production approval]
    APPROVAL --> PROD[Set production alias]
    PROD --> SERVE[Production serving API]

    CLIENT[HTTPS POST /predict] --> ALB[Internet-facing AWS ALB]
    ALB --> GW[Gateway API HTTPRoute: exact POST /predict]
    GW --> SERVE
    SERVE --> OBS[Prometheus, Grafana and Loki]
    DRIFT[Drift detection Job] --> OBS
```

- Terraform provisions the VPC, EKS, RDS PostgreSQL, S3 artifact storage, ECR, IAM and KMS.
- GitHub Actions builds the `mlflow`, `ml-jobs` and `serving` images, tags them with the full Git
  SHA and updates the corresponding Helm image references.
- Argo CD owns persistent workloads; GitHub Actions creates the short-lived data, training and
  promotion Jobs.
- Karpenter provides Spot capacity for training. MLflow, serving and platform workloads use
  on-demand capacity.
- MLflow aliases (`staging` and `production`) select model versions independently of container
  image versions. The model is loaded from the registry when the serving process starts.
- Only the production `POST /predict` route is exposed publicly. Management UIs, health endpoints
  and metrics remain internal or are accessed through `kubectl port-forward`.
  
## Platform components and their roles

| Component | Role in this project |
|---|---|
| Argo CD | Reconciles platform and application resources from Git. It manages persistent workloads and the scheduled drift detection CronJob; GitHub Actions triggers the data, training and promotion Jobs. |
| MLflow Tracking Server and Model Registry | Records experiment parameters, metrics and artifacts, and manages registered model versions. The `staging` and `production` aliases select which model version the serving API loads, independently of its container image version. |
| EKS managed node group (`base`) | Provides baseline on-demand capacity for core cluster workloads. Starts with two nodes (minimum 2, maximum 3), labelled `workload=base`. MLflow is explicitly scheduled onto this node group, independently of Karpenter-provisioned capacity. |
| Karpenter | Dynamically provisions workload-specific EC2 nodes through two NodePools: `general-ondemand` for serving and `training-spot` for training Jobs. The production serving HPA can increase pod replicas; Karpenter provisions additional nodes when those pods cannot be scheduled on existing capacity. |
| AWS Load Balancer Controller and Gateway API | The `aws-alb` GatewayClass provisions an internet-facing AWS Application Load Balancer for production serving. Its `HTTPRoute` exposes only the exact `POST /predict` endpoint; staging has no public Gateway. |
| External Secrets Operator, ClusterSecretStore and Reloader | External Secrets synchronises RDS credentials from AWS Secrets Manager into Kubernetes Secrets. Secrets are refreshed hourly; AWS rotates the application database credentials every 30 days, and Reloader restarts annotated consumers such as MLflow after secret changes. |
| Amazon ECR | Stores the MLflow, ML Jobs and serving container images, tagged with immutable Git commit SHAs. It stores container images, not trained model artifacts. |
| Amazon S3 | Stores MLflow model artifacts and aggregate drift reports. A separate bucket stores CloudTrail audit logs. |
| Amazon RDS PostgreSQL | Hosts two logical databases: `tasks` for labelled task data and `mlflow` for MLflow backend metadata. They use separate application users and credentials. |
| Prometheus and Alertmanager | Collect metrics and evaluate alerting rules for the platform and application. |
| Grafana | Provides dashboards for application traffic, prediction latency, errors, model versions, deployment health and drift metrics. |
| Loki and Alloy | Collect and store workload logs for querying through Grafana. |
| Pushgateway | Receives metrics from short-lived Kubernetes Jobs, such as drift detection, which may finish before Prometheus can scrape them. |

Production serving uses a CPU-based HPA (70% target, 2–4 replicas). Staging remains at one replica without autoscaling. Karpenter scales node capacity to accommodate pending pods; it does not scale application replicas itself.

## Model lifecycle

The main workflow is `ML lifecycle`. It can be started after a successful CI run on `main`, on its
daily schedule, or manually from GitHub Actions.

1. **Train:** a Kubernetes Job reads all labelled rows from the Tasks PostgreSQL database, trains
   the classifier and logs its parameters, metrics and model to MLflow. It records the exact
   `train_max_id` of the labelled snapshot, logs a dataset hash and tags the new model version
   `pending`. The Job is restricted to the `training-spot` Karpenter NodePool; there is no
   on-demand fallback.
2. **Evaluate:** the next lifecycle run resolves the oldest pending challenger. The candidate and
   the model currently behind `@production` are scored on the same labelled rows whose IDs are
   above both models' `train_max_id` and at or below the current maximum task ID. The candidate
   must score at least as well as production (`>=`) on that shared window; historical logged
   `f1_macro` values are not compared. If fewer than `PROMOTION_MIN_EVAL_ROWS` (100 by default)
   shared rows exist, promotion is deferred and the challenger remains pending. Promotion runs
   before training, so a newly trained challenger is evaluated on the following lifecycle run.
3. **Stage:** a promoted candidate receives the `@staging` alias. The staging serving Deployment
   is restarted and an in-cluster smoke test checks the prediction service. A rejected or deferred
   candidate leaves the existing staging alias and Deployment unchanged. A deferral also skips
   training so that only one challenger stays pending; the first run with no production model can
   initialise `@staging` without a comparison.
4. **Release:** a production release must be explicitly requested with `full_release: true` on a
   manual `ML lifecycle` run. After staging succeeds, the protected `production` GitHub Environment
   requires reviewer approval before the workflow moves `@production` and verifies the public
   prediction endpoint. The release Job re-runs the same shared-row comparison against the current
   production version and fails closed if too few new labelled rows are available.
5. **Rollback:** the protected `Production rollback` workflow can restore an existing registered
   model version to `@production`, restart serving and verify the public prediction response.

Training, promotion and rollback workflows share a concurrency group so model alias changes do not
race one another. Do not change MLflow aliases or serving Deployments manually; use the documented
workflows.

## Image delivery and GitOps

`CI security` runs on pull requests, pushes to `main` and manual dispatches. It runs the Python test
suite, dependency and code scans, Terraform validation and Helm lint/render checks. For image-relevant
changes on `main`, it calls the reusable `Image release` workflow.

`Image release` builds and scans three images:

- `images/mlflow/` — MLflow tracking server image.
- `images/ml-jobs/` — data, training, promotion and drift Job image.
- `images/serving/` — registry-backed prediction API image.

On `main`, the workflow publishes each image to its ECR repository using the full 40-character Git
SHA as an immutable tag, then commits the tag to `deploy/charts/<component>/values-image.yaml`.
Argo CD observes the Git change and reconciles the persistent workloads. It does not manage the
run-specific training or promotion Jobs; GitHub Actions creates those from the templates in
`jobs/manifests/`.

## Serving API

The serving container loads the registered model version behind its configured MLflow alias at
startup. Staging and production use the same serving image, with separate namespaces and aliases.

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/predict` | Predict `priority` (`low`, `medium` or `high`) from `title` and `description` |
| `GET` | `/health` | Process liveness |
| `GET` | `/ready` | Ready after a registry model has loaded |
| `GET` | `/metrics` | Prediction count, latency and loaded model version |

The production Gateway exposes only the exact `POST /predict` route over HTTPS. The other endpoints
are available internally for Kubernetes probes and monitoring.

## Infrastructure and AWS deployment

### Prerequisites

- AWS account and AWS CLI credentials with the permissions required by the Terraform stacks.
- Terraform 1.17.1, `kubectl`, Helm 3 and Git.
- Python 3.12 for local development and tests.
- A GitHub repository with Actions enabled.

Set `terraform/infra/terraform.tfvars` before provisioning, including the administrative principal
ARNs. Create a local `terraform/platform/terraform.tfvars` with `region` set to
`terraform -chdir=terraform/infra output -raw region` and `argocd_repo_url` set to the repository
Argo CD should track. When deploying a fork, also update the repository reference in
`deploy/argocd/templates/db-bootstrap-application.yaml`.

Provision the stacks in order. Review each plan before applying it:

```bash
terraform -chdir=terraform/bootstrap init
terraform -chdir=terraform/bootstrap plan -out=bootstrap.tfplan
terraform -chdir=terraform/bootstrap apply bootstrap.tfplan

scripts/init-backends.sh

terraform -chdir=terraform/infra init -backend-config=backend.hcl
terraform -chdir=terraform/infra plan -out=infra.tfplan
terraform -chdir=terraform/infra apply infra.tfplan

terraform -chdir=terraform/platform init -backend-config=backend.hcl
terraform -chdir=terraform/platform plan -out=platform.tfplan
terraform -chdir=terraform/platform apply platform.tfplan

scripts/verify-foundation.sh
```

The bootstrap stack creates the remote state backend used by the `infra` and `platform` stacks.
The foundation verifier checks the deployed AWS and Kubernetes prerequisites; it does not replace
the workload acceptance checks in the runbooks.

Configure the GitHub Actions repository variable `AWS_REGION` and secret `AWS_ROLE_ARN` using the
region and GitHub Actions role ARN outputs from the infra stack. Workflows assume the role through
GitHub OIDC; do not add long-lived AWS access keys to repository secrets. Configure the GitHub
`production` Environment with required reviewers before requesting a production release.

Terraform `apply` and `destroy` require explicit human approval. See
[`docs/operations/foundation-deployment.md`](docs/operations/foundation-deployment.md) for the full procedure,
expected checks and credential-rotation steps.

## GitHub Actions workflows

| Workflow | Trigger | Purpose |
|---|---|---|
| `CI security` | Pull request, push to `main`, manual | Tests, dependency/code/configuration scans, Terraform and Helm validation; calls image release when required |
| `Image release` | Reusable workflow called by CI on image-relevant changes to `main` | Build, scan and publish the MLflow, jobs and serving images; commit immutable SHA tags |
| `ML lifecycle` | Successful CI push to `main`, daily at 02:00 UTC, manual | Resolve a pending challenger on shared new rows, train the next challenger, stage and smoke-test, then optionally request production approval |
| `ML jobs` | Manual from `main` | Seed labelled starter data or append normal/drift synthetic data |
| `Production rollback` | Manual from `main`, protected `production` Environment | Restore an existing model version and verify production serving |
| `Monitoring validation` | Pull request, push to `main`, manual | Lint and render monitoring and serving charts |

Manual `ML lifecycle` runs reuse the latest committed image tag. Set `full_release: true` to
request production promotion after staging passes. `ML jobs` is limited to `seed` and `add-data`; it
does not promote models or change production.

## Observability and drift detection

The monitoring stack includes Prometheus, Alertmanager, Grafana, Loki, Alloy and Pushgateway.
The `MLFlowOps Overview` dashboard covers prediction traffic, errors, latency, loaded model
versions, deployment health, drift metrics and workload logs.

Access Grafana through a local port-forward:

```bash
kubectl -n monitoring port-forward svc/monitoring-grafana 3000:80
```

Then open <http://localhost:3000>. The MLflow UI is also internal:

```bash
kubectl -n mlflow port-forward svc/mlflow 5000:5000
```

Then open <http://localhost:5000>. Prometheus, Alertmanager, MLflow and Grafana are not exposed
through the public Gateway.

The Argo CD-managed drift CronJob compares recent labelled data with an older reference window,
uses the production model to evaluate prediction drift, uploads an aggregate report to S3 and
publishes metrics to Pushgateway. It is configured for a six-hour schedule; follow the drift runbook to validate and test it.

See [`docs/operations/monitoring.md`](docs/operations/monitoring.md) and
[`docs/operations/drift-detection.md`](docs/operations/drift-detection.md) for dashboards, alerts, log queries
and drift operations.

## Local development

The local Docker Compose stack supports the Taskly API and its PostgreSQL/Redis dependencies. It is
a development and data-source environment, not a deployment of the MLOps platform:

```bash
docker compose up --build
curl http://localhost:8000/health
# {"status":"ok","service":"tasks-api"}
```

### Train a model locally

Model dependencies are separate from the API runtime. Start PostgreSQL and create a model virtual
environment:

```bash
docker compose up -d db
python3.12 -m venv .venv-model
source .venv-model/bin/activate       # Windows: .venv-model\Scripts\activate
pip install -r model/requirements.txt "mlflow==2.22.5"
```

Seed labelled rows, then start a local MLflow tracking server in a separate terminal:

```bash
DATABASE_URL=postgresql+psycopg2://tasks:tasks@localhost:5432/tasks \
  python model/generate_data.py

mlflow server --host 127.0.0.1 --port 5050 --backend-store-uri ./mlruns
```

Run training against that server:

```bash
DATABASE_URL=postgresql+psycopg2://tasks:tasks@localhost:5432/tasks \
MLFLOW_TRACKING_URI=http://127.0.0.1:5050 \
  python model/train.py
```

`model/simulate_data.py` can append synthetic rows with `--mode normal` or `--mode drift`.
The in-cluster data workflow exposes the same modes through `ML jobs`.

## Tests

The tests cover the supporting API, serving service, ML Jobs and infrastructure/deployment
contracts. They use in-memory SQLite and fake Redis where appropriate; Docker and AWS are not
required to run the test suite.

```bash
python3.12 -m venv .venv-dev
source .venv-dev/bin/activate
pip install -r requirements-dev.txt
pip install -r model/requirements.txt -c constraints/ml-runtime.txt
pip install -r images/mlflow/requirements.txt -c constraints/ml-runtime.txt
pip install -r serving/requirements.txt -c constraints/ml-runtime.txt
pip check
python -m pytest -q tests serving/tests
```

## Repository layout

| Path | Purpose |
|---|---|
| `.github/workflows/` | CI, image release, ML lifecycle, data Jobs, rollback and monitoring validation |
| `images/` | Dockerfiles and runtime dependencies for MLflow, ML Jobs and serving |
| `model/` | Model training, starter-data generation and normal/drift data simulation |
| `jobs/` | Kubernetes Job entrypoints and manifests for training, promotion, rollback, smoke tests and drift |
| `serving/` | Registry-backed prediction API, model loading, structured logs and Prometheus metrics |
| `deploy/` | Argo CD Applications and Helm charts for platform and workloads |
| `terraform/` | Bootstrap, AWS infrastructure, EKS and Kubernetes platform provisioning |
| `docs/` | Workload/foundation contracts, runbooks, versions and security documentation |
| `scripts/` | Image build, backend initialization, foundation verification and teardown helpers |
| Root Python modules | Supporting Taskly API, PostgreSQL persistence and Redis cache |

## Documentation

| Document | Description |
|---|---|
| [`deploy/argocd/README.md`](deploy/argocd/README.md) | Argo CD ownership and workload reconciliation |
| [`docs/contracts/workloads.yaml`](docs/contracts/workloads.yaml) | Model, MLflow, Jobs, serving and monitoring interfaces |
| [`docs/contracts/foundation.yaml`](docs/contracts/foundation.yaml) | AWS, cluster, storage, identity and network contract |
| [`docs/operations/model-lifecycle.md`](docs/operations/model-lifecycle.md) | Data Jobs, training, staging promotion and serving operations |
| [`docs/operations/drift-detection.md`](docs/operations/drift-detection.md) | Drift detection, reports and Pushgateway operations |
| [`docs/operations/monitoring.md`](docs/operations/monitoring.md) | Grafana, Prometheus, alerts and Loki |
| [`docs/operations/foundation-deployment.md`](docs/operations/foundation-deployment.md) | AWS foundation deployment and verification |
| [`docs/operations/database-credentials.md`](docs/operations/database-credentials.md) | Credential rotation |
| [`docs/operations/teardown.md`](docs/operations/teardown.md) | Safe teardown and cleanup |
| [`docs/reference/versions.md`](docs/reference/versions.md) | Pinned Terraform, Helm, ML and application versions |
| [`docs/security/threat-model.md`](docs/security/threat-model.md) | Threat model and trust boundaries |
| [`docs/security/iam-policy.md`](docs/security/iam-policy.md) | IAM and workload permission details |

## Main limitations

- **Database availability:** RDS PostgreSQL is deployed in a single Availability Zone (`multi_az = false`). Automated backups are retained for seven days; this is not a highly available database configuration, but a cost trade-off for the project.
- **EKS API exposure:** The public EKS API endpoint allows `0.0.0.0/0` by default. IAM authentication is still required, but the network access range should be restricted before using the setup in a real environment.
- **TLS certificate:** The platform Terraform stack creates a self-signed ACM certificate when no certificate ARN is supplied. Provide a trusted ACM certificate for normal browser access.
- **Monitoring retention and availability:** Prometheus and Loki use single-replica configurations with seven-day retention. Loki uses filesystem storage rather than an object-storage backend.
- **Security scan enforcement:** Not every security finding blocks CI. Checkov is soft-fail, known vulnerabilities in the MLflow/jobs/serving dependency set produce warnings, and the Trivy image vulnerability scan is non-blocking. A green workflow does not mean every security finding has been resolved.
