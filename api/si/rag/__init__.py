"""Project-scoped ingestion and hybrid retrieval."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import importlib
import io
import math
import os
import threading
import time
import weakref
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from typing import cast as type_cast

from sqlalchemy import and_, cast, create_engine, func, or_, select, text, update
from sqlalchemy.engine import URL, Engine
from sqlalchemy.exc import TimeoutError as SQLAlchemyPoolTimeout

from .network import allowed_hosts, safe_fetch

MAX_DOCUMENT_BYTES = 5_000_000
MAX_DOCUMENT_CHARACTERS = 2_000_000


class _LocalReembedMutex:
    def __init__(self) -> None:
        self.lock = threading.Lock()


_IN_MEMORY_REEMBED_LOCKS: weakref.WeakValueDictionary[
    tuple[Any, str, str], _LocalReembedMutex
] = weakref.WeakValueDictionary()
_IN_MEMORY_REEMBED_LOCKS_GUARD = threading.Lock()

_POSTGRES_REEMBED_LOCK_ENGINES: dict[URL, Engine] = {}
_POSTGRES_REEMBED_LOCK_ENGINES_GUARD = threading.Lock()


def _postgres_reembed_lock_engine(bind_url: URL) -> Engine:
    """One connection per process is enough for an advisory lock; never use NullPool here."""
    with _POSTGRES_REEMBED_LOCK_ENGINES_GUARD:
        engine = _POSTGRES_REEMBED_LOCK_ENGINES.get(bind_url)
        if engine is None:
            engine = create_engine(
                bind_url,
                pool_size=1,
                max_overflow=0,
                pool_timeout=0,
                pool_pre_ping=True,
            )
            _POSTGRES_REEMBED_LOCK_ENGINES[bind_url] = engine
        return engine


def _sqlite_reembed_lock_path(bind: Any, project_id: str, collection_id: str) -> Path | None:
    database = bind.url.database
    if not database or database == ":memory:":
        return None
    if database.startswith("file:"):
        database = database.removeprefix("file:")
        if database == ":memory:" or bind.url.query.get("mode") == "memory":
            return None
        database = database.split("?", 1)[0]
    path = Path(database).expanduser().resolve()
    identity = hashlib.sha256(f"{project_id}\0{collection_id}".encode()).hexdigest()[:24]
    return path.with_name(f".{path.name}.si-reembed-{identity}.lock")


@asynccontextmanager
async def _local_reembed_lock(bind: Any, project_id: str, collection_id: str):
    with _IN_MEMORY_REEMBED_LOCKS_GUARD:
        key = (bind, project_id, collection_id)
        mutex = _IN_MEMORY_REEMBED_LOCKS.get(key)
        if mutex is None:
            mutex = _LocalReembedMutex()
            _IN_MEMORY_REEMBED_LOCKS[key] = mutex
    acquired = False
    try:
        while not acquired:
            acquired = mutex.lock.acquire(blocking=False)
            if not acquired:
                await asyncio.sleep(0.05)
        yield
    finally:
        if acquired:
            mutex.lock.release()


@asynccontextmanager
async def _sqlite_file_reembed_lock(descriptor: int, platform: str | None = None):
    platform = platform or os.name
    if platform == "posix":
        import fcntl

        def acquire() -> None:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def release() -> None:
            fcntl.flock(descriptor, fcntl.LOCK_UN)

    elif platform == "nt":
        msvcrt = type_cast(Any, importlib.import_module("msvcrt"))

        def acquire() -> None:
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)

        def release() -> None:
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)

    else:
        raise RuntimeError(f"File-backed SQLite locks are unsupported on {platform}")

    acquired = False
    try:
        while not acquired:
            try:
                acquire()
                acquired = True
            except BlockingIOError:
                await asyncio.sleep(0.05)
            except OSError as exc:
                if platform != "nt" or exc.errno != errno.EACCES:
                    raise
                await asyncio.sleep(0.05)
        yield
    finally:
        if acquired:
            release()


@asynccontextmanager
async def _reembed_lock(session: Any, project_id: str, collection_id: str):
    """Serialize a collection's re-embedding across processes and gateway commits."""
    bind = session.get_bind()
    if bind.dialect.name == "postgresql":
        # A transaction-scoped lock stays pinned to its backend through gateway commits and
        # works with transaction-pooling PgBouncer. This shared one-connection pool bounds
        # lock waiters and leaves the application's separate pool headroom for ordinary work.
        lock_engine = _postgres_reembed_lock_engine(bind.url)
        connection = None
        lock_key = int.from_bytes(
            hashlib.sha256(f"si:rag:reembed:{project_id}\0{collection_id}".encode())
            .digest()[:8],
            byteorder="big",
            signed=True,
        )
        acquired = False
        try:
            while connection is None:
                try:
                    connection = lock_engine.connect()
                except SQLAlchemyPoolTimeout:
                    await asyncio.sleep(0.05)
            while not acquired:
                acquired = bool(connection.execute(
                    text("SELECT pg_try_advisory_xact_lock(:lock_key)"),
                    {"lock_key": lock_key},
                ).scalar_one())
                if not acquired:
                    connection.commit()
                    await asyncio.sleep(0.05)
            yield
        finally:
            try:
                if connection is not None and acquired:
                    connection.rollback()
            except BaseException:
                if connection is not None:
                    connection.invalidate()
                raise
            finally:
                if connection is not None:
                    try:
                        connection.close()
                    except BaseException:
                        connection.invalidate()
                        raise
        return

    if bind.dialect.name == "sqlite":
        async with _local_reembed_lock(bind, project_id, collection_id):
            lock_path = _sqlite_reembed_lock_path(bind, project_id, collection_id)
            if lock_path is None:
                yield
                return
            descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                async with _sqlite_file_reembed_lock(descriptor):
                    yield
            finally:
                os.close(descriptor)
        return

    raise RuntimeError(f"Re-embedding locks are unsupported for {bind.dialect.name}")


