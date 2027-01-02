import uuid
from datetime import UTC, datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    text,
)
from sqlalchemy.engine import Connection
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from si.config import settings


def new_id() -> str:
    return str(uuid.uuid4())


def now() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    # SQLite returns naive datetimes; every stored timestamp is UTC.
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class Base(DeclarativeBase):
    pass


class Identified:
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)


class Project(Base, Identified):
    __tablename__ = "projects"
    name: Mapped[str] = mapped_column(String(200))


class Scoped(Identified):
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)


class APIKey(Base, Scoped):
    __tablename__ = "api_keys"
    name: Mapped[str] = mapped_column(String(200), default="API key")
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    role: Mapped[str] = mapped_column(String(20), default="developer")
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    # Nullable: keys issued before migration 0005 have no creation time.
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=now
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The person a key belongs to; empty for service keys. Its role follows their membership.
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id"), nullable=True, index=True
    )


class User(Base, Identified):
    """A person, identified by email across projects."""

    __tablename__ = "users"
    email: Mapped[str] = mapped_column(String(320), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Membership(Base, Scoped):
    """A user's role in one project. Removed members keep an inactive row, so that single
    sign-on does not let them straight back in."""

    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("project_id", "user_id"),)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    role: Mapped[str] = mapped_column(String(20))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # "sso": decided by the SI_OIDC_* settings at each sign-in; "manual": set by an admin.
    source: Mapped[str] = mapped_column(String(10), default="manual")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Agent(Base, Scoped):
    __tablename__ = "agents"
    name: Mapped[str] = mapped_column(String(200))
    system_prompt: Mapped[str] = mapped_column(Text, default="You are a helpful assistant.")
    model: Mapped[str] = mapped_column(String(200), default="mock")
    tools: Mapped[list[str]] = mapped_column(JSON, default=list)
    collection_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    max_steps: Mapped[int] = mapped_column(Integer, default=8)


class AgentRelease(Base, Scoped):
    """An immutable copy of an agent's configuration; labels point at one of these."""

    __tablename__ = "agent_releases"
    __table_args__ = (UniqueConstraint("agent_id", "version"),)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    config: Mapped[dict[str, Any]] = mapped_column(JSON)
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AgentLabel(Base, Scoped):
    """A movable name such as ``production`` for one release of an agent."""

    __tablename__ = "agent_labels"
    __table_args__ = (UniqueConstraint("agent_id", "label"),)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"))
    label: Mapped[str] = mapped_column(String(50))
    version: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Collection(Base, Scoped):
    __tablename__ = "collections"
    name: Mapped[str] = mapped_column(String(200))


class Document(Base, Scoped):
    __tablename__ = "documents"
    collection_id: Mapped[str] = mapped_column(ForeignKey("collections.id"), index=True)
    # The uploaded filename, or the URL for imported pages.
    name: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(20))
    bytes: Mapped[int] = mapped_column(Integer, default=0)
    chunks: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


# Length of the built-in mock vectors, and of every vector stored before migration 0014.
LOCAL_DIMENSIONS = 64


class Chunk(Base, Scoped):
    __tablename__ = "chunks"
    collection_id: Mapped[str] = mapped_column(ForeignKey("collections.id"), index=True)
    # Null for chunks indexed before documents were tracked (migration 0004).
    document_id: Mapped[str | None] = mapped_column(
        ForeignKey("documents.id"), nullable=True, index=True
    )
    text: Mapped[str] = mapped_column(Text)
    # Vectors of any length share this column; searches only compare those of the current model.
    embedding: Mapped[Any] = mapped_column(JSON().with_variant(Vector(), "postgresql"))
    embedding_dimensions: Mapped[int] = mapped_column(Integer, default=LOCAL_DIMENSIONS)
    # Null for chunks embedded before models were recorded (migration 0014).
    embedding_model: Mapped[str | None] = mapped_column(String(200), nullable=True)


class Memory(Base, Scoped):
    __tablename__ = "memories"
    session_id: Mapped[str] = mapped_column(String(200), index=True)
    role: Mapped[str] = mapped_column(String(30))
    content: Mapped[str] = mapped_column(Text)
    long_term: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Run(Base, Scoped):
    __tablename__ = "runs"
    __table_args__ = (
        Index("ix_runs_project_created", "project_id", "created_at"),
        Index("ix_runs_recovery_status_lease", "status", "lease_expires_at", "created_at"),
        Index("ix_runs_followup_pending_created", "created_at",
              postgresql_where=text(
                  "followup_processed IS FALSE AND status IN ('completed', 'failed', 'interrupted')"),
              sqlite_where=text(
                  "followup_processed IS 0 AND status IN ('completed', 'failed', 'interrupted')")),
    )
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    session_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Browser session the computer tool drives; empty uses a session named after the run.
    browser_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The agent release this run uses; empty uses the agent's current draft.
    release_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(30), default="queued")
    output: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    events: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    messages: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    steps: Mapped[int] = mapped_column(Integer, default=0)
    pending_tool: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # Token of the latest executor claim; only that executor may update the run.
    claim_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # The executor renews this while it works; once it passes, any worker may recover the run.
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    followup_processed: Mapped[bool] = mapped_column(Boolean, default=False)
    followup_attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class PromptVersion(Base, Scoped):
    __tablename__ = "prompt_versions"
    __table_args__ = (UniqueConstraint("project_id", "name", "version"),)
    name: Mapped[str] = mapped_column(String(200))
    version: Mapped[int] = mapped_column(Integer)
    template: Mapped[str] = mapped_column(Text)


