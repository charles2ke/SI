import asyncio
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from si import main
from si.auth import authenticate, hash_key
from si.config import DEMO_KEY, Settings
from si.db import APIKey, Audit, as_utc

PRODUCTION = {"SI_ENV": "production", "SI_BOOTSTRAP_KEY": "b" * 32, "SI_KEY_HASH_SECRET": "h" * 32}


def test_me_reports_the_calling_key(client):
    me = client.get("/v1/me", headers={"x-api-key": "viewer"})
    assert me.status_code == 200
    assert me.json() == {"id": "viewer-key", "name": "viewer", "role": "viewer",
                         "project_id": "test-one", "project_name": "One", "expires_at": None,
                         "user": None, "projects": []}
    assert client.get("/v1/me", headers={"x-api-key": "other"}).json()["project_name"] == "Two"
    assert client.get("/v1/me", headers={"x-api-key": "invalid"}).status_code == 401


def test_audit_log_filters_and_pages_newest_first(client, database):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    entries = [("a0", "collection.create", "c1", 0), ("a1", "collection.update", "c1", 1),
               ("a2", "api_key.create", "k1", 2), ("a3", "api_key.revoke", "k1", 3),
               # Same instant: the id breaks the tie so pages never skip or repeat.
               ("a4", "memory.clear", "s1", 4), ("a5", "memory.delete", "m1", 4)]
    with database() as session:
        session.add_all([
            Audit(id=identifier, project_id="test-one", action=action, resource_id=resource,
                  key_id="admin-key" if minute else "retired-key",
                  created_at=start + timedelta(minutes=minute))
            for identifier, action, resource, minute in entries
        ] + [Audit(id="foreign", project_id="test-two", key_id="other-key",
                   action="collection.create", created_at=start)])
        session.commit()

    assert client.get("/v1/audit", headers={"x-api-key": "developer"}).status_code == 403
    log = client.get("/v1/audit").json()
    assert [item["id"] for item in log] == ["a5", "a4", "a3", "a2", "a1", "a0"]
    assert (log[0]["action"], log[0]["resource_id"], log[0]["key_name"]) == (
        "memory.delete", "m1", "admin")
    assert log[-1]["key_name"] is None

    def ids(**params):
        response = client.get("/v1/audit", params=params)
        assert response.status_code == 200, response.text
        return [item["id"] for item in response.json()]

    assert ids(action="api_key.") == ["a3", "a2"]
    assert ids(action="%") == []
    assert ids(resource_id="c1") == ["a1", "a0"]
    assert ids(key_id="retired-key") == ["a0"]
    assert ids(limit=2) == ["a5", "a4"]
    assert ids(limit=2, before="a4") == ["a3", "a2"]
    assert ids(before="a5", limit=1) == ["a4"]
    assert client.get("/v1/audit", params={"before": "foreign"}).status_code == 404
    assert client.get("/v1/audit", params={"limit": 501}).status_code == 422


def test_requires_valid_credentials(client):
    assert client.get("/v1/agents", headers={"x-api-key": ""}).status_code == 401
    assert client.get("/v1/agents", headers={"x-api-key": "invalid"}).status_code == 401


def test_empty_key_never_authenticates(client, database):
    # An empty SI_BOOTSTRAP_KEY used to register an admin key for the empty string.
    with database() as session:
        session.add(APIKey(project_id="test-one", name="empty", key_hash=hash_key(""), role="admin"))
        session.commit()
    assert client.get("/v1/agents", headers={"x-api-key": ""}).status_code == 401
    assert client.get("/v1/agents", headers={"authorization": "Bearer "}).status_code == 401


