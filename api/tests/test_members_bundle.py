import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.dialects import postgresql
from test_platform import (
    idp,  # noqa: F401 - fixture
    sign_in,
)

from si import bundle as bundle_module
from si import members, projects, sso
from si.db import (
    Agent,
    AgentRelease,
    APIKey,
    Audit,
    Collection,
    Document,
    Membership,
    Project,
    PromptVersion,
    User,
)
from si.main import app

VIEWER = {"x-api-key": "viewer"}
OTHER = {"x-api-key": "other"}


def me(client, key):
    return client.get("/v1/me", headers={"x-api-key": key})


def add(client, email, role="developer", **headers):
    return client.post("/v1/members", json={"email": email, "role": role}, headers=headers)


def test_member_and_bundle_openapi_responses():
    paths = app.openapi()["paths"]

    def schema(path, method, status):
        return paths[path][method]["responses"][status]["content"]["application/json"]["schema"]

    assert schema("/v1/members", "get", "200")["items"]["$ref"].endswith("/Member")
    assert schema("/v1/members", "post", "201")["$ref"].endswith("/Member")
    assert schema("/v1/members/{member_id}", "patch", "200")["$ref"].endswith("/Member")
    assert schema("/v1/project/export", "get", "200")["$ref"] == (
        paths["/v1/project/import"]["post"]["requestBody"]["content"]["application/json"]
        ["schema"]["$ref"])
    assert schema("/v1/project/import", "post", "200")["$ref"].endswith("/BundleImport")


def test_member_keys_follow_the_membership(client):
    assert client.get("/v1/members", headers={"x-api-key": "developer"}).status_code == 403
    assert add(client, "not-an-email").status_code == 422
    assert client.post("/v1/api-keys", json={
        "name": "Empty member", "user_id": ""}).status_code == 422
    assert client.post("/v1/api-keys", json={
        "name": "Blank member", "user_id": "   "}).status_code == 422
    member = add(client, " Ada@Example.com ".strip()).json()
    assert member["email"] == "ada@example.com" and member["active"] is True
    # The key takes the member's role, whatever role was asked for.
    issued = client.post("/v1/api-keys", json={
        "name": "Laptop", "role": "admin", "user_id": member["user_id"]}).json()
    assert issued["role"] == "developer"
    profile = me(client, issued["key"]).json()
    assert profile["user"]["email"] == "ada@example.com"
    assert profile["projects"] == [{"id": "test-one", "name": "One", "role": "developer"}]

    path = f"/v1/members/{member['id']}"
    assert client.patch(path, json={"role": "viewer"}, headers=OTHER).status_code == 404
    client.patch(path, json={"role": "viewer"})
    assert me(client, issued["key"]).json()["role"] == "viewer"
    assert client.post("/v1/agents", json={"name": "x"},
                       headers={"x-api-key": issued["key"]}).status_code == 403

    assert client.delete(path).status_code == 204
    assert me(client, issued["key"]).status_code == 401
    assert client.patch(path, json={"role": "admin"}).status_code == 409
    assert client.post("/v1/api-keys", json={
        "name": "Again", "user_id": member["user_id"]}).status_code == 404
    # Adding them again does not revive revoked keys.
    assert add(client, "ada@example.com").json()["id"] == member["id"]
    assert me(client, issued["key"]).status_code == 401
    # Service keys have no user, and behave as before.
    assert me(client, "admin").json()["user"] is None


def test_members_are_per_project(client):
    member = add(client, "ada@example.com", "admin").json()
    issued = client.post("/v1/api-keys", json={
        "name": "member", "user_id": member["user_id"]}).json()
    assert client.get("/v1/members", headers=OTHER).json() == []
    assert client.post("/v1/api-keys", json={"name": "x", "user_id": member["user_id"]},
                       headers=OTHER).status_code == 404
    second = add(client, "ada@example.com", "viewer", **OTHER).json()
    assert second["user_id"] == member["user_id"] and second["role"] == "viewer"
    assert client.get("/v1/members").json()[0]["role"] == "admin"
    assert me(client, issued["key"]).json()["projects"] == [
        {"id": "test-one", "name": "One", "role": "admin"}]


