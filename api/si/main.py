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
from typing import Annotated, Any

from alembic.config import Config
from arq.connections import ArqRedis
from fastapi import Depends, FastAPI, HTTPException, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from redis.exceptions import RedisError
from sqlalchemy import and_, delete, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.types import Scope

from alembic import command
from si.auth import audit, bootstrap, hash_key, issue_key, require_admin, require_key
from si.config import settings
from si.db import (
    Agent,
    APIKey,
    Audit,
    Chunk,
    Collection,
    Document,
    EvalRun,
    Memory,
    Project,
    PromptVersion,
    Run,
    Span,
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
    Approval,
    CollectionCreate,
    CollectionUpdate,
    EvalCreate,
    KeyCreate,
    MemoryCreate,
    PromptCreate,
    Render,
    RunCreate,
    RunResume,
    RunStatus,
    Search,
    UrlIngest,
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


INTERNAL_COLUMNS = frozenset({"claim_id"})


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
    item = APIKey(project_id=key.project_id, key_hash=hash_key(raw), name=body.name,
                  role=body.role, expires_at=expires_at)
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


@app.get("/v1/me")
def me(session: DB, key: Key):
    project = session.get(Project, key.project_id)
    return {"id": key.id, "name": key.name, "role": key.role, "project_id": key.project_id,
            "project_name": project.name if project else None,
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


@app.post("/v1/chat/completions")
async def chat(request: Request, session: DB, key: Key, redis: RedisDep):
    from si.guardrails import GuardrailError, Guardrails
    from si.models import ChatRequest, Gateway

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
    return {**serialize(item), "chunks": count(Chunk), "documents": count(Document)}


@app.get("/v1/collections")
def collections(session: DB, key: Key):
    chunks = counts_by_collection(session, Chunk, key.project_id)
    documents = counts_by_collection(session, Document, key.project_id)
    return [{**item, "chunks": chunks.get(item["id"], 0),
             "documents": documents.get(item["id"], 0)}
            for item in list_owned(session, Collection, key.project_id)]


@app.post("/v1/collections", status_code=201)
def create_collection(body: CollectionCreate, session: DB, key: Key):
    item = Collection(project_id=key.project_id, **body.model_dump())
    session.add(item)
    session.flush()
    audit(session, key, "collection.create", item.id)
    session.commit()
    return serialize(item)


@app.get("/v1/collections/{collection_id}")
def get_collection(collection_id: str, session: DB, key: Key):
    return collection_detail(session, owned(session, Collection, collection_id, key.project_id))


@app.patch("/v1/collections/{collection_id}")
def update_collection(collection_id: str, body: CollectionUpdate, session: DB, key: Key):
    item = owned(session, Collection, collection_id, key.project_id)
    item.name = body.name
    audit(session, key, "collection.update", item.id)
    session.commit()
    return collection_detail(session, item)


@app.delete("/v1/collections/{collection_id}", status_code=204)
def delete_collection(collection_id: str, session: DB, key: Key):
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
    # Chunks reference documents, which reference the collection.
    session.execute(delete(Chunk).where(Chunk.collection_id == item.id))
    session.execute(delete(Document).where(Document.collection_id == item.id))
    session.delete(item)
    audit(session, key, "collection.delete", item.id)
    session.commit()


@app.get("/v1/collections/{collection_id}/documents")
def documents(collection_id: str, session: DB, key: Key):
    item = owned(session, Collection, collection_id, key.project_id)
    return [serialize(document) for document in session.scalars(
        select(Document).where(Document.collection_id == item.id)
        .order_by(Document.created_at.desc(), Document.id.desc()))]


@app.post("/v1/collections/{collection_id}/documents")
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


@app.get("/v1/agents")
def agents(session: DB, key: Key):
    return list_owned(session, Agent, key.project_id)


@app.get("/v1/agents/{agent_id}")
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
    # Spans copy run transcripts, so they go with the runs they describe.
    session.execute(delete(Span).where(
        Span.project_id == key.project_id,
        Span.run_id.in_(select(Run.id).where(Run.agent_id == item.id))))
    session.execute(delete(Run).where(Run.agent_id == item.id))
    session.delete(item)
    audit(session, key, "agent.delete", item.id)
    session.commit()


@app.get("/v1/tools")
def tools(key: Key):
    from si.agents.tools import tool_catalog
    return tool_catalog()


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
    if not ids:
        return
    found = set(session.scalars(
        select(Collection.id)
        .where(Collection.project_id == project_id, Collection.id.in_(set(ids)))
        .order_by(Collection.id)
        .with_for_update()
    ))
    if found != set(ids):
        raise HTTPException(404, "Resource not found")


def check_tools(names: list[str]) -> None:
    from si.agents.tools import unknown_tools
    unknown = unknown_tools(names)
    if unknown:
        raise HTTPException(422, "Unknown tools: " + ", ".join(unknown))


@app.post("/v1/agents", status_code=201)
def create_agent(body: AgentCreate, session: DB, key: Key):
    check_collections(session, key.project_id, body.collection_ids)
    check_tools(body.tools)
    item = Agent(project_id=key.project_id, **body.model_dump())
    session.add(item)
    session.flush()
    audit(session, key, "agent.create", item.id)
    session.commit()
    return serialize(item)


@app.patch("/v1/agents/{agent_id}")
def update_agent(agent_id: str, body: AgentPatch, session: DB, key: Key):
    item = owned(session, Agent, agent_id, key.project_id)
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


async def enqueue_run(run_id: str):
    try:
        await run_queue().enqueue_job("execute_agent", run_id, _job_id=f"run:{run_id}:{new_id()}")
    except (RedisError, OSError) as exc:
        raise HTTPException(503, "Worker queue unavailable; run remains queued for recovery") from exc


@app.post("/v1/agents/{agent_id}/runs", status_code=201)
async def create_run(agent_id: str, body: RunCreate, session: DB, key: Key, redis: RedisDep):
    from si.agents import execute_run
    owned(session, Agent, agent_id, key.project_id)
    run = Run(project_id=key.project_id, agent_id=agent_id, input=body.input,
              session_id=body.session_id)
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


@app.get("/v1/runs")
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


@app.get("/v1/runs/{run_id}")
def get_run(run_id: str, session: DB, key: Key):
    return serialize(owned(session, Run, run_id, key.project_id))


@app.post("/v1/runs/{run_id}/cancel")
def cancel(run_id: str, session: DB, key: Key):
    from si.agents import RunStateError, cancel_run
    owned(session, Run, run_id, key.project_id)
    try:
        run = cancel_run(session, run_id)
    except RunStateError as exc:
        raise HTTPException(409, str(exc)) from exc
    audit(session, key, "run.cancel", run_id)
    session.commit()
    return serialize(run)


@app.post("/v1/runs/{run_id}/resume")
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


@app.post("/v1/runs/{run_id}/approve")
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


@app.get("/v1/traces")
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


@app.get("/v1/prompts")
def prompts(session: DB, key: Key):
    return list_owned(session, PromptVersion, key.project_id)


@app.post("/v1/prompts", status_code=201)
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


@app.get("/v1/prompts/{name}/versions")
def prompt_versions(name: str, session: DB, key: Key):
    return [serialize(item) for item in session.scalars(select(PromptVersion).where(
        PromptVersion.project_id == key.project_id, PromptVersion.name == name
    ).order_by(PromptVersion.version))]


@app.post("/v1/prompts/{name}/{version}/render")
def render_prompt(name: str, version: int, body: Render, session: DB, key: Key):
    item = session.scalar(select(PromptVersion).where(
        PromptVersion.project_id == key.project_id, PromptVersion.name == name,
        PromptVersion.version == version))
    if item is None:
        raise HTTPException(404, "Prompt version not found")
    try:
        for _, field, _, _ in string.Formatter().parse(item.template):
            if field is not None and not field.isidentifier():
                raise ValueError("Only simple named placeholders are supported")
        rendered = item.template.format_map(body.variables)
    except (KeyError, ValueError, AttributeError, IndexError) as exc:
        raise HTTPException(422, "Invalid template or missing variable") from exc
    audit(session, key, "prompt.render", item.id)
    session.commit()
    return {"name": name, "version": version, "rendered": rendered}


@app.get("/v1/evals")
def evals(session: DB, key: Key):
    return [serialize(item) for item in session.scalars(
        select(EvalRun).where(EvalRun.project_id == key.project_id)
        .order_by(EvalRun.created_at.desc().nulls_last(), EvalRun.id))]


@app.get("/v1/evals/{eval_id}")
def get_eval(eval_id: str, session: DB, key: Key):
    return serialize(owned(session, EvalRun, eval_id, key.project_id))


@app.post("/v1/evals", status_code=201)
async def create_eval(body: EvalCreate, session: DB, key: Key, redis: RedisDep):
    from si.evals import evaluate
    if bool(body.agent_id) == bool(body.prompt_name):
        raise HTTPException(422, "Specify exactly one agent_id or prompt_name")
    if body.agent_id:
        owned(session, Agent, body.agent_id, key.project_id)
    try:
        result = await evaluate(session, key.project_id, body.model_dump(), redis=redis)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    audit(session, key, "eval.create")
    session.commit()
    return serialize(result) if isinstance(result, EvalRun) else result
