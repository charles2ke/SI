import asyncio
import errno
import socket
import sys
import threading
from types import SimpleNamespace

import httpx2
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import TimeoutError as SQLAlchemyPoolTimeout
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from si.db import Base, Chunk, Collection, Project, Span
from si.rag import (
    RAGService,
    _reembed_lock,
    _sqlite_file_reembed_lock,
    _sqlite_reembed_lock_path,
    chunk_text,
    parse_document,
    reciprocal_rank_fusion,
    stale_condition,
)
from si.rag.network import UnsafeURLError, safe_fetch


class Embeddings:
    async def embed(self, texts):
        return [[1.0, *([0.0] * 63)] for _ in texts]


@pytest.fixture
def rag(database):
    with database() as session:
        session.add(Collection(id="documents", project_id="test-one", name="Documents"))
        session.commit()
        yield RAGService(session, Embeddings())


def test_chunk_overlap_and_bounds():
    assert chunk_text("abcdefghij", 5, 2) == ["abcde", "defgh", "ghij"]
    assert chunk_text("  ") == []
    assert chunk_text("abc", 3, 1) == ["abc"]
    for size, overlap in [(0, 0), (10, 10), (10, -1)]:
        with pytest.raises(ValueError):
            chunk_text("text", size, overlap)


def test_parse_html_text_and_limits():
    assert parse_document("a.txt", b"hello") == "hello"
    assert parse_document("a.html", b"<script>bad()</script><p>Hello</p>") == "Hello"
    with pytest.raises(ValueError, match="5 MB"):
        parse_document("a.txt", b"x" * 5_000_001)
    with pytest.raises(ValueError, match="Supported"):
        parse_document("a.exe", b"not text")


async def test_ingest_search_and_tenant_isolation(rag):
    assert await rag.ingest("test-one", "documents", "notes.md", b"Apple release notes") == 1
    hits = await rag.search("test-one", ["documents"], "Apple")
    assert hits[0]["text"] == "Apple release notes"
    assert hits[0]["score"] > 0
    kinds = {span.kind for span in rag.session.scalars(select(Span)).all()}
    assert {"embedding", "ingestion", "retrieval"} <= kinds
    with pytest.raises(ValueError, match="project"):
        await rag.search("test-two", ["documents"], "Apple")
    with pytest.raises(ValueError, match="project"):
        await rag.ingest("test-two", "documents", "a.txt", b"denied")
    assert await rag.search("test-two", [], "Apple") == []


async def test_url_ingestion_uses_configured_host_allowlist(rag, monkeypatch):
    monkeypatch.setenv("HTTP_ALLOWED_HOSTS", "docs.example, files.example ")
    calls = []

    async def fetch(url, **kwargs):
        calls.append((url, kwargs))
        return b"Public documentation", "text/plain"

    monkeypatch.setattr("si.rag.safe_fetch", fetch)
    assert await rag.ingest_url("test-one", "documents", "https://docs.example/page") == 1
    assert calls == [(
        "https://docs.example/page",
        {"allowed_hosts": {"docs.example", "files.example"}, "max_bytes": 5_000_000},
    )]


async def test_ingest_atomic_embedding_validation(rag):
    class InvalidEmbeddings:
        async def embed(self, texts):
            return [[float("nan")] * 64 for _ in texts]

    rag.gateway = InvalidEmbeddings()
    with pytest.raises(ValueError, match="finite"):
        await rag.ingest("test-one", "documents", "a.txt", b"do not save")
    assert rag.session.scalars(select(Chunk)).all() == []


async def test_reranker(rag):
    await rag.ingest("test-one", "documents", "a.txt", b"one")
    await rag.ingest("test-one", "documents", "b.txt", b"two")
    rag.reranker = lambda query, rows: sorted(rows, key=lambda row: row["text"], reverse=True)
    assert (await rag.search("test-one", ["documents"], "one"))[0]["text"] == "two"


async def test_postgres_hybrid_uses_separate_vector_and_lexical_rankings():
    statements = []
    first = SimpleNamespace(id="semantic", text="meaning", document_id=None)
    second = SimpleNamespace(id="lexical", text="query", document_id=None)
    results = iter([["collection"], [first, second], [second]])

    class Results(list):
        def all(self):
            return self

    class Session:
        def add(self, row):
            pass

        def commit(self):
            pass

        def scalars(self, statement):
            statements.append(str(statement.compile(dialect=postgresql.dialect())))
            return Results(next(results))

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    hits = await RAGService(Session(), Embeddings()).search("project", ["collection"], "query")
    assert hits[0]["id"] == "lexical"
    assert "<=>" in statements[1]
    assert "plainto_tsquery" in statements[2]
    assert "to_tsvector" in statements[2]


