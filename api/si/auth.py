import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Any, cast

from fastapi import Depends, HTTPException, Request
from sqlalchemy import or_, select, update
from sqlalchemy.engine import Connection, CursorResult, Engine
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from si.config import DEMO_KEY, settings
from si.db import APIKey, Audit, Project, SessionLocal, as_utc, get_session, hold_startup_lock, now
from si.quotas import check_request_rate, get_redis

# Coarse enough that steady traffic does not turn every read into a write.
LAST_USED_RESOLUTION = timedelta(minutes=5)


@dataclass(frozen=True)
class RequestTrace:
    """What the request middleware needs to record a span once the response is sent."""

    bind: Engine | Connection
    project_id: str
    key_id: str


def hash_key(raw: str) -> str:
    return hmac.digest(settings.key_hash_secret.encode(), raw.encode(), "sha256").hex()


def bootstrap() -> None:
    with SessionLocal() as session:
        hold_startup_lock(session)
        if session.scalar(select(APIKey).where(APIKey.key_hash == hash_key(settings.bootstrap_key))):
            return
        project = session.get(Project, "default")
        if project is None:
            project = Project(id="default", name="Default")
            session.add(project)
            session.flush()
        session.add(APIKey(project_id=project.id, name="Bootstrap", role="admin",
                           key_hash=hash_key(settings.bootstrap_key)))
        session.commit()
    if settings.bootstrap_key == DEMO_KEY:
        logging.getLogger("si").warning(
            '{"event":"demo_bootstrap_credential","message":"Set SI_BOOTSTRAP_KEY before deployment"}')


async def require_key(
    request: Request,
    session: Annotated[Session, Depends(get_session)],
    redis: Annotated[Any, Depends(get_redis)],
) -> APIKey:
    header = request.headers.get("authorization", "")
    raw = header[7:] if header.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
    key = await run_in_threadpool(authenticate, session, raw) if raw else None
    if key is None:
        raise HTTPException(401, "Invalid API key", headers={"WWW-Authenticate": "Bearer"})
    await check_request_rate(redis, key.project_id)
    if request.method not in {"GET", "HEAD", "OPTIONS"} and key.role == "viewer":
        raise HTTPException(403, "Viewer keys are read-only")
    request.state.si_trace = RequestTrace(session.get_bind(), key.project_id, key.id)
    return key


def authenticate(session: Session, raw: str) -> APIKey | None:
    key = session.scalar(select(APIKey).where(
        APIKey.key_hash == hash_key(raw), APIKey.revoked.is_(False)))
    if key is None:
        return None
    current = now()
    if key.expires_at is not None and as_utc(key.expires_at) <= current:
        raise HTTPException(401, "API key expired", headers={"WWW-Authenticate": "Bearer"})
    result = cast(
        CursorResult[Any],
        session.execute(
            update(APIKey)
            .where(
                APIKey.id == key.id,
                or_(
                    APIKey.last_used_at.is_(None),
                    APIKey.last_used_at <= current - LAST_USED_RESOLUTION,
                ),
            )
            .values(last_used_at=current)
            .execution_options(synchronize_session="fetch")
        )
    )
    if result.rowcount != 1:
        session.refresh(key, attribute_names=["last_used_at"])
    session.commit()
    return key


def require_admin(key: Annotated[APIKey, Depends(require_key)]) -> APIKey:
    if key.role != "admin":
        raise HTTPException(403, "Admin role required")
    return key


def issue_key() -> str:
    return "si_" + secrets.token_urlsafe(32)


def audit(session: Session, key: APIKey, action: str, resource_id: str | None = None) -> None:
    session.add(Audit(project_id=key.project_id, key_id=key.id, action=action,
                      resource_id=resource_id))
