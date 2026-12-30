import asyncio
import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from si import otel
from si.config import settings
from si.db import Base, Project, Span


@pytest.fixture
def collector_settings(monkeypatch):
    monkeypatch.setattr(otel, "settings", replace(settings, otlp_endpoint="https://collector.example"))


def test_late_span_and_legacy_cursor_are_not_skipped(database, redis, collector_settings):
    recorded = []
    transport = httpx2.MockTransport(
        lambda request: recorded.append(request.content) or httpx2.Response(200)
    )
    older = datetime(2020, 1, 1, tzinfo=UTC)
    redis.values[otel.CURSOR_KEY] = "2099-01-01T00:00:00+00:00|z"
    with database() as session:
        session.add(Span(id="newer", project_id="test-one", kind="run", name="newer",
                         created_at=older + timedelta(days=1)))
        session.commit()
        assert asyncio.run(otel.push(session, redis, transport)) == 1
        # A transaction with an older timestamp may commit after the first push.
        session.add(Span(id="late", project_id="test-one", kind="run", name="late",
                         created_at=older))
        session.commit()
        assert asyncio.run(otel.push(session, redis, transport)) == 1
        assert asyncio.run(otel.push(session, redis, transport)) == 0
    assert len(recorded) == 2
    assert otel.span_id("late").encode() in recorded[1]


def test_ingestion_request_spans_are_not_pushed_back(database, redis, collector_settings):
    recorded = []
    transport = httpx2.MockTransport(
        lambda request: recorded.append(request.content) or httpx2.Response(200)
    )
    with database() as session:
        session.add_all([
            Span(id="ingest-request", project_id="test-one", kind="request",
                 name="POST /v1/otel/traces"),
            Span(id="work", project_id="test-one", kind="gateway", name="chat"),
        ])
        session.commit()
        assert asyncio.run(otel.push(session, redis, transport)) == 1
        assert [span["name"] for span in json.loads(recorded[0])["resourceSpans"][0]
                ["scopeSpans"][0]["spans"]] == ["gateway chat"]
        assert session.get(Span, "ingest-request").otlp_exported is True


def test_ingestion_request_alone_is_marked_exported(database, redis, collector_settings):
    recorded = []
    transport = httpx2.MockTransport(
        lambda request: recorded.append(request.content) or httpx2.Response(200)
    )
    with database() as session:
        session.add(Span(id="only-ingest-request", project_id="test-one", kind="request",
                         name="POST /v1/otel/traces"))
        session.commit()

        assert asyncio.run(otel.push(session, redis, transport)) == 0
        assert session.get(Span, "only-ingest-request").otlp_exported is True
        session.rollback()
        assert asyncio.run(otel.push(session, redis, transport)) == 0

    assert recorded == []


def test_retries_and_rollback_on_transport_error(database, redis, collector_settings):
    statuses = iter([429, 503, 200])
    transport = httpx2.MockTransport(lambda request: httpx2.Response(next(statuses)))
    with database() as session:
        session.add(Span(id="retry", project_id="test-one", kind="run", name="retry"))
        session.commit()
        for expected in [0, 0, 1, 0]:
            assert asyncio.run(otel.push(session, redis, transport)) == expected

        session.add(Span(id="exception", project_id="test-one", kind="run", name="exception"))
        session.commit()
        def fail(request):
            raise httpx2.ConnectError("unavailable")

        with pytest.raises(httpx2.ConnectError):
            asyncio.run(otel.push(session, redis, httpx2.MockTransport(fail)))
        assert session.get(Span, "exception").otlp_exported is False
        session.rollback()
        assert asyncio.run(otel.push(session, redis, httpx2.MockTransport(
            lambda request: httpx2.Response(200)))) == 1


def test_push_refuses_to_commit_callers_transaction(database, redis, collector_settings):
    with database() as session:
        session.add(Span(id="pending", project_id="test-one", kind="run", name="pending"))
        with pytest.raises(ValueError, match="dedicated session"):
            asyncio.run(otel.push(session, redis))
        assert session.new
        session.rollback()


def test_concurrent_exporters_serialize_and_cleanup(redis, collector_settings):
    path = Path(f"otel-test-{uuid.uuid4().hex}.db")
    engine = create_engine(f"sqlite:///{path}", connect_args={"timeout": 10})
    try:
        Base.metadata.create_all(engine)
        factory = sessionmaker(engine, expire_on_commit=False)
        with factory.begin() as session:
            session.add_all([otel.ExportLock(id=1), Project(id="p", name="P"),
                             Span(id="s", project_id="p", kind="run", name="one")])
        started = threading.Event()
        release = threading.Event()
        requests = []

        def collector(request):
            requests.append(request)
            started.set()
            assert release.wait(5)
            return httpx2.Response(200)

        def run():
            with factory() as session:
                return asyncio.run(otel.push(session, redis, httpx2.MockTransport(collector)))

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(run)
            assert started.wait(5)
            second = pool.submit(run)
            assert second.result(timeout=3) == 0
            release.set()
            assert first.result(timeout=10) == 1
        assert len(requests) == 1
        with factory.begin() as session:
            session.delete(session.get(Span, "s"))
            session.add(Span(id="async", project_id="p", kind="run", name="async"))
        with factory() as session:
            assert session.scalar(select(Span).where(Span.id == "s")) is None

        async def same_loop():
            entered, unblock = asyncio.Event(), asyncio.Event()

            async def waiting_collector(request):
                entered.set()
                await unblock.wait()
                return httpx2.Response(200)

            with factory() as one, factory() as two:
                first = asyncio.create_task(otel.push(
                    one, redis, httpx2.MockTransport(waiting_collector)))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    assert await asyncio.wait_for(otel.push(
                        two, redis, httpx2.MockTransport(waiting_collector)), 2) == 0
                finally:
                    unblock.set()
                assert await first == 1

        asyncio.run(same_loop())
    finally:
        engine.dispose()
        path.unlink(missing_ok=True)


def test_otel_migration_replays_existing_spans_and_downgrades(monkeypatch):
    from alembic.config import Config
    from sqlalchemy import inspect, text

    from alembic import command

    engine = create_engine("sqlite://")
    monkeypatch.setattr("si.db.engine", engine)
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    try:
        command.upgrade(config, "0009_exposures")
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO projects (id, name) VALUES ('p', 'P')"))
            connection.execute(text(
                "INSERT INTO spans (id, project_id, kind, name, inputs, outputs, latency_ms, "
                "tokens, cost, created_at) VALUES "
                "('old', 'p', 'run', 'old', '{}', '{}', 0, 0, 0, '2020-01-01')"
            ))
        command.upgrade(config, "0010_otel")
        with engine.connect() as connection:
            assert connection.execute(text("SELECT otlp_exported FROM spans")).scalar_one() == 0
            assert connection.execute(text("SELECT id FROM otlp_export_lock")).scalar_one() == 1
        command.downgrade(config, "0009_exposures")
        assert "otlp_exported" not in {c["name"] for c in inspect(engine).get_columns("spans")}
        assert "otlp_export_lock" not in inspect(engine).get_table_names()
        with engine.connect() as connection:
            assert connection.execute(text("SELECT id FROM spans")).scalar_one() == "old"
    finally:
        engine.dispose()