def test_rrf():
    assert reciprocal_rank_fusion([["a", "b"], ["b"]])[0][0] == "b"


async def test_network_blocks_private_and_default_deny(monkeypatch):
    async def resolve(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    with pytest.raises(UnsafeURLError, match="Non-public"):
        await safe_fetch("http://internal.example")
    with pytest.raises(UnsafeURLError, match="allowlisted"):
        await safe_fetch("https://public.example", allowed_hosts=set())
    with pytest.raises(UnsafeURLError):
        await safe_fetch("file:///etc/passwd")
    with pytest.raises(UnsafeURLError):
        await safe_fetch("******public.example")


async def test_network_pins_dns_and_rechecks_redirect(monkeypatch):
    requests = []

    async def resolve(host, port, **kwargs):
        address = "127.0.0.1" if host == "private.example" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    def respond(request):
        requests.append(request)
        return httpx2.Response(302, headers={"location": "http://private.example"})

    client_type = httpx2.AsyncClient
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(
        httpx2, "AsyncClient",
        lambda **kwargs: client_type(transport=httpx2.MockTransport(respond), **kwargs),
    )
    with pytest.raises(UnsafeURLError, match="Non-public"):
        await safe_fetch("https://public.example", allowed_hosts={"public.example", "private.example"})
    assert len(requests) == 1
    assert requests[0].url.host == "93.184.216.34"
    assert requests[0].headers["host"] == "public.example"
    assert requests[0].extensions["sni_hostname"] == "public.example"


async def test_network_enforces_byte_limit(monkeypatch):
    async def resolve(host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    client_type = httpx2.AsyncClient
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
    monkeypatch.setattr(
        httpx2, "AsyncClient",
        lambda **kwargs: client_type(
            transport=httpx2.MockTransport(lambda request: httpx2.Response(200, content=b"large")),
            **kwargs,
        ),
    )
    with pytest.raises(ValueError, match="byte limit"):
        await safe_fetch("https://public.example", max_bytes=2)


def test_rag_http_api_ingest_search(client, redis):
    collection = client.post("/v1/collections", json={"name": "Docs"}).json()
    uploaded = client.post(
        f"/v1/collections/{collection['id']}/documents",
        files={"file": ("notes.txt", b"SI supports retrieval", "text/plain")},
    )
    assert uploaded.status_code == 200, uploaded.text
    document = uploaded.json()["document"]
    assert uploaded.json()["chunks"] == 1
    assert (document["name"], document["source"], document["chunks"]) == ("notes.txt", "upload", 1)
    assert document["bytes"] == len(b"SI supports retrieval")
    found = client.post(
        f"/v1/collections/{collection['id']}/search", json={"query": "retrieval"}
    )
    assert found.status_code == 200, found.text
    assert found.json()[0]["text"] == "SI supports retrieval"
    assert found.json()[0]["document_id"] == document["id"]
    assert found.json()[0]["document_name"] == "notes.txt"
    assert redis.usage[0] > 0


class Sized:
    """An embedding model whose vectors have the given length."""

    def __init__(self, size):
        self.size = size

    async def embed(self, texts):
        return [[1.0 if "fruit" in text or "Apple" in text else -1.0, *([0.1] * (self.size - 1))]
                for text in texts]


async def test_changing_the_model_degrades_to_keywords_until_reembedded(
        client, database, rag, monkeypatch):
    await rag.ingest("test-one", "documents", "a.txt", b"Apple harvest")
    await rag.ingest("test-one", "documents", "b.txt", b"Submarine cables")
    path = "/v1/collections/documents"
    assert client.get(path).json()["stale_chunks"] == 0

    monkeypatch.setenv("EMBEDDING_MODEL", "openai:text-embedding-3-small")
    monkeypatch.delenv("EMBEDDING_DIMENSIONS", raising=False)
    rag.gateway = Sized(1536)
    assert client.get(path).json()["stale_chunks"] == 2
    assert client.get("/v1/collections").json()[0]["stale_chunks"] == 2
    assert await rag.search("test-one", ["documents"], "fruit") == []
    assert [hit["text"] for hit in await rag.search("test-one", ["documents"], "Submarine")] == [
        "Submarine cables"]

    # New documents of the new length live next to the old ones.
    await rag.ingest("test-one", "documents", "c.txt", b"Apple pie")
    assert [hit["text"] for hit in await rag.search("test-one", ["documents"], "fruit")] == ["Apple pie"]

    assert await rag.reembed("test-one", "documents", limit=1) == 1
    assert client.get(path).json()["stale_chunks"] == 1
    assert await rag.reembed("test-one", "documents") == 1
    assert await rag.reembed("test-one", "documents") == 0
    assert client.get(path).json()["stale_chunks"] == 0
    hits = await rag.search("test-one", ["documents"], "fruit")
    assert len(hits) == 3 and hits[-1]["text"] == "Submarine cables"
    with pytest.raises(ValueError, match="project"):
        await rag.reembed("test-two", "documents")


async def test_clearing_embedding_dimensions_marks_old_vectors_stale(rag, monkeypatch):
    monkeypatch.setenv("EMBEDDING_MODEL", "openai:text-embedding-3-small")
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "64")
    rag.gateway = Sized(64)
    await rag.ingest("test-one", "documents", "a.txt", b"Apple harvest")
    assert rag.session.scalar(select(func.count()).select_from(Chunk).where(
        stale_condition())) == 0

    monkeypatch.delenv("EMBEDDING_DIMENSIONS")
    rag.gateway = Sized(1536)
    assert rag.session.scalar(select(func.count()).select_from(Chunk).where(
        stale_condition())) == 1
    assert await rag.reembed("test-one", "documents") == 1
    assert rag.session.scalar(select(func.count()).select_from(Chunk).where(
        stale_condition())) == 0


async def test_compatible_endpoint_change_requires_forced_rebuild(
        rag, database, redis, monkeypatch):
    from si.reembed import reembed

    monkeypatch.setenv("EMBEDDING_MODEL", "compatible:same-model")
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "64")
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://endpoint-a.example/v1")
    rag.gateway = Sized(64)
    await rag.ingest("test-one", "documents", "a.txt", b"Apple harvest")
    chunk = rag.session.scalar(select(Chunk))
    first_identity = chunk.embedding_model

    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://endpoint-b.example/v1")
    assert rag.session.scalar(select(func.count()).select_from(Chunk).where(
        stale_condition())) == 0
    rag.session.commit()

    async def replacement(self, texts):
        return [[0.0, 1.0, *([0.0] * 62)] for _ in texts]

    monkeypatch.setattr("si.agents.runtime.ProjectGateway.embed", replacement)
    assert await reembed(database, redis, project="test-one", force=True) == 1
    rag.session.expire_all()
    assert chunk.embedding_model == first_identity
    assert list(chunk.embedding) == [0.0, 1.0, *([0.0] * 62)]
    assert rag.session.scalar(select(func.count()).select_from(Chunk).where(
        stale_condition())) == 0


