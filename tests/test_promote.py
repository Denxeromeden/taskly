from types import SimpleNamespace

import pytest

from jobs.db import LabeledTask
from jobs.promotion_eval import rows_hash
from jobs.promote import (
    DEFAULT_MODEL_NAME,
    PromotionError,
    find_pending_candidate,
    main,
    promote_pending_model,
)


MODEL_NAME = DEFAULT_MODEL_NAME


class MissingAliasError(Exception):
    error_code = "RESOURCE_DOES_NOT_EXIST"


class InvalidParameterAliasError(Exception):
    error_code = "INVALID_PARAMETER_VALUE"


def model_version(version, *, train_max_id=None, status=None, run_id=None):
    tags = {}
    if train_max_id is not None:
        tags["train_max_id"] = str(train_max_id)
    if status is not None:
        tags["promotion_status"] = status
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
        search_error=None,
        alias_update_error=None,
        tag_error=None,
    ):
        self.versions = list(versions)
        self.aliases = {}
        if production is not None:
            self.aliases["production"] = production
        if staging is not None:
            self.aliases["staging"] = staging
        self.search_error = search_error
        self.alias_update_error = alias_update_error
        self.tag_error = tag_error
        self.alias_updates = []
        self.alias_lookups = []
        self.tag_calls = []
        self.run_lookups = []
        self.run_metrics = {}
        self.version_lookups = []

    def _find(self, version):
        for item in self.versions:
            if str(item.version) == str(version):
                return item
        return None

    def search_model_versions(self, *, filter_string):
        assert filter_string == f"name = '{MODEL_NAME}'"
        if self.search_error is not None:
            raise self.search_error
        return list(self.versions)

    def get_model_version(self, name, version):
        self.version_lookups.append((name, str(version)))
        found = self._find(version)
        if found is None:
            raise AssertionError(f"unexpected model version lookup: {version}")
        return found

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

    def set_model_version_tag(self, name, version, key, value):
        if self.tag_error is not None:
            raise self.tag_error
        found = self._find(version)
        if found is None:
            raise AssertionError(f"unexpected tag target: {version}")
        self.tag_calls.append((name, str(version), key, value))
        found.tags[key] = value

    def get_run(self, run_id):
        self.run_lookups.append(run_id)
        return SimpleNamespace(
            data=SimpleNamespace(metrics=self.run_metrics.get(run_id, {}))
        )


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


def test_no_pending_candidate_leaves_aliases_and_scoring_untouched():
    staging = model_version(1, train_max_id=5, status="promoted")
    client = StubMlflowClient(
        [staging, model_version(2, train_max_id=6, status="rejected")],
        staging=staging,
    )
    loader = RecordingLoader([task(11), task(12)])
    scorer = RecordingScorer({})
    logs = []

    result = promote_pending_model(
        client,
        loader=loader,
        now_id=20,
        scorer=scorer,
        min_eval_rows=1,
        log=logs.append,
    )

    assert result.decision == "NO_PENDING_CANDIDATE"
    assert result.candidate_version is None
    assert client.alias_updates == []
    assert loader.calls == []
    assert scorer.calls == []
    assert client.run_lookups == []
    assert "registered versions found" in logs[0]
    assert "decision=NO_PENDING_CANDIDATE" in logs[-1]


def test_first_candidate_without_production_moves_staging_without_scoring():
    candidate = model_version(2, train_max_id=10, status="pending")
    client = StubMlflowClient([candidate])
    loader = RecordingLoader([task(11)])
    scorer = RecordingScorer({})

    result = promote_pending_model(
        client,
        loader=loader,
        now_id=20,
        scorer=scorer,
        min_eval_rows=1,
    )

    assert result.decision == "INITIAL_STAGING_CANDIDATE"
    assert result.candidate_version == "2"
    assert result.production_version is None
    assert client.alias_updates == [(MODEL_NAME, "staging", "2")]
    assert client.aliases["staging"] is candidate
    assert client.tag_calls == [
        (MODEL_NAME, "2", "promotion_status", "promoted")
    ]
    assert loader.calls == []
    assert scorer.calls == []


