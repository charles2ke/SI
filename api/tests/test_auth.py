from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from si.auth import hash_key
from si.db import APIKey, Audit


def test_me_reports_the_calling_key(client):
    me = client.get("/v1/me", headers={"x-api-key": "viewer"})
    assert me.status_code == 200
    assert me.json() == {"id": "viewer-key", "name": "viewer", "role": "viewer",
                         "project_id": "test-one", "project_name": "One"}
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