def test_keys_expire_and_record_last_use(client, database):
    assert client.post("/v1/api-keys", json={"name": "x", "expires_in_days": 0}).status_code == 422
    created = client.post("/v1/api-keys", json={"name": "ci", "role": "viewer",
                                                "expires_in_days": 30}).json()
    remaining = datetime.fromisoformat(created["expires_at"]) - datetime.now(UTC)
    assert timedelta(days=29) < remaining <= timedelta(days=30)
    assert client.post("/v1/api-keys", json={"name": "forever"}).json()["expires_at"] is None
    assert client.get("/v1/agents", headers={"x-api-key": created["key"]}).status_code == 200
    assert client.get("/v1/me", headers={"x-api-key": created["key"]}).json()["expires_at"]
    listed = {item["id"]: item for item in client.get("/v1/api-keys").json()}[created["id"]]
    assert listed["created_at"] and listed["last_used_at"] and listed["expires_at"]
    with database() as session:
        session.get(APIKey, created["id"]).expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    expired = client.get("/v1/agents", headers={"x-api-key": created["key"]})
    assert (expired.status_code, expired.json()["detail"]) == (401, "API key expired")


def test_last_used_write_is_throttled(database, monkeypatch):
    current = [datetime(2026, 1, 1, tzinfo=UTC)]
    monkeypatch.setattr("si.auth.now", lambda: current[0])
    recent = current[0] - timedelta(minutes=1)
    with database() as session:
        key = session.get(APIKey, "admin-key")
        key.last_used_at = recent
        session.commit()
    with database() as session:
        assert as_utc(authenticate(session, "admin").last_used_at) == recent
    current[0] += timedelta(minutes=4)
    with database() as session:
        assert as_utc(authenticate(session, "admin").last_used_at) == current[0]


def configure(monkeypatch, **values):
    for name in ("SI_ENV", "SI_BOOTSTRAP_KEY", "SI_KEY_HASH_SECRET", "SI_ENABLE_PYTHON_TOOL",
                 "SI_ENABLE_DOCS", "SI_TRACE_CONTENT", "SI_ALLOWED_PROVIDERS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return Settings()


def test_production_refuses_unsafe_configuration(monkeypatch):
    safe = configure(monkeypatch, **PRODUCTION)
    assert (safe.problems(), safe.enable_docs) == ([], False)
    unset = " ".join(configure(monkeypatch, SI_ENV="production").problems())
    assert "SI_BOOTSTRAP_KEY" in unset and "SI_KEY_HASH_SECRET" in unset
    shared = configure(monkeypatch, **{**PRODUCTION, "SI_KEY_HASH_SECRET": "b" * 32})
    assert shared.problems() == ["SI_KEY_HASH_SECRET must differ from SI_BOOTSTRAP_KEY"]
    python = configure(monkeypatch, **PRODUCTION, SI_ENABLE_PYTHON_TOOL="true").problems()
    assert python == ["SI_ENABLE_PYTHON_TOOL must be false: the Python tool is not a sandbox"]
    with pytest.raises(RuntimeError, match="Unsafe configuration: SI_ENV"):
        configure(monkeypatch, SI_ENV="staging").validate()
    with pytest.raises(ValueError, match="SI_TRACE_CONTENT"):
        configure(monkeypatch, SI_TRACE_CONTENT="maybe")
    # Compose passes unset variables as empty strings; they must not become an empty key.
    development = configure(monkeypatch, SI_BOOTSTRAP_KEY="", SI_KEY_HASH_SECRET="")
    assert development.bootstrap_key == development.key_hash_secret == DEMO_KEY
    assert development.problems() == []


def test_allowed_providers_must_be_known(monkeypatch):
    allowed = configure(monkeypatch, SI_ALLOWED_PROVIDERS=" Anthropic, compatible ,")
    assert (allowed.allowed_providers, allowed.problems()) == (("anthropic", "compatible"), [])
    typo = configure(monkeypatch, **PRODUCTION, SI_ALLOWED_PROVIDERS="antropic,compatible").problems()
    assert len(typo) == 1 and typo[0].startswith("SI_ALLOWED_PROVIDERS names unknown providers: antropic;")


def test_embedding_settings_are_validated_at_startup(monkeypatch):
    invalid_dimensions = configure(
        monkeypatch, EMBEDDING_MODEL="openai:text-embedding-3-small",
        EMBEDDING_DIMENSIONS="20000").problems()
    assert any("EMBEDDING_DIMENSIONS" in problem for problem in invalid_dimensions)
    invalid_model = configure(monkeypatch, EMBEDDING_MODEL="unknown:model").problems()
    assert any("EMBEDDING_MODEL" in problem for problem in invalid_model)


@pytest.mark.parametrize(
    "model",
    ["gemini:gemini-embedding-001", "anthropic:embed", "ergo:embed", "mock:embed"],
)
def test_unsupported_embedding_providers_fail_startup_validation(monkeypatch, model):
    monkeypatch.setenv("EMBEDDING_MODEL", model)
    monkeypatch.delenv("EMBEDDING_DIMENSIONS", raising=False)
    monkeypatch.delenv("OPENAI_COMPATIBLE_BASE_URL", raising=False)

    problems = Settings(environment="development").problems()

    expected = "Invalid EMBEDDING_MODEL" if model == "mock:embed" else "openai or compatible"
    assert any(expected in item and "EMBEDDING_MODEL" in item for item in problems)


@pytest.mark.parametrize(
    ("model", "base_url"),
    [
        ("openai:text-embedding-3-small", None),
        ("compatible:nomic-embed-text", None),
        ("nomic-embed-text", "https://embeddings.example/v1"),
    ],
)
def test_supported_embedding_providers_pass_startup_validation(monkeypatch, model, base_url):
    monkeypatch.setenv("EMBEDDING_MODEL", model)
    monkeypatch.delenv("EMBEDDING_DIMENSIONS", raising=False)
    if base_url:
        monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", base_url)
    else:
        monkeypatch.delenv("OPENAI_COMPATIBLE_BASE_URL", raising=False)

    problems = Settings(environment="development").problems()

    assert not any("EMBEDDING_MODEL" in item for item in problems)


def test_startup_refuses_unsafe_production_settings(monkeypatch):
    monkeypatch.setattr(main, "settings", replace(main.settings, environment="production"))

    async def start():
        async with main.lifespan(main.app):
            pass

    with pytest.raises(RuntimeError, match="Unsafe configuration"):
        asyncio.run(start())


def test_production_hides_api_docs():
    code = "from si.main import app; print(app.docs_url, app.redoc_url, app.openapi_url)"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                            cwd=Path(__file__).parents[1],
                            env={**os.environ, "SI_ENV": "production", "DATABASE_URL": "sqlite://"})
    assert result.stdout.split() == ["None", "None", "None"]


