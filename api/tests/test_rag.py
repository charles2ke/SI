import asyncio
import socket
from types import SimpleNamespace

import httpx2
import pytest
from sqlalchemy import func, select
from sqlalchemy.dialects import postgresql

from si.db import Chunk, Collection, Span
from si.rag import RAGService, chunk_text, parse_document, reciprocal_rank_fusion, stale_condition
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


async def test_unknown_embedding_provenance_is_only_accepted_for_local_hash(
        rag, monkeypatch):
    await rag.ingest("test-one", "documents", "a.txt", b"Apple harvest")
    chunk = rag.session.scalar(select(Chunk))
    chunk.embedding_model = None
    rag.session.commit()
    monkeypatch.setenv("EMBEDDING_MODEL", "openai:text-embedding-3-small")
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "64")
    rag.gateway = Sized(64)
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
