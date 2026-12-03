import pandas as pd
import pytest
from types import SimpleNamespace

from model import train


class FakeRun:
    def __init__(self, run_id):
        self.info = SimpleNamespace(run_id=run_id)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False


class FakeMlflow:
    def __init__(self, run_id="run-123", model_info=None, version="7"):
        self.run_id = run_id
        self.model_info = model_info or SimpleNamespace(
            model_uri=f"runs:/{run_id}/model"
        )
        self.version = version
        self.tracking_uri = None
        self.experiment = None
        self.params = {}
        self.metrics = {}
        self.logged_models = []
        self.registered_models = []
        self.sklearn = SimpleNamespace(log_model=self.log_model)

    def set_tracking_uri(self, tracking_uri):
        self.tracking_uri = tracking_uri

    def set_experiment(self, experiment):
        self.experiment = experiment

    def start_run(self):
        return FakeRun(self.run_id)

    def log_param(self, key, value):
        self.params[key] = value

    def log_metric(self, key, value):
        self.metrics[key] = value

    def log_model(self, pipeline, artifact_path):
        self.logged_models.append((pipeline, artifact_path))
        return self.model_info

    def register_model(self, model_uri, model_name):
        self.registered_models.append((model_uri, model_name))
        return SimpleNamespace(version=self.version)


class FakeMlflowClient:
    def __init__(self, fail_first=0, fail_always=False):
        self.fail_first = fail_first
        self.fail_always = fail_always
        self.tag_calls = []
        self.tags = {}

    def set_model_version_tag(self, model_name, version, key, value):
        self.tag_calls.append((model_name, version, key, value))
        if self.fail_always or self.fail_first > 0:
            if self.fail_first > 0:
                self.fail_first -= 1
            raise RuntimeError("tag write unavailable")
        self.tags[key] = value


def training_dataframe(rows=30):
    priorities = ["low", "medium", "high"]
    records = [
        {
            "id": 100 + index,
            "title": f"title {index}",
            "description": f"description {index}",
            "priority": priorities[index % len(priorities)],
        }
        for index in range(rows)
    ]
    frame = pd.DataFrame(records)
    frame["text"] = frame["title"] + " " + frame["description"]
    return frame


def test_load_dataset_selects_id_and_builds_text_with_empty_fallbacks(monkeypatch):
    captured = {}
    frame = pd.DataFrame(
        {
            "id": [1, 2],
            "title": [None, "Second"],
            "description": ["First", None],
            "priority": ["low", "high"],
        }
    )

    def fake_read_sql(sql, engine):
        captured["sql"] = sql
        captured["engine"] = engine
        return frame.copy()

    monkeypatch.setattr(train, "create_engine", lambda url: f"engine:{url}")
    monkeypatch.setattr(train.pd, "read_sql", fake_read_sql)

    result = train.load_dataset()

    assert "SELECT id, title, description, priority" in captured["sql"]
    assert "priority IS NOT NULL" in captured["sql"]
    assert result["text"].tolist() == [" First", "Second "]


def test_load_dataset_rejects_empty_data(monkeypatch):
    empty = pd.DataFrame(
        columns=["id", "title", "description", "priority"]
    )

    monkeypatch.setattr(train, "create_engine", lambda url: object())
    monkeypatch.setattr(train.pd, "read_sql", lambda sql, engine: empty.copy())

    with pytest.raises(RuntimeError, match="No labeled tasks found"):
        train.load_dataset()


def test_dataset_hash_is_order_independent_and_content_sensitive():
    frame = pd.DataFrame(
        {
            "id": [2, 1],
            "title": [None, "First"],
            "description": ["Second", None],
            "priority": ["high", "low"],
        }
    )

    baseline = train.compute_dataset_hash(frame)

    assert train.compute_dataset_hash(frame.iloc[::-1]) == baseline
    assert len(baseline) == 64

    changed = frame.copy()
    changed.loc[changed["id"] == 1, "title"] = "Changed"
    assert train.compute_dataset_hash(changed) != baseline


def test_main_logs_exact_provenance_and_registers_the_run_model(monkeypatch):
    frame = training_dataframe()
    fake_mlflow = FakeMlflow()
    fake_client = FakeMlflowClient()

    monkeypatch.setattr(train, "load_dataset", lambda: frame.copy())
    monkeypatch.setattr(train, "mlflow", fake_mlflow)
    monkeypatch.setattr(train, "MlflowClient", lambda: fake_client)

    train.main()

    expected_hash = train.compute_dataset_hash(frame)
    assert fake_mlflow.params["train_max_id"] == 129
    assert fake_mlflow.params["dataset_rows"] == 30
    assert fake_mlflow.params["dataset_hash"] == expected_hash
    assert fake_mlflow.params["train_rows"] == 24
    assert fake_mlflow.params["test_rows"] == 6
    assert set(fake_mlflow.metrics) == {"accuracy", "f1_macro"}
    assert fake_mlflow.logged_models[0][1] == "model"
    assert fake_mlflow.registered_models == [
        ("runs:/run-123/model", "task-priority-classifier")
    ]
    assert fake_client.tags == {
        "train_max_id": "129",
        "dataset_hash": expected_hash,
        "training_run_id": "run-123",
        "promotion_status": "pending",
    }
    assert fake_client.tag_calls[-1][2] == "promotion_status"


def test_register_and_tag_model_retries_transient_write_failures(monkeypatch):
    fake_mlflow = FakeMlflow()
    fake_client = FakeMlflowClient(fail_first=1)
    sleeps = []

    monkeypatch.setattr(train, "mlflow", fake_mlflow)
    monkeypatch.setattr(train, "MlflowClient", lambda: fake_client)
    monkeypatch.setattr(train.time, "sleep", sleeps.append)

    version = train.register_and_tag_model("pipeline", "run-123", 129, "abc123")

    assert version == "7"
    assert sleeps == [1]
    assert fake_client.tags == {
        "train_max_id": "129",
        "dataset_hash": "abc123",
        "training_run_id": "run-123",
        "promotion_status": "pending",
    }
    assert fake_client.tag_calls[-1][2] == "promotion_status"


def test_register_and_tag_model_fails_after_all_tag_attempts(monkeypatch):
    fake_mlflow = FakeMlflow()
    fake_client = FakeMlflowClient(fail_always=True)
    sleeps = []

    monkeypatch.setattr(train, "mlflow", fake_mlflow)
    monkeypatch.setattr(train, "MlflowClient", lambda: fake_client)
    monkeypatch.setattr(train.time, "sleep", sleeps.append)

    with pytest.raises(RuntimeError, match="failed to tag model version 7"):
        train.register_and_tag_model("pipeline", "run-123", 129, "abc123")

    assert sleeps == [1, 2]
    assert fake_client.tags == {}


def test_register_and_tag_model_falls_back_to_the_run_artifact_uri(monkeypatch):
    fake_mlflow = FakeMlflow(model_info=SimpleNamespace())
    fake_client = FakeMlflowClient()

    monkeypatch.setattr(train, "mlflow", fake_mlflow)
    monkeypatch.setattr(train, "MlflowClient", lambda: fake_client)

    train.register_and_tag_model("pipeline", "run-123", 129, "abc123")

    assert fake_mlflow.registered_models == [
        ("runs:/run-123/model", "task-priority-classifier")
    ]