def test_sso_roles_and_removal(client, idp):  # noqa: F811
    _, fragment, _ = sign_in(client, idp)
    key = fragment["si_key"]
    member = client.get("/v1/members").json()[0]
    assert (member["source"], member["role"]) == ("sso", "viewer")
    client.patch(f"/v1/members/{member['id']}", json={"role": "developer"})
    assert me(client, key).json()["role"] == "developer"
    # An admin's choice survives the next sign-in.
    _, fragment, _ = sign_in(client, idp)
    assert me(client, fragment["si_key"]).json()["role"] == "developer"

    client.delete(f"/v1/members/{member['id']}")
    assert me(client, fragment["si_key"]).status_code == 401
    _, fragment, _ = sign_in(client, idp)
    assert "removed" in fragment["si_error"]
    # A removed member with access elsewhere is taken there instead.
    add(client, "ada@example.com", "viewer", **OTHER)
    _, fragment, _ = sign_in(client, idp)
    assert me(client, fragment["si_key"]).json()["project_id"] == "test-two"


def test_member_views_do_not_expose_global_login_activity(client, idp):  # noqa: F811
    member = add(client, "ada@example.com", "viewer", **OTHER).json()
    assert "last_login_at" not in member
    _, fragment, _ = sign_in(client, idp)
    assert me(client, fragment["si_key"]).json()["project_id"] == "test-one"
    listed = client.get("/v1/members", headers=OTHER).json()[0]
    assert listed["id"] == member["id"] and "last_login_at" not in listed
    updated = client.patch(f"/v1/members/{member['id']}", json={"role": "developer"},
                           headers=OTHER).json()
    assert "last_login_at" not in updated
    assert "last_login_at" not in add(client, "ada@example.com", "viewer", **OTHER).json()


def test_losing_configured_access_takes_effect_at_the_next_sign_in(
        client, idp, monkeypatch):  # noqa: F811
    sign_in(client, idp, email="boss@example.com")
    assert client.get("/v1/members").json()[0]["role"] == "admin"
    monkeypatch.setattr(sso, "settings", replace(sso.settings, oidc_admin_emails=()))
    _, fragment, _ = sign_in(client, idp, email="boss@example.com")
    assert me(client, fragment["si_key"]).json()["role"] == "viewer"
    monkeypatch.setattr(sso, "settings", replace(sso.settings, oidc_allowed_domains=("x.test",)))
    _, fragment, _ = sign_in(client, idp, email="boss@example.com")
    assert "not allowed" in fragment["si_error"]


def test_removing_a_configured_sso_admin_blocks_sign_in(client, idp):  # noqa: F811
    sign_in(client, idp, email="boss@example.com")
    member = client.get("/v1/members").json()[0]
    client.delete(f"/v1/members/{member['id']}")
    _, fragment, _ = sign_in(client, idp, email="boss@example.com")
    assert "removed" in fragment["si_error"]


@pytest.mark.parametrize("operation", ["user", "member", "sso_new", "sso_existing"])
def test_new_membership_work_rolls_back_with_caller(database, monkeypatch, operation):
    email = "rollback@example.com"
    monkeypatch.setattr(members, "is_admin", lambda _: False)
    monkeypatch.setattr(members, "role_for", lambda _: "viewer")
    existing = operation in {"member", "sso_existing"}
    if existing:
        with database() as session:
            session.add(User(email=email))
            session.commit()

    with database() as session:
        if operation == "user":
            members.ensure_user(session, email)
        elif operation == "member":
            user = session.scalar(select(User).where(User.email == email))
            members.set_member(session, "test-one", user, "viewer")
        else:
            members.admit(session, email, "test-one")
        session.rollback()

    with database() as session:
        user = session.scalar(select(User).where(User.email == email))
        assert (user is not None) == existing
        assert session.scalar(select(func.count()).select_from(Membership)) == 0