def test_roles_and_one_time_key(client, database):
    assert client.post("/v1/collections", json={"name": "No"},
                       headers={"x-api-key": "viewer"}).status_code == 403
    assert client.post("/v1/api-keys", json={"name": "No"},
                       headers={"x-api-key": "developer"}).status_code == 403
    created = client.post("/v1/api-keys", json={"name": "test", "role": "viewer"}).json()
    assert created["key"].startswith("si_")
    listing = client.get("/v1/api-keys").json()
    assert all("key" not in item and "key_hash" not in item for item in listing)
    with database() as session:
        assert session.get(APIKey, created["id"]).key_hash == hash_key(created["key"])
        assert session.scalar(select(Audit).where(Audit.action == "api_key.create"))
    assert client.get("/v1/agents", headers={"x-api-key": created["key"]}).status_code == 200
    assert client.delete(f"/v1/api-keys/{created['id']}").status_code == 204
    assert client.get("/v1/agents", headers={"x-api-key": created["key"]}).status_code == 401


def test_project_ownership(client):
    collection = client.post("/v1/collections", json={"name": "Private"}).json()
    agent = client.post("/v1/agents", json={"name": "Private"}).json()
    other = {"x-api-key": "other"}
    assert client.get("/v1/collections", headers=other).json() == []
    assert client.patch(f"/v1/agents/{agent['id']}", json={"name": "stolen"},
                        headers=other).status_code == 404
    assert client.post("/v1/agents", json={"name": "bad", "collection_ids": [collection["id"]]},
                       headers=other).status_code == 404