class PromptLabel(Base, Scoped):
    """A movable pointer such as ``production`` to one version of a named prompt."""

    __tablename__ = "prompt_labels"
    __table_args__ = (UniqueConstraint("project_id", "name", "label"),)
    name: Mapped[str] = mapped_column(String(200))
    label: Mapped[str] = mapped_column(String(50))
    version: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Feedback(Base, Scoped):
    """A human or programmatic score for a run, from 0 (bad) to 1 (good)."""

    __tablename__ = "feedback"
    __table_args__ = (Index("ix_feedback_project_created", "project_id", "created_at"),)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), index=True)
    key_id: Mapped[str] = mapped_column(String(36))
    score: Mapped[float] = mapped_column(Float)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    # "user", "annotation" or "online:<rule id>" for automatic online evaluation.
    source: Mapped[str] = mapped_column(String(80), default="user", server_default="user")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Dataset(Base, Scoped):
    """A reusable list of evaluation cases ({"input", "expected"})."""

    __tablename__ = "datasets"
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class DatasetVersion(Base, Scoped):
    """An immutable snapshot of a dataset's cases, taken whenever they change."""

    __tablename__ = "dataset_versions"
    __table_args__ = (UniqueConstraint("dataset_id", "version"),)
    dataset_id: Mapped[str] = mapped_column(ForeignKey("datasets.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AnnotationQueue(Base, Scoped):
    """A list of runs waiting for human review."""

    __tablename__ = "annotation_queues"
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AnnotationItem(Base, Scoped):
    __tablename__ = "annotation_items"
    __table_args__ = (
        UniqueConstraint("queue_id", "run_id"),
        Index("ix_annotation_items_queue_status", "queue_id", "status"),
    )
    queue_id: Mapped[str] = mapped_column(ForeignKey("annotation_queues.id"))
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewer_key_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class OnlineEvalRule(Base, Scoped):
    """Scores a sample of an agent's live runs as they complete."""

    __tablename__ = "online_eval_rules"
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    scorer: Mapped[str] = mapped_column(String(30))
    expected: Mapped[Any] = mapped_column(JSON, nullable=True)
    # The evaluator template this rule was created from, if any.
    template: Mapped[str | None] = mapped_column(String(50), nullable=True)
    model: Mapped[str | None] = mapped_column(String(200), nullable=True)
    sample_rate: Mapped[float] = mapped_column(Float, default=1.0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class OnlineEvalClaim(Base):
    """A rule/run pair claimed before its online evaluation is performed."""

    __tablename__ = "online_eval_claims"
    rule_id: Mapped[str] = mapped_column(
        ForeignKey("online_eval_rules.id", ondelete="CASCADE"), primary_key=True
    )
    run_id: Mapped[str] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True
    )
    token: Mapped[str] = mapped_column(String(36))
    claimed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    completed: Mapped[bool] = mapped_column(Boolean, default=False)


class AutomationRule(Base, Scoped):
    """Sends failed or low-scoring runs to an annotation queue or dataset."""

    __tablename__ = "automation_rules"
    name: Mapped[str] = mapped_column(String(200))
    # Empty applies the rule to every agent in the project.
    agent_id: Mapped[str | None] = mapped_column(
        ForeignKey("agents.id", ondelete="CASCADE"), nullable=True, index=True
    )
    trigger: Mapped[str] = mapped_column(String(20))
    threshold: Mapped[float] = mapped_column(Float, default=0.5)
    action: Mapped[str] = mapped_column(String(20))
    # An annotation queue or dataset ID, depending on the action.
    target_id: Mapped[str] = mapped_column(String(36), index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AutomationMatch(Base):
    """A run a rule has already handled, so it is never routed twice."""

    __tablename__ = "automation_matches"
    rule_id: Mapped[str] = mapped_column(
        ForeignKey("automation_rules.id", ondelete="CASCADE"), primary_key=True
    )
    run_id: Mapped[str] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    # "added", "present" (already in the queue) or "full" (the dataset is at its limit).
    outcome: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Experiment(Base, Scoped):
    """A prompt A/B test: weighted variants, each a version or label of one prompt."""

    __tablename__ = "experiments"
    name: Mapped[str] = mapped_column(String(200))
    prompt_name: Mapped[str] = mapped_column(String(200))
    variants: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(20), default="running")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ExperimentExposure(Base, Scoped):
    __tablename__ = "experiment_exposures"
    __table_args__ = (
        Index("ix_experiment_exposures_experiment", "experiment_id", "variant"),
        UniqueConstraint("experiment_id", "subject", "variant", "version",
                         name="uq_experiment_exposures_identity"),
    )
    experiment_id: Mapped[str] = mapped_column(ForeignKey("experiments.id"))
    variant: Mapped[str] = mapped_column(String(50))
    version: Mapped[int] = mapped_column(Integer)
    subject: Mapped[str] = mapped_column(String(200))
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Webhook(Base, Scoped):
    """An HTTPS endpoint that receives signed event notifications."""

    __tablename__ = "webhooks"
    url: Mapped[str] = mapped_column(String(2000))
    events: Mapped[list[str]] = mapped_column(JSON, default=list)
    secret: Mapped[str] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_delivery_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class WebhookDelivery(Base, Scoped):
    """One event for one webhook: retried until it is delivered or dead."""

    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        UniqueConstraint("webhook_id", "event_id"),
        Index("ix_webhook_deliveries_due", "status", "next_attempt_at"),
        Index("ix_webhook_deliveries_project_created", "project_id", "created_at"),
    )
    webhook_id: Mapped[str] = mapped_column(ForeignKey("webhooks.id", ondelete="CASCADE"))
    # Sent as the payload's "id" on every attempt, so receivers can discard duplicates.
    event_id: Mapped[str] = mapped_column(String(36))
    event: Mapped[str] = mapped_column(String(40))
    # The exact bytes sent; it can hold run content, so the API never returns it.
    body: Mapped[str] = mapped_column(Text)
    # Pending payloads can outlive their run so delivery retries are preserved.
    run_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer)
    # When the next attempt is due, or when the current attempt's claim expires.
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class AlertRule(Base, Scoped):
    """Fires an ``alert.triggered`` webhook when a metric crosses a threshold."""

    __tablename__ = "alert_rules"
    name: Mapped[str] = mapped_column(String(200))
    metric: Mapped[str] = mapped_column(String(40))
    agent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    threshold: Mapped[float] = mapped_column(Float)
    window_minutes: Mapped[int] = mapped_column(Integer, default=60)
    cooldown_minutes: Mapped[int] = mapped_column(Integer, default=60)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_triggered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Span(Base, Scoped):
    __tablename__ = "spans"
    __table_args__ = (
        Index("ix_spans_project_created", "project_id", "created_at"),
        Index("ix_spans_otlp_pending", "otlp_exported", "created_at", "id"),
    )
    run_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(50))
    name: Mapped[str] = mapped_column(String(200))
    inputs: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    outputs: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    latency_ms: Mapped[float] = mapped_column(Float, default=0)
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[float] = mapped_column(Float, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    otlp_exported: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )


