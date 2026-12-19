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
from fastapi import Path as PathParam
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
    Dataset,
    Document,
    EvalRun,
    Feedback,
    Memory,
    Project,
    PromptLabel,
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
    DatasetAppend,
    DatasetCreate,
    DatasetPatch,
    EvalCreate,
    FeedbackCreate,
    KeyCreate,
    MemoryCreate,
    PromptCreate,
    PromptLabelSet,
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
    session.execute(delete(Feedback).where(
        Feedback.run_id.in_(select(Run.id).where(Run.agent_id == item.id))))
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


@app.post("/v1/runs/{run_id}/feedback", status_code=201)
def create_feedback(run_id: str, body: FeedbackCreate, session: DB, key: Key):
    run = owned(session, Run, run_id, key.project_id)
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
    session.commit()
    return serialize(item)


@app.get("/v1/runs/{run_id}/feedback")
def run_feedback(run_id: str, session: DB, key: Key):
    run = owned(session, Run, run_id, key.project_id)
    return [serialize(item) for item in session.scalars(
        select(Feedback).where(Feedback.run_id == run.id)
        .order_by(Feedback.created_at.desc(), Feedback.id.desc()))]


@app.get("/v1/feedback")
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


@app.get("/v1/prompts")
def prompts(session: DB, key: Key):
    return labelled(session, key.project_id, list(session.scalars(
        select(PromptVersion).where(PromptVersion.project_id == key.project_id))))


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
    return labelled(session, key.project_id, list(session.scalars(select(PromptVersion).where(
        PromptVersion.project_id == key.project_id, PromptVersion.name == name
    ).order_by(PromptVersion.version))), name)


@app.get("/v1/prompts/{name}/labels")
def prompt_labels(name: str, session: DB, key: Key):
    return [serialize(item) for item in session.scalars(select(PromptLabel).where(
        PromptLabel.project_id == key.project_id, PromptLabel.name == name
    ).order_by(PromptLabel.label))]


@app.post("/v1/prompts/{name}/labels")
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


@app.post("/v1/prompts/{name}/{version}/render")
def render_prompt(name: str, version: Annotated[str, PathParam(max_length=50)], body: Render,
                  session: DB, key: Key):
    """Render a version number, ``latest``, or a label such as ``production``."""
    item = resolve_prompt(session, key.project_id, name, version)
    try:
        for _, field, _, _ in string.Formatter().parse(item.template):
            if field is not None and not field.isidentifier():
                raise ValueError("Only simple named placeholders are supported")
        rendered = item.template.format_map(body.variables)
    except (KeyError, ValueError, AttributeError, IndexError) as exc:
        raise HTTPException(422, "Invalid template or missing variable") from exc
    audit(session, key, "prompt.render", item.id)
    session.commit()
    return {"name": name, "version": item.version, "rendered": rendered}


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
    if (body.dataset is None) == (body.dataset_id is None):
        raise HTTPException(422, "Specify exactly one dataset or dataset_id")
    if body.prompt_label and body.prompt_version is not None:
        raise HTTPException(422, "Specify prompt_version or prompt_label, not both")
    if body.prompt_label and not body.prompt_name:
        raise HTTPException(422, "Prompt label requires prompt name")
    if body.agent_id:
        owned(session, Agent, body.agent_id, key.project_id)
    options = body.model_dump(exclude={"dataset_id", "prompt_label"})
    metadata: dict[str, Any] = {}
    if body.dataset_id:
        saved = owned(session, Dataset, body.dataset_id, key.project_id)
        options["dataset"] = list(saved.items)
        metadata.update(dataset_id=saved.id, dataset_name=saved.name)
    if body.prompt_label and body.prompt_name:
        options["prompt_version"] = resolve_prompt(
            session, key.project_id, body.prompt_name, body.prompt_label).version
        metadata["prompt_label"] = body.prompt_label
    if metadata:
        options["metadata"] = metadata
    try:
        result = await evaluate(session, key.project_id, options, redis=redis)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    audit(session, key, "eval.create")
    session.commit()
    return serialize(result) if isinstance(result, EvalRun) else result


def dataset_summary(item: Dataset) -> dict[str, Any]:
    return {**{name: value for name, value in serialize(item).items() if name != "items"},
            "item_count": len(item.items or [])}


@app.get("/v1/datasets")
def datasets(session: DB, key: Key):
    return [dataset_summary(item) for item in session.scalars(
        select(Dataset).where(Dataset.project_id == key.project_id)
        .order_by(Dataset.created_at.desc(), Dataset.id.desc()))]


@app.post("/v1/datasets", status_code=201)
def create_dataset(body: DatasetCreate, session: DB, key: Key):
    item = Dataset(project_id=key.project_id, name=body.name, description=body.description,
                   items=[case.model_dump() for case in body.items])
    session.add(item)
    session.flush()
    audit(session, key, "dataset.create", item.id)
    session.commit()
    return serialize(item)


@app.get("/v1/datasets/{dataset_id}")
def get_dataset(dataset_id: str, session: DB, key: Key):
    return serialize(owned(session, Dataset, dataset_id, key.project_id))


@app.patch("/v1/datasets/{dataset_id}")
def update_dataset(dataset_id: str, body: DatasetPatch, session: DB, key: Key):
    item = owned(session, Dataset, dataset_id, key.project_id)
    values = body.model_dump(exclude_unset=True)
    if any(value is None for value in values.values()):
        raise HTTPException(422, "Fields cannot be null")
    for name, value in values.items():
        setattr(item, name, value)
    item.updated_at = now()
    audit(session, key, "dataset.update", item.id)
    session.commit()
    return serialize(item)


@app.post("/v1/datasets/{dataset_id}/items")
def append_dataset_items(dataset_id: str, body: DatasetAppend, session: DB, key: Key):
    """Add cases, for example a run's input with its reviewed output as expected."""
    item = session.scalar(select(Dataset).where(
        Dataset.id == dataset_id, Dataset.project_id == key.project_id).with_for_update())
    if item is None:
        raise HTTPException(404, "Resource not found")
    if len(item.items or []) + len(body.items) > 1000:
        raise HTTPException(422, "Datasets hold at most 1000 cases")
    item.items = [*(item.items or []), *(case.model_dump() for case in body.items)]
    item.updated_at = now()
    audit(session, key, "dataset.append", item.id)
    session.commit()
    return dataset_summary(item)


@app.delete("/v1/datasets/{dataset_id}", status_code=204)
def delete_dataset(dataset_id: str, session: DB, key: Key):
    item = owned(session, Dataset, dataset_id, key.project_id)
    session.delete(item)
    audit(session, key, "dataset.delete", item.id)
    session.commit()
