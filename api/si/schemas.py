from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

RunStatus = Literal[
    "queued", "running", "waiting_approval", "cancelling",
    "completed", "failed", "interrupted", "cancelled",
]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class KeyCreate(Input):
    name: str = Field(min_length=1, max_length=200)
    role: Literal["admin", "developer", "viewer"] = "developer"
    # None issues a key that never expires.
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    # A member the key belongs to; it then has their role and ends with their membership.
    user_id: str | None = Field(default=None, max_length=36)

    @field_validator("user_id")
    @classmethod
    def reject_empty_user_id(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("user_id must not be empty")
        return value


class MemberCreate(Input):
    email: str = Field(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")
    role: Literal["admin", "developer", "viewer"] = "developer"


class MemberPatch(Input):
    role: Literal["admin", "developer", "viewer"]


class CollectionCreate(Input):
    name: str = Field(min_length=1, max_length=200)


class CollectionUpdate(Input):
    name: str = Field(min_length=1, max_length=200)


class Search(Input):
    query: str = Field(min_length=1, max_length=10000)
    limit: int = Field(default=5, ge=1, le=50)


class MemoryCreate(Input):
    session_id: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=100000)
    role: Literal["user", "assistant"] = "user"
    long_term: bool = False


class AgentCreate(Input):
    name: str = Field(min_length=1, max_length=200)
    system_prompt: str = "You are a helpful assistant."
    model: str = "mock"
    tools: list[str] = Field(default_factory=list)
    collection_ids: list[str] = Field(default_factory=list)
    max_steps: int = Field(default=8, ge=1, le=32)


class AgentPatch(Input):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    system_prompt: str | None = None
    model: str | None = None
    tools: list[str] | None = None
    collection_ids: list[str] | None = None
    max_steps: int | None = Field(default=None, ge=1, le=32)


class RunCreate(Input):
    input: str = Field(min_length=1, max_length=100000)
    session_id: str | None = Field(default=None, max_length=200)
    # An open browser session (see /v1/browser-sessions) for the computer tool to drive.
    browser_session_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{1,64}$")
    background: bool = True
    # A release version, ``latest``, or a label such as ``production``. Omit for the draft.
    release: str | None = Field(default=None, min_length=1, max_length=50)


class AgentReleaseCreate(Input):
    notes: str = Field(default="", max_length=10000)


class BrowserSessionCreate(Input):
    url: str | None = Field(default=None, min_length=1, max_length=8192)


class BrowserActions(Input):
    actions: list[dict[str, Any]] = Field(min_length=1, max_length=10)


class RunResume(Input):
    background: bool = True


class UrlIngest(Input):
    url: str = Field(min_length=1, max_length=8192)


class Approval(Input):
    approved: bool


class PromptCreate(Input):
    name: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_.-]+$")
    template: str = Field(min_length=1, max_length=100000)


class Render(Input):
    variables: dict[str, str | int | float | bool] = Field(default_factory=dict)


class EvalItem(Input):
    input: str
    expected: Any


# Labels start with a letter so they never look like version numbers.
LABEL_PATTERN = r"^[a-z][a-z0-9_-]{0,49}$"


class EvalCreate(Input):
    model: str = Field(default="mock", min_length=1, max_length=200)
    # Exactly one of an inline dataset or a saved dataset_id.
    dataset: list[EvalItem] | None = Field(default=None, min_length=1, max_length=1000)
    dataset_id: str | None = Field(default=None, min_length=1, max_length=36)
    # Exactly one of a scorer or an evaluator template (see /v1/evaluator-templates).
    scorer: Literal["exact_match", "contains", "regex", "json_schema", "llm_judge"] | None = None
    template: str | None = Field(default=None, max_length=50)
    agent_id: str | None = None
    # A release version or label of the agent; omit to evaluate its draft.
    agent_release: str | None = Field(default=None, min_length=1, max_length=50)
    prompt_name: str | None = None
    prompt_version: int | None = Field(default=None, ge=1)
    prompt_label: str | None = Field(default=None, pattern=LABEL_PATTERN)
    threshold: float = Field(default=1, ge=0, le=1)
    # A saved dataset's earlier snapshot; defaults to its current cases.
    dataset_version: int | None = Field(default=None, ge=1)


class PairwiseCreate(Input):
    baseline_id: str = Field(max_length=36)
    model: str = Field(min_length=1, max_length=200)
    criteria: str | None = Field(default=None, min_length=1, max_length=10000)


class PromptLabelSet(Input):
    label: str = Field(pattern=LABEL_PATTERN)
    version: int = Field(ge=1)


