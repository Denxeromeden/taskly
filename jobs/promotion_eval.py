"""Shared-data evaluation helpers for the model promotion gate."""

from __future__ import annotations

import hashlib
from typing import Callable, Sequence

from jobs.db import LabeledTask

MIN_EVAL_ROWS = 100


def build_text(row: LabeledTask) -> str:
    """Build the model input exactly as model/train.py does."""
    return f"{row.title} {row.description}"


def rows_hash(rows: Sequence[LabeledTask]) -> str:
    """Return a stable fingerprint for an ordered evaluation window."""
    digest = hashlib.sha256()
    for row in rows:
        digest.update(
            f"{row.id}\t{row.priority}\t{row.title}\t{row.description}\n".encode(
                "utf-8"
            )
        )
    return digest.hexdigest()


def score_model(model_uri: str, rows: Sequence[LabeledTask]) -> float:
    """Score a registered model on the supplied rows with macro F1."""
    import mlflow.sklearn
    from sklearn.metrics import f1_score

    model = mlflow.sklearn.load_model(model_uri)
    predictions = model.predict([build_text(row) for row in rows])
    return float(
        f1_score(
            [row.priority for row in rows],
            predictions,
            average="macro",
        )
    )


def evaluate_pair(
    model_name: str,
    candidate_version: str,
    production_version: str,
    rows: Sequence[LabeledTask],
    scorer: Callable[[str, Sequence[LabeledTask]], float] = score_model,
) -> tuple[float, float]:
    """Score the candidate and champion on the identical ordered rows."""
    candidate_f1 = scorer(
        f"models:/{model_name}/{candidate_version}",
        rows,
    )
    production_f1 = scorer(
        f"models:/{model_name}/{production_version}",
        rows,
    )
    return candidate_f1, production_f1
