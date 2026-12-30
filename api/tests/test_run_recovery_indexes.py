import asyncio
from pathlib import Path

from alembic.config import Config
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker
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


def test_pending_index_excludes_unhandled_statuses(monkeypatch):
    import worker.main as worker

    engine = create_engine("sqlite://", poolclass=StaticPool)
    monkeypatch.setattr("si.db.engine", engine)
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    command.upgrade(config, "0018_run_recovery_indexes")
    command.upgrade(config, "0019_pending_followup_statuses")
    index_name = "ix_runs_followup_pending_created"
    with engine.begin() as connection:
        for status in ("queued", "running", "cancelling", "waiting_approval",
                       "cancelled", "completed", "failed", "interrupted"):
            connection.execute(Run.__table__.insert().values(
                id=status, project_id="project", agent_id="agent", input="",
                status=status, followup_processed=False))
        connection.execute(Run.__table__.insert().values(
            id="processed", project_id="project", agent_id="agent", input="",
            status="completed", followup_processed=True))
        connection.execute(Run.__table__.insert(), [
            {"id": f"old-{i}", "project_id": "project", "agent_id": "agent", "input": "",
             "status": "cancelled" if i % 2 else "completed",
             "followup_processed": not bool(i % 2)}
            for i in range(1000)
        ])
        connection.execute(text("ANALYZE"))
        predicate = next(index for index in inspect(connection).get_indexes("runs")
                         if index["name"] == index_name)["dialect_options"]["sqlite_where"]
        assert "status IN" in str(predicate)
        metadata_predicate = Run.__table__.indexes
        expected = next(index for index in metadata_predicate if index.name == index_name)
        assert str(expected.dialect_options["sqlite"]["where"]) == str(predicate)
    queries = []
    seen = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT") and "followup_attempted_at <" in statement:
            queries.append((statement, parameters))

    async def finished(session, run):
        seen.append(run.id)

    monkeypatch.setattr(worker, "SessionLocal", sessionmaker(engine))
    monkeypatch.setattr(worker, "recover_runs", lambda session: ([], []))
    monkeypatch.setattr(worker, "run_finished", finished)
    event.listen(engine, "before_cursor_execute", capture)
    try:
        asyncio.run(worker.recover({}))
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert set(seen) == {"completed", "failed", "interrupted"}
    assert len(queries) == 1
    with engine.connect() as connection:
        statement, parameters = queries[0]
        plan = connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters).all()
    assert any(index_name in str(row) for row in plan), (statement, plan)
    command.downgrade(config, "0018_run_recovery_indexes")
    predicate = next(index for index in inspect(engine).get_indexes("runs")
                     if index["name"] == index_name)["dialect_options"]["sqlite_where"]
    assert str(predicate) == "followup_processed IS 0"
    engine.dispose()
