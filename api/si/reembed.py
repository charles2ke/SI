"""Re-embed stored chunks after changing EMBEDDING_MODEL or EMBEDDING_DIMENSIONS.

``python -m si.reembed`` processes every project; ``--project ID`` limits it to one. It uses
the stored text, so documents need not be uploaded again, and can be stopped and rerun. Rate
limits and budgets of each project apply; rerun it when a project reaches one.
Use ``--force`` to rebuild every chunk explicitly; after invalidation commits, resume an
interrupted rebuild without ``--force``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select, update

from .db import Chunk, Collection, SessionLocal
from .rag import RAGService, stale_condition


class ReembedQuotaError(RuntimeError):
    def __init__(self, failures: dict[str, str], embedded_chunks: int):
        self.failures = failures
        self.embedded_chunks = embedded_chunks
        super().__init__("Quota limits prevented re-embedding for " + ", ".join(failures))


async def reembed(session_factory: Callable[[], Any], redis: Any = None,
                  project: str | None = None, *, force: bool = False) -> int:
    from .agents.runtime import ProjectGateway

    total = 0
    with session_factory() as session:
        if force:
            invalidation = update(Chunk)
            if project:
                invalidation = invalidation.where(Chunk.project_id == project)
            # Persist the entire rebuild scope before embedding, so a normal rerun can
            # recover untouched collections as well as a partially completed one.
            session.execute(invalidation.values(embedding_model="rag:force-rebuild"))
            session.commit()
        statement = select(Collection.project_id, Collection.id, Collection.name).where(
            Collection.id.in_(select(Chunk.collection_id).where(stale_condition())))
        if project:
            statement = statement.where(Collection.project_id == project)
        collections = session.execute(statement).all()
        session.commit()
        failures: dict[str, str] = {}
        for project_id, collection_id, name in collections:
            if project_id in failures:
                continue
            service = RAGService(session, ProjectGateway(session, project_id, redis))
            count = 0
            try:
                while done := await service.reembed(project_id, collection_id):
                    count += done
            except HTTPException as exc:
                if exc.status_code != 429:
                    raise
                session.rollback()
                failures[project_id] = str(exc.detail)
                total += count
                continue
            session.commit()
            total += count
            print(json.dumps({"project_id": project_id, "collection": name, "chunks": count}))
        if failures:
            raise ReembedQuotaError(failures, total)
    return total


if __name__ == "__main__":
    from .quotas import get_redis

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", help="only this project ID")
    parser.add_argument("--force", action="store_true",
                        help="rebuild every chunk, even chunks not detected as stale")
    args = parser.parse_args()
    try:
        asyncio.run(reembed(SessionLocal, get_redis(), args.project, force=args.force))
    except ReembedQuotaError as exc:
        for project_id, detail in exc.failures.items():
            print(json.dumps({"project_id": project_id, "error": detail}), file=sys.stderr)
        raise SystemExit(1) from exc