def chunk_text(text: str, chunk_size: int = 1000, overlap: int = 150) -> list[str]:
    if not 1 <= chunk_size <= 20_000 or not 0 <= overlap < chunk_size:
        raise ValueError("Require 1 <= chunk_size <= 20000 and 0 <= overlap < chunk_size")
    text = text.strip()
    if not text:
        return []
    step = chunk_size - overlap
    chunks = []
    for start in range(0, len(text), step):
        chunks.append(text[start : start + chunk_size])
        if start + chunk_size >= len(text):
            break
    return chunks


def parse_document(filename: str, data: bytes) -> str:
    if len(data) > MAX_DOCUMENT_BYTES:
        raise ValueError("Document exceeds 5 MB")
    extension = Path(filename).suffix.lower()
    if extension == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise ValueError("Encrypted PDFs are unsupported")
        if len(reader.pages) > 500:
            raise ValueError("PDF exceeds 500 pages")
        parts = []
        characters = 0
        for page in reader.pages:
            part = page.extract_text() or ""
            characters += len(part)
            if characters > MAX_DOCUMENT_CHARACTERS:
                raise ValueError("Extracted document is too large")
            parts.append(part)
        result = "\n".join(parts)
    elif extension in {".txt", ".md", ".markdown", ".html", ".htm"}:
        result = data.decode("utf-8", errors="replace")
        if extension in {".html", ".htm"}:
            from bs4 import BeautifulSoup

            soup = BeautifulSoup(result, "html.parser")
            for node in soup(["script", "style", "noscript"]):
                node.decompose()
            result = soup.get_text(" ", strip=True)
    else:
        raise ValueError("Supported formats: txt, md, html, pdf")
    if len(result) > MAX_DOCUMENT_CHARACTERS:
        raise ValueError("Extracted document is too large")
    return result


def reciprocal_rank_fusion(
    rankings: list[list[str]], limit: int = 5, k: int = 60
) -> list[tuple[str, float]]:
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, identifier in enumerate(ranking, 1):
            scores[identifier] = scores.get(identifier, 0) + 1 / (k + rank)
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:limit]