async def test_native_dimension_change_requires_forced_rebuild(
        rag, database, redis, monkeypatch):
    from si.reembed import reembed

    monkeypatch.setenv("EMBEDDING_MODEL", "compatible:same-model")
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://endpoint-a.example/v1")
    monkeypatch.delenv("EMBEDDING_DIMENSIONS", raising=False)
    rag.gateway = Sized(64)
    await rag.ingest("test-one", "documents", "a.txt", b"Apple harvest")
    chunk = rag.session.scalar(select(Chunk))

    assert rag.session.scalar(select(func.count()).select_from(Chunk).where(
        stale_condition())) == 0
    rag.session.commit()
    monkeypatch.setattr("si.agents.runtime.ProjectGateway.embed",
                        lambda self, texts: Sized(128).embed(texts))
    assert await reembed(database, redis, project="test-one", force=True) == 1
    rag.session.expire_all()
    assert chunk.embedding_dimensions == 128
    assert rag.session.scalar(select(func.count()).select_from(Chunk).where(
        stale_condition())) == 0


async def test_native_dimensions_do_not_mark_current_vectors_stale(rag, monkeypatch):
    monkeypatch.setenv("EMBEDDING_MODEL", "openai:text-embedding-3-small")
    monkeypatch.delenv("EMBEDDING_DIMENSIONS", raising=False)
    rag.gateway = Sized(1536)
    await rag.ingest("test-one", "documents", "a.txt", b"Apple harvest")
    chunk = rag.session.scalar(select(Chunk))
    chunk.embedding_model = "openai:text-embedding-3-small:dimensions=native"
    rag.session.commit()
    assert rag.session.scalar(select(func.count()).select_from(Chunk).where(
        stale_condition())) == 0


