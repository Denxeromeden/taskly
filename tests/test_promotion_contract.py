from pathlib import Path
import re

import yaml


ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = ROOT / "docs" / "contracts" / "workloads.yaml"
PROMOTION_MANIFESTS = [
    ROOT / "jobs" / "manifests" / "promote.yaml",
    ROOT / "jobs" / "manifests" / "promote-production.yaml",
]
DB_SECRETS = {
    "TASKS_DB_HOST": "host",
    "TASKS_DB_PORT": "port",
    "TASKS_DB_NAME": "dbname",
    "TASKS_DB_USERNAME": "username",
    "TASKS_DB_PASSWORD": "password",
}


def promotion_environment(manifest_path):
    document = yaml.safe_load(manifest_path.read_text())
    containers = document["spec"]["template"]["spec"]["containers"]
    assert len(containers) == 1
    return {
        item["name"]: item
        for item in containers[0].get("env", [])
    }


def test_contract_declares_mutable_training_and_shared_row_evaluation():
    contract = yaml.safe_load(CONTRACT_PATH.read_text())

    model = contract["model"]
    assert model["training_script_mutable"] is True
    assert model["promotion_metric"] == "f1_macro"
    assert model["promotion_rule"] == (
        "candidate_greater_than_or_equal_to_production"
    )
    assert model["promotion_evaluation"] == "shared_new_rows_since_train_max_id"


def test_promotion_manifests_have_database_credentials_and_evaluation_budget():
    for manifest_path in PROMOTION_MANIFESTS:
        document = yaml.safe_load(manifest_path.read_text())
        environment = promotion_environment(manifest_path)
        container = document["spec"]["template"]["spec"]["containers"][0]

        for variable, secret_key in DB_SECRETS.items():
            secret_ref = environment[variable]["valueFrom"]["secretKeyRef"]
            assert secret_ref["name"] == "tasks-db-credentials"
            assert secret_ref["key"] == secret_key

        assert environment["PROMOTION_MIN_EVAL_ROWS"]["value"] == "100"
        assert document["spec"]["activeDeadlineSeconds"] >= 600
        assert container["resources"]["limits"]["memory"] == "1Gi"


def test_workflow_resolves_promotion_before_training_and_handles_deferral():
    workflow = (ROOT / ".github" / "workflows" / "ml-lifecycle.yml").read_text()
    job = workflow.split("  train-and-stage:", 1)[1].split(
        "  production-release:", 1
    )[0]

    assert "DEFERRED_INSUFFICIENT_NEW_DATA" in job
    assert job.index("jobs/manifests/promote.yaml") < job.index(
        "jobs/manifests/train.yaml"
    )
    assert re.search(r'wait_for_job "\$promote_job" 660', job)
