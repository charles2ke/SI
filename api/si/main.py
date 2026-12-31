import asyncio
import hashlib
import json
import logging
import os
import re
import string
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlencode

import httpx2
from alembic.config import Config
from arq.connections import ArqRedis
from fastapi import Depends, FastAPI, HTTPException, Query, Request, UploadFile
from fastapi import Path as PathParam
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from redis.exceptions import RedisError
from sqlalchemy import and_, delete, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.types import Scope

from alembic import command
from si import (
    automation,
    bundle,
    events,
    members,
    otel,
    otel_ingest,
    releases,
    responses,
    sso,
    stats,
)
from si.auth import audit, bootstrap, hash_key, issue_key, require_admin, require_key
from si.browser import BrowserClient, BrowserError, BrowserSessionNotFound
from si.browser import parse_actions as parse_browser_actions
from si.config import settings
from si.db import (
    Agent,
    AgentLabel,
    AgentRelease,
    AlertRule,
    AnnotationItem,
    AnnotationQueue,
    APIKey,
    Audit,
    AutomationMatch,
    AutomationRule,
    Chunk,
    Collection,
    Dataset,
    DatasetVersion,
    Document,
    EvalRun,
    Experiment,
    ExperimentExposure,
    Feedback,
    Membership,
    Memory,
    OnlineEvalClaim,
    OnlineEvalRule,
    Project,
    PromptLabel,
    PromptVersion,
    Run,
    Span,
    User,
    Webhook,
    WebhookDelivery,
    engine,
    get_session,
    new_id,
    now,
)
from si.middleware import BodyLimitMiddleware, ErrorEnvelopeMiddleware, RequestContextMiddleware
from si.quotas import get_redis, reserve
from si.quotas import usage as quota_usage
from si.schemas import (
    AgentCreate,
    AgentPatch,
    AgentReleaseCreate,
    AlertCreate,
    AlertPatch,
    AnnotationEnqueue,
    AnnotationQueueCreate,
    AnnotationSubmit,
    Approval,
    AutomationCreate,
    AutomationPatch,
    BrowserActions,
    BrowserSessionCreate,
    CollectionCreate,
    CollectionUpdate,
    DatasetAppend,
    DatasetCreate,
    DatasetPatch,
    EvalCreate,
    ExperimentCreate,
    ExperimentPatch,
    ExperimentRender,
    ExposureOutcome,
    FeedbackCreate,
    KeyCreate,
    MemberCreate,
    MemberPatch,
    MemoryCreate,
    OnlineEvalCreate,
    OnlineEvalPatch,
    PairwiseCreate,
    PromptCreate,
    PromptLabelSet,
    Render,
    RunCreate,
    RunResume,
    RunStatus,
    Search,
    UrlIngest,
    WebhookCreate,
    WebhookPatch,
)
from si.tracing import content as trace_content
from si.tracing import record_span

logging.basicConfig(level=logging.INFO, format="%(message)s")


@lru_cache(maxsize=1)
def run_queue() -> ArqRedis:
    # Shared and lazily connected, so enqueueing reuses pooled connections.
    return ArqRedis.from_url(settings.redis_url, socket_connect_timeout=5, socket_timeout=10)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.validate()
    await asyncio.to_thread(command.upgrade, Config(str(Path(__file__).parents[1] / "alembic.ini")), "head")
    await asyncio.to_thread(bootstrap)
    try:
        yield
    finally:
        await get_redis().aclose()
        if run_queue.cache_info().currsize:
            await run_queue().aclose()


UPLOAD_PATH = re.compile(r"/v1/collections/[^/]+/documents/?")
# Uploads read 10 MiB plus one byte; allow multipart framing on top of that.
UPLOAD_LIMIT = 11 * 1024 * 1024


def request_body_limit(scope: Scope) -> int:
    if scope["method"] == "POST" and UPLOAD_PATH.fullmatch(scope["path"]):
        return UPLOAD_LIMIT
    return settings.max_request_bytes


DOCS = settings.enable_docs
app = FastAPI(title="SI", version="0.1.0", lifespan=lifespan, docs_url="/docs" if DOCS else None,
              redoc_url="/redoc" if DOCS else None, openapi_url="/openapi.json" if DOCS else None)
# Added innermost first: requests pass RequestContext, CORS, ErrorEnvelope, BodyLimit, GZip.
# SSE responses are never compressed, so events are not held back.
app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(BodyLimitMiddleware, limit=request_body_limit)
app.add_middleware(ErrorEnvelopeMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in
                   os.getenv("CORS_ORIGINS", "http://localhost:3000").split(",") if origin.strip()],
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key", "Last-Event-ID", "X-Request-ID"],
    # Browsers hide non-safelisted response headers unless they are exposed.
    expose_headers=["Retry-After", "X-Request-ID"],
)
app.add_middleware(RequestContextMiddleware, hsts=settings.production)
DB = Annotated[Session, Depends(get_session)]
Key = Annotated[APIKey, Depends(require_key)]
Admin = Annotated[APIKey, Depends(require_admin)]
RedisDep = Annotated[Any, Depends(get_redis)]


def owned(session: Session, model: Any, identity: str, project_id: str):
    obj = session.get(model, identity)
    if obj is None or obj.project_id != project_id:
        raise HTTPException(404, "Resource not found")
    return obj


INTERNAL_COLUMNS = frozenset({
    "claim_id", "lease_expires_at", "followup_processed", "followup_attempted_at",
})


def serialize(obj: Any) -> dict[str, Any]:
    return {column.name: jsonable_encoder(getattr(obj, column.name))
            for column in obj.__table__.columns if column.name not in INTERNAL_COLUMNS}


def list_owned(session: Session, model: Any, project_id: str):
    return [serialize(obj) for obj in session.scalars(
        select(model).where(model.project_id == project_id)).all()]


@app.get("/health/live")
@app.get("/health")
def live():
    return {"status": "ok"}


def ping_database() -> None:
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))


@app.get("/health/ready")
async def ready(redis: RedisDep):
    try:
        async with asyncio.timeout(5):
            await run_in_threadpool(ping_database)
            await redis.ping()
    except Exception:  # noqa: BLE001 - any dependency failure means not ready
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return {"status": "ready"}


@app.get("/v1/api-keys")
def keys(session: DB, key: Admin):
    return [{k: v for k, v in item.items() if k != "key_hash"}
            for item in list_owned(session, APIKey, key.project_id)]


@app.post("/v1/api-keys", status_code=201)
def create_key(body: KeyCreate, session: DB, key: Admin):
    raw = issue_key()
    expires_at = now() + timedelta(days=body.expires_in_days) if body.expires_in_days else None
    role: str = body.role
    if body.user_id:
        member = members.lock_membership(session, key.project_id, body.user_id)
        if member is None or not member.active:
            raise HTTPException(404, "Member not found")
        role = member.role
    item = APIKey(project_id=key.project_id, key_hash=hash_key(raw), name=body.name,
                  role=role, expires_at=expires_at, user_id=body.user_id)
    session.add(item)
    session.flush()
    audit(session, key, "api_key.create", item.id)
    session.commit()
    return {"id": item.id, "name": item.name, "role": item.role,
            "expires_at": jsonable_encoder(item.expires_at), "key": raw}


@app.delete("/v1/api-keys/{key_id}", status_code=204)
def revoke_key(key_id: str, session: DB, key: Admin):
    item = owned(session, APIKey, key_id, key.project_id)
    item.revoked = True
    audit(session, key, "api_key.revoke", item.id)
    session.commit()


# Members: people with a role in this project. Their keys follow the membership.

def member_view(member: Membership, user: User) -> dict[str, Any]:
    return {**serialize(member), "email": user.email}


@app.get("/v1/members", responses=responses.returns(list[responses.Member]))
def list_members(session: DB, key: Admin):
    rows = session.execute(select(Membership, User).join(User, User.id == Membership.user_id)
                           .where(Membership.project_id == key.project_id).order_by(User.email))
    return [member_view(member, user) for member, user in rows]


@app.post("/v1/members", status_code=201, responses=responses.returns(responses.Member, 201))
def add_member(body: MemberCreate, session: DB, key: Admin):
    """Add a person, or restore a removed one. Their earlier keys stay revoked."""
    user = members.ensure_user(session, body.email)
    member = members.set_member(session, key.project_id, user, body.role)
    session.flush()
    audit(session, key, "member.add", member.id)
    session.commit()
    return member_view(member, user)


@app.patch("/v1/members/{member_id}", responses=responses.returns(responses.Member))
def update_member(member_id: str, body: MemberPatch, session: DB, key: Admin):
    member = owned(session, Membership, member_id, key.project_id)
    member = members.lock_membership(session, key.project_id, member.user_id)
    if member is None:
        raise HTTPException(404, "Resource not found")
    if not member.active:
        raise HTTPException(409, "This member was removed; add them again first")
    user = session.get_one(User, member.user_id)
    member = members.set_member(session, key.project_id, user, body.role)
    audit(session, key, "member.update", member.id)
    session.commit()
    return member_view(member, user)


@app.delete("/v1/members/{member_id}", status_code=204)
def delete_member(member_id: str, session: DB, key: Admin):
    """Remove a person and revoke every key they hold in this project."""
    member = owned(session, Membership, member_id, key.project_id)
    members.remove_member(session, member)
    audit(session, key, "member.remove", member.id)
    session.commit()


# A portable copy of the project's definitions, without keys, secrets or documents.

@app.get("/v1/project/export", responses=responses.returns(bundle.Bundle))
def export_project(session: DB, key: Admin):
    result = bundle.export_snapshot(session, key.project_id)
    audit(session, key, "project.export", key.project_id)
    session.commit()
    return result


@app.post("/v1/project/import", responses=responses.returns(responses.BundleImport))
def import_project(body: bundle.Bundle, session: DB, key: Admin,
                   on_conflict: Literal["fail", "skip"] = "fail", dry_run: bool = False):
    """Create everything in the bundle, or nothing. ``skip`` keeps existing same-named items."""
    for agent in body.agents:
        for tools in (agent.config.tools, *(release.config.tools for release in agent.releases)):
            check_tools(tools)
    # Serialize with prompt versioning and other imports.
    session.execute(select(Project).where(Project.id == key.project_id)
                    .with_for_update(key_share=True))
    try:
        result = bundle.load(session, key.project_id, body, skip=on_conflict == "skip")
    except bundle.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if dry_run:
        session.rollback()
        return {"dry_run": True, **result}
    audit(session, key, "project.import", key.project_id)
    session.commit()
    return {"dry_run": False, **result}


@app.get("/v1/me", responses=responses.returns(responses.Profile))
def me(session: DB, key: Key):
    project = session.get(Project, key.project_id)
    user = session.get(User, key.user_id) if key.user_id else None
    memberships = [member for member in members.projects(session, user.id)
                   if member.project_id == key.project_id] if user else []
    names = {row.id: row.name for row in session.execute(select(Project.id, Project.name).where(
        Project.id.in_([member.project_id for member in memberships])))}
    return {"id": key.id, "name": key.name, "role": key.role, "project_id": key.project_id,
            "project_name": project.name if project else None,
            "user": {"id": user.id, "email": user.email} if user else None,
            "projects": [{"id": member.project_id, "name": names[member.project_id],
                          "role": member.role} for member in memberships],
            "expires_at": jsonable_encoder(key.expires_at)}


@app.get("/v1/usage")
async def usage(key: Key, redis: RedisDep):
    return await quota_usage(redis, key.project_id)