async def test_long_model_identities_do_not_collide_or_adopt_truncated_legacy(rag, monkeypatch):
    prefix = "openai:" + "x" * 153
    monkeypatch.setenv("EMBEDDING_MODEL", prefix + "first")
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "64")
    rag.gateway = Sized(64)
    await rag.ingest("test-one", "documents", "a.txt", b"Apple harvest")
    chunk = rag.session.scalar(select(Chunk))
    first_identity = chunk.embedding_model
    assert len(first_identity) <= 200

    monkeypatch.setenv("EMBEDDING_MODEL", prefix + "second")
    assert rag.session.scalar(select(func.count()).select_from(Chunk).where(stale_condition())) == 1
    assert await rag.search("test-one", ["documents"], "fruit") == []
    assert await rag.reembed("test-one", "documents") == 1
    assert chunk.embedding_model != first_identity
    assert [hit["text"] for hit in await rag.search("test-one", ["documents"], "fruit")] == [
        "Apple harvest"]

    # A formerly truncated name cannot be distinguished from an exact 160-character model.
    chunk.embedding_model = f"{prefix}:dimensions=64"
    rag.session.commit()
    monkeypatch.setenv("EMBEDDING_MODEL", prefix)
    assert rag.session.scalar(select(func.count()).select_from(Chunk).where(stale_condition())) == 1
    assert await rag.search("test-one", ["documents"], "fruit") == []


async def test_unknown_embedding_provenance_is_always_stale(rag, monkeypatch):
    await rag.ingest("test-one", "documents", "a.txt", b"Apple harvest")
    chunk = rag.session.scalar(select(Chunk))
    chunk.embedding_model = None
    rag.session.commit()

    # Unknown legacy vectors must not be adopted by the mock or a real provider.
    assert rag.session.scalar(select(func.count()).select_from(Chunk).where(
        stale_condition())) == 1
    apple_hits = await rag.search("test-one", ["documents"], "Apple")
    assert [hit["text"] for hit in apple_hits] == ["Apple harvest"]
    assert await rag.search("test-one", ["documents"], "unmatched semantic query") == []
    assert await rag.reembed("test-one", "documents") == 1
    assert chunk.embedding_model == "local-hash"
    semantic_hits = await rag.search("test-one", ["documents"], "unmatched semantic query")
    assert [hit["text"] for hit in semantic_hits] == ["Apple harvest"]

    monkeypatch.setenv("EMBEDDING_MODEL", "openai:text-embedding-3-small")
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "64")
    rag.gateway = Sized(64)
    chunk.embedding_model = None
    rag.session.commit()
    assert rag.session.scalar(select(func.count()).select_from(Chunk).where(
        stale_condition())) == 1
    assert await rag.search("test-one", ["documents"], "unmatched query") == []


async def test_reembed_endpoint_and_command(client, database, rag, monkeypatch, redis):
    from si.reembed import reembed

    await rag.ingest("test-one", "documents", "a.txt", b"Apple harvest")
    with database() as session:
        # As if another model had produced the vectors before the project returned to the mock.
        session.scalar(select(Chunk)).embedding_model = "openai:old"
        session.commit()
    path = "/v1/collections/documents/reembed"
    assert client.post(path, headers={"x-api-key": "viewer"}).status_code == 403
    assert client.post(path, headers={"x-api-key": "other"}).status_code == 404
    assert client.post(path).json() == {"reembedded": 1, "remaining": 0}
    with database() as session:
        chunk = session.scalar(select(Chunk))
        assert (chunk.embedding_model, chunk.embedding_dimensions) == ("local-hash", 64)
        chunk.embedding_model = "openai:old"
        session.commit()
    assert await reembed(database, redis, project="test-two") == 0
    assert await reembed(database, redis) == 1
    assert await reembed(database, redis) == 0
    assert await reembed(database, redis, force=True) == 1
    assert await reembed(database, redis) == 0


