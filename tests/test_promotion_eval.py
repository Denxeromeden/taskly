import hashlib

import pytest
from sqlalchemy import create_engine, text

from jobs.db import LabeledTask, load_labeled_tasks, max_labeled_task_id
from jobs.promotion_eval import build_text, evaluate_pair, rows_hash, score_model


def task(
    task_id: int,
    priority: str = "low",
    title: str = "Title",
    description: str = "Description",
) -> LabeledTask:
    return LabeledTask(
        id=task_id,
        title=title,
        description=description,
        priority=priority,
    )


def create_tasks_database(tmp_path, rows):
    database_url = f"sqlite:///{tmp_path / 'tasks.db'}"
    engine = create_engine(database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE tasks ("
                "id INTEGER PRIMARY KEY, "
                "title TEXT, "
                "description TEXT, "
                "priority TEXT"
                ")"
            )
        )
        for row in rows:
            connection.execute(
                text(
                    "INSERT INTO tasks (id, title, description, priority) "
                    "VALUES (:id, :title, :description, :priority)"
                ),
                row,
            )
    engine.dispose()
    return database_url


def test_build_text_matches_the_training_input():
    row = task(1, "high", "Fix login", "Button does nothing")

    assert build_text(row) == "Fix login Button does nothing"


def test_rows_hash_is_deterministic_and_sensitive_to_content_and_order():
    first = task(1, "low", "One", "First")
    second = task(2, "high", "Two", "Second")

    baseline = rows_hash([first, second])

    assert baseline == rows_hash([first, second])
    assert baseline != rows_hash([task(1, "medium", "One", "First"), second])
    assert baseline != rows_hash([task(1, "low", "Changed", "First"), second])
    assert baseline != rows_hash([task(1, "low", "One", "Changed"), second])
    assert baseline != rows_hash([second, first])
    assert len(baseline) == hashlib.sha256().digest_size * 2


def test_score_model_loads_the_exact_version_and_uses_macro_f1(monkeypatch):
    import mlflow.sklearn
    import sklearn.metrics

    loaded = {}
    predictions = []
    f1_calls = []

    class FakeModel:
        def predict(self, texts):
            predictions.extend(texts)
            return ["low", "high"]

    def fake_load_model(uri):
        loaded["uri"] = uri
        return FakeModel()

    def fake_f1_score(labels, predicted, average):
        f1_calls.append((labels, predicted, average))
        return 0.75

    monkeypatch.setattr(mlflow.sklearn, "load_model", fake_load_model)
    monkeypatch.setattr(sklearn.metrics, "f1_score", fake_f1_score)

    rows = [
        task(1, "low", "First", "Description"),
        task(2, "high", "Second", "Description"),
    ]

    result = score_model("models:/task-priority-classifier/5", rows)

    assert result == pytest.approx(0.75)
    assert loaded["uri"] == "models:/task-priority-classifier/5"
    assert predictions == ["First Description", "Second Description"]
    assert f1_calls == [(["low", "high"], ["low", "high"], "macro")]


def test_evaluate_pair_scores_both_versions_on_the_identical_rows():
    rows = [task(1), task(2)]
    calls = []

    def scorer(uri, scored_rows):
        calls.append((uri, list(scored_rows)))
        return 0.9 if uri.endswith("/2") else 0.8

    candidate_f1, production_f1 = evaluate_pair(
        "task-priority-classifier",
        "2",
        "1",
        rows,
        scorer=scorer,
    )

    assert (candidate_f1, production_f1) == (0.9, 0.8)
    assert [uri for uri, _ in calls] == [
        "models:/task-priority-classifier/2",
        "models:/task-priority-classifier/1",
    ]
    assert calls[0][1] == rows
    assert calls[1][1] == rows


def test_max_labeled_task_id_returns_zero_when_the_table_is_absent(tmp_path):
    database_url = f"sqlite:///{tmp_path / 'empty.db'}"

    assert max_labeled_task_id(database_url) == 0
    assert load_labeled_tasks(database_url, 0, 100) == []


def test_max_labeled_task_id_returns_zero_for_an_empty_table(tmp_path):
    database_url = create_tasks_database(tmp_path, [])

    assert max_labeled_task_id(database_url) == 0


def test_load_labeled_tasks_applies_the_window_filters_and_order(tmp_path):
    database_url = create_tasks_database(
        tmp_path,
        [
            {"id": 1, "title": "One", "description": "First", "priority": "low"},
            {"id": 2, "title": "Two", "description": "Second", "priority": "low"},
            {"id": 3, "title": "Unlabeled", "description": "Skip", "priority": None},
            {"id": 4, "title": None, "description": None, "priority": "high"},
            {"id": 5, "title": "Five", "description": "Fifth", "priority": "medium"},
            {"id": 6, "title": "Six", "description": "Sixth", "priority": "low"},
            {"id": 9, "title": "Newest unlabeled", "description": "Skip", "priority": None},
        ],
    )

    rows = load_labeled_tasks(database_url, after_id=2, up_to_id=5)

    assert rows == [
        LabeledTask(id=4, title="", description="", priority="high"),
        LabeledTask(id=5, title="Five", description="Fifth", priority="medium"),
    ]
    assert max_labeled_task_id(database_url) == 6
