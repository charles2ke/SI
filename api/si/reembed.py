"""Re-embed stored chunks after changing EMBEDDING_MODEL or EMBEDDING_DIMENSIONS.

``python -m si.reembed`` processes every project; ``--project ID`` limits it to one. It uses
the stored text, so documents need not be uploaded again, and can be stopped and rerun. Rate
limits and budgets of each project apply; rerun it when a project reaches one.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Callable
from typing import Any

from sqlalchemy import select

from .db import Chunk, Collection, SessionLocal
from .rag import RAGService, stale_condition


async def reembed(session_factory: Callable[[], Any], redis: Any = None,
                  project: str | None = None) -> int:
    from .agents.runtime import ProjectGateway

    total = 0
    with session_factory() as session:
        statement = select(Collection.project_id, Collection.id, Collection.name).where(
            Collection.id.in_(select(Chunk.collection_id).where(stale_condition())))
        if project:
            statement = statement.where(Collection.project_id == project)
        collections = session.execute(statement).all()
        session.commit()
        for project_id, collection_id, name in collections:
            service = RAGService(session, ProjectGateway(session, project_id, redis))
            count = 0
            while done := await service.reembed(project_id, collection_id):
                count += done
            session.commit()
            total += count
            print(json.dumps({"project_id": project_id, "collection": name, "chunks": count}))
    return total


if __name__ == "__main__":
    from .quotas import get_redis

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", help="only this project ID")
    asyncio.run(reembed(SessionLocal, get_redis(), parser.parse_args().project))
