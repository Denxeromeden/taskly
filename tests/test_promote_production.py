from types import SimpleNamespace

import pytest

from jobs.db import LabeledTask
from jobs.promote import DEFAULT_MODEL_NAME, PromotionError
from jobs.promote_production import main, promote_staging_to_production


MODEL_NAME = DEFAULT_MODEL_NAME


class MissingAliasError(Exception):
    error_code = "RESOURCE_DOES_NOT_EXIST"


class InvalidParameterAliasError(Exception):
    error_code = "INVALID_PARAMETER_VALUE"


def model_version(version, *, train_max_id=None, run_id=None):
    tags = {}
    if train_max_id is not None:
        tags["train_max_id"] = str(train_max_id)
    return SimpleNamespace(
        version=str(version),
        tags=tags,
        run_id=run_id or f"run-{version}",
    )


class StubMlflowClient:
    def __init__(
        self,
        versions,
        *,
        production=None,
        staging=None,
        alias_update_error=None,
    ):
        self.versions = list(versions)
        self.aliases = {}
        if production is not None:
            self.aliases["production"] = production
        if staging is not None:
            self.aliases["staging"] = staging
        self.alias_update_error = alias_update_error
        self.alias_updates = []
        self.alias_lookups = []
        self.run_lookups = []

    def _find(self, version):
        for item in self.versions:
            if str(item.version) == str(version):
                return item
        return None

    def get_model_version_by_alias(self, name, alias):
        self.alias_lookups.append((name, alias))
        if alias not in self.aliases:
            raise MissingAliasError(f"{alias} alias does not exist")
        return self.aliases[alias]

    def set_registered_model_alias(self, name, alias, version):
        if self.alias_update_error is not None:
            raise self.alias_update_error
        found = self._find(version)
        if found is None:
            found = SimpleNamespace(version=str(version), tags={})
        self.aliases[alias] = found
        self.alias_updates.append((name, alias, str(version)))

    def get_run(self, run_id):
        self.run_lookups.append(run_id)
        raise AssertionError("the production gate must not read historic metrics")


class RecordingLoader:
    def __init__(self, rows):
        self.rows = list(rows)
        self.calls = []

    def __call__(self, after_id, up_to_id):
        self.calls.append((after_id, up_to_id))
        return [
            row for row in self.rows if after_id < row.id <= up_to_id
        ]


class RecordingScorer:
    def __init__(self, scores):
        self.scores = scores
        self.calls = []

    def __call__(self, model_uri, rows):
        self.calls.append((model_uri, [row.id for row in rows]))
        return self.scores[model_uri]


def uri(version):
    return f"models:/{MODEL_NAME}/{version}"


def task(task_id, priority="low"):
    return LabeledTask(
        id=task_id,
        title=f"title {task_id}",
        description=f"description {task_id}",
        priority=priority,
    )


def test_first_release_moves_the_exact_staging_version_to_production():
    staging = model_version(3)
    client = StubMlflowClient(
        [model_version(9), staging],
        staging=staging,
    )
    loader = RecordingLoader([task(4)])
    scorer = RecordingScorer({})
    logs = []

    result = promote_staging_to_production(
        client,
        loader=loader,
        now_id=20,
        scorer=scorer,
        min_eval_rows=1,
        log=logs.append,
    )

    assert result.decision == "INITIALIZED_PRODUCTION"
    assert result.staging_version == "3"
    assert result.production_version is None
    assert client.alias_updates == [(MODEL_NAME, "production", "3")]
    assert client.aliases["production"] is staging
    assert loader.calls == []
    assert scorer.calls == []
    assert "staging_version=3" in logs[-1]
    assert "decision=INITIALIZED_PRODUCTION" in logs[-1]


def test_same_version_is_an_idempotent_successful_noop():
    current = model_version(4)
    client = StubMlflowClient(
        [current],
        production=current,
        staging=current,
    )
    loader = RecordingLoader([task(5)])
    scorer = RecordingScorer({})

    result = promote_staging_to_production(
        client,
        loader=loader,
        now_id=20,
        scorer=scorer,
        min_eval_rows=1,
    )

    assert result.decision == "NOOP_ALREADY_CURRENT"
    assert result.staging_version == "4"
    assert result.production_version == "4"
    assert client.alias_updates == []
    assert loader.calls == []
    assert scorer.calls == []


