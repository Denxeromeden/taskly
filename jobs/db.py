"""Database helpers shared by the ML job entrypoints and promotion jobs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

SECRET_ENVIRONMENT = {
    "TASKS_DB_HOST": "host",
    "TASKS_DB_PORT": "port",
    "TASKS_DB_NAME": "dbname",
    "TASKS_DB_USERNAME": "username",
    "TASKS_DB_PASSWORD": "password",
}


@dataclass(frozen=True)
class LabeledTask:
    """A labelled task row used for shared-data promotion evaluation."""

    id: int
    title: str
    description: str
    priority: str


def build_database_url(environment: Mapping[str, str]) -> str:
    """Build a PostgreSQL URL while safely encoding credential characters."""
    from sqlalchemy.engine import URL

    missing = [key for key in SECRET_ENVIRONMENT if not environment.get(key)]
    if missing:
        raise ValueError(
            "Missing required database environment variables: " + ", ".join(missing)
        )

    try:
        port = int(environment["TASKS_DB_PORT"])
    except ValueError as exc:
        raise ValueError("TASKS_DB_PORT must be an integer") from exc

    if not 1 <= port <= 65535:
        raise ValueError("TASKS_DB_PORT must be between 1 and 65535")

    url = URL.create(
        drivername="postgresql+psycopg2",
        username=environment["TASKS_DB_USERNAME"],
        password=environment["TASKS_DB_PASSWORD"],
        host=environment["TASKS_DB_HOST"],
        port=port,
        database=environment["TASKS_DB_NAME"],
        query={"sslmode": "require"},
    )
    return url.render_as_string(hide_password=False)


def max_labeled_task_id(database_url: str) -> int:
    """Return the highest labelled task id, or 0 when the table is absent."""
    from sqlalchemy import create_engine, inspect, text
    from sqlalchemy.exc import SQLAlchemyError

    engine = create_engine(database_url)
    try:
        if not inspect(engine).has_table("tasks"):
            return 0
        with engine.connect() as connection:
            value = connection.execute(
                text(
                    "SELECT COALESCE(MAX(id), 0) FROM tasks "
                    "WHERE priority IS NOT NULL"
                )
            ).scalar_one()
        return int(value)
    except SQLAlchemyError as exc:
        raise RuntimeError(
            f"could not read the labelled task boundary ({type(exc).__name__}); "
            "verify database connectivity"
        ) from None
    finally:
        engine.dispose()


def load_labeled_tasks(
    database_url: str, after_id: int, up_to_id: int
) -> list[LabeledTask]:
    """Load labelled rows in the exclusive-inclusive id window, ordered by id."""
    from sqlalchemy import create_engine, inspect, text
    from sqlalchemy.exc import SQLAlchemyError

    engine = create_engine(database_url)
    try:
        if not inspect(engine).has_table("tasks"):
            return []
        with engine.connect() as connection:
            rows = (
                connection.execute(
                    text(
                        "SELECT id, title, description, priority FROM tasks "
                        "WHERE priority IS NOT NULL "
                        "AND id > :after_id AND id <= :up_to_id "
                        "ORDER BY id"
                    ),
                    {"after_id": after_id, "up_to_id": up_to_id},
                )
                .mappings()
                .all()
            )
        return [
            LabeledTask(
                id=int(row["id"]),
                title="" if row["title"] is None else str(row["title"]),
                description=(
                    "" if row["description"] is None else str(row["description"])
                ),
                priority=str(row["priority"]),
            )
            for row in rows
        ]
    except SQLAlchemyError as exc:
        raise RuntimeError(
            f"could not read the labelled evaluation window ({type(exc).__name__}); "
            "verify database connectivity"
        ) from None
    finally:
        engine.dispose()
