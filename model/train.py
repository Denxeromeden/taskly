"""Train the task-priority classifier and log it to MLflow.

Given a task's title + description, predicts priority: low | medium | high.
The model itself is intentionally trivial (TF-IDF + logistic regression) —
the point of this project is the infrastructure around training, tracking,
versioning, and serving it, not the model quality.

Reads labeled tasks straight from the app's Postgres database (any row with a
`priority` set). Run model/generate_data.py first if the table doesn't have
enough labeled rows yet.

Usage:
    MLFLOW_TRACKING_URI=http://localhost:5000 python model/train.py
"""
import hashlib
import json
import os
import time

import mlflow
import mlflow.sklearn
import pandas as pd
from mlflow.tracking import MlflowClient
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, f1_score
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline
from sqlalchemy import create_engine

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql+psycopg2://tasks:tasks@localhost:5432/tasks"
)
EXPERIMENT_NAME = "task-priority-classifier"
REGISTERED_MODEL_NAME = "task-priority-classifier"
PROVENANCE_TAG_ATTEMPTS = 3


def load_dataset() -> pd.DataFrame:
    engine = create_engine(DATABASE_URL)
    df = pd.read_sql(
        "SELECT id, title, description, priority FROM tasks WHERE priority IS NOT NULL",
        engine,
    )
    if df.empty:
        raise RuntimeError(
            "No labeled tasks found in the database. Seed some with "
            "`python model/generate_data.py`, or create tasks with a `priority` "
            "set through the API, before training."
        )
    df["text"] = df["title"].fillna("") + " " + df["description"].fillna("")
    return df


def compute_dataset_hash(df: pd.DataFrame) -> str:
    """Fingerprint the exact rows used for training, ordered by task id."""
    digest = hashlib.sha256()
    ordered = df.sort_values("id")
    for row in ordered[
        ["id", "priority", "title", "description"]
    ].itertuples(index=False, name=None):
        task_id, priority, title, description = row
        payload = json.dumps(
            [
                int(task_id),
                str(priority),
                "" if pd.isna(title) else str(title),
                "" if pd.isna(description) else str(description),
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        digest.update((payload + "\n").encode("utf-8"))
    return digest.hexdigest()


def register_and_tag_model(
    pipeline, run_id: str, train_max_id: int, dataset_hash: str
) -> str:
    """Register the trained pipeline and persist its promotion provenance."""
    model_info = mlflow.sklearn.log_model(pipeline, artifact_path="model")
    model_uri = getattr(model_info, "model_uri", None)
    if not model_uri:
        model_uri = f"runs:/{run_id}/model"

    version = mlflow.register_model(model_uri, REGISTERED_MODEL_NAME)
    version_number = str(version.version)
    tags = {
        "train_max_id": str(train_max_id),
        "dataset_hash": dataset_hash,
        "training_run_id": run_id,
    }

    client = MlflowClient()
    last_error = None
    for attempt in range(PROVENANCE_TAG_ATTEMPTS):
        try:
            for key, value in tags.items():
                client.set_model_version_tag(
                    REGISTERED_MODEL_NAME, version_number, key, value
                )
            # Set the status last so a partially tagged version is never pending.
            client.set_model_version_tag(
                REGISTERED_MODEL_NAME, version_number, "promotion_status", "pending"
            )
            return version_number
        except Exception as exc:  # MLflow raises several transport-specific errors.
            last_error = exc
            if attempt + 1 < PROVENANCE_TAG_ATTEMPTS:
                time.sleep(2**attempt)

    raise RuntimeError(
        f"failed to tag model version {version_number} with promotion provenance"
    ) from last_error


def main() -> None:
    mlflow.set_tracking_uri(os.environ.get("MLFLOW_TRACKING_URI", "http://localhost:5000"))
    mlflow.set_experiment(EXPERIMENT_NAME)

    df = load_dataset()
    train_max_id = int(df["id"].max())
    dataset_rows = len(df)
    dataset_hash = compute_dataset_hash(df)
    X_train, X_test, y_train, y_test = train_test_split(
        df["text"], df["priority"], test_size=0.2, random_state=42, stratify=df["priority"]
    )

    pipeline = Pipeline([
        ("tfidf", TfidfVectorizer(max_features=500, ngram_range=(1, 2))),
        ("clf", LogisticRegression(max_iter=1000)),
    ])

    with mlflow.start_run() as run:
        pipeline.fit(X_train, y_train)
        preds = pipeline.predict(X_test)

        accuracy = accuracy_score(y_test, preds)
        f1 = f1_score(y_test, preds, average="macro")

        mlflow.log_param("model_type", "tfidf+logreg")
        mlflow.log_param("train_rows", len(X_train))
        mlflow.log_param("test_rows", len(X_test))
        mlflow.log_param("train_max_id", train_max_id)
        mlflow.log_param("dataset_rows", dataset_rows)
        mlflow.log_param("dataset_hash", dataset_hash)
        mlflow.log_metric("accuracy", accuracy)
        mlflow.log_metric("f1_macro", f1)

        version = register_and_tag_model(
            pipeline,
            run.info.run_id,
            train_max_id,
            dataset_hash,
        )

        print(f"accuracy={accuracy:.3f} f1_macro={f1:.3f} version={version}")


if __name__ == "__main__":
    main()