def test_pending_candidate_already_in_production_is_a_tag_repairing_noop():
    candidate = model_version(5, train_max_id=10, status="pending")
    staging = model_version(4, train_max_id=9, status="promoted")
    client = StubMlflowClient(
        [staging, candidate],
        staging=staging,
        production=candidate,
    )
    loader = RecordingLoader([task(11)])
    scorer = RecordingScorer({})

    result = promote_pending_model(
        client,
        loader=loader,
        now_id=20,
        scorer=scorer,
        min_eval_rows=1,
    )

    assert result.decision == "NOOP_ALREADY_PRODUCTION"
    assert result.candidate_version == "5"
    assert result.production_version == "5"
    assert client.alias_updates == []
    assert client.tag_calls == [
        (MODEL_NAME, "5", "promotion_status", "promoted")
    ]
    assert loader.calls == []
    assert scorer.calls == []


def test_insufficient_rows_defer_and_keep_the_candidate_pending():
    candidate = model_version(2, train_max_id=10, status="pending")
    production = model_version(1, train_max_id=8, status="promoted")
    client = StubMlflowClient(
        [production, candidate],
        production=production,
    )
    rows = [task(11), task(12)]
    loader = RecordingLoader(rows)
    scorer = RecordingScorer({})
    logs = []

    result = promote_pending_model(
        client,
        loader=loader,
        now_id=20,
        scorer=scorer,
        min_eval_rows=3,
        log=logs.append,
    )

    assert result.decision == "DEFERRED_INSUFFICIENT_NEW_DATA"
    assert result.eval_rows == 2
    assert result.eval_min_id == 11
    assert result.eval_max_id == 12
    assert result.eval_hash == rows_hash(rows)
    assert client.alias_updates == []
    assert client.tag_calls == []
    assert candidate.tags["promotion_status"] == "pending"
    assert loader.calls == [(10, 20)]
    assert scorer.calls == []
    assert "eval_rows=2" in logs[-1]
    assert "decision=DEFERRED_INSUFFICIENT_NEW_DATA" in logs[-1]


def test_logged_metric_regression_can_still_promote_on_shared_rows():
    candidate = model_version(
        2, train_max_id=10, status="pending", run_id="candidate-run"
    )
    production = model_version(
        1, train_max_id=8, status="promoted", run_id="production-run"
    )
    client = StubMlflowClient(
        [production, candidate],
        production=production,
        staging=production,
    )
    client.run_metrics = {
        "candidate-run": {"f1_macro": 0.70},
        "production-run": {"f1_macro": 0.90},
    }
    rows = [task(11), task(12), task(13), task(14), task(15)]
    loader = RecordingLoader(rows)
    scorer = RecordingScorer({uri("2"): 0.85, uri("1"): 0.80})

    result = promote_pending_model(
        client,
        loader=loader,
        now_id=20,
        scorer=scorer,
        min_eval_rows=3,
    )

    assert result.decision == "PROMOTED_TO_STAGING"
    assert result.candidate_metric == pytest.approx(0.85)
    assert result.production_metric == pytest.approx(0.80)
    assert result.eval_rows == 5
    assert client.alias_updates == [(MODEL_NAME, "staging", "2")]
    assert client.aliases["staging"] is candidate
    assert client.tag_calls == [
        (MODEL_NAME, "2", "promotion_status", "promoted")
    ]
    assert loader.calls == [(10, 20)]
    assert scorer.calls == [
        (uri("2"), [11, 12, 13, 14, 15]),
        (uri("1"), [11, 12, 13, 14, 15]),
    ]
    assert client.run_lookups == []


def test_shared_row_regression_rejects_even_with_better_logged_metrics():
    candidate = model_version(
        2, train_max_id=10, status="pending", run_id="candidate-run"
    )
    production = model_version(
        1, train_max_id=8, status="promoted", run_id="production-run"
    )
    client = StubMlflowClient(
        [production, candidate],
        production=production,
        staging=production,
    )
    client.run_metrics = {
        "candidate-run": {"f1_macro": 0.90},
        "production-run": {"f1_macro": 0.70},
    }
    rows = [task(11), task(12), task(13), task(14), task(15)]
    loader = RecordingLoader(rows)
    scorer = RecordingScorer({uri("2"): 0.80, uri("1"): 0.85})
    logs = []

    result = promote_pending_model(
        client,
        loader=loader,
        now_id=20,
        scorer=scorer,
        min_eval_rows=3,
        log=logs.append,
    )

    assert result.decision == "REJECTED_METRIC_REGRESSION"
    assert result.candidate_metric == pytest.approx(0.80)
    assert result.production_metric == pytest.approx(0.85)
    assert client.alias_updates == []
    assert client.aliases["staging"] is production
    assert client.aliases["production"] is production
    assert client.tag_calls == [
        (MODEL_NAME, "2", "promotion_status", "rejected")
    ]
    assert client.run_lookups == []
    assert "candidate_f1_macro=0.800000" in logs[-1]
    assert "production_f1_macro=0.850000" in logs[-1]
    assert "decision=REJECTED_METRIC_REGRESSION" in logs[-1]


