from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool

from alembic import command


def test_exposure_migration_deduplicates_and_preserves_scored_row(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool)
    monkeypatch.setattr("si.db.engine", engine)
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    command.upgrade(config, "0008_events")

    with engine.begin() as connection:
        connection.execute(text("INSERT INTO projects (id, name) VALUES ('p', 'Project')"))
        connection.execute(text(
            "INSERT INTO experiments "
            "(id, project_id, name, prompt_name, variants, status, created_at) "
            "VALUES ('e', 'p', 'Experiment', 'prompt', '[]', 'running', CURRENT_TIMESTAMP)"
        ))
        for identity, score in (("unscored", None), ("scored", 0.75)):
            connection.execute(text(
                "INSERT INTO experiment_exposures "
                "(id, project_id, experiment_id, variant, version, subject, score, created_at) "
                "VALUES (:id, 'p', 'e', 'control', 1, 'subject', :score, CURRENT_TIMESTAMP)"
            ), {"id": identity, "score": score})

    command.upgrade(config, "0009_exposures")
    with engine.connect() as connection:
        rows = connection.execute(text(
            "SELECT id, score FROM experiment_exposures WHERE experiment_id = 'e'"
        )).all()
    assert rows == [("scored", 0.75)]
    constraints = inspect(engine).get_unique_constraints("experiment_exposures")
    assert any(
        set(constraint["column_names"]) == {"experiment_id", "subject", "variant", "version"}
        for constraint in constraints
    )
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO experiment_exposures "
            "(id, project_id, experiment_id, variant, version, subject, created_at) "
            "VALUES ('duplicate', 'p', 'e', 'control', 1, 'subject', CURRENT_TIMESTAMP)"
        ))
    engine.dispose()