@app.get("/v1/audit")
def audit_log(
    session: DB,
    key: Admin,
    action: Annotated[str | None, Query(max_length=200)] = None,
    key_id: Annotated[str | None, Query(max_length=36)] = None,
    resource_id: Annotated[str | None, Query(max_length=200)] = None,
    before: Annotated[str | None, Query(max_length=36)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    statement = (
        select(Audit, APIKey.name)
        .outerjoin(APIKey, APIKey.id == Audit.key_id)
        .where(Audit.project_id == key.project_id)
    )
    if action:
        # A prefix such as "api_key." selects a whole resource family.
        statement = statement.where(Audit.action.startswith(action, autoescape=True))
    if key_id:
        statement = statement.where(Audit.key_id == key_id)
    if resource_id:
        statement = statement.where(Audit.resource_id == resource_id)
    if before:
        cursor = owned(session, Audit, before, key.project_id)
        statement = statement.where(or_(
            Audit.created_at < cursor.created_at,
            and_(Audit.created_at == cursor.created_at, Audit.id < cursor.id),
        ))
    rows = session.execute(
        statement.order_by(Audit.created_at.desc(), Audit.id.desc()).limit(limit)
    ).all()
    return [{**serialize(item), "key_name": name} for item, name in rows]


@app.get("/v1/models")
def models(key: Key):
    from si.models import Gateway

    return {"object": "list", "data": [
        {"id": model["id"], "object": "model", "owned_by": "si"}
        for model in Gateway().list_models() if model["available"]]}


@app.post("/v1/chat/completions",
          responses=responses.returns(responses.ChatCompletion), openapi_extra=dict(responses.CHAT_REQUEST))
async def chat(request: Request, session: DB, key: Key, redis: RedisDep):
    from si.guardrails import GuardrailError, Guardrails
    from si.models import ChatRequest, Gateway
    from si.models.schemas import image_count

    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise TypeError("Expected an object")
        streaming = payload.pop("stream", False)
        if not isinstance(streaming, bool):
            raise TypeError("stream must be a boolean")
        if "max_completion_tokens" in payload:
            payload["max_tokens"] = payload.pop("max_completion_tokens")
        response_format = payload.pop("response_format", None)
        if response_format:
            if response_format.get("type") == "json_schema":
                payload["response_schema"] = response_format["json_schema"]["schema"]
            elif response_format.get("type") == "json_object":
                payload["response_schema"] = {"type": "object"}
        for tool in payload.get("tools", []):
            if tool.get("type") == "function":
                function = tool["function"]
                tool.clear()
                tool.update(name=function["name"], description=function.get("description", ""),
                            parameters=function.get("parameters", {"type": "object"}))
        for message_input in payload.get("messages", []):
            for call in message_input.get("tool_calls") or []:
                if call.get("type") == "function":
                    function = call.pop("function")
                    call.pop("type")
                    call["name"] = function["name"]
                    call["arguments"] = json.loads(function["arguments"])
            if message_input.get("content") is None:
                message_input["content"] = ""
        body = ChatRequest.model_validate(payload)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise HTTPException(422, "Invalid chat request") from exc
    if image_count(body):
        # Images are internal to computer-use runs; the public chat API stays text-only.
        raise HTTPException(422, "Chat messages do not accept images")
    gateway = Gateway()
    body = gateway.resolve_output_limit(body)
    guard = Guardrails()
    try:
        body = guard.check_request(body)
    except GuardrailError as exc:
        raise HTTPException(400, str(exc)) from exc
    maximum = body.max_tokens or 1024
    estimate = len(json.dumps(body.model_dump(mode="json")).encode()) + maximum
    reservation = await reserve(redis, key.project_id, estimate, estimate * 0.0001)
    cache_key = "si:cache:v1:" + key.project_id + ":" + hashlib.sha256(
        json.dumps(body.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()
    cache_eligible = False
    cached = None
    try:
        cache_eligible = body.temperature == 0 and not streaming and gateway.can_cache(body.model)
        if cache_eligible:
            cached = await redis.get(cache_key)
        if cached:
            result_data = json.loads(cached)
            result_data["choices"][0]["message"]["content"] = guard.post(
                result_data["choices"][0]["message"]["content"])
            await reservation.reconcile(0, 0)
            record_span(session, key.project_id, "gateway", body.model,
                        outputs={"cache_hit": True})
            audit(session, key, "chat.completions")
            session.commit()
            return result_data
        started = time.perf_counter()
        result = await gateway.chat(body)
        result.content = guard.post(result.content or "")
    except GuardrailError as exc:
        await reservation.reconcile(
            getattr(locals().get("result"), "input_tokens", 0) +
            getattr(locals().get("result"), "output_tokens", 0),
            getattr(locals().get("result"), "cost", 0))
        raise HTTPException(400, str(exc)) from exc
    except RedisError as exc:
        raise HTTPException(503, "Cache service unavailable") from exc
    except Exception as exc:
        # Retain the reservation on unknown upstream failures: usage might have accrued.
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(502, "Model request failed") from exc
    await reservation.reconcile(result.input_tokens + result.output_tokens, result.cost)
    record_span(session, key.project_id, "gateway", body.model,
                inputs=trace_content({"messages": [message.model_dump() for message in body.messages]}),
                outputs={"model": result.model, **trace_content({
                    "content": result.content,
                    "tool_calls": [call.model_dump() for call in result.tool_calls]})},
                latency_ms=(time.perf_counter() - started) * 1000,
                tokens=result.input_tokens + result.output_tokens, cost=result.cost)
    audit(session, key, "chat.completions")
    session.commit()
    message: dict[str, Any] = {"role": "assistant", "content": result.content}
    openai_calls = [{"id": call.id, "type": "function",
                     "function": {"name": call.name, "arguments": json.dumps(call.arguments)}}
                    for call in result.tool_calls]
    if openai_calls:
        message["tool_calls"] = openai_calls
    response = {"id": "chatcmpl-" + new_id(), "object": "chat.completion",
                "created": int(time.time()), "model": result.model,
                "choices": [{"index": 0, "message": message,
                             "finish_reason": "tool_calls" if result.tool_calls else "stop"}],
                "usage": {"prompt_tokens": result.input_tokens,
                          "completion_tokens": result.output_tokens,
                          "total_tokens": result.input_tokens + result.output_tokens}}
    if cache_eligible and gateway.supports_temperature(result.model):
        try:
            await redis.set(cache_key, json.dumps(response), ex=settings.cache_ttl)
        except RedisError as exc:
            raise HTTPException(503, "Cache service unavailable") from exc
    if not streaming:
        return response

    async def stream():
        # Buffer before emission so post-generation policy can never leak rejected content.
        base = {"id": response["id"], "object": "chat.completion.chunk",
                "created": response["created"], "model": result.model}
        yield "data: " + json.dumps({**base, "choices": [
            {"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}) + "\n\n"
        content = result.content or ""
        for offset in range(0, len(content), 32):
            yield "data: " + json.dumps({**base, "choices": [
                {"index": 0, "delta": {"content": content[offset:offset + 32]},
                 "finish_reason": None}]}) + "\n\n"
        if result.tool_calls:
            yield "data: " + json.dumps({**base, "choices": [
                {"index": 0, "delta": {"tool_calls": [
                    {"index": index, **call} for index, call in enumerate(openai_calls)]},
                 "finish_reason": None}]}) + "\n\n"
        yield "data: " + json.dumps({**base, "choices": [
            {"index": 0, "delta": {}, "finish_reason": "tool_calls" if result.tool_calls else "stop"}],
            "usage": response["usage"]}) + "\n\n"
        yield "data: [DONE]\n\n"
    return StreamingResponse(stream(), media_type="text/event-stream")


def counts_by_collection(session: Session, model: Any, project_id: str) -> dict[str, int]:
    return {collection_id: count for collection_id, count in session.execute(
        select(model.collection_id, func.count()).where(model.project_id == project_id)
        .group_by(model.collection_id))}


def collection_detail(session: Session, item: Collection) -> dict[str, Any]:
    def count(model: Any) -> int:
        return session.scalar(
            select(func.count()).select_from(model).where(model.collection_id == item.id)) or 0
    from si.rag import stale_condition
    stale = session.scalar(select(func.count()).select_from(Chunk).where(
        Chunk.collection_id == item.id, stale_condition())) or 0
    return {**serialize(item), "chunks": count(Chunk), "documents": count(Document),
            "stale_chunks": stale}


@app.get("/v1/collections", responses=responses.returns(list[responses.CollectionDetail]))
def collections(session: DB, key: Key):
    chunks = counts_by_collection(session, Chunk, key.project_id)
    documents = counts_by_collection(session, Document, key.project_id)
    from si.rag import stale_condition
    stale = {collection: count for collection, count in session.execute(
        select(Chunk.collection_id, func.count()).where(
            Chunk.project_id == key.project_id, stale_condition()).group_by(Chunk.collection_id))}
    return [{**item, "stale_chunks": stale.get(item["id"], 0), "chunks": chunks.get(item["id"], 0),
             "documents": documents.get(item["id"], 0)}
            for item in list_owned(session, Collection, key.project_id)]


@app.post("/v1/collections", status_code=201,
          responses=responses.returns(responses.Collection, 201))
def create_collection(body: CollectionCreate, session: DB, key: Key):
    item = Collection(project_id=key.project_id, **body.model_dump())
    session.add(item)
    session.flush()
    audit(session, key, "collection.create", item.id)
    session.commit()
    return serialize(item)


@app.get("/v1/collections/{collection_id}", responses=responses.returns(responses.CollectionDetail))
def get_collection(collection_id: str, session: DB, key: Key):
    return collection_detail(session, owned(session, Collection, collection_id, key.project_id))


@app.patch("/v1/collections/{collection_id}",
           responses=responses.returns(responses.CollectionDetail))
def update_collection(collection_id: str, body: CollectionUpdate, session: DB, key: Key):
    item = owned(session, Collection, collection_id, key.project_id)
    item.name = body.name
    audit(session, key, "collection.update", item.id)
    session.commit()
    return collection_detail(session, item)


@app.delete("/v1/collections/{collection_id}", status_code=204)
def delete_collection(collection_id: str, session: DB, key: Key):
    from si.agents import ACTIVE_RUN_STATUSES

    item = session.scalar(select(Collection).where(
        Collection.id == collection_id, Collection.project_id == key.project_id
    ).with_for_update())
    if item is None:
        raise HTTPException(404, "Resource not found")
    users = sorted(agent.name for agent in session.scalars(
        select(Agent).where(Agent.project_id == key.project_id))
        if item.id in (agent.collection_ids or []))
    if users:
        raise HTTPException(409, "Collection is used by agents: " + ", ".join(users[:10]))
    if labelled := releases.labelled_users(session, key.project_id, item.id):
        raise HTTPException(
            409, "Collection is used by labelled agent releases: " + ", ".join(labelled[:10]))
    pinned = session.execute(
        select(Agent.name, AgentRelease.config)
        .join(AgentRelease, AgentRelease.agent_id == Agent.id)
        .join(Run, (Run.agent_id == AgentRelease.agent_id)
              & (Run.release_version == AgentRelease.version))
        .where(Agent.project_id == key.project_id, Run.status.in_(ACTIVE_RUN_STATUSES))
    )
    run_users = sorted({name for name, config in pinned
                        if item.id in ((config or {}).get("collection_ids") or [])})
    if run_users:
        raise HTTPException(
            409, "Collection is used by active runs of: " + ", ".join(run_users[:10]))
    # Chunks reference documents, which reference the collection.
    session.execute(delete(Chunk).where(Chunk.collection_id == item.id))
    session.execute(delete(Document).where(Document.collection_id == item.id))
    session.delete(item)
    audit(session, key, "collection.delete", item.id)
    session.commit()


@app.post("/v1/collections/{collection_id}/reembed",
          responses=responses.returns(responses.Reembedded))
async def reembed_collection(
    collection_id: str, session: DB, key: Key, redis: RedisDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 256,
):
    """Embed chunks of another model again; repeat until ``remaining`` is 0."""
    from si.agents.runtime import ProjectGateway
    from si.rag import RAGService, stale_condition
    owned(session, Collection, collection_id, key.project_id)
    # Release the validation snapshot and pooled connection before waiting on the lock.
    session.commit()
    try:
        done = await RAGService(session, ProjectGateway(session, key.project_id, redis)).reembed(
            key.project_id, collection_id, limit)
    except ValueError as exc:
        status = 404 if str(exc) == "Collection not found in project" else 422
        raise HTTPException(status, str(exc)) from exc
    remaining = session.scalar(select(func.count()).select_from(Chunk).where(
        Chunk.collection_id == collection_id, stale_condition())) or 0
    audit(session, key, "collection.reembed", collection_id)
    session.commit()
    return {"reembedded": done, "remaining": remaining}


@app.get("/v1/collections/{collection_id}/documents",
         responses=responses.returns(list[responses.Document]))
def documents(collection_id: str, session: DB, key: Key):
    item = owned(session, Collection, collection_id, key.project_id)
    return [serialize(document) for document in session.scalars(
        select(Document).where(Document.collection_id == item.id)
        .order_by(Document.created_at.desc(), Document.id.desc()))]


@app.post("/v1/collections/{collection_id}/documents",
          responses=responses.returns(responses.Ingested))
async def ingest_document(collection_id: str, file: UploadFile, session: DB, key: Key, redis: RedisDep):
    from si.agents.runtime import ProjectGateway
    from si.rag import RAGService
    owned(session, Collection, collection_id, key.project_id)
    content = await file.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(413, "Document exceeds 10 MiB")
    try:
        document = await RAGService(session, ProjectGateway(session, key.project_id, redis)).add_document(
            key.project_id, collection_id, file.filename or "document.txt", content)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    audit(session, key, "document.ingest", collection_id)
    session.commit()
    return {"chunks": document.chunks, "document": serialize(document)}


@app.delete("/v1/collections/{collection_id}/documents/{document_id}", status_code=204)
def delete_document(collection_id: str, document_id: str, session: DB, key: Key):
    item = owned(session, Document, document_id, key.project_id)
    if item.collection_id != collection_id:
        raise HTTPException(404, "Resource not found")
    session.execute(delete(Chunk).where(Chunk.document_id == item.id))
    session.delete(item)
    audit(session, key, "document.delete", item.id)
    session.commit()


@app.post("/v1/collections/{collection_id}/urls")
async def ingest_url(collection_id: str, body: UrlIngest, session: DB, key: Key, redis: RedisDep):
    import httpx2

    from si.agents.runtime import ProjectGateway
    from si.rag import RAGService
    owned(session, Collection, collection_id, key.project_id)
    try:
        document = await RAGService(session, ProjectGateway(session, key.project_id, redis)).import_url(
            key.project_id, collection_id, body.url)
    except (ValueError, httpx2.InvalidURL) as exc:
        raise HTTPException(422, str(exc)) from exc
    except httpx2.HTTPStatusError as exc:
        raise HTTPException(502, f"URL returned HTTP {exc.response.status_code}") from exc
    except (httpx2.HTTPError, TimeoutError) as exc:
        raise HTTPException(502, "URL could not be fetched") from exc
    audit(session, key, "document.ingest_url", collection_id)
    session.commit()
    return {"chunks": document.chunks, "url": body.url, "document": serialize(document)}


@app.post("/v1/collections/{collection_id}/search")
async def search_collection(collection_id: str, body: Search, session: DB, key: Key, redis: RedisDep):
    from si.agents.runtime import ProjectGateway
    from si.rag import search
    owned(session, Collection, collection_id, key.project_id)
    result = await search(session, key.project_id, collection_id, body.query, body.limit,
                          gateway=ProjectGateway(session, key.project_id, redis))
    audit(session, key, "collection.search", collection_id)
    session.commit()
    return result


@app.get("/v1/agents", responses=responses.returns(list[responses.Agent]))
def agents(session: DB, key: Key):
    return list_owned(session, Agent, key.project_id)


@app.get("/v1/agents/{agent_id}", responses=responses.returns(responses.Agent))
def get_agent(agent_id: str, session: DB, key: Key):
    return serialize(owned(session, Agent, agent_id, key.project_id))


@app.delete("/v1/agents/{agent_id}", status_code=204)
def delete_agent(agent_id: str, session: DB, key: Key):
    from si.agents import ACTIVE_RUN_STATUSES
    item = owned(session, Agent, agent_id, key.project_id)
    # Concurrent run inserts wait on this lock for their foreign key check, then fail.
    session.execute(select(Agent.id).where(Agent.id == item.id).with_for_update())
    session.scalars(select(Run.id).where(Run.agent_id == item.id).with_for_update()).all()
    active = session.scalar(select(func.count()).select_from(Run).where(
        Run.agent_id == item.id, Run.status.in_(ACTIVE_RUN_STATUSES)))
    if active:
        raise HTTPException(409, f"Agent has {active} active run(s); cancel them first")
    pending = session.scalar(select(func.count()).select_from(Run).where(
        Run.agent_id == item.id, Run.status.in_(("completed", "failed", "interrupted")),
        Run.followup_processed.is_(False)))
    if pending:
        raise HTTPException(409, f"Agent has {pending} run(s) with pending follow-ups")
    # Spans copy run transcripts, so they go with the runs they describe.
    session.execute(delete(Span).where(
        Span.project_id == key.project_id,
        Span.run_id.in_(select(Run.id).where(Run.agent_id == item.id))))
    session.execute(delete(Feedback).where(
        Feedback.run_id.in_(select(Run.id).where(Run.agent_id == item.id))))
    session.execute(delete(AnnotationItem).where(
        AnnotationItem.run_id.in_(select(Run.id).where(Run.agent_id == item.id))))
    session.execute(delete(OnlineEvalClaim).where(or_(
        OnlineEvalClaim.rule_id.in_(select(OnlineEvalRule.id).where(
            OnlineEvalRule.agent_id == item.id)),
        OnlineEvalClaim.run_id.in_(select(Run.id).where(Run.agent_id == item.id)))))
    session.execute(delete(OnlineEvalRule).where(OnlineEvalRule.agent_id == item.id))
    session.execute(delete(AutomationMatch).where(or_(
        AutomationMatch.rule_id.in_(select(AutomationRule.id).where(
            AutomationRule.agent_id == item.id)),
        AutomationMatch.run_id.in_(select(Run.id).where(Run.agent_id == item.id)))))
    session.execute(delete(AutomationRule).where(AutomationRule.agent_id == item.id))
    session.execute(delete(AgentLabel).where(AgentLabel.agent_id == item.id))
    session.execute(delete(AgentRelease).where(AgentRelease.agent_id == item.id))
    session.execute(delete(WebhookDelivery).where(
        WebhookDelivery.run_id.in_(select(Run.id).where(Run.agent_id == item.id)),
        WebhookDelivery.status == "delivered"))
    session.execute(delete(Run).where(Run.agent_id == item.id))
    session.delete(item)
    audit(session, key, "agent.delete", item.id)
    session.commit()


@app.get("/v1/tools")
def tools(key: Key):
    from si.agents.tools import tool_catalog
    return tool_catalog()


BrowserSessionId = Annotated[str, PathParam(pattern=r"^[A-Za-z0-9-]{1,64}$")]


async def browser_call(call: Any) -> Any:
    try:
        return await call
    except BrowserError as exc:
        raise HTTPException(exc.status, exc.detail) from exc


@app.get("/v1/browser-sessions")
async def browser_sessions(key: Key):
    client = BrowserClient()
    if not client.configured:
        return {"data": [], "configured": False}
    return {"data": await browser_call(client.sessions(key.project_id)), "configured": True}


@app.post("/v1/browser-sessions", status_code=201)
async def create_browser_session(body: BrowserSessionCreate, session: DB, key: Key):
    state = await browser_call(BrowserClient().create(key.project_id, url=body.url))
    audit(session, key, "browser_session.create", state["id"])
    session.commit()
    return state


@app.get("/v1/browser-sessions/{browser_session_id}")
async def get_browser_session(browser_session_id: BrowserSessionId, key: Key,
                              screenshot: bool = True):
    return await browser_call(
        BrowserClient().get(key.project_id, browser_session_id, screenshot=screenshot))


@app.post("/v1/browser-sessions/{browser_session_id}/actions")
async def browser_actions(browser_session_id: BrowserSessionId, body: BrowserActions, key: Key):
    """Act in the shared browser, for example to take over from an agent paused for approval."""
    try:
        actions = parse_browser_actions(body.actions)
    except ValueError as exc:
        raise HTTPException(422, "Invalid browser actions") from exc
    return await browser_call(BrowserClient().act(key.project_id, browser_session_id, actions))


@app.delete("/v1/browser-sessions/{browser_session_id}", status_code=204)
async def close_browser_session(browser_session_id: BrowserSessionId, session: DB, key: Key):
    await browser_call(BrowserClient().close(key.project_id, browser_session_id))
    audit(session, key, "browser_session.close", browser_session_id)
    session.commit()


@app.get("/v1/memory")
def memory(session_id: str, session: DB, key: Key,
           limit: Annotated[int, Query(ge=1, le=100)] = 20):
    from si.agents.memory import MemoryStore
    try:
        return [serialize(item)
                for item in MemoryStore(session).load(key.project_id, session_id, limit)]
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/v1/memory/sessions")
def memory_sessions(session: DB, key: Key, limit: Annotated[int, Query(ge=1, le=500)] = 100):
    from si.agents.memory import MemoryStore
    return MemoryStore(session).sessions(key.project_id, limit)


@app.delete("/v1/memory/{memory_id}", status_code=204)
def forget(memory_id: str, session: DB, key: Key):
    item = owned(session, Memory, memory_id, key.project_id)
    session.delete(item)
    audit(session, key, "memory.delete", item.id)
    session.commit()


@app.delete("/v1/memory")
def clear_memory(session_id: Annotated[str, Query(min_length=1, max_length=200)],
                 session: DB, key: Key, include_long_term: bool = False):
    from si.agents.memory import MemoryStore
    deleted = MemoryStore(session).clear(key.project_id, session_id, include_long_term)
    audit(session, key, "memory.clear", session_id)
    session.commit()
    return {"deleted": deleted}


@app.post("/v1/memory", status_code=201)
def remember(body: MemoryCreate, session: DB, key: Key):
    from si.agents.memory import MemoryStore
    from si.guardrails import GuardrailError, Guardrails
    try:
        guard = Guardrails()
        item = MemoryStore(session).remember(
            key.project_id, body.session_id, guard.post(guard.pre(body.content)),
            body.role, body.long_term,
        )
    except (ValueError, GuardrailError) as exc:
        raise HTTPException(422, str(exc)) from exc
    session.flush()
    audit(session, key, "memory.create", item.id)
    session.commit()
    return serialize(item)


def check_collections(session: Session, project_id: str, ids: list[str]):
    if not releases.lock_collections(session, project_id, ids):
        raise HTTPException(404, "Resource not found")


def check_tools(names: list[str]) -> None:
    from si.agents.tools import unknown_tools
    unknown = unknown_tools(names)
    if unknown:
        raise HTTPException(422, "Unknown tools: " + ", ".join(unknown))


@app.post("/v1/agents", status_code=201, responses=responses.returns(responses.Agent, 201))
def create_agent(body: AgentCreate, session: DB, key: Key):
    check_collections(session, key.project_id, body.collection_ids)
    check_tools(body.tools)
    item = Agent(project_id=key.project_id, **body.model_dump())
    session.add(item)
    session.flush()
    audit(session, key, "agent.create", item.id)
    session.commit()
    return serialize(item)


@app.patch("/v1/agents/{agent_id}", responses=responses.returns(responses.Agent))
def update_agent(agent_id: str, body: AgentPatch, session: DB, key: Key):
    item = lock_agent(session, agent_id, key.project_id)
    values = body.model_dump(exclude_unset=True)
    if any(value is None for value in values.values()):
        raise HTTPException(422, "Fields cannot be null")
    check_collections(session, key.project_id, values.get("collection_ids", []))
    check_tools(values.get("tools", []))
    for name, value in values.items():
        setattr(item, name, value)
    audit(session, key, "agent.update", item.id)
    session.commit()
    return serialize(item)


# Releases: frozen agent configurations, promoted and rolled back by moving a label.

def lock_agent(session: Session, agent_id: str, project_id: str) -> Agent:
    """Serialize version and label changes of one agent."""
    agent = session.scalar(select(Agent).where(
        Agent.id == agent_id, Agent.project_id == project_id).with_for_update())
    if agent is None:
        raise HTTPException(404, "Resource not found")
    return agent


def find_release(session: Session, agent_id: str, ref: str) -> AgentRelease:
    release = releases.resolve(session, agent_id, ref)
    if release is None:
        raise HTTPException(404, "Agent release not found")
    return release


def release_views(session: Session, agent_id: str, items: list[AgentRelease]) -> list[dict[str, Any]]:
    labels: dict[int, list[str]] = {}
    for item in session.scalars(select(AgentLabel).where(
            AgentLabel.agent_id == agent_id).order_by(AgentLabel.label)):
        labels.setdefault(item.version, []).append(item.label)
    return [{**serialize(item), "labels": labels.get(item.version, [])} for item in items]


@app.get("/v1/agents/{agent_id}/releases",
         responses=responses.returns(list[responses.AgentRelease]))
def agent_releases(agent_id: str, session: DB, key: Key):
    owned(session, Agent, agent_id, key.project_id)
    return release_views(session, agent_id, list(session.scalars(select(AgentRelease).where(
        AgentRelease.agent_id == agent_id).order_by(AgentRelease.version.desc()))))


@app.post("/v1/agents/{agent_id}/releases", status_code=201,
          responses=responses.returns(responses.AgentRelease, 201))
def create_agent_release(agent_id: str, body: AgentReleaseCreate, session: DB, key: Key):
    """Freeze the agent's current configuration as its next release."""
    agent = lock_agent(session, agent_id, key.project_id)
    version = session.scalar(select(func.max(AgentRelease.version)).where(
        AgentRelease.agent_id == agent.id)) or 0
    item = AgentRelease(project_id=key.project_id, agent_id=agent.id, version=version + 1,
                        config=releases.config(agent), notes=body.notes)
    session.add(item)
    session.flush()
    audit(session, key, "agent.release", item.id)
    session.commit()
    return {**serialize(item), "labels": []}


@app.get("/v1/agents/{agent_id}/releases/{ref}",
         responses=responses.returns(responses.AgentRelease))
def get_agent_release(agent_id: str, ref: str, session: DB, key: Key):
    owned(session, Agent, agent_id, key.project_id)
    return release_views(session, agent_id, [find_release(session, agent_id, ref)])[0]


@app.post("/v1/agents/{agent_id}/labels", responses=responses.returns(responses.AgentLabel))
def set_agent_label(agent_id: str, body: PromptLabelSet, session: DB, key: Key):
    """Point a label at a release; pointing it at an earlier one is a rollback."""
    if body.label == "latest":
        raise HTTPException(422, "\"latest\" always means the newest version")
    agent = lock_agent(session, agent_id, key.project_id)
    release = find_release(session, agent.id, str(body.version))
    # The draft may have dropped a collection or tool that this release still needs.
    check_collections(session, key.project_id, release.config["collection_ids"])
    check_tools(release.config["tools"])
    item = session.scalar(select(AgentLabel).where(
        AgentLabel.agent_id == agent.id, AgentLabel.label == body.label))
    if item is None:
        item = AgentLabel(project_id=key.project_id, agent_id=agent.id, label=body.label,
                          version=body.version)
        session.add(item)
    else:
        item.version = body.version
        item.updated_at = now()
    session.flush()
    audit(session, key, "agent.label", item.id)
    session.commit()
    return serialize(item)


@app.delete("/v1/agents/{agent_id}/labels/{label}", status_code=204)
def delete_agent_label(agent_id: str, label: str, session: DB, key: Key):
    agent = lock_agent(session, agent_id, key.project_id)
    item = session.scalar(select(AgentLabel).where(
        AgentLabel.agent_id == agent.id, AgentLabel.label == label))
    if item is None:
        raise HTTPException(404, "Resource not found")
    session.delete(item)
    audit(session, key, "agent.unlabel", item.id)
    session.commit()


async def enqueue_run(run_id: str):
    try:
        await run_queue().enqueue_job("execute_agent", run_id, _job_id=f"run:{run_id}:{new_id()}")
    except (RedisError, OSError) as exc:
        raise HTTPException(503, "Worker queue unavailable; run remains queued for recovery") from exc


@app.post("/v1/agents/{agent_id}/runs", status_code=201,
          responses=responses.returns(responses.Run, 201))
async def create_run(agent_id: str, body: RunCreate, session: DB, key: Key, redis: RedisDep):
    from si.agents import execute_run
    owned(session, Agent, agent_id, key.project_id)
    if body.browser_session_id:
        try:
            await BrowserClient().get(key.project_id, body.browser_session_id, screenshot=False)
        except BrowserSessionNotFound as exc:
            raise HTTPException(422, "Browser session not found; open one first") from exc
        except BrowserError as exc:
            raise HTTPException(exc.status, exc.detail) from exc
    # A label is resolved once, so moving it later does not change this run.
    release = None
    if body.release:
        lock_agent(session, agent_id, key.project_id)
        frozen = find_release(session, agent_id, body.release)
        check_collections(session, key.project_id, frozen.config["collection_ids"])
        release = frozen.version
    run = Run(project_id=key.project_id, agent_id=agent_id, input=body.input, release_version=release,
              session_id=body.session_id, browser_session_id=body.browser_session_id)
    session.add(run)
    try:
        session.flush()
    except IntegrityError as exc:
        # The agent was deleted concurrently.
        session.rollback()
        raise HTTPException(404, "Resource not found") from exc
    audit(session, key, "run.create", run.id)
    session.commit()
    if body.background:
        await enqueue_run(run.id)
    else:
        await execute_run(session, run.id, redis=redis)
    session.refresh(run)
    return serialize(run)


RUN_SUMMARY_COLUMNS = [column for column in Run.__table__.columns
                       if column.name not in {"messages", "events", *INTERNAL_COLUMNS}]


@app.get("/v1/runs", responses=responses.returns(list[responses.RunSummary]))
def runs(session: DB, key: Key, agent_id: str | None = None, status: RunStatus | None = None,
         session_id: str | None = None, limit: Annotated[int, Query(ge=1, le=200)] = 50):
    query = select(*RUN_SUMMARY_COLUMNS).where(Run.project_id == key.project_id)
    if agent_id:
        query = query.where(Run.agent_id == agent_id)
    if status:
        query = query.where(Run.status == status)
    if session_id:
        query = query.where(Run.session_id == session_id)
    rows = session.execute(query.order_by(Run.created_at.desc(), Run.id.desc()).limit(limit))
    return [{name: jsonable_encoder(value) for name, value in row.items()}
            for row in rows.mappings()]


@app.get("/v1/runs/{run_id}", responses=responses.returns(responses.Run))
def get_run(run_id: str, session: DB, key: Key):
    return serialize(owned(session, Run, run_id, key.project_id))


@app.post("/v1/runs/{run_id}/cancel", responses=responses.returns(responses.Run))
async def cancel(run_id: str, session: DB, key: Key):
    from si.agents import RunStateError, cancel_run, release_browser
    owned(session, Run, run_id, key.project_id)
    try:
        run = cancel_run(session, run_id)
    except RunStateError as exc:
        raise HTTPException(409, str(exc)) from exc
    audit(session, key, "run.cancel", run_id)
    session.commit()
    # A running run is only asked to stop; its executor closes the browser when it does.
    await release_browser(run)
    return serialize(run)


@app.post("/v1/runs/{run_id}/resume", responses=responses.returns(responses.Run))
async def resume(run_id: str, session: DB, key: Key, redis: RedisDep,
                 body: RunResume | None = None):
    from si.agents import RunStateError, execute_run, resume_run
    owned(session, Run, run_id, key.project_id)
    try:
        run = resume_run(session, run_id)
    except RunStateError as exc:
        raise HTTPException(409, str(exc)) from exc
    audit(session, key, "run.resume", run_id)
    session.commit()
    if body is None or body.background:
        await enqueue_run(run_id)
    else:
        await execute_run(session, run_id, redis=redis)
    session.refresh(run)
    return serialize(run)


@app.get("/v1/runs/{run_id}/events")
async def run_events(run_id: str, session: DB, key: Key, request: Request):
    owned(session, Run, run_id, key.project_id)
    session_factory = sessionmaker(bind=session.get_bind(), expire_on_commit=False)
    session.close()
    last = request.headers.get("last-event-id", "-1")
    try:
        offset = max(0, int(last) + 1)
    except ValueError as exc:
        raise HTTPException(400, "Invalid Last-Event-ID") from exc

    def poll() -> tuple[list[Any], str]:
        with session_factory() as polling_session:
            run = owned(polling_session, Run, run_id, key.project_id)
            return list(run.events[offset:]), run.status

    async def events():
        nonlocal offset
        delay = 0.25
        while not await request.is_disconnected():
            pending_events, status = await run_in_threadpool(poll)
            for index, event in enumerate(pending_events, start=offset):
                yield f"id: {index}\ndata: {json.dumps(event)}\n\n"
                offset = index + 1
            if status in {"completed", "failed", "waiting_approval", "interrupted", "cancelled"}:
                yield "data: [DONE]\n\n"
                break
            yield ": heartbeat\n\n"
            # Poll quickly while events flow and back off while a step is quiet.
            delay = 0.25 if pending_events else min(delay * 2, 1.0)
            await asyncio.sleep(delay)
    return StreamingResponse(events(), media_type="text/event-stream")


@app.post("/v1/runs/{run_id}/approve", responses=responses.returns(responses.Run))
async def approve(run_id: str, body: Approval, session: DB, key: Key, redis: RedisDep):
    from si.agents import RunStateError, approve_run
    run = owned(session, Run, run_id, key.project_id)
    if run.status != "waiting_approval":
        raise HTTPException(409, "Run is not waiting for approval")
    try:
        await approve_run(session, run_id, body.approved, redis=redis)
    except RunStateError as exc:
        raise HTTPException(409, str(exc)) from exc
    audit(session, key, "run.approve" if body.approved else "run.reject", run_id)
    session.commit()
    session.refresh(run)
    return serialize(run)


@app.post("/v1/runs/{run_id}/feedback", status_code=201,
          responses=responses.returns(responses.Feedback, 201))
def create_feedback(run_id: str, body: FeedbackCreate, session: DB, key: Key):
    run = owned(session, Run, run_id, key.project_id)
    if run.status not in {"completed", "failed", "cancelled"}:
        raise HTTPException(409, "Feedback can only be submitted for a final run")
    item = Feedback(project_id=key.project_id, run_id=run.id, key_id=key.id,
                    score=body.score, comment=body.comment)
    session.add(item)
    try:
        session.flush()
    except IntegrityError as exc:
        # The run was deleted concurrently.
        session.rollback()
        raise HTTPException(404, "Resource not found") from exc
    audit(session, key, "feedback.create", item.id)
    automation.apply(session, run, [body.score])
    session.commit()
    return serialize(item)


@app.get("/v1/runs/{run_id}/feedback", responses=responses.returns(list[responses.Feedback]))
def run_feedback(run_id: str, session: DB, key: Key):
    run = owned(session, Run, run_id, key.project_id)
    return [serialize(item) for item in session.scalars(
        select(Feedback).where(Feedback.run_id == run.id)
        .order_by(Feedback.created_at.desc(), Feedback.id.desc()))]


@app.get("/v1/feedback", responses=responses.returns(list[responses.FeedbackWithRun]))
def feedback(session: DB, key: Key, agent_id: str | None = None,
             limit: Annotated[int, Query(ge=1, le=500)] = 100):
    statement = (
        select(Feedback, Run.agent_id, Run.input)
        .join(Run, Run.id == Feedback.run_id)
        .where(Feedback.project_id == key.project_id)
    )
    if agent_id:
        statement = statement.where(Run.agent_id == agent_id)
    rows = session.execute(statement.order_by(
        Feedback.created_at.desc(), Feedback.id.desc()).limit(limit)).all()
    return [{**serialize(item), "agent_id": agent, "run_input": run_input[:500]}
            for item, agent, run_input in rows]


@app.delete("/v1/feedback/{feedback_id}", status_code=204)
def delete_feedback(feedback_id: str, session: DB, key: Key):
    item = owned(session, Feedback, feedback_id, key.project_id)
    session.delete(item)
    audit(session, key, "feedback.delete", item.id)
    session.commit()


@app.get("/v1/analytics")
def analytics(session: DB, key: Key, days: Annotated[int, Query(ge=1, le=365)] = 30):
    """Model usage, run outcomes and feedback over the last ``days`` days."""
    since = now() - timedelta(days=days)
    in_window = (Span.project_id == key.project_id, Span.created_at >= since,
                 Span.kind.in_(("gateway", "embedding")))
    by_model = [
        {"kind": kind, "model": name, "calls": calls, "tokens": int(tokens or 0),
         "cost": float(cost or 0), "avg_latency_ms": round(float(latency or 0), 1)}
        for kind, name, calls, tokens, cost, latency in session.execute(
            select(Span.kind, Span.name, func.count(), func.sum(Span.tokens), func.sum(Span.cost),
                   func.avg(Span.latency_ms))
            .where(*in_window).group_by(Span.kind, Span.name)
            .order_by(func.count().desc(), Span.name))
    ]
    # Group by UTC calendar day on both PostgreSQL and SQLite.
    created = (func.timezone("UTC", Span.created_at)
               if session.get_bind().dialect.name == "postgresql" else Span.created_at)
    day = func.date(created)
    by_day = [
        {"date": str(value), "calls": calls, "tokens": int(tokens or 0), "cost": float(cost or 0)}
        for value, calls, tokens, cost in session.execute(
            select(day, func.count(), func.sum(Span.tokens), func.sum(Span.cost))
            .where(*in_window).group_by(day).order_by(day))
    ]
    runs_by_status = {str(status): total for status, total in session.execute(
        select(Run.status, func.count()).where(
            Run.project_id == key.project_id, Run.created_at >= since).group_by(Run.status))}
    count, average, positive = session.execute(
        select(func.count(), func.avg(Feedback.score),
               func.count().filter(Feedback.score >= 0.5))
        .where(Feedback.project_id == key.project_id, Feedback.created_at >= since)).one()
    calls = sum(item["calls"] for item in by_model)
    return {
        "days": days,
        "since": jsonable_encoder(since),
        "totals": {
            "calls": calls,
            "tokens": sum(item["tokens"] for item in by_model),
            "cost": sum(item["cost"] for item in by_model),
            "avg_latency_ms": round(sum(item["avg_latency_ms"] * item["calls"]
                                        for item in by_model) / calls, 1) if calls else 0,
        },
        "by_model": by_model,
        "by_day": by_day,
        "runs": {"total": sum(runs_by_status.values()), "by_status": runs_by_status},
        "feedback": {"count": count, "positive": positive,
                     "average_score": round(float(average), 3) if average is not None else None},
    }


@app.get("/v1/traces", responses=responses.returns(list[responses.Span]))
def traces(session: DB, key: Key, run_id: str | None = None,
           kind: Annotated[str | None, Query(max_length=50)] = None,
           before: Annotated[str | None, Query(max_length=36)] = None,
           limit: Annotated[int, Query(ge=1, le=500)] = 500):
    query = select(Span).where(Span.project_id == key.project_id)
    if run_id:
        query = query.where(Span.run_id == run_id)
    if kind:
        query = query.where(Span.kind == kind)
    if before:
        cursor = owned(session, Span, before, key.project_id)
        query = query.where(or_(
            Span.created_at < cursor.created_at,
            and_(Span.created_at == cursor.created_at, Span.id < cursor.id),
        ))
    return [serialize(item) for item in session.scalars(
        query.order_by(Span.created_at.desc(), Span.id.desc()).limit(limit))]


def labelled(session: Session, project_id: str, items: list[Any],
             name: str | None = None) -> list[dict[str, Any]]:
    """Serialize prompt versions with the labels that point at each one."""
    statement = select(PromptLabel).where(PromptLabel.project_id == project_id)
    if name is not None:
        statement = statement.where(PromptLabel.name == name)
    labels: dict[tuple[str, int], list[str]] = {}
    for label in session.scalars(statement.order_by(PromptLabel.label)):
        labels.setdefault((label.name, label.version), []).append(label.label)
    return [{**serialize(item), "labels": labels.get((item.name, item.version), [])}
            for item in items]


def resolve_prompt(session: Session, project_id: str, name: str, ref: str) -> PromptVersion:
    """Find a prompt by version number, ``latest``, or a label such as ``production``."""
    statement = select(PromptVersion).where(
        PromptVersion.project_id == project_id, PromptVersion.name == name)
    # ASCII digits only ("²".isdigit() is true), and small enough for an integer column.
    if re.fullmatch(r"[0-9]{1,9}", ref):
        statement = statement.where(PromptVersion.version == int(ref))
    elif ref != "latest":
        statement = statement.where(PromptVersion.version == select(PromptLabel.version).where(
            PromptLabel.project_id == project_id, PromptLabel.name == name,
            PromptLabel.label == ref).scalar_subquery())
    item = session.scalar(statement.order_by(PromptVersion.version.desc()).limit(1))
    if item is None:
        raise HTTPException(404, "Prompt version not found")
    return item


@app.get("/v1/prompts", responses=responses.returns(list[responses.LabelledPrompt]))
def prompts(session: DB, key: Key):
    return labelled(session, key.project_id, list(session.scalars(
        select(PromptVersion).where(PromptVersion.project_id == key.project_id))))


@app.post("/v1/prompts", status_code=201, responses=responses.returns(responses.PromptVersion, 201))
def create_prompt(body: PromptCreate, session: DB, key: Key):
    # Lock the project to serialize version assignment across concurrent requests.
    from si.db import Project
    session.execute(select(Project).where(Project.id == key.project_id).with_for_update())
    version = session.scalar(select(func.max(PromptVersion.version)).where(
        PromptVersion.project_id == key.project_id, PromptVersion.name == body.name)) or 0
    item = PromptVersion(project_id=key.project_id, version=version + 1, **body.model_dump())
    session.add(item)
    session.flush()
    audit(session, key, "prompt.create", item.id)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(409, "Concurrent prompt version conflict; retry") from exc
    return serialize(item)


@app.get("/v1/prompts/{name}/versions", responses=responses.returns(list[responses.LabelledPrompt]))
def prompt_versions(name: str, session: DB, key: Key):
    return labelled(session, key.project_id, list(session.scalars(select(PromptVersion).where(
        PromptVersion.project_id == key.project_id, PromptVersion.name == name
    ).order_by(PromptVersion.version))), name)


@app.get("/v1/prompts/{name}/labels", responses=responses.returns(list[responses.PromptLabel]))
def prompt_labels(name: str, session: DB, key: Key):
    return [serialize(item) for item in session.scalars(select(PromptLabel).where(
        PromptLabel.project_id == key.project_id, PromptLabel.name == name
    ).order_by(PromptLabel.label))]


@app.post("/v1/prompts/{name}/labels", responses=responses.returns(responses.PromptLabel))
def set_prompt_label(name: str, body: PromptLabelSet, session: DB, key: Key):
    if body.label == "latest":
        raise HTTPException(422, "\"latest\" always means the newest version")
    # Lock the project to serialize label creation, as for version assignment.
    session.execute(select(Project).where(Project.id == key.project_id).with_for_update())
    resolve_prompt(session, key.project_id, name, str(body.version))
    item = session.scalar(select(PromptLabel).where(
        PromptLabel.project_id == key.project_id, PromptLabel.name == name,
        PromptLabel.label == body.label))
    if item is None:
        item = PromptLabel(project_id=key.project_id, name=name, label=body.label,
                           version=body.version)
        session.add(item)
    else:
        item.version = body.version
        item.updated_at = now()
    session.flush()
    audit(session, key, "prompt.label", item.id)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(409, "Concurrent prompt label conflict; retry") from exc
    return serialize(item)


@app.delete("/v1/prompts/{name}/labels/{label}", status_code=204)
def delete_prompt_label(name: str, label: str, session: DB, key: Key):
    item = session.scalar(select(PromptLabel).where(
        PromptLabel.project_id == key.project_id, PromptLabel.name == name,
        PromptLabel.label == label))
    if item is None:
        raise HTTPException(404, "Resource not found")
    session.delete(item)
    audit(session, key, "prompt.unlabel", item.id)
    session.commit()


def render_template(template: str, variables: dict[str, Any]) -> str:
    try:
        for _, field, _, _ in string.Formatter().parse(template):
            if field is not None and not field.isidentifier():
                raise ValueError("Only simple named placeholders are supported")
        return template.format_map(variables)
    except (KeyError, ValueError, AttributeError, IndexError) as exc:
        raise HTTPException(422, "Invalid template or missing variable") from exc


@app.post("/v1/prompts/{name}/{version}/render", responses=responses.returns(responses.Rendered))
def render_prompt(name: str, version: Annotated[str, PathParam(max_length=50)], body: Render,
                  session: DB, key: Key):
    """Render a version number, ``latest``, or a label such as ``production``."""
    item = resolve_prompt(session, key.project_id, name, version)
    rendered = render_template(item.template, body.variables)
    audit(session, key, "prompt.render", item.id)
    session.commit()
    return {"name": name, "version": item.version, "rendered": rendered}


def find_template(template: str | None, scorer: str | None) -> Any:
    from si.evals.templates import TEMPLATES
    if (template is None) == (scorer is None):
        raise HTTPException(422, "Specify exactly one scorer or template")
    if template is not None and template not in TEMPLATES:
        raise HTTPException(422, "Unknown evaluator template: " + template)
    return TEMPLATES[template] if template else None


@app.get("/v1/evaluator-templates", responses=responses.returns(list[responses.EvaluatorTemplate]))
def evaluator_templates(key: Key):
    from si.evals.templates import catalogue
    return catalogue()


@app.get("/v1/evals", responses=responses.returns(list[responses.Eval]))
def evals(session: DB, key: Key):
    return [serialize(item) for item in session.scalars(
        select(EvalRun).where(EvalRun.project_id == key.project_id)
        .order_by(EvalRun.created_at.desc().nulls_last(), EvalRun.id))]


@app.get("/v1/evals/{eval_id}", responses=responses.returns(responses.Eval))
def get_eval(eval_id: str, session: DB, key: Key):
    return serialize(owned(session, EvalRun, eval_id, key.project_id))


@app.get("/v1/evals/{eval_id}/compare/{baseline_id}",
         responses=responses.returns(responses.EvalComparison))
def compare_evals(eval_id: str, baseline_id: str, session: DB, key: Key):
    """Per-case score changes from a baseline evaluation of the same cases."""
    from si.evals.compare import regressions
    candidate = owned(session, EvalRun, eval_id, key.project_id)
    baseline = owned(session, EvalRun, baseline_id, key.project_id)
    if {candidate.status, baseline.status} != {"completed"}:
        raise HTTPException(409, "Both evaluations must be completed")
    names = ("scorer", "template", "threshold")
    if any(candidate.config.get(name) != baseline.config.get(name) for name in names):
        raise HTTPException(422, "Both evaluations must use the same scorer and threshold")
    if (candidate.config.get("scorer") == "llm_judge"
            and candidate.config.get("model") != baseline.config.get("model")):
        raise HTTPException(422, "Both llm_judge evaluations must use the same judge model")
    try:
        result = regressions(baseline.results, candidate.results)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"eval_id": candidate.id, "baseline_id": baseline.id, "score": candidate.score,
            "baseline_score": baseline.score, "delta": candidate.score - baseline.score, **result}


@app.post("/v1/evals/{eval_id}/pairwise", status_code=201,
          responses=responses.returns(responses.Eval, 201))
async def pairwise_eval(eval_id: str, body: PairwiseCreate, session: DB, key: Key, redis: RedisDep):
    """Have a model pick the better answer per case; makes two model calls per case."""
    from si.agents.runtime import ProjectGateway
    from si.evals.compare import DEFAULT_CRITERIA, pairs, pairwise
    candidate = owned(session, EvalRun, eval_id, key.project_id)
    baseline = owned(session, EvalRun, body.baseline_id, key.project_id)
    if {candidate.status, baseline.status} != {"completed"}:
        raise HTTPException(409, "Both evaluations must be completed")
    try:
        cases = pairs(baseline.results, candidate.results)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    criteria = body.criteria or DEFAULT_CRITERIA
    config = {"scorer": "pairwise", "model": body.model, "criteria": criteria,
              "candidate_id": candidate.id, "baseline_id": baseline.id, "cases": len(cases)}
    item = EvalRun(project_id=key.project_id, status="running", results=[], score=0, config=config)
    session.add(item)
    audit(session, key, "eval.pairwise", candidate.id)
    session.commit()
    gateway = ProjectGateway(session, key.project_id, redis)
    points = {"candidate": 1.0, "tie": 0.5, "baseline": 0.0}
    results: list[dict[str, Any]] = []
    for before, after in cases:
        result: dict[str, Any] = {"index": after["index"], "input": after["input"]}
        try:
            if "output" not in before or "output" not in after:
                raise ValueError("One evaluation has no answer for this case")
            winner, reasons = await pairwise(gateway, body.model, criteria, after["input"],
                                             before["output"], after["output"])
            result.update(winner=winner, reasons=reasons, score=points[winner],
                          passed=winner != "baseline")
        except Exception as exc:  # noqa: BLE001 - a failing case is recorded, not fatal
            session.rollback()
            result.update(score=0.0, passed=False, error=str(exc)[:2000])
        results.append(result)
        item.results = list(results)
        session.commit()
    judged = [result for result in results if "winner" in result]
    # Failed judgements say nothing about either answer, so they do not count as losses.
    item.score = sum(result["score"] for result in judged) / len(judged) if judged else 0
    item.config = {**config, "judged": len(judged), **{
        f"{side}_wins" if side != "tie" else "ties":
        sum(result["winner"] == side for result in judged) for side in points}}
    item.status = "completed" if judged else "failed"
    queued = events.queue_event(session, key.project_id, "eval.completed", {
        "eval_id": item.id, "score": item.score, "status": item.status, "config": item.config})
    session.commit()
    if queued:
        await events.nudge()
    return serialize(item)


@app.post("/v1/evals", status_code=201, responses=responses.returns(responses.Eval, 201))
async def create_eval(body: EvalCreate, session: DB, key: Key, redis: RedisDep):
    from si.evals import evaluate
    if bool(body.agent_id) == bool(body.prompt_name):
        raise HTTPException(422, "Specify exactly one agent_id or prompt_name")
    if (body.dataset is None) == (body.dataset_id is None):
        raise HTTPException(422, "Specify exactly one dataset or dataset_id")
    if body.prompt_label and body.prompt_version is not None:
        raise HTTPException(422, "Specify prompt_version or prompt_label, not both")
    if body.prompt_label and not body.prompt_name:
        raise HTTPException(422, "Prompt label requires prompt name")
    template = find_template(body.template, body.scorer)
    if template and template.uses_context and not body.agent_id:
        raise HTTPException(422, "This evaluator needs an agent that retrieves context")
    if body.agent_release and not body.agent_id:
        raise HTTPException(422, "Agent release requires agent_id")
    if body.agent_id:
        owned(session, Agent, body.agent_id, key.project_id)
    if body.dataset_version is not None and not body.dataset_id:
        raise HTTPException(422, "Dataset version requires dataset_id")
    options = body.model_dump(exclude={
        "dataset_id", "prompt_label", "dataset_version", "agent_release"})
    if template:
        options["scorer"] = template.scorer
    metadata: dict[str, Any] = {}
    if body.agent_id and body.agent_release:
        options["release_version"] = find_release(session, body.agent_id, body.agent_release).version
        metadata["agent_release"] = body.agent_release
    if body.dataset_id:
        saved = owned(session, Dataset, body.dataset_id, key.project_id)
        cases, version = list(saved.items), saved.version
        if body.dataset_version is not None and body.dataset_version != saved.version:
            snapshot = session.scalar(select(DatasetVersion).where(
                DatasetVersion.dataset_id == saved.id,
                DatasetVersion.version == body.dataset_version))
            if snapshot is None:
                raise HTTPException(404, "Dataset version not found")
            cases, version = list(snapshot.items), snapshot.version
        options["dataset"] = cases
        metadata.update(dataset_id=saved.id, dataset_name=saved.name, dataset_version=version)
    if body.prompt_label and body.prompt_name:
        options["prompt_version"] = resolve_prompt(
            session, key.project_id, body.prompt_name, body.prompt_label).version
        metadata["prompt_label"] = body.prompt_label
    if metadata:
        options["metadata"] = metadata
    queued = False

    def finish_evaluation(item: EvalRun) -> None:
        nonlocal queued
        audit(session, key, "eval.create")
        queued = bool(events.queue_event(session, key.project_id, "eval.completed", {
            "eval_id": item.id, "score": item.score, "status": item.status,
            "config": item.config}))

    try:
        result = await evaluate(
            session, key.project_id, options, redis=redis, on_complete=finish_evaluation)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if isinstance(result, EvalRun):
        if queued:
            await events.nudge()
        return serialize(result)
    audit(session, key, "eval.create")
    session.commit()
    return result


def dataset_summary(item: Dataset) -> dict[str, Any]:
    return {**{name: value for name, value in serialize(item).items() if name != "items"},
            "item_count": len(item.items or [])}


def snapshot(session: Session, item: Dataset) -> None:
    session.add(DatasetVersion(project_id=item.project_id, dataset_id=item.id,
                               version=item.version, items=list(item.items or [])))


@app.get("/v1/datasets", responses=responses.returns(list[responses.DatasetSummary]))
def datasets(session: DB, key: Key):
    rows = session.execute(
        select(Dataset.id, Dataset.project_id, Dataset.name, Dataset.description, Dataset.version,
               Dataset.created_at, Dataset.updated_at, func.json_array_length(Dataset.items))
        .where(Dataset.project_id == key.project_id)
        .order_by(Dataset.created_at.desc(), Dataset.id.desc())
    ).all()
    return [{"id": identity, "project_id": project_id, "name": name, "description": description,
             "version": version, "created_at": jsonable_encoder(created_at),
             "updated_at": jsonable_encoder(updated_at), "item_count": item_count}
            for identity, project_id, name, description, version, created_at, updated_at, item_count in rows]


@app.post("/v1/datasets", status_code=201, responses=responses.returns(responses.Dataset, 201))
def create_dataset(body: DatasetCreate, session: DB, key: Key):
    item = Dataset(project_id=key.project_id, name=body.name, description=body.description,
                   items=[case.model_dump() for case in body.items], version=1)
    session.add(item)
    session.flush()
    snapshot(session, item)
    audit(session, key, "dataset.create", item.id)
    session.commit()
    return serialize(item)


@app.get("/v1/datasets/{dataset_id}", responses=responses.returns(responses.Dataset))
def get_dataset(dataset_id: str, session: DB, key: Key):
    return serialize(owned(session, Dataset, dataset_id, key.project_id))


@app.patch("/v1/datasets/{dataset_id}", responses=responses.returns(responses.Dataset))
def update_dataset(dataset_id: str, body: DatasetPatch, session: DB, key: Key):
    item = owned(session, Dataset, dataset_id, key.project_id)
    values = body.model_dump(exclude_unset=True)
    if any(value is None for value in values.values()):
        raise HTTPException(422, "Fields cannot be null")
    if "items" in values:
        # Lock so concurrent edits cannot both claim the next version number.
        session.refresh(item, with_for_update=True)
    for name, value in values.items():
        setattr(item, name, value)
    if "items" in values:
        item.version += 1
        snapshot(session, item)
    item.updated_at = now()
    audit(session, key, "dataset.update", item.id)
    session.commit()
    return serialize(item)


@app.post("/v1/datasets/{dataset_id}/items", responses=responses.returns(responses.DatasetSummary))
def append_dataset_items(dataset_id: str, body: DatasetAppend, session: DB, key: Key):
    """Add cases, for example a run's input with its reviewed output as expected."""
    item = session.scalar(select(Dataset).where(
        Dataset.id == dataset_id, Dataset.project_id == key.project_id).with_for_update())
    if item is None:
        raise HTTPException(404, "Resource not found")
    if len(item.items or []) + len(body.items) > 1000:
        raise HTTPException(422, "Datasets hold at most 1000 cases")
    item.items = [*(item.items or []), *(case.model_dump() for case in body.items)]
    item.version += 1
    snapshot(session, item)
    item.updated_at = now()
    audit(session, key, "dataset.append", item.id)
    session.commit()
    return dataset_summary(item)


@app.delete("/v1/datasets/{dataset_id}", status_code=204)
def delete_dataset(dataset_id: str, session: DB, key: Key):
    item = owned(session, Dataset, dataset_id, key.project_id)
    session.refresh(item, with_for_update=True)
    delete_automations(session, AutomationRule.target_id == item.id)
    session.execute(delete(DatasetVersion).where(DatasetVersion.dataset_id == item.id))
    session.delete(item)
    audit(session, key, "dataset.delete", item.id)
    session.commit()


@app.get("/v1/datasets/{dataset_id}/versions",
         responses=responses.returns(list[responses.DatasetVersionSummary]))
def dataset_versions(dataset_id: str, session: DB, key: Key):
    dataset_exists = session.scalar(select(Dataset.id).where(
        Dataset.id == dataset_id, Dataset.project_id == key.project_id))
    if dataset_exists is None:
        raise HTTPException(404, "Resource not found")
    rows = session.execute(
        select(DatasetVersion.dataset_id, DatasetVersion.version,
               func.json_array_length(DatasetVersion.items), DatasetVersion.created_at)
        .where(DatasetVersion.dataset_id == dataset_id)
        .order_by(DatasetVersion.version.desc())
    ).all()
    return [{"dataset_id": identity, "version": version, "item_count": item_count,
             "created_at": jsonable_encoder(created_at)}
            for identity, version, item_count, created_at in rows]


@app.get("/v1/datasets/{dataset_id}/versions/{version}",
         responses=responses.returns(responses.DatasetVersion))
def dataset_version(dataset_id: str, version: int, session: DB, key: Key):
    item = owned(session, Dataset, dataset_id, key.project_id)
    found = session.scalar(select(DatasetVersion).where(
        DatasetVersion.dataset_id == item.id, DatasetVersion.version == version))
    if found is None:
        raise HTTPException(404, "Dataset version not found")
    return serialize(found)


@app.post("/v1/datasets/{dataset_id}/versions/{version}/restore",
          responses=responses.returns(responses.DatasetSummary))
def restore_dataset_version(dataset_id: str, version: int, session: DB, key: Key):
    """Make an earlier snapshot current again, as a new version."""
    item = session.scalar(select(Dataset).where(
        Dataset.id == dataset_id, Dataset.project_id == key.project_id).with_for_update())
    if item is None:
        raise HTTPException(404, "Resource not found")
    found = session.scalar(select(DatasetVersion).where(
        DatasetVersion.dataset_id == item.id, DatasetVersion.version == version))
    if found is None:
        raise HTTPException(404, "Dataset version not found")
    item.items = list(found.items)
    item.version += 1
    snapshot(session, item)
    item.updated_at = now()
    audit(session, key, "dataset.restore", item.id)
    session.commit()
    return dataset_summary(item)


# Annotation queues: people review runs one at a time; each review is stored as feedback.

def queue_counts(session: Session, queue_ids: list[str]) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {queue: {"pending": 0, "done": 0, "skipped": 0}
                                         for queue in queue_ids}
    for queue, status, total in session.execute(
            select(AnnotationItem.queue_id, AnnotationItem.status, func.count())
            .where(AnnotationItem.queue_id.in_(queue_ids))
            .group_by(AnnotationItem.queue_id, AnnotationItem.status)):
        counts[queue][status] = total
    return counts


@app.get("/v1/annotation-queues", responses=responses.returns(list[responses.AnnotationQueue]))
def annotation_queues(session: DB, key: Key):
    queues = list(session.scalars(select(AnnotationQueue).where(
        AnnotationQueue.project_id == key.project_id)
        .order_by(AnnotationQueue.created_at.desc(), AnnotationQueue.id)))
    counts = queue_counts(session, [queue.id for queue in queues])
    return [{**serialize(queue), "counts": counts[queue.id]} for queue in queues]


@app.post("/v1/annotation-queues", status_code=201,
          responses=responses.returns(responses.AnnotationQueue, 201))
def create_annotation_queue(body: AnnotationQueueCreate, session: DB, key: Key):
    queue = AnnotationQueue(project_id=key.project_id, name=body.name,
                            description=body.description)
    session.add(queue)
    session.flush()
    audit(session, key, "annotation_queue.create", queue.id)
    session.commit()
    return {**serialize(queue), "counts": {"pending": 0, "done": 0, "skipped": 0}}


@app.get("/v1/annotation-queues/{queue_id}", responses=responses.returns(responses.AnnotationQueue))
def get_annotation_queue(queue_id: str, session: DB, key: Key):
    queue = owned(session, AnnotationQueue, queue_id, key.project_id)
    return {**serialize(queue), "counts": queue_counts(session, [queue.id])[queue.id]}


@app.delete("/v1/annotation-queues/{queue_id}", status_code=204)
def delete_annotation_queue(queue_id: str, session: DB, key: Key):
    queue = owned(session, AnnotationQueue, queue_id, key.project_id)
    session.refresh(queue, with_for_update=True)
    delete_automations(session, AutomationRule.target_id == queue.id)
    session.execute(delete(AnnotationItem).where(AnnotationItem.queue_id == queue.id))
    session.delete(queue)
    audit(session, key, "annotation_queue.delete", queue.id)
    session.commit()


@app.post("/v1/annotation-queues/{queue_id}/items", responses=responses.returns(responses.Enqueued))
def enqueue_annotations(queue_id: str, body: AnnotationEnqueue, session: DB, key: Key):
    queue = owned(session, AnnotationQueue, queue_id, key.project_id)
    wanted = list(dict.fromkeys(body.run_ids))
    found = set(session.scalars(select(Run.id).where(
        Run.id.in_(wanted), Run.project_id == key.project_id)))
    if missing := [run_id for run_id in wanted if run_id not in found]:
        raise HTTPException(404, f"Run not found: {missing[0]}")
    present = set(session.scalars(select(AnnotationItem.run_id).where(
        AnnotationItem.queue_id == queue.id, AnnotationItem.run_id.in_(wanted))))
    added = [run_id for run_id in wanted if run_id not in present]
    session.add_all(AnnotationItem(project_id=key.project_id, queue_id=queue.id, run_id=run_id)
                    for run_id in added)
    try:
        session.flush()
    except IntegrityError as exc:
        # A run was deleted, or the same run was queued concurrently.
        session.rollback()
        raise HTTPException(409, "Queue changed concurrently; retry") from exc
    audit(session, key, "annotation_queue.enqueue", queue.id)
    session.commit()
    return {"added": len(added), "skipped": len(wanted) - len(added)}


def annotation_view(item: AnnotationItem, run: Run) -> dict[str, Any]:
    return {**serialize(item), "run": {
        "id": run.id, "agent_id": run.agent_id, "status": run.status, "input": run.input,
        "output": run.output, "error": run.error, "created_at": jsonable_encoder(run.created_at)}}


@app.get("/v1/annotation-queues/{queue_id}/items",
         responses=responses.returns(list[responses.AnnotationTask]))
def annotation_items(queue_id: str, session: DB, key: Key,
                     status: Literal["pending", "done", "skipped"] | None = None,
                     limit: Annotated[int, Query(ge=1, le=500)] = 100):
    queue = owned(session, AnnotationQueue, queue_id, key.project_id)
    statement = (select(AnnotationItem, Run).join(Run, Run.id == AnnotationItem.run_id)
                 .where(AnnotationItem.queue_id == queue.id))
    if status:
        statement = statement.where(AnnotationItem.status == status)
    return [annotation_view(item, run) for item, run in session.execute(
        statement.order_by(AnnotationItem.created_at, AnnotationItem.id).limit(limit))]


@app.get("/v1/annotation-queues/{queue_id}/next",
         responses=responses.returns(responses.NextAnnotation))
def next_annotation(queue_id: str, session: DB, key: Key):
    """The oldest pending item, or ``item: null`` when the queue is done."""
    queue = owned(session, AnnotationQueue, queue_id, key.project_id)
    row = session.execute(
        select(AnnotationItem, Run).join(Run, Run.id == AnnotationItem.run_id)
        .where(AnnotationItem.queue_id == queue.id, AnnotationItem.status == "pending")
        .order_by(AnnotationItem.created_at, AnnotationItem.id).limit(1)).first()
    pending = queue_counts(session, [queue.id])[queue.id]["pending"]
    return {"item": annotation_view(*row) if row else None, "pending": pending}


@app.post("/v1/annotation-queues/{queue_id}/items/{item_id}",
          responses=responses.returns(responses.AnnotationItem))
def submit_annotation(queue_id: str, item_id: str, body: AnnotationSubmit, session: DB, key: Key):
    """Score (or skip) a queued run. Scores are also saved as run feedback."""
    if not body.skip and body.score is None:
        raise HTTPException(422, "Provide a score, or skip")
    run_id = session.scalar(select(AnnotationItem.run_id).where(
        AnnotationItem.id == item_id, AnnotationItem.queue_id == queue_id,
        AnnotationItem.project_id == key.project_id))
    if run_id is None:
        raise HTTPException(404, "Resource not found")
    run = session.scalar(select(Run).where(
        Run.id == run_id, Run.project_id == key.project_id)
        .with_for_update(key_share=True).execution_options(populate_existing=True))
    if run is None:
        raise HTTPException(404, "Resource not found")
    rules = (automation.matching_rules(session, run, [body.score])
             if not body.skip and body.score is not None else [])
    automation.lock_targets(session, rules, source_queue=(key.project_id, queue_id))
    item = session.scalar(select(AnnotationItem).where(
        AnnotationItem.id == item_id, AnnotationItem.queue_id == queue_id,
        AnnotationItem.project_id == key.project_id).with_for_update())
    if item is None:
        raise HTTPException(404, "Resource not found")
    if item.status != "pending":
        raise HTTPException(409, "Item was already reviewed")
    item.status = "skipped" if body.skip else "done"
    item.score = None if body.skip else body.score
    item.comment = body.comment
    item.reviewer_key_id = key.id
    item.completed_at = now()
    if not body.skip and body.score is not None:
        session.add(Feedback(project_id=key.project_id, run_id=item.run_id, key_id=key.id,
                             score=body.score, comment=body.comment, source="annotation"))
        automation.apply(session, run, prepared_rules=rules)
    audit(session, key, "annotation.submit", item.id)
    session.commit()
    return serialize(item)


# Automation: send failed or low-scoring runs to a review queue or a dataset.

def delete_automations(session: Session, *conditions: Any) -> None:
    session.execute(delete(AutomationMatch).where(
        AutomationMatch.rule_id.in_(select(AutomationRule.id).where(*conditions))))
    session.execute(delete(AutomationRule).where(*conditions))


@app.get("/v1/automations", responses=responses.returns(list[responses.AutomationWithCounts]))
def automations(session: DB, key: Key):
    rules = list(session.scalars(select(AutomationRule).where(
        AutomationRule.project_id == key.project_id)
        .order_by(AutomationRule.created_at.desc(), AutomationRule.id)))
    counts: dict[str, dict[str, int]] = {
        rule.id: {"added": 0, "present": 0, "full": 0} for rule in rules}
    for rule_id, outcome, total in session.execute(
            select(AutomationMatch.rule_id, AutomationMatch.outcome, func.count())
            .where(AutomationMatch.rule_id.in_(list(counts)))
            .group_by(AutomationMatch.rule_id, AutomationMatch.outcome)):
        counts[rule_id][outcome] = total
    return [{**serialize(rule), "counts": counts[rule.id]} for rule in rules]


@app.post("/v1/automations", status_code=201,
          responses=responses.returns(responses.Automation, 201))
def create_automation(body: AutomationCreate, session: DB, key: Key):
    if body.agent_id is not None:
        owned(session, Agent, body.agent_id, key.project_id)
    target = AnnotationQueue if body.action == "annotation_queue" else Dataset
    # Hold the target so it cannot be deleted before the rule that names it is stored.
    if session.scalar(select(target.id).where(
            target.id == body.target_id, target.project_id == key.project_id)
            .with_for_update()) is None:
        raise HTTPException(404, "Resource not found")
    rule = AutomationRule(project_id=key.project_id, **body.model_dump())
    session.add(rule)
    session.flush()
    audit(session, key, "automation.create", rule.id)
    session.commit()
    return serialize(rule)


@app.patch("/v1/automations/{rule_id}", responses=responses.returns(responses.Automation))
def update_automation(rule_id: str, body: AutomationPatch, session: DB, key: Key):
    rule = owned(session, AutomationRule, rule_id, key.project_id)
    values = body.model_dump(exclude_unset=True)
    if any(value is None for value in values.values()):
        raise HTTPException(422, "Fields cannot be null")
    for name, value in values.items():
        setattr(rule, name, value)
    audit(session, key, "automation.update", rule.id)
    session.commit()
    return serialize(rule)


@app.delete("/v1/automations/{rule_id}", status_code=204)
def delete_automation(rule_id: str, session: DB, key: Key):
    rule = owned(session, AutomationRule, rule_id, key.project_id)
    delete_automations(session, AutomationRule.id == rule.id)
    audit(session, key, "automation.delete", rule_id)
    session.commit()


# Online evaluation: score a sample of live runs as they complete.

def check_online_rule(scorer: str, expected: Any) -> None:
    from si.evals import _validate_schema
    if scorer != "llm_judge" and expected is None:
        raise HTTPException(422, f"Scorer {scorer} requires expected")
    if len(json.dumps(expected)) > 20_000:
        raise HTTPException(422, "Expected value exceeds limits")
    if scorer in ("contains", "regex") and not isinstance(expected, str):
        raise HTTPException(422, f"Scorer {scorer} requires a string expected value")
    if scorer == "regex" and len(expected) > 1000:
        raise HTTPException(422, "Regex pattern exceeds limits")
    if scorer == "json_schema":
        try:
            _validate_schema(expected)
        except Exception as exc:
            raise HTTPException(422, f"Invalid JSON schema: {str(exc)[:200]}") from exc


@app.get("/v1/online-evals", responses=responses.returns(list[responses.OnlineEvalWithStats]))
def online_evals(session: DB, key: Key, agent_id: str | None = None):
    statement = select(OnlineEvalRule).where(OnlineEvalRule.project_id == key.project_id)
    if agent_id:
        statement = statement.where(OnlineEvalRule.agent_id == agent_id)
    rules = list(session.scalars(statement.order_by(OnlineEvalRule.created_at.desc())))
    stats = {source: (count, average) for source, count, average in session.execute(
        select(Feedback.source, func.count(), func.avg(Feedback.score))
        .where(Feedback.project_id == key.project_id,
               Feedback.source.in_([f"online:{rule.id}" for rule in rules]))
        .group_by(Feedback.source))}
    result = []
    for rule in rules:
        count, average = stats.get(f"online:{rule.id}", (0, None))
        result.append({**serialize(rule), "scored": count,
                       "average_score": round(float(average), 3) if average is not None else None})
    return result


@app.post("/v1/online-evals", status_code=201,
          responses=responses.returns(responses.OnlineEval, 201))
def create_online_eval(body: OnlineEvalCreate, session: DB, key: Key):
    owned(session, Agent, body.agent_id, key.project_id)
    template = find_template(body.template, body.scorer)
    values = body.model_dump()
    if template:
        if template.uses_reference:
            raise HTTPException(422, "Live runs have no expected answer; use this in evaluations")
        if body.expected is not None:
            raise HTTPException(422, "Templates define their own expected value")
        values.update(scorer=template.scorer, expected=template.expected)
    check_online_rule(values["scorer"], values["expected"])
    rule = OnlineEvalRule(project_id=key.project_id, **values)
    session.add(rule)
    session.flush()
    audit(session, key, "online_eval.create", rule.id)
    session.commit()
    return serialize(rule)


@app.patch("/v1/online-evals/{rule_id}", responses=responses.returns(responses.OnlineEval))
def update_online_eval(rule_id: str, body: OnlineEvalPatch, session: DB, key: Key):
    rule = owned(session, OnlineEvalRule, rule_id, key.project_id)
    values = body.model_dump(exclude_unset=True)
    if any(value is None for name, value in values.items() if name not in ("expected", "model")):
        raise HTTPException(422, "Fields cannot be null")
    if "expected" in values:
        if rule.template:
            raise HTTPException(422, "Templates define their own expected value")
        check_online_rule(rule.scorer, values["expected"])
    for name, value in values.items():
        setattr(rule, name, value)
    audit(session, key, "online_eval.update", rule.id)
    session.commit()
    return serialize(rule)


@app.delete("/v1/online-evals/{rule_id}", status_code=204)
def delete_online_eval(rule_id: str, session: DB, key: Key):
    rule = owned(session, OnlineEvalRule, rule_id, key.project_id)
    session.execute(delete(OnlineEvalClaim).where(OnlineEvalClaim.rule_id == rule.id))
    session.delete(rule)
    audit(session, key, "online_eval.delete", rule.id)
    session.commit()


@app.get("/v1/online-evals/{rule_id}/results",
         responses=responses.returns(list[responses.Feedback]))
def online_eval_results(rule_id: str, session: DB, key: Key,
                        limit: Annotated[int, Query(ge=1, le=500)] = 100):
    rule = owned(session, OnlineEvalRule, rule_id, key.project_id)
    return [serialize(item) for item in session.scalars(
        select(Feedback).where(Feedback.project_id == key.project_id,
                               Feedback.source == f"online:{rule.id}")
        .order_by(Feedback.created_at.desc(), Feedback.id.desc()).limit(limit))]


# Prompt experiments: deterministic weighted A/B assignment across prompt versions.

def assign_variant(experiment: Experiment, subject: str) -> dict[str, Any]:
    digest = hashlib.sha256(f"{experiment.id}:{subject}".encode()).digest()
    point = int.from_bytes(digest[:8], "big") / 2**64 * sum(
        variant["weight"] for variant in experiment.variants)
    for variant in experiment.variants:
        point -= variant["weight"]
        if point < 0:
            return variant
    return experiment.variants[-1]


@app.get("/v1/experiments", responses=responses.returns(list[responses.Experiment]))
def experiments(session: DB, key: Key):
    return [serialize(item) for item in session.scalars(select(Experiment).where(
        Experiment.project_id == key.project_id).order_by(Experiment.created_at.desc()))]


@app.post("/v1/experiments", status_code=201,
          responses=responses.returns(responses.Experiment, 201))
def create_experiment(body: ExperimentCreate, session: DB, key: Key):
    names = [variant.name for variant in body.variants]
    if len(set(names)) != len(names):
        raise HTTPException(422, "Variant names must be unique")
    for variant in body.variants:
        resolve_prompt(session, key.project_id, body.prompt_name, variant.ref)
    item = Experiment(project_id=key.project_id, name=body.name, prompt_name=body.prompt_name,
                      variants=[variant.model_dump() for variant in body.variants])
    session.add(item)
    session.flush()
    audit(session, key, "experiment.create", item.id)
    session.commit()
    return serialize(item)


@app.get("/v1/experiments/{experiment_id}", responses=responses.returns(responses.Experiment))
def get_experiment(experiment_id: str, session: DB, key: Key):
    return serialize(owned(session, Experiment, experiment_id, key.project_id))


@app.patch("/v1/experiments/{experiment_id}", responses=responses.returns(responses.Experiment))
def update_experiment(experiment_id: str, body: ExperimentPatch, session: DB, key: Key):
    item = owned(session, Experiment, experiment_id, key.project_id)
    item.status = body.status
    audit(session, key, "experiment.update", item.id)
    session.commit()
    return serialize(item)


@app.delete("/v1/experiments/{experiment_id}", status_code=204)
def delete_experiment(experiment_id: str, session: DB, key: Key):
    item = owned(session, Experiment, experiment_id, key.project_id)
    session.execute(delete(ExperimentExposure).where(ExperimentExposure.experiment_id == item.id))
    session.delete(item)
    audit(session, key, "experiment.delete", item.id)
    session.commit()


@app.post("/v1/experiments/{experiment_id}/render",
          responses=responses.returns(responses.ExperimentRendering))
def render_experiment(experiment_id: str, body: ExperimentRender, session: DB, key: Key):
    """Assign the subject to a variant, render that prompt, and record the exposure."""
    item = owned(session, Experiment, experiment_id, key.project_id)
    if item.status != "running":
        raise HTTPException(409, "Experiment is stopped")
    variant = assign_variant(item, body.subject)
    prompt = resolve_prompt(session, key.project_id, item.prompt_name, variant["ref"])
    rendered = render_template(prompt.template, body.variables)
    exposure = session.scalar(select(ExperimentExposure).where(
        ExperimentExposure.experiment_id == item.id, ExperimentExposure.subject == body.subject,
        ExperimentExposure.variant == variant["name"], ExperimentExposure.version == prompt.version))
    if exposure is None:
        candidate = ExperimentExposure(project_id=key.project_id, experiment_id=item.id,
                                       variant=variant["name"], version=prompt.version,
                                       subject=body.subject)
        try:
            with session.begin_nested():
                session.add(candidate)
                session.flush()
            exposure = candidate
        except IntegrityError:
            exposure = session.scalar(select(ExperimentExposure).where(
                ExperimentExposure.experiment_id == item.id,
                ExperimentExposure.subject == body.subject,
                ExperimentExposure.variant == variant["name"],
                ExperimentExposure.version == prompt.version))
            if exposure is None:
                raise
    session.commit()
    return {"experiment_id": item.id, "exposure_id": exposure.id, "variant": variant["name"],
            "ref": variant["ref"], "version": prompt.version, "rendered": rendered}


@app.post("/v1/experiments/{experiment_id}/exposures/{exposure_id}/outcome",
          responses=responses.returns(responses.Exposure))
def experiment_outcome(experiment_id: str, exposure_id: str, body: ExposureOutcome,
                       session: DB, key: Key):
    exposure = owned(session, ExperimentExposure, exposure_id, key.project_id)
    if exposure.experiment_id != experiment_id:
        raise HTTPException(404, "Resource not found")
    exposure.score = body.score
    audit(session, key, "experiment.outcome", exposure.id)
    session.commit()
    return serialize(exposure)


@app.get("/v1/experiments/{experiment_id}/results",
         responses=responses.returns(responses.ExperimentResults))
def experiment_results(
    experiment_id: str,
    session: DB,
    key: Key,
    min_samples: Annotated[int, Query(ge=stats.MIN_SAMPLES, le=1_000_000)] = stats.MIN_SAMPLES,
    minimum_effect: Annotated[float, Query(gt=0, le=1)] = 0.05,
):
    """Averages per variant and whether their differences are statistically significant."""
    item = owned(session, Experiment, experiment_id, key.project_id)
    exposures: dict[str, int] = {}
    scored: dict[str, int] = {}
    versions: dict[str, int] = {}
    for variant, total, with_score, distinct in session.execute(
            select(ExperimentExposure.variant, func.count(), func.count(ExperimentExposure.score),
                   func.count(ExperimentExposure.version.distinct()))
            .where(ExperimentExposure.experiment_id == item.id)
            .group_by(ExperimentExposure.variant)):
        exposures[variant], scored[variant], versions[variant] = total, with_score, distinct
    # The subject is the independent unit: one that saw several versions counts once.
    scores: dict[str, list[float]] = {variant["name"]: [] for variant in item.variants}
    for name, average in session.execute(
            select(ExperimentExposure.variant, func.avg(ExperimentExposure.score))
            .where(ExperimentExposure.experiment_id == item.id,
                   ExperimentExposure.score.is_not(None))
            .group_by(ExperimentExposure.variant, ExperimentExposure.subject)):
        if name in scores:
            scores[name].append(float(average))
    variants = []
    for variant in item.variants:
        name = variant["name"]
        interval = stats.mean_interval(stats.Sample.of(scores[name]))
        variants.append({
            **variant, "exposures": exposures.get(name, 0), "scored": scored.get(name, 0),
            "average_score": round(stats.Sample.of(scores[name]).mean, 4)
            if scores[name] else None,
            "scored_subjects": len(scores[name]),
            "confidence_interval": [round(value, 4) for value in interval] if interval else None})
    significance = stats.analyze(scores, min_samples=min_samples, minimum_effect=minimum_effect)
    if any(scored.get(name, 0) < count for name, count in exposures.items()):
        significance["caveats"].append("Some exposures have no outcome. If missing outcomes "
                                       "differ between variants, the comparison is biased.")
    if any(count > 1 for count in versions.values()):
        significance["caveats"].append("A variant's label moved during the experiment, so its "
                                       "scores mix several prompt versions.")
    return {"experiment": serialize(item), "variants": variants, "significance": significance}


# Webhooks and alerts.

def webhook_view(hook: Webhook) -> dict[str, Any]:
    return {name: value for name, value in serialize(hook).items() if name != "secret"}


@app.get("/v1/webhooks", responses=responses.returns(list[responses.Webhook]))
def webhooks(session: DB, key: Admin):
    return [webhook_view(hook) for hook in session.scalars(select(Webhook).where(
        Webhook.project_id == key.project_id).order_by(Webhook.created_at.desc()))]


@app.post("/v1/webhooks", status_code=201,
          responses=responses.returns(responses.CreatedWebhook, 201))
def create_webhook(body: WebhookCreate, session: DB, key: Admin):
    try:
        events.check_url(body.url)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    hook = Webhook(project_id=key.project_id, url=body.url, events=list(dict.fromkeys(body.events)),
                   secret=events.new_secret())
    session.add(hook)
    session.flush()
    audit(session, key, "webhook.create", hook.id)
    session.commit()
    # The signing secret is shown only once.
    return {**webhook_view(hook), "secret": hook.secret}


@app.patch("/v1/webhooks/{webhook_id}", responses=responses.returns(responses.Webhook))
def update_webhook(webhook_id: str, body: WebhookPatch, session: DB, key: Admin):
    hook = owned(session, Webhook, webhook_id, key.project_id)
    values = body.model_dump(exclude_unset=True)
    if any(value is None for value in values.values()):
        raise HTTPException(422, "Fields cannot be null")
    if "url" in values:
        try:
            events.check_url(values["url"])
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    for name, value in values.items():
        setattr(hook, name, list(dict.fromkeys(value)) if name == "events" else value)
    audit(session, key, "webhook.update", hook.id)
    session.commit()
    return webhook_view(hook)


@app.delete("/v1/webhooks/{webhook_id}", status_code=204)
def delete_webhook(webhook_id: str, session: DB, key: Admin):
    hook = session.scalar(select(Webhook).where(
        Webhook.id == webhook_id, Webhook.project_id == key.project_id,
    ).with_for_update())
    if hook is None:
        raise HTTPException(404, "Resource not found")
    # Lock the webhook before its deliveries, matching attempt_delivery's lock order and
    # preventing concurrent inserts from passing the deliveries' webhook foreign key.
    session.execute(delete(WebhookDelivery).where(WebhookDelivery.webhook_id == hook.id))
    session.delete(hook)
    audit(session, key, "webhook.delete", hook.id)
    session.commit()


@app.post("/v1/webhooks/{webhook_id}/test", responses=responses.returns(responses.WebhookTest))
async def test_webhook(webhook_id: str, session: DB, key: Admin):
    """Deliver a ``webhook.test`` event now and report the receiver's response."""
    hook = owned(session, Webhook, webhook_id, key.project_id)
    audit(session, key, "webhook.test", hook.id)
    session.commit()
    delivered = await events.deliver(session, hook, "webhook.test", {"webhook_id": hook.id})
    return {"delivered": delivered, "status": hook.last_status, "error": hook.last_error}


def delivery_view(delivery: WebhookDelivery) -> dict[str, Any]:
    view = {name: value for name, value in serialize(delivery).items() if name != "body"}
    if delivery.status != "pending":
        view["next_attempt_at"] = None
    return view


@app.get("/v1/webhook-deliveries", responses=responses.returns(list[responses.WebhookDelivery]))
def webhook_deliveries(
    session: DB,
    key: Admin,
    webhook_id: Annotated[str | None, Query(max_length=36)] = None,
    status: Literal["pending", "delivered", "dead"] | None = None,
    before: Annotated[str | None, Query(max_length=36)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
):
    """Recent deliveries, newest first; ``status=dead`` lists the ones SI gave up on."""
    statement = select(WebhookDelivery).where(WebhookDelivery.project_id == key.project_id)
    if webhook_id:
        statement = statement.where(WebhookDelivery.webhook_id == webhook_id)
    if status:
        statement = statement.where(WebhookDelivery.status == status)
    if before:
        cursor = owned(session, WebhookDelivery, before, key.project_id)
        statement = statement.where(or_(
            WebhookDelivery.created_at < cursor.created_at,
            and_(WebhookDelivery.created_at == cursor.created_at,
                 WebhookDelivery.id < cursor.id)))
    return [delivery_view(item) for item in session.scalars(statement.order_by(
        WebhookDelivery.created_at.desc(), WebhookDelivery.id.desc()).limit(limit))]


@app.post("/v1/webhook-deliveries/{delivery_id}/replay",
          responses=responses.returns(responses.WebhookDelivery))
async def replay_delivery(delivery_id: str, session: DB, key: Admin):
    """Send a finished delivery again with its original event ID and a fresh set of retries."""
    delivery = owned(session, WebhookDelivery, delivery_id, key.project_id)
    hook = session.get(Webhook, delivery.webhook_id)
    if hook is not None and not hook.enabled:
        raise HTTPException(409, "Webhook is disabled; enable it before replaying")
    if not events.replay(session, delivery):
        raise HTTPException(409, "Delivery is already pending")
    audit(session, key, "webhook.replay", delivery.id)
    session.commit()
    await events.nudge()
    session.refresh(delivery)
    return delivery_view(delivery)


def check_alert_scope(session: Session, project_id: str, metric: str, agent_id: str | None):
    if agent_id is None:
        return
    if metric in events.PROJECT_METRICS:
        raise HTTPException(422, f"Metric {metric} is project-wide; omit agent_id")
    owned(session, Agent, agent_id, project_id)


@app.get("/v1/alerts")
def alerts(session: DB, key: Key):
    return [serialize(rule) for rule in session.scalars(select(AlertRule).where(
        AlertRule.project_id == key.project_id).order_by(AlertRule.created_at.desc()))]


@app.post("/v1/alerts", status_code=201)
def create_alert(body: AlertCreate, session: DB, key: Key):
    check_alert_scope(session, key.project_id, body.metric, body.agent_id)
    if body.metric in ("error_rate", "negative_feedback_rate") and body.threshold > 1:
        raise HTTPException(422, "Rate thresholds are between 0 and 1")
    rule = AlertRule(project_id=key.project_id, **body.model_dump())
    session.add(rule)
    session.flush()
    audit(session, key, "alert.create", rule.id)
    session.commit()
    return serialize(rule)


@app.patch("/v1/alerts/{alert_id}")
def update_alert(alert_id: str, body: AlertPatch, session: DB, key: Key):
    rule = owned(session, AlertRule, alert_id, key.project_id)
    values = body.model_dump(exclude_unset=True)
    if any(value is None for value in values.values()):
        raise HTTPException(422, "Fields cannot be null")
    if (rule.metric in ("error_rate", "negative_feedback_rate")
            and values.get("threshold", 0) > 1):
        raise HTTPException(422, "Rate thresholds are between 0 and 1")
    for name, value in values.items():
        setattr(rule, name, value)
    audit(session, key, "alert.update", rule.id)
    session.commit()
    return serialize(rule)


@app.delete("/v1/alerts/{alert_id}", status_code=204)
def delete_alert(alert_id: str, session: DB, key: Key):
    rule = owned(session, AlertRule, alert_id, key.project_id)
    session.delete(rule)
    audit(session, key, "alert.delete", rule.id)
    session.commit()


@app.post("/v1/alerts/{alert_id}/check")
async def check_alert(alert_id: str, session: DB, key: Key):
    """Evaluate the rule now; a breach outside the cooldown fires ``alert.triggered``."""
    rule = owned(session, AlertRule, alert_id, key.project_id)
    payload = events.evaluate_alert(session, rule)
    if payload:
        await events.nudge()
    return {"value": rule.last_value, "fired": payload is not None, "alert": serialize(rule)}


# OpenTelemetry export.

@app.get("/v1/otel/traces")
def otlp_traces(session: DB, key: Key, run_id: str | None = None,
                limit: Annotated[int, Query(ge=1, le=1000)] = 500):
    """The project's most recent spans as an OTLP/HTTP JSON ``ExportTraceServiceRequest``."""
    statement = select(Span).where(Span.project_id == key.project_id)
    if run_id:
        statement = statement.where(Span.run_id == run_id)
    spans = list(session.scalars(statement.order_by(Span.created_at.desc(), Span.id.desc())
                                 .limit(limit)))
    return otel.to_otlp(reversed(spans))


@app.post("/v1/otel/traces", responses=responses.returns(responses.OtlpAccepted),
          openapi_extra=responses.OTLP_REQUEST)
async def receive_otlp_traces(request: Request, session: DB, key: Key):
    """Record spans from another application's OTLP/HTTP exporter (JSON encoding only)."""
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Send OTLP as JSON; protobuf is not supported")
    if request.headers.get("content-encoding", "identity").lower() != "identity":
        raise HTTPException(415, "Turn off the exporter's compression")
    try:
        rejected = otel_ingest.ingest(session, key.project_id, json.loads(await request.body()))
    except (ValueError, RecursionError) as exc:
        detail = str(exc) if type(exc) is ValueError else "Request body is not valid JSON"
        raise HTTPException(400, detail) from exc
    return {"partialSuccess": {
        "rejectedSpans": rejected, "errorMessage": "Some spans were malformed"} if rejected else {}}


# Single sign-on (OpenID Connect).

@app.get("/v1/auth/sso")
def sso_status():
    return {"enabled": settings.oidc_enabled,
            "login_url": "/v1/auth/sso/login" if settings.oidc_enabled else None}


@app.get("/v1/auth/sso/login")
async def sso_login(redis: RedisDep,
                    project: Annotated[str | None, Query(max_length=36)] = None):
    if not settings.oidc_enabled:
        raise HTTPException(404, "Single sign-on is not configured")
    try:
        url, binding = await sso.login_url(redis, project)
    except (sso.SSOError, httpx2.HTTPError) as exc:
        raise HTTPException(502, "Identity provider unavailable") from exc
    response = RedirectResponse(url, status_code=302)
    # Ties the callback to the browser that started sign-in, so a stolen callback URL
    # cannot sign someone else in (login CSRF).
    response.set_cookie(sso.COOKIE, binding, max_age=sso.STATE_TTL, path="/v1/auth/sso",
                        httponly=True, samesite="lax",
                        secure=settings.oidc_redirect_uri.startswith("https://"))
    return response


def console_redirect(fragment: dict[str, str]) -> RedirectResponse:
    # The fragment is never sent to servers, so the key stays out of logs and referrers.
    response = RedirectResponse(f"{settings.console_url}/#{urlencode(fragment)}", status_code=302)
    response.delete_cookie(sso.COOKIE, path="/v1/auth/sso")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.get("/v1/auth/sso/callback")
async def sso_callback(request: Request, session: DB, redis: RedisDep,
                       code: Annotated[str | None, Query(max_length=4096)] = None,
                       state: Annotated[str | None, Query(max_length=200)] = None,
                       error: Annotated[str | None, Query(max_length=200)] = None):
    if not settings.oidc_enabled:
        raise HTTPException(404, "Single sign-on is not configured")
    if error or not code or not state:
        return console_redirect({"si_error": "Sign-in was cancelled or rejected"})
    try:
        email, project = await sso.complete(redis, code, state, request.cookies.get(sso.COOKIE))
    except sso.SSOError as exc:
        return console_redirect({"si_error": str(exc)})
    except httpx2.HTTPError:
        return console_redirect({"si_error": "Identity provider unavailable"})
    if session.get(Project, settings.oidc_project) is None:
        return console_redirect({"si_error": "SSO project does not exist"})
    try:
        user, member = members.admit(session, email, settings.oidc_project, project)
    except sso.SSOError as exc:
        session.rollback()
        return console_redirect({"si_error": str(exc)})
    raw = issue_key()
    key = APIKey(project_id=member.project_id, name=f"SSO: {email}"[:200], role=member.role,
                 key_hash=hash_key(raw), user_id=user.id,
                 expires_at=now() + timedelta(hours=settings.oidc_session_hours))
    session.add(key)
    session.flush()
    audit(session, key, "sso.login", key.id)
    session.commit()
    return console_redirect({"si_key": raw})
