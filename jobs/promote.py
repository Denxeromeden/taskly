"""Resolve the oldest pending challenger and update staging after a fair evaluation."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from jobs.db import (
    LabeledTask,
    build_database_url,
    load_labeled_tasks,
    max_labeled_task_id,
)
from jobs.promotion_eval import MIN_EVAL_ROWS, evaluate_pair, rows_hash, score_model


STAGING_ALIAS = "staging"
PRODUCTION_ALIAS = "production"
DEFAULT_MODEL_NAME = "task-priority-classifier"
DEFAULT_MIN_EVAL_ROWS = MIN_EVAL_ROWS


class PromotionError(RuntimeError):
    """Raised when promotion cannot safely make a decision."""

    def __init__(self, message: str, *, decision: str | None = None):
        super().__init__(message)
        self.decision = decision


@dataclass(frozen=True)
class PromotionResult:
    decision: str
    candidate_version: str | None
    candidate_metric: float | None
    production_version: str | None
    production_metric: float | None
    eval_rows: int = 0
    eval_min_id: int | None = None
    eval_max_id: int | None = None
    eval_hash: str | None = None
    registered_versions: tuple[str, ...] = ()


def _version_string(model_version: Any) -> str:
    version = str(getattr(model_version, "version", "")).strip()
    if not version.isdigit():
        raise PromotionError("A registered model version has an invalid version number")
    return version


def _version_number(model_version: Any) -> int:
    try:
        return int(_version_string(model_version))
    except (TypeError, ValueError) as exc:
        raise PromotionError(
            "A registered model version has an invalid version number"
        ) from exc


def _model_version_tags(model_version: Any) -> dict[str, str]:
    tags = getattr(model_version, "tags", None)
    if isinstance(tags, Mapping):
        return {
            str(key): "" if value is None else str(value)
            for key, value in tags.items()
        }

    normalised: dict[str, str] = {}
    if isinstance(tags, (list, tuple)):
        for tag in tags:
            key = getattr(tag, "key", None)
            if key is None:
                continue
            value = getattr(tag, "value", None)
            normalised[str(key)] = "" if value is None else str(value)
    return normalised


def _parse_train_boundary(tags: Mapping[str, str]) -> int | None:
    value = tags.get("train_max_id")
    if value is None or value.strip() == "":
        return None
    try:
        boundary = int(value)
    except (TypeError, ValueError):
        return None
    return boundary if boundary >= 0 else None


def _is_missing_alias_error(error: Exception, alias: str) -> bool:
    """Recognize supported MLflow missing-alias responses only."""
    error_code = getattr(error, "error_code", None)
    if error_code is None or isinstance(error_code, int):
        get_error_code = getattr(error, "get_error_code", None)
        if callable(get_error_code):
            error_code = get_error_code()

    if hasattr(error_code, "name"):
        error_code = error_code.name
    normalized_code = str(error_code).rsplit(".", 1)[-1]

    # Older MLflow responses use RESOURCE_DOES_NOT_EXIST for a missing alias.
    if normalized_code == "RESOURCE_DOES_NOT_EXIST":
        return True

    # Some MLflow versions report a missing alias as INVALID_PARAMETER_VALUE.
    # Only this specific message is safe to interpret as the first-run case.
    if normalized_code == "INVALID_PARAMETER_VALUE":
        expected_message = f"registered model alias {alias.lower()} not found"
        return expected_message in str(error).lower()

    return False


def _resolve_alias(client: Any, model_name: str, alias: str) -> Any | None:
    try:
        return client.get_model_version_by_alias(model_name, alias)
    except Exception as exc:
        if _is_missing_alias_error(exc, alias):
            return None
        raise


def _tag_promotion_status(
    client: Any, model_name: str, version: str, status: str
) -> None:
    client.set_model_version_tag(model_name, version, "promotion_status", status)


def find_pending_candidate(
    client: Any, model_name: str, versions: Sequence[Any] | None = None
) -> Any | None:
    """Return the oldest pending version not already behind @staging.

    A pending version that is already @production is intentionally returned so
    the no-op path can repair its tag after a previous partial alias update.
    """
    if versions is None:
        versions = list(
            client.search_model_versions(filter_string=f"name = '{model_name}'")
        )
    if not versions:
        return None

    staging = _resolve_alias(client, model_name, STAGING_ALIAS)
    staging_version = _version_string(staging) if staging is not None else None

    pending = []
    for listed_version in versions:
        version_number = _version_string(listed_version)
        if version_number == staging_version:
            continue

        model_version = client.get_model_version(model_name, version_number)
        tags = _model_version_tags(model_version)
        if tags.get("promotion_status") == "pending":
            pending.append(model_version)

    if not pending:
        return None
    return min(pending, key=_version_number)


def _log_result(log: Callable[[str], None], result: PromotionResult) -> None:
    candidate_version = result.candidate_version or "none"
    production_version = result.production_version or "none"
    eval_min_id = result.eval_min_id if result.eval_min_id is not None else "none"
    eval_max_id = result.eval_max_id if result.eval_max_id is not None else "none"
    eval_hash = result.eval_hash or "none"
    candidate_metric = (
        f"{result.candidate_metric:.6f}"
        if result.candidate_metric is not None
        else "missing"
    )
    production_metric = (
        f"{result.production_metric:.6f}"
        if result.production_metric is not None
        else "missing"
    )
    log(
        "promotion result: "
        f"candidate_version={candidate_version} "
        f"production_version={production_version} "
        f"eval_rows={result.eval_rows} "
        f"eval_min_id={eval_min_id} "
        f"eval_max_id={eval_max_id} "
        f"eval_hash={eval_hash} "
        f"candidate_f1_macro={candidate_metric} "
        f"production_f1_macro={production_metric} "
        f"decision={result.decision}"
    )


def _result(
    decision: str,
    *,
    candidate_version: str | None = None,
    candidate_metric: float | None = None,
    production_version: str | None = None,
    production_metric: float | None = None,
    eval_rows: int = 0,
    eval_min_id: int | None = None,
    eval_max_id: int | None = None,
    eval_hash: str | None = None,
    registered_versions: tuple[str, ...] = (),
) -> PromotionResult:
    return PromotionResult(
        decision=decision,
        candidate_version=candidate_version,
        candidate_metric=candidate_metric,
        production_version=production_version,
        production_metric=production_metric,
        eval_rows=eval_rows,
        eval_min_id=eval_min_id,
        eval_max_id=eval_max_id,
        eval_hash=eval_hash,
        registered_versions=registered_versions,
    )


def _fail_closed(
    log: Callable[[str], None],
    result: PromotionResult,
    message: str,
) -> None:
    _log_result(log, result)
    raise PromotionError(message, decision=result.decision)


def promote_pending_model(
    client: Any,
    model_name: str = DEFAULT_MODEL_NAME,
    *,
    loader: Callable[[int, int], Sequence[LabeledTask]],
    now_id: int,
    scorer: Callable[[str, Sequence[LabeledTask]], float] = score_model,
    min_eval_rows: int = DEFAULT_MIN_EVAL_ROWS,
    log: Callable[[str], None] = print,
) -> PromotionResult:
    """Resolve one pending challenger against production on unseen rows."""
    if not model_name.strip():
        raise PromotionError("MODEL_NAME must not be empty")
    if min_eval_rows < 0:
        raise PromotionError("PROMOTION_MIN_EVAL_ROWS must not be negative")

    versions = sorted(
        client.search_model_versions(filter_string=f"name = '{model_name}'"),
        key=_version_number,
    )
    version_numbers = tuple(_version_string(version) for version in versions)
    if version_numbers:
        log(f"registered versions found for {model_name}: {', '.join(version_numbers)}")
    else:
        log(f"no registered versions found for {model_name}")

    candidate = find_pending_candidate(client, model_name, versions=versions)
    if candidate is None:
        result = _result(
            "NO_PENDING_CANDIDATE",
            registered_versions=version_numbers,
        )
        _log_result(log, result)
        return result

    candidate_version = _version_string(candidate)
    candidate_tags = _model_version_tags(candidate)
    candidate_train_max_id = _parse_train_boundary(candidate_tags)
    if candidate_train_max_id is None:
        _fail_closed(
            log,
            _result(
                "FAIL_CLOSED_MISSING_TRAIN_BOUNDARY",
                candidate_version=candidate_version,
                registered_versions=version_numbers,
            ),
            "The pending candidate has no usable train_max_id; no model alias was changed",
        )

    production = _resolve_alias(client, model_name, PRODUCTION_ALIAS)
    production_version = (
        _version_string(production) if production is not None else None
    )

    if production is None:
        client.set_registered_model_alias(model_name, STAGING_ALIAS, candidate_version)
        _tag_promotion_status(client, model_name, candidate_version, "promoted")
        result = _result(
            "INITIAL_STAGING_CANDIDATE",
            candidate_version=candidate_version,
            production_version=None,
            registered_versions=version_numbers,
        )
        _log_result(log, result)
        return result

    if production_version == candidate_version:
        _tag_promotion_status(client, model_name, candidate_version, "promoted")
        result = _result(
            "NOOP_ALREADY_PRODUCTION",
            candidate_version=candidate_version,
            production_version=production_version,
            registered_versions=version_numbers,
        )
        _log_result(log, result)
        return result

    production_tags = _model_version_tags(production)
    production_train_max_id = _parse_train_boundary(production_tags)
    if production_train_max_id is None:
        if int(production_version) < int(candidate_version):
            production_train_max_id = candidate_train_max_id
        else:
            _fail_closed(
                log,
                _result(
                    "FAIL_CLOSED_MISSING_TRAIN_BOUNDARY",
                    candidate_version=candidate_version,
                    production_version=production_version,
                    registered_versions=version_numbers,
                ),
                "The production version has no usable train_max_id and is not older "
                "than the candidate; no model alias was changed",
            )

    after_id = max(candidate_train_max_id, production_train_max_id)
    rows = list(loader(after_id, now_id))
    eval_hash = rows_hash(rows)
    eval_min_id = rows[0].id if rows else None
    eval_max_id = rows[-1].id if rows else None

    if len(rows) < min_eval_rows:
        result = _result(
            "DEFERRED_INSUFFICIENT_NEW_DATA",
            candidate_version=candidate_version,
            production_version=production_version,
            eval_rows=len(rows),
            eval_min_id=eval_min_id,
            eval_max_id=eval_max_id,
            eval_hash=eval_hash,
            registered_versions=version_numbers,
        )
        _log_result(log, result)
        return result

    candidate_f1, production_f1 = evaluate_pair(
        model_name,
        candidate_version,
        production_version,
        rows,
        scorer=scorer,
    )

    if candidate_f1 >= production_f1:
        client.set_registered_model_alias(model_name, STAGING_ALIAS, candidate_version)
        _tag_promotion_status(client, model_name, candidate_version, "promoted")
        decision = "PROMOTED_TO_STAGING"
    else:
        _tag_promotion_status(client, model_name, candidate_version, "rejected")
        decision = "REJECTED_METRIC_REGRESSION"

    result = _result(
        decision,
        candidate_version=candidate_version,
        candidate_metric=float(candidate_f1),
        production_version=production_version,
        production_metric=float(production_f1),
        eval_rows=len(rows),
        eval_min_id=eval_min_id,
        eval_max_id=eval_max_id,
        eval_hash=eval_hash,
        registered_versions=version_numbers,
    )
    _log_result(log, result)
    return result


def main() -> int:
    tracking_uri = os.environ.get("MLFLOW_TRACKING_URI", "").strip()
    model_name = os.environ.get("MODEL_NAME", DEFAULT_MODEL_NAME).strip()
    if not tracking_uri:
        print("promotion failed: MLFLOW_TRACKING_URI is required", file=sys.stderr)
        return 1
    if not model_name:
        print("promotion failed: MODEL_NAME must not be empty", file=sys.stderr)
        return 1

    try:
        min_eval_rows_text = os.environ.get(
            "PROMOTION_MIN_EVAL_ROWS", str(DEFAULT_MIN_EVAL_ROWS)
        ).strip()
        try:
            min_eval_rows = int(min_eval_rows_text)
        except ValueError as exc:
            raise PromotionError("PROMOTION_MIN_EVAL_ROWS must be an integer") from exc
        if min_eval_rows < 0:
            raise PromotionError("PROMOTION_MIN_EVAL_ROWS must not be negative")

        database_url = build_database_url(os.environ)
        now_id = max_labeled_task_id(database_url)
        loader = lambda after_id, up_to_id: load_labeled_tasks(  # noqa: E731
            database_url, after_id, up_to_id
        )

        from mlflow.tracking import MlflowClient

        client = MlflowClient(tracking_uri=tracking_uri)
        promote_pending_model(
            client,
            model_name=model_name,
            loader=loader,
            now_id=now_id,
            min_eval_rows=min_eval_rows,
        )
    except PromotionError as exc:
        if exc.decision:
            print(f"decision={exc.decision}", file=sys.stderr)
        print(f"promotion failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"promotion failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