async def test_reembed_continues_after_one_project_exceeds_quota(
        database, rag, monkeypatch, redis):
    from fastapi import HTTPException

    from si.db import Collection
    from si.reembed import ReembedQuotaError, reembed

    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    await rag.ingest("test-one", "documents", "one.txt", b"first project")
    with database() as session:
        session.add(Collection(id="second-project-docs", project_id="test-two", name="Second"))
        session.commit()
        await RAGService(session, Embeddings()).ingest(
            "test-two", "second-project-docs", "two.txt", b"second project")
    with database() as session:
        for chunk in session.scalars(select(Chunk)):
            chunk.embedding_model = "old-model"
        session.commit()

    async def embed(self, texts):
        if self.project_id == "test-one":
            raise HTTPException(429, "Monthly token budget exceeded")
        return [[1.0, *([0.0] * 63)] for _ in texts]

    monkeypatch.setattr("si.agents.runtime.ProjectGateway.embed", embed)
    with pytest.raises(ReembedQuotaError) as error:
        await reembed(database, redis)
    assert error.value.failures == {"test-one": "Monthly token budget exceeded"}
    assert error.value.embedded_chunks == 1
    with database() as session:
        chunks = {chunk.project_id: chunk for chunk in session.scalars(select(Chunk))}
        assert chunks["test-one"].embedding_model == "old-model"
        assert chunks["test-two"].embedding_model == "local-hash"


async def test_interrupted_forced_reembed_resumes_every_collection(database, redis, monkeypatch):
    from si.reembed import reembed

    with database() as session:
        for project_id, collection_id in (
                ("test-one", "first"), ("test-one", "second"), ("test-two", "other")):
            session.add(Collection(id=collection_id, project_id=project_id, name=collection_id))
            session.flush()
            session.add(Chunk(
                project_id=project_id, collection_id=collection_id, text=collection_id,
                embedding=[0.0] * 64, embedding_dimensions=64, embedding_model="local-hash",
            ))
        session.commit()

    def markers():
        with database() as session:
            return dict(session.execute(select(Chunk.collection_id, Chunk.embedding_model)).all())

    async def fail(self, texts):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr("si.agents.runtime.ProjectGateway.embed", fail)
        with pytest.raises(RuntimeError, match="interrupted"):
            await reembed(database, redis, project="test-one", force=True)
    assert markers() == {"first": "rag:force-rebuild", "second": "rag:force-rebuild",
                         "other": "local-hash"}
    assert await reembed(database, redis, project="test-one") == 2
    assert markers() == dict.fromkeys(("first", "second", "other"), "local-hash")


async def test_forced_reembed_over_256_chunks_resumes_through_normal_stale_batches(
        database, rag, redis):
    from si.reembed import reembed

    with database() as session:
        for index in range(300):
            session.add(Chunk(
                project_id="test-one",
                collection_id="documents",
                text=f"chunk {index}",
                embedding=[0.0] * 64,
                embedding_dimensions=64,
                embedding_model="local-hash",
            ))
        session.commit()

    assert await reembed(database, redis, force=True) == 300
    with database() as session:
        stale = session.scalar(select(func.count()).select_from(Chunk).where(stale_condition()))
        assert stale == 0


async def test_reembed_command_releases_noop_read_before_next_collection(monkeypatch):
    from si.reembed import reembed

    calls = []

    class Session:
        reading = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, statement):
            self.reading = True
            return SimpleNamespace(all=lambda: [
                ("test-one", "first", "First"), ("test-one", "second", "Second"),
            ])

        def commit(self):
            self.reading = False

    session = Session()

    class NoopService:
        def __init__(self, supplied_session, gateway):
            assert supplied_session is session

        async def reembed(self, project_id, collection_id):
            assert not session.reading
            calls.append(collection_id)
            session.reading = True
            return 0

    monkeypatch.setattr("si.reembed.RAGService", NoopService)
    assert await reembed(lambda: session) == 0
    assert calls == ["first", "second"]
    assert not session.reading


