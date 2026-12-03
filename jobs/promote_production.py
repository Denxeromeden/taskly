"""Promote the exact MLflow @staging version to @production after a fresh check.

The GitHub lifecycle workflow runs this inside the ml-jobs namespace after the
protected `production` Environment approval. It never selects the newest
registered version: the approved release is bound to whatever @staging points
to at execution time.

Both models are scored on the same rows that arrived after either model's
training cutoff. This is a cumulative window: it includes the rows used by the
staging gate plus anything that arrived since. Missing provenance, too little
new data, or a regression fails closed without moving @production. A second run
that finds @production already on the approved version is a successful no-op.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from jobs.db import (
    LabeledTask,
    build_database_url,
    load_labeled_tasks,
    max_labeled_task_id,
)
from jobs.promote import (
    DEFAULT_MODEL_NAME,
    PRODUCTION_ALIAS,
    STAGING_ALIAS,
    PromotionError,
    _model_version_tags,
    _parse_train_boundary,
    _resolve_alias,
    _version_string,
)
from jobs.promotion_eval import MIN_EVAL_ROWS, evaluate_pair, rows_hash, score_model


@dataclass(frozen=True)
class ProductionPromotionResult:
    decision: str
    staging_version: str
    production_version: str | None
    staging_metric: float | None
    production_metric: float | None
    eval_rows: int = 0
    eval_min_id: int | None = None
    eval_max_id: int | None = None
    eval_hash: str | None = None


def _log_result(log: Callable[[str], None], result: ProductionPromotionResult) -> None:
    production_version = result.production_version or "none"
    eval_min_id = result.eval_min_id if result.eval_min_id is not None else "none"
    eval_max_id = result.eval_max_id if result.eval_max_id is not None else "none"
    eval_hash = result.eval_hash or "none"
    staging_metric = (
        f"{result.staging_metric:.6f}"
        if result.staging_metric is not None
        else "missing"
    )
    production_metric = (
        f"{result.production_metric:.6f}"
        if result.production_metric is not None
        else "missing"
    )
    log(
        "production promotion result: "
        f"staging_version={result.staging_version} "
        f"staging_f1_macro={staging_metric} "
        f"production_version={production_version} "
        f"production_f1_macro={production_metric} "
        f"eval_rows={result.eval_rows} "
        f"eval_min_id={eval_min_id} "
        f"eval_max_id={eval_max_id} "
        f"eval_hash={eval_hash} "
        f"decision={result.decision}"
    )


def _result(
    decision: str,
    *,
    staging_version: str,
    production_version: str | None = None,
    staging_metric: float | None = None,
    production_metric: float | None = None,
    eval_rows: int = 0,
    eval_min_id: int | None = None,
    eval_max_id: int | None = None,
    eval_hash: str | None = None,
) -> ProductionPromotionResult:
    return ProductionPromotionResult(
        decision=decision,
        staging_version=staging_version,
        production_version=production_version,
        staging_metric=staging_metric,
        production_metric=production_metric,
        eval_rows=eval_rows,
        eval_min_id=eval_min_id,
        eval_max_id=eval_max_id,
        eval_hash=eval_hash,
    )


def _fail_closed(
    log: Callable[[str], None],
    result: ProductionPromotionResult,
    message: str,
) -> None:
    _log_result(log, result)
    raise PromotionError(message, decision=result.decision)


def promote_staging_to_production(
    client: Any,
    model_name: str = DEFAULT_MODEL_NAME,
    *,
    loader: Callable[[int, int], Sequence[LabeledTask]],
    now_id: int,
    scorer: Callable[[str, Sequence[LabeledTask]], float] = score_model,
    min_eval_rows: int = MIN_EVAL_ROWS,
    log: Callable[[str], None] = print,
) -> ProductionPromotionResult:
    """Move @production to @staging only after a shared-row re-check."""
    if not model_name.strip():
        raise PromotionError("MODEL_NAME must not be empty")
    if min_eval_rows < 0:
        raise PromotionError("PROMOTION_MIN_EVAL_ROWS must not be negative")

    staging = _resolve_alias(client, model_name, STAGING_ALIAS)
    if staging is None:
        raise PromotionError(
            f"No @{STAGING_ALIAS} model version is available to promote "
            f"to @{PRODUCTION_ALIAS}"
        )

    staging_version = _version_string(staging)
    production = _resolve_alias(client, model_name, PRODUCTION_ALIAS)
    production_version = (
        _version_string(production) if production is not None else None
    )

    if production is None:
        client.set_registered_model_alias(model_name, PRODUCTION_ALIAS, staging_version)
        result = _result(
            "INITIALIZED_PRODUCTION",
            staging_version=staging_version,
            production_version=None,
        )
        _log_result(log, result)
        return result

    if production_version == staging_version:
        result = _result(
            "NOOP_ALREADY_CURRENT",
            staging_version=staging_version,
            production_version=production_version,
        )
        _log_result(log, result)
        return result

    staging_train_max_id = _parse_train_boundary(_model_version_tags(staging))
    if staging_train_max_id is None:
        _fail_closed(
            log,
            _result(
                "FAIL_CLOSED_MISSING_TRAIN_BOUNDARY",
                staging_version=staging_version,
                production_version=production_version,
            ),
            "The staging version has no usable train_max_id; no model alias was changed",
        )

    production_train_max_id = _parse_train_boundary(
        _model_version_tags(production)
    )
    if production_train_max_id is None:
        if int(production_version) < int(staging_version):
            production_train_max_id = staging_train_max_id
        else:
            _fail_closed(
                log,
                _result(
                    "FAIL_CLOSED_MISSING_TRAIN_BOUNDARY",
                    staging_version=staging_version,
                    production_version=production_version,
                ),
                "The production version has no usable train_max_id and is not older "
                "than staging; no model alias was changed",
            )

    after_id = max(staging_train_max_id, production_train_max_id)
    rows = list(loader(after_id, now_id))
    eval_hash = rows_hash(rows)
    eval_min_id = rows[0].id if rows else None
    eval_max_id = rows[-1].id if rows else None

    if len(rows) < min_eval_rows:
        _fail_closed(
            log,
            _result(
                "FAIL_CLOSED_INSUFFICIENT_EVAL_DATA",
                staging_version=staging_version,
                production_version=production_version,
                eval_rows=len(rows),
                eval_min_id=eval_min_id,
                eval_max_id=eval_max_id,
                eval_hash=eval_hash,
            ),
            "Fewer than PROMOTION_MIN_EVAL_ROWS new labelled rows are available "
            f"in the shared evaluation window ({len(rows)} < {min_eval_rows}); "
            "no model alias was changed",
        )

    staging_f1, production_f1 = evaluate_pair(
        model_name,
        staging_version,
        production_version,
        rows,
        scorer=scorer,
    )

    if staging_f1 >= production_f1:
        client.set_registered_model_alias(model_name, PRODUCTION_ALIAS, staging_version)
        result = _result(
            "PROMOTED_TO_PRODUCTION",
            staging_version=staging_version,
            production_version=production_version,
            staging_metric=float(staging_f1),
            production_metric=float(production_f1),
            eval_rows=len(rows),
            eval_min_id=eval_min_id,
            eval_max_id=eval_max_id,
            eval_hash=eval_hash,
        )
        _log_result(log, result)
        return result

    result = _result(
        "REJECTED_METRIC_REGRESSION",
        staging_version=staging_version,
        production_version=production_version,
        staging_metric=float(staging_f1),
        production_metric=float(production_f1),
        eval_rows=len(rows),
        eval_min_id=eval_min_id,
        eval_max_id=eval_max_id,
        eval_hash=eval_hash,
    )
    _log_result(log, result)
    raise PromotionError(
        "The approved staging candidate no longer matches or exceeds the current "
        "production model on the shared evaluation window; no model alias was changed",
        decision=result.decision,
    )


def main() -> int:
    tracking_uri = os.environ.get("MLFLOW_TRACKING_URI", "").strip()
    model_name = os.environ.get("MODEL_NAME", DEFAULT_MODEL_NAME).strip()
    if not tracking_uri:
        print("production promotion failed: MLFLOW_TRACKING_URI is required", file=sys.stderr)
        return 1
    if not model_name:
        print("production promotion failed: MODEL_NAME must not be empty", file=sys.stderr)
        return 1

    try:
        min_eval_rows_text = os.environ.get(
            "PROMOTION_MIN_EVAL_ROWS", str(MIN_EVAL_ROWS)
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
        promote_staging_to_production(
            client,
            model_name=model_name,
            loader=loader,
            now_id=now_id,
            min_eval_rows=min_eval_rows,
        )
    except PromotionError as exc:
        if exc.decision:
            print(f"decision={exc.decision}", file=sys.stderr)
        print(f"production promotion failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"production promotion failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