class FeedbackCreate(Input):
    score: float = Field(ge=0, le=1)
    comment: str | None = Field(default=None, max_length=10000)


class DatasetCreate(Input):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=10000)
    items: list[EvalItem] = Field(min_length=1, max_length=1000)


class DatasetPatch(Input):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=10000)
    items: list[EvalItem] | None = Field(default=None, min_length=1, max_length=1000)


class DatasetAppend(Input):
    items: list[EvalItem] = Field(min_length=1, max_length=1000)


class AnnotationQueueCreate(Input):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=10000)


class AnnotationEnqueue(Input):
    run_ids: list[str] = Field(min_length=1, max_length=500)


class AnnotationSubmit(Input):
    # Omit score (or set skip) to skip a run without scoring it.
    score: float | None = Field(default=None, ge=0, le=1)
    comment: str | None = Field(default=None, max_length=10000)
    skip: bool = False


Scorer = Literal["exact_match", "contains", "regex", "json_schema", "llm_judge"]


class OnlineEvalCreate(Input):
    agent_id: str = Field(max_length=36)
    name: str = Field(min_length=1, max_length=200)
    # Exactly one of a scorer or an evaluator template (see /v1/evaluator-templates).
    scorer: Scorer | None = None
    template: str | None = Field(default=None, max_length=50)
    # Expected value for deterministic scorers; grading criteria for llm_judge.
    expected: Any = None
    model: str | None = Field(default=None, min_length=1, max_length=200)
    sample_rate: float = Field(default=1, ge=0, le=1)
    enabled: bool = True


class OnlineEvalPatch(Input):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    expected: Any = None
    model: str | None = Field(default=None, min_length=1, max_length=200)
    sample_rate: float | None = Field(default=None, ge=0, le=1)
    enabled: bool | None = None


class AutomationCreate(Input):
    name: str = Field(min_length=1, max_length=200)
    agent_id: str | None = Field(default=None, max_length=36)
    trigger: Literal["run_failed", "low_score"]
    # low_score matches scores below this value.
    threshold: float = Field(default=0.5, gt=0, le=1)
    action: Literal["annotation_queue", "dataset"]
    target_id: str = Field(max_length=36)
    enabled: bool = True


class AutomationPatch(Input):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    threshold: float | None = Field(default=None, gt=0, le=1)
    enabled: bool | None = None


class ExperimentVariant(Input):
    name: str = Field(pattern=r"^[A-Za-z0-9_-]{1,50}$")
    # A version number, ``latest``, or a label such as ``production``.
    ref: str = Field(min_length=1, max_length=50)
    weight: float = Field(default=1, gt=0, le=1000)


class ExperimentCreate(Input):
    name: str = Field(min_length=1, max_length=200)
    prompt_name: str = Field(min_length=1, max_length=200)
    variants: list[ExperimentVariant] = Field(min_length=2, max_length=10)


class ExperimentPatch(Input):
    status: Literal["running", "stopped"]


class ExperimentRender(Input):
    # A stable id such as a user or session id; the same subject always gets the same variant.
    subject: str = Field(min_length=1, max_length=200)
    variables: dict[str, str | int | float | bool] = Field(default_factory=dict)


class ExposureOutcome(Input):
    score: float = Field(ge=0, le=1)


WebhookEvent = Literal["run.completed", "run.failed", "eval.completed", "alert.triggered", "*"]


class WebhookCreate(Input):
    url: str = Field(min_length=1, max_length=2000)
    events: list[WebhookEvent] = Field(min_length=1, max_length=10)


class WebhookPatch(Input):
    url: str | None = Field(default=None, min_length=1, max_length=2000)
    events: list[WebhookEvent] | None = Field(default=None, min_length=1, max_length=10)
    enabled: bool | None = None


AlertMetric = Literal["error_rate", "negative_feedback_rate", "cost", "avg_latency_ms"]


class AlertCreate(Input):
    name: str = Field(min_length=1, max_length=200)
    metric: AlertMetric
    agent_id: str | None = Field(default=None, max_length=36)
    threshold: float = Field(ge=0)
    window_minutes: int = Field(default=60, ge=5, le=10080)
    cooldown_minutes: int = Field(default=60, ge=0, le=10080)
    enabled: bool = True


class AlertPatch(Input):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    threshold: float | None = Field(default=None, ge=0)
    window_minutes: int | None = Field(default=None, ge=5, le=10080)
    cooldown_minutes: int | None = Field(default=None, ge=0, le=10080)
    enabled: bool | None = None