async def test_concurrent_sqlite_reembedding_serializes_gateway_commits(database):
    with database() as session:
        session.add(Collection(id="reembed-lock", project_id="test-one", name="Documents"))
        session.flush()
        session.add(
            Chunk(
                project_id="test-one",
                collection_id="reembed-lock",
                text="stored text",
                embedding=[0.0] * 64,
                embedding_dimensions=64,
                embedding_model="openai:previous",
            )
        )
        session.commit()

    calls = []
    first_gateway_commit = asyncio.Event()
    release_first_gateway = asyncio.Event()

    class CommittingGateway:
        def __init__(self, session):
            self.session = session

        async def embed(self, texts):
            calls.append(texts)
            self.session.commit()
            if len(calls) == 1:
                first_gateway_commit.set()
                await release_first_gateway.wait()
            return [[1.0] + [0.0] * 63 for _ in texts]

    async def reembed():
        with database() as session:
            return await RAGService(session, CommittingGateway(session)).reembed(
                "test-one", "reembed-lock"
            )

    first = asyncio.create_task(reembed())
    await first_gateway_commit.wait()
    second = asyncio.create_task(reembed())
    await asyncio.sleep(0.02)
    calls_while_first_is_paused = len(calls)
    release_first_gateway.set()

    assert await asyncio.gather(first, second) == [1, 0]
    assert calls_while_first_is_paused == 1


async def test_in_memory_sqlite_lock_coordinates_threads_and_releases_on_cancellation(monkeypatch):
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
    )
    session = SimpleNamespace(get_bind=lambda: engine)
    held = asyncio.Event()
    main_thread = threading.get_ident()
    original_sleep = asyncio.sleep

    async def cancel_contended_wait(delay):
        if threading.get_ident() != main_thread:
            raise asyncio.CancelledError
        await original_sleep(delay)

    monkeypatch.setattr("si.rag.asyncio.sleep", cancel_contended_wait)

    async def hold():
        async with _reembed_lock(session, "project", "collection"):
            held.set()
            await asyncio.Event().wait()

    async def compete(cancel_in_body=False):
        try:
            async with _reembed_lock(session, "project", "collection"):
                if cancel_in_body:
                    raise asyncio.CancelledError
                return "acquired"
        except asyncio.CancelledError:
            return "cancelled"

    holder = asyncio.create_task(hold())
    try:
        await held.wait()
        # A contended acquisition cancels deterministically at its first async wait.
        assert await asyncio.to_thread(lambda: asyncio.run(compete())) == "cancelled"
        # Cancelling a waiter must not release the other thread's lock.
        assert await asyncio.to_thread(lambda: asyncio.run(compete())) == "cancelled"
        holder.cancel()
        with pytest.raises(asyncio.CancelledError):
            await holder
        assert await asyncio.to_thread(lambda: asyncio.run(compete())) == "acquired"
        assert await asyncio.to_thread(lambda: asyncio.run(compete(True))) == "cancelled"
        assert await asyncio.to_thread(lambda: asyncio.run(compete())) == "acquired"
    finally:
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        engine.dispose()