@pytest.mark.parametrize("active", [True, False])
def test_sso_admission_rechecks_membership_after_insert_conflict(
        database, monkeypatch, active):
    monkeypatch.setattr(members, "is_admin", lambda _: False)
    monkeypatch.setattr(members, "role_for", lambda _: "viewer")
    with database() as session:
        user = members.ensure_user(session, "ada@example.com")
        row = Membership(project_id="test-one", user_id=user.id, role="developer",
                         active=active, source="manual")
        session.add(row)
        session.commit()

        lock_membership = members.lock_membership
        missed_first_lock = True

        def lock_after_race(session, project_id, user_id):
            nonlocal missed_first_lock
            if missed_first_lock:
                missed_first_lock = False
                return None
            return lock_membership(session, project_id, user_id)

        monkeypatch.setattr(members, "lock_membership", lock_after_race)
        if active:
            _, admitted = members.admit(session, "ada@example.com", "test-one")
            assert (admitted.active, admitted.role, admitted.source) == (
                True, "developer", "manual")
        else:
            with pytest.raises(sso.SSOError, match="access to this project was removed"):
                members.admit(session, "ada@example.com", "test-one")
            session.rollback()
            assert lock_membership(session, "test-one", user.id).active is False


@pytest.mark.parametrize("new_user,admin_action", [
    (True, "create"), (True, "remove"), (False, "create"), (False, "remove")])
def test_postgresql_first_sso_admission_races_admin(database, monkeypatch, new_user, admin_action):
    with database() as session:
        if session.get_bind().dialect.name != "postgresql":
            pytest.skip("PostgreSQL concurrency regression")
        if not new_user:
            members.ensure_user(session, "ada@example.com")
            session.commit()
    monkeypatch.setattr(members, "is_admin", lambda _: False)
    monkeypatch.setattr(members, "role_for", lambda _: "viewer")
    paused, resume = threading.Event(), threading.Event()

    with database() as sso_session, ThreadPoolExecutor(max_workers=1) as pool:
        def pause():
            if not paused.is_set():
                paused.set()
                assert resume.wait(10)

        # Stop SSO just after it finds nothing: before it creates a new user, or, for an
        # existing user, after its membership lock matches no row.
        ensure_user, lock_membership = members.ensure_user, members.lock_membership

        def pausing_ensure_user(session, email):
            if new_user and session is sso_session:
                pause()
            return ensure_user(session, email)

        def pausing_lock_membership(session, project_id, user_id):
            member = lock_membership(session, project_id, user_id)
            if not new_user and session is sso_session:
                pause()
            return member

        monkeypatch.setattr(members, "ensure_user", pausing_ensure_user)
        monkeypatch.setattr(members, "lock_membership", pausing_lock_membership)

        def sign_in_with_sso():
            sso_session.execute(text("SET LOCAL lock_timeout = '5s'"))
            _, member = members.admit(sso_session, "ada@example.com", "test-one")
            sso_session.commit()
            return member.active, member.role, member.source

        future = pool.submit(sign_in_with_sso)
        try:
            assert paused.wait(10)
            with database() as admin_session:
                admin_session.execute(text("SET LOCAL lock_timeout = '5s'"))
                user = members.ensure_user(admin_session, "ada@example.com")
                member = members.set_member(admin_session, "test-one", user, "developer")
                admin_session.commit()
                if admin_action == "remove":
                    members.remove_member(admin_session, member)
                    admin_session.commit()
        finally:
            resume.set()

        if admin_action == "create":
            # The admin's manual role wins over the configured SSO role.
            assert future.result(timeout=10) == (True, "developer", "manual")
        else:
            with pytest.raises(sso.SSOError, match="access to this project was removed"):
                future.result(timeout=10)

    with database() as session:
        row = session.scalars(select(Membership)).one()
        assert (row.active, row.role, row.source) == (
            admin_action == "create", "developer", "manual")


def test_invited_people_reach_only_their_projects(client, idp):  # noqa: F811
    # Outside the allowed domain, but invited to the other project.
    add(client, "guest@partner.test", "developer", **OTHER)
    _, fragment, _ = sign_in(client, idp, email="guest@partner.test")
    profile = me(client, fragment["si_key"]).json()
    assert (profile["project_id"], profile["role"]) == ("test-two", "developer")

    def sign_in_to(project, email):
        original = client.get

        def get(url, **kwargs):
            if url == "/v1/auth/sso/login":
                kwargs["params"] = {"project": project}
            return original(url, **kwargs)

        client.get = get
        try:
            return sign_in(client, idp, email=email)[1]
        finally:
            client.get = original

    assert "not allowed" in sign_in_to("test-one", "guest@partner.test")["si_error"]
    # Neither the domain rule nor the admin list opens any other project.
    assert "not a member" in sign_in_to("test-two", "ada@example.com")["si_error"]
    assert "not a member" in sign_in_to("test-two", "boss@example.com")["si_error"]