def test_equal_shared_row_scores_promote():
    candidate = model_version(2, train_max_id=10, status="pending")
    production = model_version(1, train_max_id=8, status="promoted")
    client = StubMlflowClient(
        [production, candidate],
        production=production,
        staging=production,
    )
    loader = RecordingLoader([task(11), task(12), task(13)])
    scorer = RecordingScorer({uri("2"): 0.80, uri("1"): 0.80})

    result = promote_pending_model(
        client,
        loader=loader,
        now_id=20,
        scorer=scorer,
        min_eval_rows=3,
    )

    assert result.decision == "PROMOTED_TO_STAGING"
    assert client.alias_updates == [(MODEL_NAME, "staging", "2")]


def test_loader_window_starts_after_the_newer_of_both_training_cutoffs():
    candidate = model_version(2, train_max_id=10, status="pending")
    production = model_version(1, train_max_id=15, status="promoted")
    client = StubMlflowClient(
        [production, candidate],
        production=production,
        staging=production,
    )
    rows = [task(16), task(17), task(18)]
    loader = RecordingLoader(rows)
    scorer = RecordingScorer({uri("2"): 0.90, uri("1"): 0.80})

    result = promote_pending_model(
        client,
        loader=loader,
        now_id=25,
        scorer=scorer,
        min_eval_rows=3,
    )

    assert result.decision == "PROMOTED_TO_STAGING"
    assert loader.calls == [(15, 25)]
    assert scorer.calls[0][1] == [16, 17, 18]
    assert scorer.calls[1][1] == [16, 17, 18]


def test_missing_candidate_boundary_fails_closed_before_loading_rows():
    candidate = model_version(2, status="pending")
    production = model_version(1, train_max_id=8, status="promoted")
    client = StubMlflowClient(
        [production, candidate],
        production=production,
    )
    loader = RecordingLoader([task(11)])
    logs = []

    with pytest.raises(PromotionError) as error:
        promote_pending_model(
            client,
            loader=loader,
            now_id=20,
            scorer=RecordingScorer({}),
            min_eval_rows=1,
            log=logs.append,
        )

    assert error.value.decision == "FAIL_CLOSED_MISSING_TRAIN_BOUNDARY"
    assert client.alias_updates == []
    assert loader.calls == []
    assert "decision=FAIL_CLOSED_MISSING_TRAIN_BOUNDARY" in logs[-1]


def test_missing_older_production_boundary_uses_the_candidate_cutoff():
    candidate = model_version(2, train_max_id=10, status="pending")
    production = model_version(1, status="promoted")
    client = StubMlflowClient(
        [production, candidate],
        production=production,
    )
    rows = [task(11), task(12)]
    loader = RecordingLoader(rows)
    scorer = RecordingScorer({uri("2"): 0.90, uri("1"): 0.80})

    result = promote_pending_model(
        client,
        loader=loader,
        now_id=20,
        scorer=scorer,
        min_eval_rows=2,
    )

    assert result.decision == "PROMOTED_TO_STAGING"
    assert loader.calls == [(10, 20)]


def test_missing_newer_production_boundary_fails_closed():
    candidate = model_version(2, train_max_id=10, status="pending")
    production = model_version(3, status="promoted")
    client = StubMlflowClient(
        [production, candidate],
        production=production,
    )
    loader = RecordingLoader([task(11)])
    logs = []

    with pytest.raises(PromotionError) as error:
        promote_pending_model(
            client,
            loader=loader,
            now_id=20,
            scorer=RecordingScorer({}),
            min_eval_rows=1,
            log=logs.append,
        )

    assert error.value.decision == "FAIL_CLOSED_MISSING_TRAIN_BOUNDARY"
    assert client.alias_updates == []
    assert loader.calls == []
    assert "not older than the candidate" in str(error.value)