async def test_file_backed_sqlite_concurrent_reembedding_serializes_gateway_commits(tmp_path):
    database_path = tmp_path / "reembed-lock.sqlite"
    engine_one = create_engine(f"sqlite:///{database_path}", connect_args={"check_same_thread": False})
    engine_two = create_engine(f"sqlite:///{database_path}", connect_args={"check_same_thread": False})
    sessions_one = sessionmaker(engine_one, expire_on_commit=False)
    sessions_two = sessionmaker(engine_two, expire_on_commit=False)
    lock_path = _sqlite_reembed_lock_path(engine_one, "test-one", "reembed-file")
    invalid_lock_path = _sqlite_reembed_lock_path(engine_one, "test-one", "missing")
    calls = []
    first_gateway_commit = asyncio.Event()
    release_first_gateway = asyncio.Event()
    tasks = []

    class CommittingGateway:
        def __init__(self, session):
            self.session = session

        async def embed(self, texts):
            calls.append(texts)
            self.session.commit()
            if len(calls) == 1:
                first_gateway_commit.set()
                await release_first_gateway.wait()
            return [[1.0] + [0.0] * 63 for _ in texts]

    async def reembed(factory):
        with factory() as session:
            return await RAGService(session, CommittingGateway(session)).reembed(
                "test-one", "reembed-file"
            )

    try:
        Base.metadata.create_all(engine_one)
        with sessions_one() as session:
            session.add(Project(id="test-one", name="One"))
            session.add(Collection(id="reembed-file", project_id="test-one", name="Documents"))
            session.flush()
            session.add(
                Chunk(
                    project_id="test-one",
                    collection_id="reembed-file",
                    text="stored text",
                    embedding=[0.0] * 64,
                    embedding_dimensions=64,
                    embedding_model="openai:previous",
                )
            )
            session.commit()

        from fastapi import HTTPException

        from si.main import reembed_collection

        with sessions_one() as session:
            with pytest.raises(HTTPException) as missing:
                await reembed_collection(
                    "missing", session, SimpleNamespace(project_id="test-one"), None,
                )
            assert missing.value.status_code == 404
        assert invalid_lock_path is not None and not invalid_lock_path.exists()

        tasks.append(asyncio.create_task(reembed(sessions_one)))
        await asyncio.wait_for(first_gateway_commit.wait(), timeout=5)
        tasks.append(asyncio.create_task(reembed(sessions_two)))
        await asyncio.sleep(0.05)
        calls_while_first_is_paused = len(calls)
        release_first_gateway.set()

        assert await asyncio.gather(*tasks) == [1, 0]
        assert calls_while_first_is_paused == 1
    finally:
        release_first_gateway.set()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        engine_two.dispose()
        engine_one.dispose()
        database_path.unlink(missing_ok=True)
        if lock_path is not None:
            lock_path.unlink(missing_ok=True)
        if invalid_lock_path is not None:
            invalid_lock_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_postgres_reembed_lock_pool_wait_retries_without_retaining_connection(monkeypatch):
    engines = {}
    monkeypatch.setattr("si.rag._POSTGRES_REEMBED_LOCK_ENGINES", engines)
    connect_calls = 0
    engine_kwargs = []

    class Result:
        def scalar_one(self):
            return True

    class Connection:
        def execute(self, statement, params=None):
            return Result()

        def rollback(self):
            pass

        def close(self):
            pass

    connection = Connection()

    class LockEngine:
        def connect(self):
            nonlocal connect_calls
            connect_calls += 1
            if connect_calls == 1:
                raise SQLAlchemyPoolTimeout("bounded lock pool is busy")
            return connection

    lock_engine = LockEngine()

    class Bind:
        dialect = SimpleNamespace(name="postgresql")
        url = "postgresql+psycopg://localhost/db"

    bind = Bind()

    def create_engine(*args, **kwargs):
        engine_kwargs.append(kwargs)
        return lock_engine

    monkeypatch.setattr("si.rag.create_engine", create_engine)
    sleeps = []

    async def sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("si.rag.asyncio.sleep", sleep)
    session = SimpleNamespace(get_bind=lambda: bind)

    async with _reembed_lock(session, "project", "collection"):
        pass
    async with _reembed_lock(session, "project", "another-collection"):
        pass

    assert connect_calls == 3
    assert sleeps == [0.05]
    assert engine_kwargs == [{
        "pool_size": 1,
        "max_overflow": 0,
        "pool_timeout": 0,
        "pool_pre_ping": True,
    }]
    assert len(engines) == 1


@pytest.mark.asyncio
async def test_postgres_reembed_lock_pool_wait_is_cancellable(monkeypatch):
    monkeypatch.setattr("si.rag._POSTGRES_REEMBED_LOCK_ENGINES", {})

    class LockEngine:
        def connect(self):
            raise SQLAlchemyPoolTimeout("bounded lock pool is busy")

    class Bind:
        dialect = SimpleNamespace(name="postgresql")
        url = "postgresql+psycopg://localhost/db"

    bind = Bind()
    monkeypatch.setattr("si.rag.create_engine", lambda *args, **kwargs: LockEngine())

    async def cancelled_sleep(delay):
        raise asyncio.CancelledError

    monkeypatch.setattr("si.rag.asyncio.sleep", cancelled_sleep)
    session = SimpleNamespace(get_bind=lambda: bind)

    with pytest.raises(asyncio.CancelledError):
        async with _reembed_lock(session, "project", "collection"):
            raise AssertionError("pool wait should not acquire or enter the lock body")


