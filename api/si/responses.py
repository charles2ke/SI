"""Response schemas for the OpenAPI document, which the TypeScript SDK is generated from.

They only document: handlers still return plain dictionaries. The API tests check every
response against them, so a changed response without a changed schema fails.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, create_model
from sqlalchemy import JSON

from si import db
from si.schemas import RunStatus


def returns(model: Any, status: int = 200) -> dict[int | str, dict[str, Any]]:
    """The ``responses`` argument of a route that answers with ``model``."""
    return {status: {"model": model}}


def _record(name: str, table: Any, *, omit: tuple[str, ...] = (), **fields: Any) -> Any:
    """A schema with the table's public columns; ``fields`` types JSON columns and extras."""
    columns: dict[str, Any] = {}
    for column in table.__table__.columns:
        if column.name in omit or column.name in fields:
            continue
        if isinstance(column.type, JSON):
            raise TypeError(f"{name}.{column.name} needs an explicit type")
        kind = column.type.python_type
        columns[column.name] = (kind | None if column.nullable else kind, ...)
    columns.update({field: (kind, ...) for field, kind in fields.items()})
    return create_model(name, **columns)


class RunEvent(BaseModel):
    type: str
    data: Any
    at: str


class Usage(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class FunctionCall(BaseModel):
    name: str
    arguments: str


class ToolCallOut(BaseModel):
    id: str
    type: Literal["function"]
    function: FunctionCall


class ChatMessage(BaseModel):
    role: Literal["assistant"]
    content: str
    tool_calls: list[ToolCallOut] = []


class ChatChoice(BaseModel):
    index: int
    message: ChatMessage
    finish_reason: Literal["stop", "tool_calls"]


class ChatCompletion(BaseModel):
    id: str
    object: Literal["chat.completion"]
    created: int
    model: str
    choices: list[ChatChoice]
    usage: Usage


class Profile(BaseModel):
    class User(BaseModel):
        id: str
        email: str

    class Access(BaseModel):
        id: str
        name: str
        role: str

    id: str
    name: str
    role: str
    project_id: str
    project_name: str | None
    user: User | None
    projects: list[Access]
    expires_at: datetime | None


Collection = _record("Collection", db.Collection)
CollectionDetail = _record("CollectionDetail", db.Collection, chunks=int, documents=int,
                           stale_chunks=int)
Member = _record("Member", db.Membership, email=str)
Document = _record("Document", db.Document)
Ingested = create_model("Ingested", chunks=(int, ...), document=(Document, ...))
Reembedded = create_model("Reembedded", reembedded=(int, ...), remaining=(int, ...))


class BundleCounts(BaseModel):
    collections: int
    agents: int
    prompts: int
    datasets: int


class BundleSkipped(BaseModel):
    collections: list[str]
    agents: list[str]
    prompts: list[str]
    datasets: list[str]


class BundleDocumentsToUpload(BaseModel):
    collection_id: str
    collection: str
    documents: list[str]


class BundleImport(BaseModel):
    dry_run: bool
    created: BundleCounts
    skipped: BundleSkipped
    documents_to_upload: list[BundleDocumentsToUpload]


_AGENT: dict[str, Any] = {"tools": list[str], "collection_ids": list[str]}
Agent = _record("Agent", db.Agent, **_AGENT)
AgentConfig = _record("AgentConfig", db.Agent, omit=("id", "project_id"), **_AGENT)
AgentRelease = _record("AgentRelease", db.AgentRelease, config=AgentConfig, labels=list[str])
AgentLabel = _record("AgentLabel", db.AgentLabel)
_LEASE = ("claim_id", "lease_expires_at")
_FOLLOWUP = ("followup_processed", "followup_attempted_at")
RunSummary = _record("RunSummary", db.Run, omit=(*_LEASE, *_FOLLOWUP, "events", "messages"),
                     status=RunStatus, pending_tool=dict[str, Any] | None)
Run = _record("Run", db.Run, omit=(*_LEASE, *_FOLLOWUP), status=RunStatus,
              pending_tool=dict[str, Any] | None,
              events=list[RunEvent], messages=list[dict[str, Any]])
Feedback = _record("Feedback", db.Feedback)
FeedbackWithRun = _record("FeedbackWithRun", db.Feedback, agent_id=str, run_input=str)
Span = _record("Span", db.Span, inputs=Any, outputs=Any)

PromptVersion = _record("PromptVersion", db.PromptVersion)
LabelledPrompt = _record("LabelledPrompt", db.PromptVersion, labels=list[str])
PromptLabel = _record("PromptLabel", db.PromptLabel)
Rendered = create_model("Rendered", name=(str, ...), version=(int, ...), rendered=(str, ...))


class DatasetCase(BaseModel):
    input: str
    expected: Any = None


Dataset = _record("Dataset", db.Dataset, items=list[DatasetCase])
DatasetSummary = _record("DatasetSummary", db.Dataset, omit=("items",), item_count=int)
DatasetVersion = _record("DatasetVersion", db.DatasetVersion, items=list[DatasetCase])
DatasetVersionSummary = _record("DatasetVersionSummary", db.DatasetVersion,
                                omit=("items", "id", "project_id"), item_count=int)
Eval = _record("Eval", db.EvalRun, results=list[dict[str, Any]], config=dict[str, Any])


class EvaluatorTemplate(BaseModel):
    id: str
    name: str
    category: str
    description: str
    scorer: str
    expected: Any
    uses_context: bool
    uses_reference: bool


class EvalComparison(BaseModel):
    class Case(BaseModel):
        index: int
        input: Any
        change: Literal["improved", "regressed", "unchanged"]
        delta: float
        baseline_score: float
        score: float
        newly_failing: bool
        newly_passing: bool
        error: str | None

    eval_id: str
    baseline_id: str
    score: float
    baseline_score: float
    delta: float
    improved: int
    regressed: int
    unchanged: int
    newly_failing: int
    newly_passing: int
    cases: list[Case]


class AssignedVariant(BaseModel):
    name: str
    ref: str
    weight: float


Experiment = _record("Experiment", db.Experiment, variants=list[AssignedVariant])
Exposure = _record("Exposure", db.ExperimentExposure)


class ExperimentRendering(BaseModel):
    experiment_id: str
    exposure_id: str
    variant: str
    ref: str
    version: int
    rendered: str


class VariantResult(AssignedVariant):
    exposures: int
    scored: int
    average_score: float | None
    scored_subjects: int
    confidence_interval: tuple[float, float] | None


class VariantComparison(BaseModel):
    baseline: str
    variant: str
    difference: float
    confidence_interval: tuple[float, float] | None
    p_value: float | None
    significant: bool


class Significance(BaseModel):
    method: str
    confidence_level: float
    min_samples: int
    minimum_effect: float
    recommended_samples: int | None
    status: Literal["insufficient_data", "inconclusive", "significant"]
    winner: str | None
    comparisons: list[VariantComparison]
    caveats: list[str]


ExperimentResults = create_model(
    "ExperimentResults", experiment=(Experiment, ...), variants=(list[VariantResult], ...),
    significance=(Significance, ...))


class QueueCounts(BaseModel):
    pending: int
    done: int
    skipped: int


class AutomationCounts(BaseModel):
    added: int
    present: int
    full: int


AnnotationQueue = _record("AnnotationQueue", db.AnnotationQueue, counts=QueueCounts)
AnnotationItem = _record("AnnotationItem", db.AnnotationItem)


class AnnotatedRun(BaseModel):
    id: str
    agent_id: str
    status: RunStatus
    input: str
    output: str | None
    error: str | None
    created_at: datetime


AnnotationTask = _record("AnnotationTask", db.AnnotationItem, run=AnnotatedRun)
NextAnnotation = create_model("NextAnnotation", item=(AnnotationTask | None, ...),
                              pending=(int, ...))
Enqueued = create_model("Enqueued", added=(int, ...), skipped=(int, ...))
Automation = _record("Automation", db.AutomationRule)
AutomationWithCounts = _record("AutomationWithCounts", db.AutomationRule, counts=AutomationCounts)
OnlineEval = _record("OnlineEval", db.OnlineEvalRule, expected=Any)
OnlineEvalWithStats = _record("OnlineEvalWithStats", db.OnlineEvalRule, expected=Any, scored=int,
                              average_score=float | None)

Webhook = _record("Webhook", db.Webhook, omit=("secret",), events=list[str])
CreatedWebhook = _record("CreatedWebhook", db.Webhook, events=list[str])
WebhookTest = create_model("WebhookTest", delivered=(bool, ...), status=(int | None, ...),
                           error=(str | None, ...))
WebhookDelivery = _record("WebhookDelivery", db.WebhookDelivery, omit=("body",),
                          status=Literal["pending", "delivered", "dead"],
                          next_attempt_at=datetime | None)

class OtlpAccepted(BaseModel):
    partialSuccess: dict[str, Any]


OTLP_REQUEST: dict[str, Any] = {"requestBody": {"required": True, "content": {
    "application/json": {"schema": {
        "type": "object", "required": ["resourceSpans"],
        "properties": {"resourceSpans": {"type": "array", "items": {
            "type": "object", "additionalProperties": True}}}}}}}}

# The handler parses the body itself because it accepts OpenAI's shapes, so describe it here.
CHAT_REQUEST: Mapping[str, Any] = {"requestBody": {"required": True, "content": {
    "application/json": {"schema": {
        "type": "object",
        "required": ["messages"],
        "properties": {
            "model": {"type": "string", "default": "mock"},
            "messages": {"type": "array", "items": {
                "type": "object",
                "required": ["role", "content"],
                "properties": {
                    "role": {"type": "string", "enum": ["system", "user", "assistant", "tool"]},
                    "content": {"type": ["string", "null"]},
                    "tool_calls": {"type": "array",
                                   "items": {"type": "object", "additionalProperties": True}},
                    "tool_call_id": {"type": "string"},
                }}},
            "tools": {"type": "array", "items": {"type": "object", "additionalProperties": True}},
            "response_format": {"type": "object", "additionalProperties": True},
            "temperature": {"type": "number"},
            "max_tokens": {"type": "integer"},
            "stream": {"type": "boolean", "default": False},
        }}}}}}
