from pathlib import Path

from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from alembic import command


def test_membership_migration_revokes_legacy_sso_keys_only(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool)
    monkeypatch.setattr("si.db.engine", engine)
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    command.upgrade(config, "0015_releases_automation")

    with engine.begin() as connection:
        connection.execute(text("INSERT INTO projects (id, name) VALUES ('p', 'Project')"))
        for key_id, name in (("sso", "SSO: member@example.com"), ("service", "Service key")):
            connection.execute(text(
                "INSERT INTO api_keys (id, project_id, name, key_hash, role, revoked) "
                "VALUES (:id, 'p', :name, :hash, 'developer', FALSE)"
            ), {"id": key_id, "name": name, "hash": key_id})
        connection.execute(text(
            "INSERT INTO agents (id, project_id, name, system_prompt, model, tools, "
            "collection_ids, max_steps) VALUES "
            "('a', 'p', 'Agent', '', 'mock', '[]', '[]', 8)"
        ))
        connection.execute(text(
            "INSERT INTO runs (id, project_id, agent_id, input, status, events, messages, "
            "steps, created_at) VALUES ('r', 'p', 'a', 'hello', 'completed', '[]', '[]', "
            "0, CURRENT_TIMESTAMP)"
        ))
        for run_id, status in (
            ("queued", "queued"), ("running", "running"),
            ("waiting", "waiting_approval"), ("cancelling", "cancelling"),
        ):
            connection.execute(text(
                "INSERT INTO runs (id, project_id, agent_id, input, status, events, messages, "
                "steps, created_at) VALUES (:id, 'p', 'a', 'hello', :status, '[]', '[]', "
                "0, CURRENT_TIMESTAMP)"
            ), {"id": run_id, "status": status})

    command.upgrade(config, "0016_users_memberships")
    with engine.connect() as connection:
        states = dict(connection.execute(text(
            "SELECT id, revoked FROM api_keys ORDER BY id"
        )).all())
    assert states == {"service": 0, "sso": 1}
    command.upgrade(config, "0017_durable_run_followups")
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO runs (id, project_id, agent_id, input, status, events, messages, "
            "steps, created_at) VALUES ('new', 'p', 'a', 'hello', 'completed', '[]', '[]', "
            "0, CURRENT_TIMESTAMP)"
        ))
    with engine.connect() as connection:
        processed = dict(connection.execute(text(
            "SELECT id, followup_processed FROM runs ORDER BY id"
        )).all())
    assert processed == {
        "new": 0, "r": 1,
        "queued": 0, "running": 0, "waiting": 0, "cancelling": 0,
    }
    engine.dispose()