def test_staging_win_on_shared_rows_promotes_to_production():
    staging = model_version(4, train_max_id=10, run_id="staging-run")
    production = model_version(3, train_max_id=8, run_id="production-run")
    client = StubMlflowClient(
        [staging, production],
        production=production,
        staging=staging,
    )
    rows = [task(11), task(12), task(13), task(14), task(15)]
    loader = RecordingLoader(rows)
    scorer = RecordingScorer({uri("4"): 0.86, uri("3"): 0.82})
    logs = []

    result = promote_staging_to_production(
        client,
        loader=loader,
        now_id=20,
        scorer=scorer,
        min_eval_rows=3,
        log=logs.append,
    )

    assert result.decision == "PROMOTED_TO_PRODUCTION"
    assert result.staging_metric == pytest.approx(0.86)
    assert result.production_metric == pytest.approx(0.82)
    assert result.eval_rows == 5
    assert result.eval_min_id == 11
    assert result.eval_max_id == 15
    assert client.alias_updates == [(MODEL_NAME, "production", "4")]
    assert client.aliases["production"] is staging
    assert loader.calls == [(10, 20)]
    assert scorer.calls == [
        (uri("4"), [11, 12, 13, 14, 15]),
        (uri("3"), [11, 12, 13, 14, 15]),
    ]
    assert client.run_lookups == []
    assert "staging_f1_macro=0.860000" in logs[-1]
    assert "production_f1_macro=0.820000" in logs[-1]
    assert "decision=PROMOTED_TO_PRODUCTION" in logs[-1]


def test_equal_shared_row_scores_promote_to_production():
    staging = model_version(4, train_max_id=10)
    production = model_version(3, train_max_id=8)
    client = StubMlflowClient(
        [staging, production],
        production=production,
        staging=staging,
    )
    loader = RecordingLoader([task(11), task(12)])
    scorer = RecordingScorer({uri("4"): 0.80, uri("3"): 0.80})

    result = promote_staging_to_production(
        client,
        loader=loader,
        now_id=20,
        scorer=scorer,
        min_eval_rows=2,
    )

    assert result.decision == "PROMOTED_TO_PRODUCTION"
    assert client.alias_updates == [(MODEL_NAME, "production", "4")]


def test_staging_loss_on_shared_rows_rejects_without_moving_aliases():
    staging = model_version(4, train_max_id=10)
    production = model_version(3, train_max_id=8)
    client = StubMlflowClient(
        [staging, production],
        production=production,
        staging=staging,
    )
    loader = RecordingLoader([task(11), task(12), task(13)])
    scorer = RecordingScorer({uri("4"): 0.80, uri("3"): 0.85})
    logs = []

    with pytest.raises(PromotionError) as error:
        promote_staging_to_production(
            client,
            loader=loader,
            now_id=20,
            scorer=scorer,
            min_eval_rows=3,
            log=logs.append,
        )

    assert error.value.decision == "REJECTED_METRIC_REGRESSION"
    assert client.alias_updates == []
    assert client.aliases["production"] is production
    assert client.aliases["staging"] is staging
    assert client.run_lookups == []
    assert "decision=REJECTED_METRIC_REGRESSION" in logs[-1]
    assert "staging_f1_macro=0.800000" in logs[-1]
    assert "production_f1_macro=0.850000" in logs[-1]


def test_insufficient_shared_rows_fails_closed_without_scoring():
    staging = model_version(4, train_max_id=10)
    production = model_version(3, train_max_id=8)
    client = StubMlflowClient(
        [staging, production],
        production=production,
        staging=staging,
    )
    rows = [task(11), task(12)]
    loader = RecordingLoader(rows)
    scorer = RecordingScorer({})
    logs = []

    with pytest.raises(PromotionError) as error:
        promote_staging_to_production(
            client,
            loader=loader,
            now_id=20,
            scorer=scorer,
            min_eval_rows=3,
            log=logs.append,
        )

    assert error.value.decision == "FAIL_CLOSED_INSUFFICIENT_EVAL_DATA"
    assert client.alias_updates == []
    assert loader.calls == [(10, 20)]
    assert scorer.calls == []
    assert "eval_rows=2" in logs[-1]
    assert "decision=FAIL_CLOSED_INSUFFICIENT_EVAL_DATA" in logs[-1]


def test_missing_staging_boundary_fails_closed_before_loading_rows():
    staging = model_version(4)
    production = model_version(3, train_max_id=8)
    client = StubMlflowClient(
        [staging, production],
        production=production,
        staging=staging,
    )
    loader = RecordingLoader([task(11)])

    with pytest.raises(PromotionError) as error:
        promote_staging_to_production(
            client,
            loader=loader,
            now_id=20,
            scorer=RecordingScorer({}),
            min_eval_rows=1,
        )

    assert error.value.decision == "FAIL_CLOSED_MISSING_TRAIN_BOUNDARY"
    assert client.alias_updates == []
    assert loader.calls == []


def test_missing_older_production_boundary_uses_the_staging_cutoff():
    staging = model_version(4, train_max_id=10)
    production = model_version(3)
    client = StubMlflowClient(
        [staging, production],
        production=production,
        staging=staging,
    )
    loader = RecordingLoader([task(11), task(12)])
    scorer = RecordingScorer({uri("4"): 0.90, uri("3"): 0.80})

    result = promote_staging_to_production(
        client,
        loader=loader,
        now_id=20,
        scorer=scorer,
        min_eval_rows=2,
    )

    assert result.decision == "PROMOTED_TO_PRODUCTION"
    assert loader.calls == [(10, 20)]


