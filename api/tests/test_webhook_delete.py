import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError

from si import events
from si.db import Audit, Webhook, WebhookDelivery, now


def test_delete_webhook_locks_parent_before_deleting_deliveries(client, database, monkeypatch):
    monkeypatch.setenv("HTTP_ALLOWED_HOSTS", "hooks.example")
    hook = client.post("/v1/webhooks", json={
        "url": "https://hooks.example/si", "events": ["run.completed"],
    }).json()
    with database() as session:
        session.add_all([
            WebhookDelivery(project_id="test-one", webhook_id=hook["id"],
                            event_id="event-pending", event="run.completed", body="{}",
                            max_attempts=3),
            WebhookDelivery(project_id="test-one", webhook_id=hook["id"],
                            event_id="event-delivered", event="run.completed", body="{}",
                            status="delivered", max_attempts=3),
        ])
        session.commit()
        engine = session.get_bind()

    statements = []

    def capture_statements(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lstrip().upper()
        webhook_select = sql.startswith("SELECT") and "FROM WEBHOOKS" in sql
        webhook_delete = sql.startswith(("DELETE FROM WEBHOOKS", "DELETE FROM WEBHOOK_DELIVERIES"))
        if webhook_select or webhook_delete:
            statements.append(sql)

    event.listen(engine, "before_cursor_execute", capture_statements)
    try:
        response = client.delete(f"/v1/webhooks/{hook['id']}")
    finally:
        event.remove(engine, "before_cursor_execute", capture_statements)

    assert response.status_code == 204 and response.content == b""
    assert statements[0].startswith("SELECT") and "FROM WEBHOOKS" in statements[0]
    assert "WEBHOOKS.PROJECT_ID" in statements[0]
    if engine.dialect.name == "postgresql":
        assert "FOR UPDATE" in statements[0]
    assert [statement.split()[2] for statement in statements[1:]] == [
        "WEBHOOK_DELIVERIES", "WEBHOOKS",
    ]
    with database() as session:
        assert session.get(Webhook, hook["id"]) is None
        assert session.scalar(select(func.count()).select_from(WebhookDelivery)) == 0
        assert session.scalar(select(func.count()).select_from(Audit).where(
            Audit.action == "webhook.delete", Audit.resource_id == hook["id"])) == 1


def test_delete_webhook_serializes_with_active_attempt(client, database, monkeypatch):
    with database() as session:
        if session.get_bind().dialect.name != "postgresql":
            pytest.skip("Needs PostgreSQL row locks and independent connections")
        hook = Webhook(project_id="test-one", url="https://hooks.example/si",
                       events=["*"], secret="secret")
        session.add(hook)
        session.flush()
        delivery = WebhookDelivery(project_id="test-one", webhook_id=hook.id,
                                   event_id="event-active", event="run.completed", body="{}",
                                   max_attempts=3, next_attempt_at=now())
        session.add(delivery)
        session.commit()
        hook_id, delivery_id = hook.id, delivery.id
        engine = session.get_bind()

    parent_locked = threading.Event()
    attempt_holds_parent = threading.Event()
    release_attempt = threading.Event()
    delete_waiting_for_parent = threading.Event()
    release_delete = threading.Event()
    inserting_delivery = threading.Event()
    operation = ContextVar("webhook_delete_operation", default=None)
    attempt_parent_updated = ContextVar("webhook_attempt_parent_updated", default=False)
    delete_pid = []
    insert_pid = []

    async def send(*args, **kwargs):
        return 200, None

    monkeypatch.setattr(events, "_send", send)

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lstrip().upper()
        if operation.get() == "attempt":
            if sql.startswith("UPDATE WEBHOOK_DELIVERIES") and attempt_parent_updated.get():
                attempt_holds_parent.set()
                if not release_attempt.wait(10):
                    raise TimeoutError("test did not release webhook delivery attempt")
        elif operation.get() == "delete" and sql.startswith("SELECT") and (
                "FROM WEBHOOKS" in sql and "FOR UPDATE" in sql):
            delete_pid.append(conn.connection.driver_connection.info.backend_pid)
            delete_waiting_for_parent.set()
        elif operation.get() == "insert" and sql.startswith("INSERT INTO WEBHOOK_DELIVERIES"):
            insert_pid.append(conn.connection.driver_connection.info.backend_pid)
            inserting_delivery.set()

    def after_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        sql = statement.lstrip().upper()
        if operation.get() == "attempt" and sql.startswith("UPDATE WEBHOOKS"):
            attempt_parent_updated.set(True)
        elif operation.get() == "delete" and sql.startswith("SELECT") and (
                "FROM WEBHOOKS" in sql and "FOR UPDATE" in sql):
            parent_locked.set()
            if not release_delete.wait(10):
                raise TimeoutError("test did not release webhook deletion lock")

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    event.listen(engine, "after_cursor_execute", after_cursor_execute)

    def delete():
        token = operation.set("delete")
        try:
            return client.delete(f"/v1/webhooks/{hook_id}")
        finally:
            operation.reset(token)

    def deliver():
        token = operation.set("attempt")
        try:
            with database() as session:
                return asyncio.run(events.attempt_delivery(session, delivery_id))
        finally:
            operation.reset(token)

    def insert_delivery():
        token = operation.set("insert")
        try:
            with database() as session:
                session.add(WebhookDelivery(
                    project_id="test-one", webhook_id=hook_id, event_id="event-concurrent",
                    event="run.completed", body="{}", max_attempts=3, next_attempt_at=now(),
                ))
                session.commit()
        finally:
            operation.reset(token)

    def waiting_for_lock(pid):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with database() as session:
                wait_type = session.scalar(text(
                    "SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"),
                    {"pid": pid})
            if wait_type == "Lock":
                return True
            time.sleep(0.01)
        return False

    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            try:
                attempt = pool.submit(deliver)
                assert attempt_holds_parent.wait(5), (
                    "attempt did not hold the webhook lock before updating its delivery")
                deletion = pool.submit(delete)
                assert delete_waiting_for_parent.wait(5), (
                    "delete did not issue its project-scoped parent lock")
                assert waiting_for_lock(delete_pid[0]), (
                    "delete should wait on the active attempt before deleting deliveries")
                release_attempt.set()
                attempt.result(timeout=5)
                assert parent_locked.wait(5), "delete did not acquire the webhook row lock"
                insertion = pool.submit(insert_delivery)
                assert inserting_delivery.wait(5), "delivery insert did not start"
                assert waiting_for_lock(insert_pid[0]), (
                    "the parent row lock should block a concurrent FK-constrained delivery")
                release_delete.set()
                assert deletion.result(timeout=5).status_code == 204
                with pytest.raises(IntegrityError):
                    insertion.result(timeout=5)
            finally:
                release_attempt.set()
                release_delete.set()
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)
        event.remove(engine, "after_cursor_execute", after_cursor_execute)

    with database() as session:
        assert session.get(Webhook, hook_id) is None
        assert session.get(WebhookDelivery, delivery_id) is None