class EvalRun(Base, Scoped):
    __tablename__ = "eval_runs"
    results: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    score: Mapped[float] = mapped_column(Float, default=0)
    status: Mapped[str] = mapped_column(String(30), default="running")
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, server_default=text("'{}'"))
    # Nullable: evaluations recorded before migration 0002 have no timestamp.
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=now
    )


class Audit(Base, Scoped):
    __tablename__ = "audits"
    __table_args__ = (Index("ix_audits_project_created", "project_id", "created_at"),)
    key_id: Mapped[str] = mapped_column(String(36))
    action: Mapped[str] = mapped_column(String(200))
    resource_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


engine = create_engine(settings.database_url, pool_pre_ping=True, **(
    {"connect_args": {"check_same_thread": False}} if settings.database_url.startswith("sqlite")
    else {"pool_size": settings.db_pool_size, "max_overflow": settings.db_max_overflow,
          # Recycle before common proxy and load balancer idle timeouts drop connections.
          "pool_recycle": 1800}))
SessionLocal = sessionmaker(engine, expire_on_commit=False)
# ASCII "SISTART". Any fixed id works as long as every replica uses the same one.
STARTUP_LOCK = 0x5349_5354_4152_54


def hold_startup_lock(connection: Connection | Session) -> None:
    """Wait for other replicas to finish migrating or bootstrapping; released at transaction end."""
    bind = connection.get_bind() if isinstance(connection, Session) else connection
    if bind.dialect.name == "postgresql":
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": STARTUP_LOCK})


def get_session():
    with SessionLocal() as session:
        yield session
