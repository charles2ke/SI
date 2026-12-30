from pathlib import Path

from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool

from alembic import command
from si.db import Run


def test_recovery_indexes_in_schema_and_migration(monkeypatch):
    names = {index.name for index in Run.__table__.indexes}
    expected = {"ix_runs_followup_pending_created", "ix_runs_recovery_status_lease"}
    assert expected <= names

    engine = create_engine("sqlite://", poolclass=StaticPool)
    monkeypatch.setattr("si.db.engine", engine)
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    command.upgrade(config, "0017_durable_run_followups")
    command.upgrade(config, "0018_run_recovery_indexes")
    assert expected <= {index["name"] for index in inspect(engine).get_indexes("runs")}
    with engine.connect() as connection:
        plan = connection.execute(text(
            "EXPLAIN QUERY PLAN SELECT id FROM runs WHERE followup_processed IS 0 "
            "ORDER BY created_at LIMIT 100"
        )).all()
    assert any("ix_runs_followup_pending_created" in str(row) for row in plan)
    command.downgrade(config, "0017_durable_run_followups")
    assert not expected & {index["name"] for index in inspect(engine).get_indexes("runs")}
    engine.dispose()