def test_projects_command(database, monkeypatch, capsys):
    monkeypatch.setattr(projects, "SessionLocal", database)
    projects.main(["create", "Third", "--admin-email", "ada@example.com"])
    assert '"name": "Third"' in capsys.readouterr().out
    with database() as session:
        project = session.scalar(select(Project).where(Project.name == "Third"))
        assert session.scalar(select(Membership.role).where(
            Membership.project_id == project.id)) == "admin"
    projects.main(["list"])
    assert "Third" in capsys.readouterr().out


@pytest.fixture
def exported(client):
    collection = client.post("/v1/collections", json={"name": "Docs"}).json()
    client.post(f"/v1/collections/{collection['id']}/documents",
                files={"file": ("guide.txt", b"SECRET-CONTENT refunds take five days")})
    agent = client.post("/v1/agents", json={
        "name": "Support", "tools": ["rag_search"], "collection_ids": [collection["id"]]}).json()
    client.post(f"/v1/agents/{agent['id']}/releases", json={"notes": "first"})
    client.post(f"/v1/agents/{agent['id']}/labels", json={"label": "production", "version": 1})
    for template in ("one {input}", "two {input}"):
        client.post("/v1/prompts", json={"name": "greet", "template": template})
    client.post("/v1/prompts/greet/labels", json={"label": "production", "version": 1})
    client.post("/v1/datasets", json={"name": "Cases", "items": [{"input": "a", "expected": {"b": 1}}]})
    client.post("/v1/webhooks", json={"url": "https://hooks.example/x", "events": ["*"]})
    assert client.get("/v1/project/export", headers={"x-api-key": "developer"}).status_code == 403
    response = client.get("/v1/project/export")
    assert "SECRET-CONTENT" not in response.text and "hooks.example" not in response.text
    return response.json()


def test_bundle_moves_a_project(client, database, exported):
    preview = client.post("/v1/project/import", params={"dry_run": True}, json=exported,
                          headers=OTHER).json()
    assert preview["dry_run"] is True and preview["created"]["agents"] == 1
    with database() as session:
        assert session.scalar(select(func.count()).select_from(Agent).where(
            Agent.project_id == "test-two")) == 0
    result = client.post("/v1/project/import", json=exported, headers=OTHER).json()
    assert result["created"] == {"collections": 1, "agents": 1, "prompts": 1, "datasets": 1}
    assert result["documents_to_upload"][0]["documents"] == ["guide.txt"]

    copy = client.get("/v1/project/export", headers=OTHER).json()
    new_id = copy["collections"][0]["id"]
    assert new_id != exported["collections"][0]["id"]
    assert copy["agents"][0]["config"]["collection_ids"] == [new_id]
    assert copy["agents"][0]["releases"][0]["config"]["collection_ids"] == [new_id]
    assert copy["agents"][0]["labels"] == exported["agents"][0]["labels"]
    for part in ("prompts", "prompt_labels", "datasets"):
        assert copy[part] == exported[part]
    with database() as session:
        assert "project.import" in session.scalars(
            select(Audit.action).where(Audit.project_id == "test-two")).all()


def test_postgresql_request_session_is_not_globally_repeatable(database):
    with database() as session:
        if session.get_bind().dialect.name != "postgresql":
            pytest.skip("PostgreSQL isolation regression")
        assert session.scalar(text("SHOW transaction_isolation")) == "read committed"
        assert session.scalar(select(APIKey.id).where(APIKey.key_hash == "missing")) is None


def test_bundle_export_uses_repeatable_snapshot(database, exported, monkeypatch):
    with database() as session:
        if session.get_bind().dialect.name != "postgresql":
            pytest.skip("PostgreSQL snapshot regression")
        original_export = bundle_module.export
        changed = False

        def export_after_mutation(snapshot, project):
            nonlocal changed
            assert snapshot.scalar(text("SHOW transaction_isolation")) == "repeatable read"
            if not changed:
                changed = True
                with database() as mutator:
                    collection = mutator.scalar(select(Collection).where(
                        Collection.project_id == "test-one", Collection.name == "Docs"))
                    collection.name = "Changed after snapshot"
                    mutator.commit()
            return original_export(snapshot, project)

        monkeypatch.setattr(bundle_module, "export", export_after_mutation)
        snapshot = bundle_module.export_snapshot(session, "test-one")

    assert snapshot["collections"][0]["name"] == "Docs"
    with database() as session:
        assert session.scalar(select(Collection.name).where(
            Collection.project_id == "test-one")) == "Changed after snapshot"