def _model_name() -> str:
    from si.models import embedding_dimensions, embedding_model

    model = embedding_model()
    if model == "local-hash":
        return model
    dimensions = embedding_dimensions()
    # Older identities truncated at 160 characters; do not adopt ambiguous legacy vectors.
    if len(model) >= 160:
        model = f"sha256:{hashlib.sha256(model.encode('utf-8')).hexdigest()}"
    return f"{model}:dimensions={dimensions or 'native'}"


def stale_condition() -> Any:
    """Matches chunks that searches by meaning skip because another model embedded them."""
    from si.db import Chunk
    from si.models import embedding_dimensions

    dimensions = embedding_dimensions()
    model = _model_name()
    stale = and_(Chunk.embedding_model.is_not(None), Chunk.embedding_model != model)
    if model != "local-hash":
        stale = or_(stale, Chunk.embedding_model.is_(None))
    if dimensions is not None:
        stale = or_(stale, Chunk.embedding_dimensions != dimensions)
    return stale


class RAGService:
    def __init__(
        self,
        session: Any,
        gateway: Any,
        reranker: Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
    ):
        self.session = session
        self.gateway = gateway
        self.reranker = reranker

    def _span(
        self, project_id: str, kind: str, name: str, started: float,
        inputs: dict[str, Any], outputs: dict[str, Any],
    ) -> None:
        from si.db import Span

        self.session.add(
            Span(
                project_id=project_id, kind=kind, name=name, inputs=inputs, outputs=outputs,
                latency_ms=(time.monotonic() - started) * 1000,
            )
        )

    async def _embed(self, project_id: str, texts: list[str]) -> list[list[float]]:
        started = time.monotonic()
        vectors = await self.gateway.embed(texts)
        if not getattr(self.gateway, "records_embedding_spans", False):
            self._span(
                project_id, "embedding", "rag_embedding", started,
                {"count": len(texts)}, {"dimensions": len(vectors[0]) if vectors else 0, "count": len(vectors)},
            )
        return vectors

    def _collections(self, project_id: str, collection_ids: list[str]) -> None:
        from si.db import Collection

        if not collection_ids:
            return
        found = set(
            self.session.scalars(
                select(Collection.id).where(
                    Collection.project_id == project_id, Collection.id.in_(collection_ids)
                )
            )
        )
        if found != set(collection_ids):
            raise ValueError("Collection not found in project")

    async def add_document(
        self, project_id: str, collection_id: str, filename: str, data: bytes,
        *, name: str | None = None, source: str = "upload",
    ) -> Any:
        """Index a document and record it; nothing is written unless every chunk embeds."""
        from si.db import Chunk, Document

        started = time.monotonic()
        self._collections(project_id, [collection_id])
        pieces = chunk_text(parse_document(filename, data))
        # Bound embedding batches, not one provider request per document.
        embedded = []
        for start in range(0, len(pieces), 64):
            batch = pieces[start : start + 64]
            vectors = await self._embed(project_id, batch)
            if len(vectors) != len(batch):
                raise ValueError("Embedding count does not match input")
            for piece, vector in zip(batch, vectors, strict=True):
                self._validate_vector(vector)
                embedded.append((piece, vector))
        if len({len(vector) for _, vector in embedded}) > 1:
            raise ValueError("Embedding lengths differ within the document")
        model = _model_name()
        document = Document(
            project_id=project_id, collection_id=collection_id, name=name or filename,
            source=source, bytes=len(data), chunks=len(embedded),
        )
        self.session.add(document)
        # Chunks reference the document row, so it must be inserted first.
        self.session.flush()
        self.session.add_all(
            Chunk(
                project_id=project_id,
                collection_id=collection_id,
                document_id=document.id,
                text=piece,
                embedding=vector,
                embedding_dimensions=len(vector),
                embedding_model=model,
            )
            for piece, vector in embedded
        )
        self._span(
            project_id, "ingestion", document.name[:200], started,
            {"collection_id": collection_id, "document_id": document.id, "bytes": len(data)},
            {"chunks": len(embedded)},
        )
        self.session.commit()
        return document

    async def ingest(
        self, project_id: str, collection_id: str, filename: str, data: bytes
    ) -> int:
        document = await self.add_document(project_id, collection_id, filename, data)
        return document.chunks

    async def import_url(self, project_id: str, collection_id: str, url: str) -> Any:
        """Fetch an allowlisted page and record it as a document named by its URL."""
        self._collections(project_id, [collection_id])
        data, content_type = await safe_fetch(
            url, allowed_hosts=allowed_hosts(), max_bytes=MAX_DOCUMENT_BYTES
        )
        filename = "document.pdf" if "application/pdf" in content_type else "document.html"
        if content_type.startswith("text/plain"):
            filename = "document.txt"
        return await self.add_document(
            project_id, collection_id, filename, data, name=url, source="url",
        )

    async def ingest_url(self, project_id: str, collection_id: str, url: str) -> int:
        document = await self.import_url(project_id, collection_id, url)
        return document.chunks

    @staticmethod
    def _validate_vector(vector: list[float]) -> None:
        from si.models import embedding_dimensions

        expected = embedding_dimensions()
        if (not vector or (expected and len(vector) != expected)
                or not all(math.isfinite(value) for value in vector)):
            raise ValueError(f"Expected a finite {expected or 'non-empty'}"
                             f"{'-dimensional' if expected else ''} embedding")

    async def reembed(self, project_id: str, collection_id: str, limit: int = 256) -> int:
        """Embed up to `limit` stale chunks again from their stored text; returns how many.

        Each batch commits on its own, so an interrupted run continues where it stopped.
        """
        from si.db import Chunk

        async with _reembed_lock(self.session, project_id, collection_id):
            self._collections(project_id, [collection_id])
            done = 0
            while done < limit:
                rows = self.session.execute(
                    select(Chunk.id, Chunk.text)
                    .where(Chunk.project_id == project_id, Chunk.collection_id == collection_id,
                           stale_condition())
                    .order_by(Chunk.id).limit(min(64, limit - done))
                ).all()
                if not rows:
                    break
                vectors = await self._embed(project_id, [row.text for row in rows])
                if len(vectors) != len(rows):
                    raise ValueError("Embedding count does not match input")
                for vector in vectors:
                    self._validate_vector(vector)
                for row, vector in zip(rows, vectors, strict=True):
                    self.session.execute(update(Chunk).where(Chunk.id == row.id).values(
                        embedding=vector, embedding_dimensions=len(vector),
                        embedding_model=_model_name()))
                self.session.commit()
                done += len(rows)
            return done

    def _document_names(self, document_ids: set[Any]) -> dict[Any, str]:
        from si.db import Document

        if not document_ids:
            return {}
        return {
            identifier: name
            for identifier, name in self.session.execute(
                select(Document.id, Document.name).where(Document.id.in_(document_ids))
            )
        }

    async def search(
        self,
        project_id: str,
        collection_ids: list[str],
        query: str,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        from si.db import Chunk

        started = time.monotonic()
        if not 1 <= limit <= 100 or not query.strip() or len(query) > 20_000:
            raise ValueError("Invalid search query or limit")
        self._collections(project_id, collection_ids)
        if not collection_ids:
            return []
        vectors = await self._embed(project_id, [query])
        if len(vectors) != 1:
            raise ValueError("Expected one query embedding")
        vector = vectors[0]
        self._validate_vector(vector)
        candidates = max(limit * 4, 20)
        # Vectors of different models are not comparable. Skipped chunks are still found by
        # keyword until they are re-embedded.
        current_model = _model_name()
        model_matches = (or_(Chunk.embedding_model == current_model, Chunk.embedding_model.is_(None))
                         if current_model == "local-hash"
                         else Chunk.embedding_model == current_model)
        comparable = and_(Chunk.embedding_dimensions == len(vector), model_matches)
        if self.session.get_bind().dialect.name == "postgresql":
            from pgvector.sqlalchemy import Vector
            # Separate indexed rankings; combine with RRF rather than adding
            # incomparable cosine and full-text rank scores.
            semantic = self.session.scalars(
                select(Chunk)
                .where(
                    Chunk.project_id == project_id,
                    Chunk.collection_id.in_(collection_ids),
                    comparable,
                )
                .order_by(cast(Chunk.embedding, Vector(len(vector))).cosine_distance(vector))
                .limit(candidates)
            ).all()

            tsquery = func.plainto_tsquery("english", query)
            document = func.to_tsvector("english", Chunk.text)
            lexical = self.session.scalars(
                select(Chunk)
                .where(
                    Chunk.project_id == project_id,
                    Chunk.collection_id.in_(collection_ids),
                    document.op("@@")(tsquery),
                )
                .order_by(func.ts_rank_cd(document, tsquery).desc())
                .limit(candidates)
            ).all()
        else:
            # SQLite's development fallback uses real cosine and term matching;
            # it does not pretend to execute PostgreSQL full-text/vector SQL.
            rows = self.session.scalars(
                select(Chunk).where(
                    Chunk.project_id == project_id,
                    Chunk.collection_id.in_(collection_ids),
                ).limit(50_001)
            ).all()
            if len(rows) > 50_000:
                raise ValueError("SQLite retrieval is limited to 50000 chunks; use PostgreSQL")
            norm = math.sqrt(sum(v * v for v in vector))

            def cosine(row: Any) -> float:
                other = math.sqrt(sum(v * v for v in row.embedding))
                return (
                    sum(a * b for a, b in zip(vector, row.embedding, strict=True)) / (norm * other)
                    if norm and other
                    else 0
                )

            terms = set(query.lower().split())

            def lexical_score(row: Any) -> int:
                return sum(row.text.lower().count(term) for term in terms)

            semantic = sorted((
                row for row in rows if row.embedding_dimensions == len(vector)
                and (row.embedding_model == _model_name()
                     or (_model_name() == "local-hash" and row.embedding_model is None))
            ), key=cosine, reverse=True)[:candidates]
            lexical = sorted(
                (row for row in rows if lexical_score(row)), key=lexical_score, reverse=True
            )[:candidates]
        by_id = {row.id: row for row in [*semantic, *lexical]}
        ranked = reciprocal_rank_fusion(
            [[row.id for row in semantic], [row.id for row in lexical]], limit=candidates
        )
        results = [
            {"id": identifier, "text": by_id[identifier].text, "score": score,
             "document_id": by_id[identifier].document_id}
            for identifier, score in ranked
        ]
        if self.reranker:
            results = self.reranker(query, results)
        results = results[:limit]
        names = self._document_names({row.get("document_id") for row in results} - {None})
        for row in results:
            row["document_name"] = names.get(row.get("document_id"))
        from si.tracing import content

        self._span(
            project_id, "retrieval", "hybrid_search", started,
            {"collection_ids": collection_ids, "limit": limit, **content({"query": query})},
            {"matches": [{"id": row["id"], "score": row["score"]} for row in results]},
        )
        self.session.commit()
        return results


async def ingest(
    session: Any, project_id: str, collection_id: str, filename: str, data: bytes,
    gateway: Any = None, redis: Any = None,
) -> dict[str, int]:
    if gateway is None:
        from si.agents.runtime import ProjectGateway

        gateway = ProjectGateway(session, project_id, redis)
    count = await RAGService(session, gateway).ingest(project_id, collection_id, filename, data)
    return {"chunks": count}


async def search(
    session: Any, project_id: str, collection_id: str, query: str, limit: int = 5,
    gateway: Any = None, redis: Any = None,
) -> list[dict[str, Any]]:
    if gateway is None:
        from si.agents.runtime import ProjectGateway

        gateway = ProjectGateway(session, project_id, redis)
    return await RAGService(session, gateway).search(project_id, [collection_id], query, limit)