@pytest.mark.asyncio
async def test_postgres_reembed_lock_survives_gateway_commit(monkeypatch):
    monkeypatch.setattr("si.rag._POSTGRES_REEMBED_LOCK_ENGINES", {})
    statements = []
    connection_events = []
    engine_kwargs = []

    class Result:
        def scalar_one(self):
            return True

    class Connection:
        def execute(self, statement, params=None):
            statements.append(str(statement))
            return Result()

        def commit(self):
            connection_events.append("lock-commit")

        def rollback(self):
            connection_events.append("lock-rollback")

        def close(self):
            connection_events.append("close")

        def invalidate(self):
            connection_events.append("invalidate")

    connection = Connection()

    class LockEngine:
        def connect(self):
            return connection

        def dispose(self):
            connection_events.append("engine-dispose")

    lock_engine = LockEngine()

    class Bind:
        dialect = SimpleNamespace(name="postgresql")
        url = "postgresql+psycopg://localhost/db"

    class Session:
        def get_bind(self):
            return bind

        def commit(self):
            connection_events.append("gateway-commit")

    bind = Bind()
    def create_engine(*args, **kwargs):
        engine_kwargs.append(kwargs)
        return lock_engine

    monkeypatch.setattr("si.rag.create_engine", create_engine)
    async with _reembed_lock(Session(), "project", "collection"):
        Session().commit()

    assert any("pg_try_advisory_xact_lock" in statement for statement in statements)
    assert "pg_advisory_lock(" not in " ".join(statements)
    assert engine_kwargs == [{
        "pool_size": 1,
        "max_overflow": 0,
        "pool_timeout": 0,
        "pool_pre_ping": True,
    }]
    assert connection_events.index("gateway-commit") < connection_events.index("lock-rollback")
    assert connection_events.index("lock-rollback") < connection_events.index("close")


@pytest.mark.asyncio
async def test_postgres_reembed_lock_cleanup_error_invalidate_and_close(monkeypatch):
    monkeypatch.setattr("si.rag._POSTGRES_REEMBED_LOCK_ENGINES", {})
    events = []

    class Result:
        def scalar_one(self):
            return True

    class Connection:
        def execute(self, statement, params=None):
            return Result()

        def rollback(self):
            raise RuntimeError("rollback failed")

        def invalidate(self):
            events.append("invalidate")

        def close(self):
            events.append("close")

    class LockEngine:
        def connect(self):
            return Connection()

    class Bind:
        dialect = SimpleNamespace(name="postgresql")
        url = "postgresql+psycopg://localhost/db"

    bind = Bind()
    monkeypatch.setattr("si.rag.create_engine", lambda *args, **kwargs: LockEngine())
    session = SimpleNamespace(get_bind=lambda: bind)

    with pytest.raises(RuntimeError, match="rollback failed"):
        async with _reembed_lock(session, "project", "collection"):
            pass

    assert events == ["invalidate", "close"]


@pytest.mark.asyncio
async def test_postgres_reembed_lock_is_released_on_cancellation(monkeypatch):
    monkeypatch.setattr("si.rag._POSTGRES_REEMBED_LOCK_ENGINES", {})
    statements = []
    connection_events = []

    class Result:
        def scalar_one(self):
            return True

    class Connection:
        def execute(self, statement, params=None):
            statements.append(str(statement))
            return Result()

        def commit(self):
            pass

        def rollback(self):
            connection_events.append("lock-rollback")

        def close(self):
            connection_events.append("close")

        def invalidate(self):
            connection_events.append("invalidate")

    connection = Connection()

    class LockEngine:
        def connect(self):
            return connection

        def dispose(self):
            connection_events.append("engine-dispose")

    lock_engine = LockEngine()

    class Bind:
        dialect = SimpleNamespace(name="postgresql")
        url = "postgresql+psycopg://localhost/db"

    class Session:
        def get_bind(self):
            return bind

    bind = Bind()
    monkeypatch.setattr("si.rag.create_engine", lambda *args, **kwargs: lock_engine)
    with pytest.raises(asyncio.CancelledError):
        async with _reembed_lock(Session(), "project", "collection"):
            raise asyncio.CancelledError

    assert any("pg_try_advisory_xact_lock" in statement for statement in statements)
    assert connection_events == ["lock-rollback", "close"]


@pytest.mark.asyncio
async def test_windows_sqlite_file_lock_releases_after_cancellation(monkeypatch):
    attempts = []
    lock_modes = SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2)

    def locking(descriptor, mode, size):
        attempts.append(mode)
        if mode == lock_modes.LK_NBLCK and attempts.count(mode) == 1:
            raise OSError(errno.EACCES, "region already locked")

    lock_modes.locking = locking
    monkeypatch.setitem(sys.modules, "msvcrt", lock_modes)
    monkeypatch.setattr("si.rag.os.lseek", lambda *args: 0)

    with pytest.raises(asyncio.CancelledError):
        async with _sqlite_file_reembed_lock(12, platform="nt"):
            raise asyncio.CancelledError

    assert attempts == [lock_modes.LK_NBLCK, lock_modes.LK_NBLCK, lock_modes.LK_UNLCK]
