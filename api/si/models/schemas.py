"""Provider-independent messages and model requests."""

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

# Screenshots for computer use travel as base64 data URLs on user and tool messages.
MAX_IMAGES = 4
MAX_IMAGE_CHARS = 4_000_000
# Budget estimate per image; providers bill images by size, roughly this much at 1280x800.
IMAGE_TOKENS = 1_600
IMAGE_URL = re.compile(r"data:image/(png|jpeg|webp|gif);base64,[A-Za-z0-9+/]+={0,2}")


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    # Opaque Gemini thought signature, replayed with the call on later turns.
    signature: str | None = None


class Message(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = None
    # Anthropic thinking blocks that opened the assistant turn, replayed unchanged ahead of it.
    thinking_blocks: list[dict[str, Any]] | None = None
    # Data URLs of images that accompany the content (user and tool messages only).
    images: list[str] | None = Field(default=None, max_length=MAX_IMAGES)

    @field_validator("images")
    @classmethod
    def _images(cls, value: list[str] | None) -> list[str] | None:
        for image in value or []:
            if len(image) > MAX_IMAGE_CHARS or not IMAGE_URL.fullmatch(image):
                raise ValueError("Images must be base64 PNG, JPEG, WebP or GIF data URLs")
        return value or None


def split_image(url: str) -> tuple[str, str]:
    """Return the media type and base64 data of a validated image data URL."""
    header, data = url.split(",", 1)
    return header[len("data:"):-len(";base64")], data


class ToolSpec(BaseModel):
    name: str
    description: str
    parameters: dict[str, Any]
    sensitive: bool = False


class ChatRequest(BaseModel):
    model: str = "mock"
    messages: list[Message]
    tools: list[ToolSpec] = Field(default_factory=list)
    response_schema: dict[str, Any] | None = None
    temperature: float = Field(default=0, ge=0, le=2)
    max_tokens: int = Field(default=512, gt=0, le=32768)


def image_count(request: ChatRequest) -> int:
    return sum(len(message.images or []) for message in request.messages)


def without_images(request: ChatRequest, **exclude: Any) -> dict[str, Any]:
    """JSON-ready request for estimates, traces and cache keys: images are counted, not copied."""
    return request.model_dump(mode="json", exclude={"messages": {"__all__": {"images"}}, **exclude})


class ChatResponse(BaseModel):
    content: str
    model: str
    tool_calls: list[ToolCall] = Field(default_factory=list)
    thinking_blocks: list[dict[str, Any]] = Field(default_factory=list)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost: float = Field(default=0, ge=0)