def test_sqlite_export_snapshot_begins_before_project_read(database):
    with database() as session:
        if session.get_bind().dialect.name != "sqlite":
            pytest.skip("SQLite snapshot regression")
        statements = []

        def capture(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(session.get_bind(), "before_cursor_execute", capture)
        try:
            snapshot = bundle_module.export_snapshot(session, "test-one")
        finally:
            event.remove(session.get_bind(), "before_cursor_execute", capture)

    begin = next((i for i, statement in enumerate(statements)
                  if statement.strip().upper() == "BEGIN"), None)
    project_read = next((i for i, statement in enumerate(statements)
                         if "FROM projects" in statement), None)
    assert begin is not None
    assert project_read is not None
    assert begin < project_read
    assert snapshot["project_name"] == "One"


def test_import_project_lock_is_no_key_update():
    statement = select(Project.id).where(Project.id == "test-two").with_for_update(key_share=True)
    compiled = str(statement.compile(dialect=postgresql.dialect()))
    assert "FOR NO KEY UPDATE" in compiled
    assert "FOR UPDATE" not in compiled


def test_import_revalidates_reused_collection_name(database, monkeypatch):
    with database() as importer:
        collection = Collection(project_id="test-two", name="Docs")
        importer.add(collection)
        importer.flush()
        collection_id = collection.id
        importer.commit()
        original_lock = bundle_module.releases.lock_collections

        def rename_then_lock(session, project_id, ids):
            target = session.get(Collection, collection_id)
            target.name = "Renamed"
            session.flush()
            return original_lock(session, project_id, ids)

        monkeypatch.setattr(bundle_module.releases, "lock_collections", rename_then_lock)
        bundle = bundle_module.Bundle.model_validate({
            "format": "si-project",
            "version": 1,
            "collections": [{"id": "source", "name": "Docs", "documents": []}],
        })
        with pytest.raises(bundle_module.Conflict, match="changed"):
            bundle_module.load(importer, "test-two", bundle, skip=True)


def test_import_rejects_reused_collection_deleted_after_lookup(database, monkeypatch):
    with database() as importer:
        collection = Collection(project_id="test-two", name="Docs")
        importer.add(collection)
        importer.flush()
        importer.commit()
        original_lock = bundle_module.releases.lock_collections

        def delete_then_lock(session, project_id, ids):
            target = session.scalar(select(Collection).where(
                Collection.project_id == project_id, Collection.name == "Docs"))
            session.delete(target)
            session.flush()
            return original_lock(session, project_id, ids)

        monkeypatch.setattr(bundle_module.releases, "lock_collections", delete_then_lock)
        bundle = bundle_module.Bundle.model_validate({
            "format": "si-project",
            "version": 1,
            "collections": [{"id": "source", "name": "Docs", "documents": []}],
        })
        with pytest.raises(bundle_module.Conflict, match="deleted"):
            bundle_module.load(importer, "test-two", bundle, skip=True)

def test_bundle_export_hides_url_document_names(client, database, exported):
    collection_id = exported["collections"][0]["id"]
    with database() as session:
        session.add_all([
            Document(project_id="test-one", collection_id=collection_id, source="url", name=name)
            for name in (
                "https://" + "bundle-user:bundle-password"
                + "@example.test/private-token?key=secret#fragment",
                "not-a-valid-url-with-secret",
            )
        ])
        session.commit()

    response = client.get("/v1/project/export")
    assert response.status_code == 200
    for secret in ("bundle-user", "bundle-password", "private-token", "secret", "fragment"):
        assert secret not in response.text
    bundle = response.json()
    documents = bundle["collections"][0]["documents"]
    assert [doc["name"] for doc in documents if doc["source"] == "url"] == [
        "[URL document]", "[URL document]"]
    assert [doc["name"] for doc in documents if doc["source"] == "upload"] == ["guide.txt"]
    result = client.post("/v1/project/import", json=bundle, headers=OTHER).json()
    assert result["documents_to_upload"][0]["documents"].count("[URL document]") == 2


def test_bundle_conflicts_fail_or_skip(client, database, exported):
    conflict = client.post("/v1/project/import", json=exported)
    assert conflict.status_code == 409 and "Support" in conflict.text
    exported["agents"].append({"config": {
        **exported["agents"][0]["config"], "name": "New"}, "releases": [], "labels": []})
    result = client.post("/v1/project/import", params={"on_conflict": "skip"}, json=exported).json()
    assert result["created"] == {"collections": 0, "agents": 1, "prompts": 0, "datasets": 0}
    agents = {item["name"]: item for item in client.get("/v1/agents").json()}
    # The new agent uses the collection that was already there.
    assert agents["New"]["collection_ids"] == agents["Support"]["collection_ids"]


@pytest.mark.parametrize("dry_run", [True, False])
def test_bundle_skip_rejects_duplicate_source_names_with_existing_target(
        client, database, exported, dry_run):
    duplicate = {**exported["collections"][0], "id": "second-source"}
    exported["collections"].append(duplicate)
    assert client.post("/v1/collections", json={"name": "Docs"}, headers=OTHER).status_code == 201
    response = client.post("/v1/project/import", params={"on_conflict": "skip", "dry_run": dry_run},
                           json=exported, headers=OTHER)
    assert response.status_code == 409 and "Docs" in response.text
    with database() as session:
        assert session.scalar(select(func.count()).select_from(Collection).where(
            Collection.project_id == "test-two")) == 1
        for model in (Agent, AgentRelease, PromptVersion):
            assert session.scalar(select(func.count()).select_from(model).where(
                model.project_id == "test-two")) == 0


def test_bundle_skip_preserves_duplicate_source_collections_without_target(client, exported):
    duplicate = {**exported["collections"][0], "id": "second-source"}
    exported["collections"].append(duplicate)
    exported["agents"][0]["config"]["collection_ids"].append("second-source")
    exported["agents"][0]["releases"][0]["config"]["collection_ids"].append("second-source")
    response = client.post("/v1/project/import", params={"on_conflict": "skip"},
                           json=exported, headers=OTHER)
    assert response.status_code == 200
    assert response.json()["created"]["collections"] == 2
    copy = client.get("/v1/project/export", headers=OTHER).json()
    ids = {item["id"] for item in copy["collections"]}
    assert len(ids) == 2
    assert set(copy["agents"][0]["config"]["collection_ids"]) == ids
    assert set(copy["agents"][0]["releases"][0]["config"]["collection_ids"]) == ids


@pytest.mark.parametrize("dry_run", [True, False])
def test_bundle_skip_rejects_ambiguous_target_collections(client, database, exported, dry_run):
    for _ in range(2):
        assert client.post("/v1/collections", json={"name": "Docs"}, headers=OTHER).status_code == 201
    response = client.post("/v1/project/import", params={"on_conflict": "skip", "dry_run": dry_run},
                           json=exported, headers=OTHER)
    assert response.status_code == 409 and "Docs" in response.text
    with database() as session:
        assert session.scalar(select(func.count()).select_from(Collection).where(
            Collection.project_id == "test-two")) == 2
        for model in (Agent, AgentRelease, PromptVersion):
            assert session.scalar(select(func.count()).select_from(model).where(
                model.project_id == "test-two")) == 0


@pytest.mark.parametrize("change", [
    lambda b: b.update(version=2),
    lambda b: b.update(api_keys=[]),
    lambda b: b["agents"][0]["config"].update(tools=["nope"]),
    lambda b: b.update(collections=[]),
    lambda b: b["agents"][0]["labels"].append({"label": "canary", "version": 7}),
    lambda b: b["prompts"].append(b["prompts"][0]),
    lambda b: b["prompt_labels"].append({"name": "greet", "label": "x", "version": 9}),
])
def test_invalid_bundles_import_nothing(client, database, exported, change):
    change(exported)
    assert client.post("/v1/project/import", json=exported, headers=OTHER).status_code == 422
    with database() as session:
        for model in (Agent, AgentRelease, Collection, PromptVersion):
            assert session.scalar(select(func.count()).select_from(model).where(
                model.project_id == "test-two")) == 0
        assert session.scalar(select(func.count()).select_from(APIKey)) == 4