def test_alias_update_failure_leaves_aliases_and_tags_unchanged():
    candidate = model_version(2, train_max_id=10, status="pending")
    production = model_version(1, train_max_id=8, status="promoted")
    client = StubMlflowClient(
        [production, candidate],
        production=production,
        alias_update_error=RuntimeError("alias update unavailable"),
    )
    loader = RecordingLoader([task(11), task(12)])
    scorer = RecordingScorer({uri("2"): 0.90, uri("1"): 0.80})

    with pytest.raises(RuntimeError, match="alias update unavailable"):
        promote_pending_model(
            client,
            loader=loader,
            now_id=20,
            scorer=scorer,
            min_eval_rows=2,
        )

    assert client.alias_updates == []
    assert client.aliases["production"] is production
    assert "staging" not in client.aliases
    assert client.tag_calls == []


def test_registry_read_failure_leaves_aliases_unchanged():
    production = model_version(1, train_max_id=8, status="promoted")
    client = StubMlflowClient(
        [production],
        production=production,
        search_error=RuntimeError("registry unavailable"),
    )

    with pytest.raises(RuntimeError, match="registry unavailable"):
        promote_pending_model(
            client,
            loader=RecordingLoader([]),
            now_id=20,
            min_eval_rows=1,
        )

    assert client.alias_updates == []
    assert client.aliases["production"] is production


def test_first_candidate_accepts_mlflow_invalid_parameter_missing_alias():
    class InvalidParameterClient(StubMlflowClient):
        def get_model_version_by_alias(self, name, alias):
            self.alias_lookups.append((name, alias))
            if alias == "production":
                raise InvalidParameterAliasError(
                    "INVALID_PARAMETER_VALUE: Registered model alias "
                    "production not found."
                )
            return super().get_model_version_by_alias(name, alias)

    candidate = model_version(2, train_max_id=10, status="pending")
    client = InvalidParameterClient([candidate])

    result = promote_pending_model(
        client,
        loader=RecordingLoader([]),
        now_id=20,
        min_eval_rows=1,
    )

    assert result.decision == "INITIAL_STAGING_CANDIDATE"
    assert client.alias_updates == [(MODEL_NAME, "staging", "2")]


def test_unrelated_invalid_parameter_alias_error_is_not_treated_as_missing():
    class InvalidParameterClient(StubMlflowClient):
        def get_model_version_by_alias(self, name, alias):
            self.alias_lookups.append((name, alias))
            raise InvalidParameterAliasError(
                "INVALID_PARAMETER_VALUE: Invalid model version alias value."
            )

    production = model_version(1, train_max_id=8, status="promoted")
    client = InvalidParameterClient(
        [production, model_version(2, train_max_id=10, status="pending")],
        production=production,
    )

    with pytest.raises(InvalidParameterAliasError, match="Invalid model version alias"):
        promote_pending_model(
            client,
            loader=RecordingLoader([]),
            now_id=20,
            min_eval_rows=1,
        )

    assert client.alias_updates == []
    assert client.aliases["production"] is production


def test_find_pending_candidate_returns_the_oldest_pending_version():
    staging = model_version(1, train_max_id=5, status="promoted")
    pending_old = model_version(2, train_max_id=6, status="pending")
    pending_new = model_version(3, train_max_id=7, status="pending")
    rejected = model_version(4, train_max_id=8, status="rejected")
    client = StubMlflowClient(
        [pending_new, staging, rejected, pending_old],
        staging=staging,
    )

    assert find_pending_candidate(client, MODEL_NAME) is pending_old


def test_main_requires_a_tracking_uri(monkeypatch, capsys):
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)

    assert main() == 1
    assert "MLFLOW_TRACKING_URI is required" in capsys.readouterr().err


def test_main_prints_the_fail_closed_decision(monkeypatch, capsys):
    tracking = pytest.importorskip("mlflow.tracking")
    candidate = model_version(2, status="pending")
    client = StubMlflowClient([candidate])

    monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://mlflow.test:5000")
    monkeypatch.setattr("jobs.promote.build_database_url", lambda environment: "sqlite://")
    monkeypatch.setattr("jobs.promote.max_labeled_task_id", lambda url: 20)
    monkeypatch.setattr("jobs.promote.load_labeled_tasks", lambda url, after, up_to: [])
    monkeypatch.setattr(tracking, "MlflowClient", lambda tracking_uri: client)

    assert main() == 1
    error = capsys.readouterr().err
    assert "decision=FAIL_CLOSED_MISSING_TRAIN_BOUNDARY" in error
    assert "no usable train_max_id" in error