def test_missing_newer_production_boundary_fails_closed():
    staging = model_version(4, train_max_id=10)
    production = model_version(5)
    client = StubMlflowClient(
        [staging, production],
        production=production,
        staging=staging,
    )
    loader = RecordingLoader([task(11)])

    with pytest.raises(PromotionError) as error:
        promote_staging_to_production(
            client,
            loader=loader,
            now_id=20,
            scorer=RecordingScorer({}),
            min_eval_rows=1,
        )

    assert error.value.decision == "FAIL_CLOSED_MISSING_TRAIN_BOUNDARY"
    assert client.alias_updates == []
    assert loader.calls == []
    assert "not older than staging" in str(error.value)


def test_alias_update_failure_leaves_production_and_staging_unchanged():
    staging = model_version(4, train_max_id=10)
    production = model_version(3, train_max_id=8)
    client = StubMlflowClient(
        [staging, production],
        production=production,
        staging=staging,
        alias_update_error=RuntimeError("alias update unavailable"),
    )
    loader = RecordingLoader([task(11), task(12)])
    scorer = RecordingScorer({uri("4"): 0.90, uri("3"): 0.80})

    with pytest.raises(RuntimeError, match="alias update unavailable"):
        promote_staging_to_production(
            client,
            loader=loader,
            now_id=20,
            scorer=scorer,
            min_eval_rows=2,
        )

    assert client.alias_updates == []
    assert client.aliases["production"] is production
    assert client.aliases["staging"] is staging


def test_alias_read_failure_leaves_aliases_unchanged():
    staging = model_version(4, train_max_id=10)
    production = model_version(3, train_max_id=8)

    class AliasReadFailureClient(StubMlflowClient):
        def get_model_version_by_alias(self, name, alias):
            raise RuntimeError("registry unavailable")

    client = AliasReadFailureClient(
        [staging, production],
        production=production,
        staging=staging,
    )

    with pytest.raises(RuntimeError, match="registry unavailable"):
        promote_staging_to_production(
            client,
            loader=RecordingLoader([]),
            now_id=20,
            min_eval_rows=1,
        )

    assert client.alias_updates == []


def test_missing_staging_alias_fails_closed():
    production = model_version(3, train_max_id=8)
    client = StubMlflowClient([production], production=production)

    with pytest.raises(PromotionError, match="No @staging model version"):
        promote_staging_to_production(
            client,
            loader=RecordingLoader([]),
            now_id=20,
            min_eval_rows=1,
        )

    assert client.alias_updates == []
    assert client.aliases["production"] is production


def test_first_release_accepts_mlflow_invalid_parameter_missing_alias():
    class InvalidParameterClient(StubMlflowClient):
        def get_model_version_by_alias(self, name, alias):
            self.alias_lookups.append((name, alias))
            if alias == "production":
                raise InvalidParameterAliasError(
                    "INVALID_PARAMETER_VALUE: Registered model alias "
                    "production not found."
                )
            return super().get_model_version_by_alias(name, alias)

    staging = model_version(4)
    client = InvalidParameterClient([staging], staging=staging)

    result = promote_staging_to_production(
        client,
        loader=RecordingLoader([]),
        now_id=20,
        min_eval_rows=1,
    )

    assert result.decision == "INITIALIZED_PRODUCTION"
    assert client.alias_updates == [(MODEL_NAME, "production", "4")]


def test_main_requires_a_tracking_uri(monkeypatch, capsys):
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)

    assert main() == 1
    assert "MLFLOW_TRACKING_URI is required" in capsys.readouterr().err


def test_main_prints_the_fail_closed_decision(monkeypatch, capsys):
    tracking = pytest.importorskip("mlflow.tracking")
    staging = model_version(4)
    production = model_version(3, train_max_id=8)
    client = StubMlflowClient(
        [staging, production],
        production=production,
        staging=staging,
    )

    monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://mlflow.test:5000")
    monkeypatch.setattr(
        "jobs.promote_production.build_database_url",
        lambda environment: "sqlite://",
    )
    monkeypatch.setattr(
        "jobs.promote_production.max_labeled_task_id",
        lambda url: 20,
    )
    monkeypatch.setattr(
        "jobs.promote_production.load_labeled_tasks",
        lambda url, after, up_to: [],
    )
    monkeypatch.setattr(tracking, "MlflowClient", lambda tracking_uri: client)

    assert main() == 1
    error = capsys.readouterr().err
    assert "decision=FAIL_CLOSED_MISSING_TRAIN_BOUNDARY" in error
    assert "no usable train_max_id" in error
