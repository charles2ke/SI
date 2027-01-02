"""Direct REST adapters. Prices are estimates in USD, not billing guarantees.

The default mock needs no credentials. Use provider-prefixed model names, or
``auto`` / ``cheapest`` / ``fastest`` / ``best`` for configured-provider routing.
Override catalog IDs with OPENAI_MODEL, ANTHROPIC_MODEL, GEMINI_MODEL, ERGO_MODEL,
and OPENAI_COMPATIBLE_MODEL (bare provider model IDs). Provider releases may retire
built-in examples; use an ID available to your account, or an explicit
``provider:model`` request. Catalog prices/ranks remain approximate even when
IDs are overridden. Built-in IDs and list prices (USD per 1M tokens) follow
provider announcements as of November 2026 (Amazon Ergo: its December 2026 launch).
Reasoning settings in ``_REQUEST_OPTIONS`` apply only to the exact model IDs listed
there. Amazon Ergo uses Bedrock's OpenAI-compatible Chat Completions API, or
ERGO_BASE_URL for another Region or a self-hosted server. ANTHROPIC_BASE_URL points the
Anthropic adapter at another Messages API, such as Amazon Bedrock's. SI_ALLOWED_PROVIDERS
(comma-separated provider names) makes every other provider unavailable; mock is always allowed
because it makes no network calls.
Paid-provider availability is not verified by this module.
No prompt or credentials are included in provider error messages.
"""

import asyncio
import hashlib
import json
import math
import os
import re
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import jsonschema
from referencing import Registry
from referencing.exceptions import Unresolvable

from si.db import LOCAL_DIMENSIONS

from .schemas import ChatRequest, ChatResponse, ToolCall, split_image

_DEFAULT_MODELS: dict[str, dict[str, Any]] = {
    "mock": {"provider": "mock", "input_price": 0.0, "output_price": 0.0, "speed": 0, "quality": 0},
    "openai:gpt-6-luna": {
        "provider": "openai", "input_price": 0.10, "output_price": 0.50, "speed": 1, "quality": 2,
    },
    "anthropic:claude-sonnet-5-5": {
        "provider": "anthropic", "input_price": 2.0, "output_price": 10.0, "speed": 3, "quality": 3,
    },
    "gemini:gemini-3.5-flash-lite": {
        "provider": "gemini", "input_price": 0.30, "output_price": 2.50, "speed": 2, "quality": 1,
    },
    # List price for Bedrock's Global cross-Region profile; the US-only profile costs more.
    "ergo:global.amazon.ergo-1.0": {
        "provider": "ergo", "input_price": 1.0, "output_price": 3.0, "speed": 2, "quality": 2,
    },
    "compatible:default": {
        "provider": "compatible", "input_price": 0.0, "output_price": 0.0, "speed": 1, "quality": 1,
    },
}
# Top-level OpenAI/Anthropic request fields for exact model IDs, including when selected through
# MODEL_ENV. Both defaults are reasoning models; these settings turn off up-front reasoning so
# temperature, tool calls, and small token budgets keep working as with earlier defaults.
_REQUEST_OPTIONS: dict[str, dict[str, Any]] = {
    "openai:gpt-6-luna": {"reasoning_effort": "none"},
    "anthropic:claude-sonnet-5-5": {"thinking": {"type": "between_tools"}},
}
# Claude 4.7+ rejects non-default sampling values and Google recommends the default for Gemini 3+,
# so temperature is sent only to older models that still honour it. Bedrock rejects temperature
# for Ergo (HTTP 400 on Converse), so the Ergo pattern matches nothing.
_LEGACY_SAMPLING = {
    "anthropic": re.compile(r"claude-(3-|(opus|sonnet|haiku)-4-([0-6](\D|$)|\d{8}))"),
    "gemini": re.compile(r"gemini-[12]\.|gemma-"),
    "ergo": re.compile(r"(?!)"),
}
_ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
_ERGO_BASE_URL = "https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1"
# Ergo always reasons, and its reasoning tokens count toward the output limit. AWS recommends at
# least 8,192, which requests that leave max_tokens unset get; explicit limits are sent unchanged.
_ERGO_MAX_TOKENS = 8192
# Google's documented placeholder for replayed function calls that have no thought signature.
_SKIP_SIGNATURE = "skip_thought_signature_validator"
MODEL_ENV = {
    "openai": "OPENAI_MODEL",
    "anthropic": "ANTHROPIC_MODEL",
    "gemini": "GEMINI_MODEL",
    "ergo": "ERGO_MODEL",
    "compatible": "OPENAI_COMPATIBLE_MODEL",
}


def _catalog() -> dict[str, dict[str, Any]]:
    catalog = {}
    for default, info in _DEFAULT_MODELS.items():
        provider = info["provider"]
        model = os.getenv(MODEL_ENV[provider], "").strip() if provider != "mock" else ""
        identifier = f"{provider}:{model}" if model else default
        catalog[identifier] = info.copy()
    return catalog


# Backward-compatible startup catalog for API callers importing MODELS directly.
MODELS = _catalog()
KEYS = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "ergo": "ERGO_API_KEY",
    "compatible": "OPENAI_COMPATIBLE_API_KEY",
}


class GatewayError(RuntimeError):
    """A provider failed, or returned an invalid normalized response."""


def allowed_providers() -> set[str] | None:
    """Providers named by SI_ALLOWED_PROVIDERS, or None when it is unset (no restriction)."""
    value = os.getenv("SI_ALLOWED_PROVIDERS", "").strip()
    if not value:
        return None
    return {name.strip().lower() for name in value.split(",") if name.strip()}


def _image_message(images: list[str]) -> dict[str, Any]:
    return {"role": "user", "content": [
        {"type": "text", "text": "Screenshot returned by the tool call above."},
        *({"type": "image_url", "image_url": {"url": url}} for url in images),
    ]}


def _anthropic_image(url: str) -> dict[str, Any]:
    media_type, data = split_image(url)
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}


def _gemini_image(url: str) -> dict[str, Any]:
    media_type, data = split_image(url)
    return {"inlineData": {"mimeType": media_type, "data": data}}


def _arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value or "{}")
    if not isinstance(value, dict):
        raise GatewayError("Provider tool arguments must be a JSON object")
    return value


def _sample(
    schema: dict[str, Any], root: dict[str, Any] | None = None,
    depth: int = 0, budget: list[int] | None = None,
) -> Any:
    budget = [2048] if budget is None else budget
    budget[0] -= 1
    if budget[0] < 0:
        raise GatewayError("Mock schema sample exceeds node limits")
    if depth > 16:
        raise GatewayError("Mock schema exceeds supported recursion depth")
    root = schema if root is None else root
    if "$ref" in schema:
        reference = schema["$ref"]
        if not reference.startswith("#/"):
            raise GatewayError("Only local schema references are supported")
        target: Any = root
        for part in reference[2:].split("/"):
            target = target[part.replace("~1", "/").replace("~0", "~")]
        return _sample(target, root, depth + 1, budget)
    for field in ("const", "default"):
        if field in schema:
            return schema[field]
    if "enum" in schema:
        return schema["enum"][0]
    for union in ("anyOf", "oneOf"):
        if union in schema:
            return _sample(schema[union][0], root, depth + 1, budget)
    kind = schema.get("type", "object")
    if isinstance(kind, list):
        kind = next((item for item in kind if item != "null"), "null")
    if kind == "object":
        return {
            key: _sample(value, root, depth + 1, budget)
            for key, value in schema.get("properties", {}).items()
        }
    if kind == "array":
        count = schema.get("minItems", 0)
        if count > 128:
            raise GatewayError("Mock schema sample exceeds array limits")
        return [_sample(schema.get("items", {}), root, depth + 1, budget) for _ in range(count)]
    if kind == "string":
        if schema.get("minLength", 0) > 4096:
            raise GatewayError("Mock schema sample exceeds string limits")
        formats = {"email": "sample@example.com", "date": "2026-01-01", "date-time": "2026-01-01T00:00:00Z"}
        value = formats.get(schema.get("format", ""), "sample")
        return value[:schema.get("maxLength", len(value))].ljust(schema.get("minLength", 0), "x")
    if kind in ("number", "integer"):
        value = schema.get("minimum", 0)
        if "exclusiveMinimum" in schema:
            value = schema["exclusiveMinimum"] + 1
        value = min(value, schema.get("maximum", value))
        return int(value) if kind == "integer" else float(value)
    return False if kind == "boolean" else None


LOCAL_EMBEDDINGS = "local-hash"
MAX_EMBEDDING_DIMENSIONS = 16_000


def _embedding_target() -> tuple[str, str] | None:
    model = os.getenv("EMBEDDING_MODEL")
    if not model:
        return None
    return Gateway._resolve(
        f"compatible:{model}" if ":" not in model and os.getenv("OPENAI_COMPATIBLE_BASE_URL")
        else model)


def embedding_model() -> str:
    """The configured embedding model as ``provider:name``, or the name of the local mock."""
    target = _embedding_target()
    return ":".join(target) if target else LOCAL_EMBEDDINGS


def embedding_dimensions() -> int | None:
    """The configured vector length; None accepts whatever length the model returns."""
    if not os.getenv("EMBEDDING_MODEL"):
        return LOCAL_DIMENSIONS
    value = os.getenv("EMBEDDING_DIMENSIONS")
    if not value:
        return None
    if not value.isdecimal() or not 1 <= int(value) <= MAX_EMBEDDING_DIMENSIONS:
        raise GatewayError(
            f"EMBEDDING_DIMENSIONS must be between 1 and {MAX_EMBEDDING_DIMENSIONS}")
    return int(value)


class Gateway:
    def __init__(
        self,
        *,
        policy: str = "cheapest",
        retries: int = 2,
        fallback_models: list[str] | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        timeout: float = 30.0,
        backoff: float = 0.1,
    ) -> None:
        if policy not in ("cheapest", "fastest", "best"):
            raise ValueError("Unknown routing policy")
        self.policy = policy
        self.retries = max(0, retries)
        self.fallback_models = fallback_models or []
        self.transport = transport
        self.timeout = timeout
        self.backoff = backoff

    @staticmethod
    def _available(provider: str) -> bool:
        if provider == "mock":
            return True
        allowed = allowed_providers()
        if allowed is not None and provider not in allowed:
            return False
        if provider == "compatible":
            return bool(os.getenv("OPENAI_COMPATIBLE_BASE_URL"))
        if provider == "ergo":
            # Bedrock needs an API key; a self-hosted server may need only its URL.
            return bool(os.getenv("ERGO_API_KEY") or os.getenv("ERGO_BASE_URL"))
        return bool(os.getenv(KEYS[provider]))

    def model_info(self, model: str) -> dict[str, Any]:
        provider, _ = self._resolve(model)
        catalog = _catalog()
        info = catalog.get(model, next(value for value in catalog.values() if value["provider"] == provider))
        return {"id": model, **info, "available": self._available(provider)}

    def list_models(self) -> list[dict[str, Any]]:
        return [self.model_info(model) for model in _catalog()]

    def route(self, policy: str | None = None) -> str:
        policy = policy or self.policy
        if policy not in ("cheapest", "fastest", "best"):
            raise ValueError("Unknown routing policy")
        catalog = _catalog()
        candidates = [name for name, info in catalog.items()
                      if name != "mock" and self._available(info["provider"])]
        if not candidates:
            return "mock"
        def score(name: str) -> float:
            info = catalog[name]
            if policy == "best":
                return -float(info["quality"])
            return float(info["speed"] if policy == "fastest" else info["input_price"] + info["output_price"])
        return min(candidates, key=score)

    @staticmethod
    def _resolve(model: str) -> tuple[str, str]:
        if model == "mock":
            return "mock", "mock"
        if ":" in model:
            provider, name = model.split(":", 1)
        elif model.startswith("claude"):
            provider, name = "anthropic", model
        elif model.startswith("gemini"):
            provider, name = "gemini", model
        else:
            provider, name = "openai", model
        if provider not in KEYS or not name:
            raise GatewayError("Unknown provider or empty model name")
        return provider, name

    def _candidates(self, model: str) -> list[str]:
        automatic = model in ("auto", "cheapest", "fastest", "best")
        primary = self.route(None if model == "auto" else model) if automatic else model
        alternatives = [
            name for name, info in _catalog().items()
            if name != "mock" and self._available(info["provider"])
        ] if automatic else []
        return list(dict.fromkeys([primary, *self.fallback_models, *alternatives]))

    def can_cache(self, model: str) -> bool:
        return all(self.supports_temperature(candidate) for candidate in self._candidates(model))

    def resolve_output_limit(self, request: ChatRequest) -> ChatRequest:
        if "max_tokens" in request.model_fields_set:
            return request
        limit = _ERGO_MAX_TOKENS if any(
            candidate.startswith("ergo:") for candidate in self._candidates(request.model)
        ) else request.max_tokens
        return request.model_copy(update={"max_tokens": limit})

    @staticmethod
    def supports_temperature(model: str) -> bool:
        provider, name = Gateway._resolve(model)
        legacy = _LEGACY_SAMPLING.get(provider)
        return legacy is None or bool(legacy.match(name))

    async def chat(self, request: ChatRequest) -> ChatResponse:
        request = self.resolve_output_limit(request)
        self._check_request_schemas(request)
        for model in self._candidates(request.model):
            for attempt in range(self.retries + 1):
                try:
                    response = await self._chat(request.model_copy(update={"model": model}))
                    if request.response_schema is not None and not response.tool_calls:
                        jsonschema.Draft202012Validator(
                            request.response_schema, registry=Registry(),
                        ).validate(json.loads(response.content))
                    return response
                except (httpx2.HTTPError, ValueError, KeyError, IndexError, TypeError,
                        jsonschema.ValidationError, jsonschema.SchemaError, Unresolvable,
                        RecursionError, GatewayError) as exc:
                    if not self._retryable(exc):
                        break
                    if attempt < self.retries:
                        await asyncio.sleep(self.backoff * 2**attempt)
        raise GatewayError("All configured model attempts failed") from None

    @staticmethod
    def _check_schema(schema: dict[str, Any]) -> None:
        """Bound schema work; regex and dynamic/recursive references are unsupported."""
        pending: list[tuple[Any, int]] = [(schema, 0)]
        nodes = 0
        size = 0
        while pending:
            value, depth = pending.pop()
            nodes += 1
            if depth > 32 or nodes > 2048:
                raise GatewayError("JSON schema exceeds nesting or node limits")
            if isinstance(value, dict):
                if len(value) + len(pending) > 2048:
                    raise GatewayError("JSON schema exceeds node limits")
                for keyword in ("$ref", "$dynamicRef", "$recursiveRef"):
                    if keyword in value:
                        reference = value[keyword]
                        if not isinstance(reference, str) or not reference.startswith("#"):
                            raise GatewayError("Only local schema references are supported")
                        if keyword != "$ref":
                            raise GatewayError("Dynamic and recursive schema references are not supported")
                if "pattern" in value or "patternProperties" in value:
                    raise GatewayError("Regex schema keywords are not supported")
                for key, child in value.items():
                    if not isinstance(key, str):
                        raise GatewayError("JSON schema keys must be strings")
                    size += len(key)
                    pending.append((child, depth + 1))
            elif isinstance(value, list):
                if len(value) + len(pending) > 2048:
                    raise GatewayError("JSON schema exceeds node limits")
                for child in value:
                    pending.append((child, depth + 1))
            elif isinstance(value, str):
                size += len(value)
            if size > 65536 or len(pending) > 2048:
                raise GatewayError("JSON schema exceeds size limits")
        try:
            if len(json.dumps(schema, allow_nan=False).encode("utf-8")) > 65536:
                raise GatewayError("JSON schema exceeds size limits")
            jsonschema.Draft202012Validator.check_schema(schema)
        except (jsonschema.SchemaError, ValueError, TypeError, RecursionError):
            raise GatewayError("Invalid JSON schema") from None

    def _check_request_schemas(self, request: ChatRequest) -> None:
        if request.response_schema is not None:
            self._check_schema(request.response_schema)
        for tool in request.tools:
            self._check_schema(tool.parameters)

    @staticmethod
    def _retryable(exc: Exception) -> bool:
        if isinstance(exc, httpx2.HTTPStatusError):
            return exc.response.status_code in (408, 409, 429) or exc.response.status_code >= 500
        return isinstance(exc, httpx2.TransportError)

    def _endpoint(self, provider: str, name: str, *, stream: bool = False) -> tuple[str, dict[str, str]]:
        key = os.getenv(KEYS[provider], "")
        allowed = allowed_providers()
        if allowed is not None and provider not in allowed:
            raise GatewayError("Provider is not allowed by SI_ALLOWED_PROVIDERS")
        if not self._available(provider):
            raise GatewayError("Provider is not configured")
        if provider == "anthropic":
            # Version 2026-10-21 rejects every sampling parameter; 2023-06-01 still lets older
            # Claude models honour temperature. Bedrock's Messages API documents 2023-06-01 too.
            base = os.getenv("ANTHROPIC_BASE_URL") or _ANTHROPIC_BASE_URL
            return f"{base.rstrip('/')}/messages", {
                "x-api-key": key, "anthropic-version": "2023-06-01",
            }
        if provider == "gemini":
            action = "streamGenerateContent?alt=sse" if stream else "generateContent"
            return f"https://generativelanguage.googleapis.com/v1beta/models/{name}:{action}", {
                "x-goog-api-key": key,
            }
        base = {
            "compatible": os.getenv("OPENAI_COMPATIBLE_BASE_URL", ""),
            "ergo": os.getenv("ERGO_BASE_URL") or _ERGO_BASE_URL,
        }.get(provider, "https://api.openai.com/v1")
        headers = {"Authorization": "Bearer " + key} if key else {}
        return f"{base.rstrip('/')}/chat/completions", headers

    def _payload(self, request: ChatRequest, provider: str, name: str) -> dict[str, Any]:
        legacy = _LEGACY_SAMPLING.get(provider)
        sampling = {"temperature": request.temperature} if legacy is None or legacy.match(name) else {}
        # OpenAI deprecated max_tokens (reasoning models reject it) and Bedrock documents
        # max_completion_tokens for Ergo; compatible servers may only know max_tokens.
        limit = "max_completion_tokens" if provider in ("openai", "ergo") else "max_tokens"
        common: dict[str, Any] = {
            "model": name, limit: request.max_tokens, **sampling,
            **_REQUEST_OPTIONS.get(f"{provider}:{name}", {}),
        }
        if provider == "ergo":
            # Bedrock rejects "none" because Ergo always reasons; "low" is the closest setting.
            common["reasoning_effort"] = os.getenv("ERGO_REASONING_EFFORT", "").strip() or "low"
        if provider in ("openai", "compatible", "ergo"):
            messages: list[dict[str, Any]] = []
            # Chat Completions tool messages are text-only, so screenshots from tool results
            # follow the block of tool messages in a user message.
            pending: list[str] = []
            for message in request.messages:
                if pending and message.role != "tool":
                    messages.append(_image_message(pending))
                    pending = []
                item: dict[str, Any] = {"role": message.role, "content": message.content}
                if message.images and provider == "ergo":
                    item["content"] = (message.content + "\n[Images omitted: this provider "
                                       "accepts text only]").strip()
                elif message.images and message.role == "tool":
                    pending.extend(message.images)
                elif message.images:
                    item["content"] = [{"type": "text", "text": message.content}, *(
                        {"type": "image_url", "image_url": {"url": url}} for url in message.images)]
                if message.tool_call_id:
                    item["tool_call_id"] = message.tool_call_id
                if message.tool_calls:
                    item["tool_calls"] = [{
                        "id": call.id, "type": "function", "function": {
                            "name": call.name, "arguments": json.dumps(call.arguments),
                        },
                    } for call in message.tool_calls]
                messages.append(item)
            if pending:
                messages.append(_image_message(pending))
            common["messages"] = messages
            if request.tools:
                common["tools"] = [{"type": "function", "function": {
                    "name": tool.name, "description": tool.description, "parameters": tool.parameters,
                }} for tool in request.tools]
            if request.response_schema is not None:
                common["response_format"] = {"type": "json_schema", "json_schema": {
                    "name": "response", "strict": True, "schema": request.response_schema,
                }}
            return common
        call_names = {call.id: call.name for message in request.messages for call in message.tool_calls or []}
        if provider == "anthropic":
            common["system"] = "\n".join(m.content for m in request.messages if m.role == "system")
            converted = []
            for message in request.messages:
                if message.role == "system":
                    continue
                blocks: list[dict[str, Any]] = []
                if message.role == "tool":
                    result: Any = message.content
                    if message.images:
                        result = [{"type": "text", "text": message.content},
                                  *map(_anthropic_image, message.images)]
                    blocks.append({"type": "tool_result", "tool_use_id": message.tool_call_id, "content": result})
                else:
                    if message.role == "assistant":
                        blocks.extend(block for block in message.thinking_blocks or []
                                      if block.get("type") in ("thinking", "redacted_thinking"))
                    if message.content:
                        blocks.append({"type": "text", "text": message.content})
                    blocks.extend(map(_anthropic_image, message.images or []))
                    blocks.extend({"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
                                  for c in message.tool_calls or [])
                converted.append({"role": "assistant" if message.role == "assistant" else "user", "content": blocks})
            common["messages"] = converted
            if request.tools:
                common["tools"] = [{"name": t.name, "description": t.description, "input_schema": t.parameters}
                                   for t in request.tools]
            if request.response_schema is not None:
                common["system"] += "\nReturn only JSON matching this schema: " + json.dumps(request.response_schema)
            return common
        contents = []
        for message in request.messages:
            if message.role == "system":
                continue
            parts: list[dict[str, Any]] = []
            if message.role == "tool":
                try:
                    result = json.loads(message.content)
                except ValueError:
                    result = {"result": message.content}
                parts.append({"functionResponse": {
                    "name": call_names.get(message.tool_call_id or "", message.tool_call_id or "tool"),
                    "response": result if isinstance(result, dict) else {"result": result},
                }})
                parts.extend(map(_gemini_image, message.images or []))
            else:
                if message.content:
                    parts.append({"text": message.content})
                parts.extend(map(_gemini_image, message.images or []))
                for index, call in enumerate(message.tool_calls or []):
                    part: dict[str, Any] = {"functionCall": {"name": call.name, "args": call.arguments}}
                    # Gemini 3+ rejects a step whose first call lacks a signature; calls created
                    # elsewhere (other providers, OpenAI-compatible clients) get the placeholder.
                    signature = call.signature or (_SKIP_SIGNATURE if index == 0 else None)
                    if signature:
                        part["thoughtSignature"] = signature
                    parts.append(part)
            contents.append({"role": "model" if message.role == "assistant" else "user", "parts": parts})
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"maxOutputTokens": request.max_tokens, **sampling},
        }
        system = "\n".join(m.content for m in request.messages if m.role == "system")
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        if request.tools:
            payload["tools"] = [{"functionDeclarations": [
                {"name": t.name, "description": t.description, "parametersJsonSchema": t.parameters}
                for t in request.tools
            ]}]
        if request.response_schema is not None:
            payload["generationConfig"].update({
                "responseMimeType": "application/json", "responseJsonSchema": request.response_schema,
            })
        return payload

    async def _chat(self, request: ChatRequest) -> ChatResponse:
        provider, name = self._resolve(request.model)
        if provider == "mock":
            return self._mock(request)
        url, headers = self._endpoint(provider, name)
        async with httpx2.AsyncClient(transport=self.transport, timeout=self.timeout) as client:
            response = await client.post(url, headers=headers, json=self._payload(request, provider, name))
            response.raise_for_status()
            data = response.json()
        calls: list[ToolCall] = []
        thinking: list[dict[str, Any]] = []
        if provider == "anthropic":
            content = "".join(block.get("text", "") for block in data["content"] if block["type"] == "text")
            calls = [ToolCall(id=b["id"], name=b["name"], arguments=_arguments(b["input"]))
                     for b in data["content"] if b["type"] == "tool_use"]
            # Newer Claude models, Sonnet 5.5 included, reject a thinking block whose conversation
            # prefix changed. Replay rebuilds the turn as thinking, text, then tool calls, so only
            # blocks that opened it keep their prefix; later ones are dropped, losing their reasoning
            # without an error.
            for block in data["content"]:
                if block["type"] not in ("thinking", "redacted_thinking"):
                    break
                thinking.append(block)
            usage = data.get("usage", {})
            input_tokens, output_tokens = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
        elif provider == "gemini":
            parts = data["candidates"][0]["content"].get("parts", [])
            content = "".join(p.get("text", "") for p in parts)
            response_id = uuid.uuid4().hex
            calls = [ToolCall(id=f"gemini-{response_id}-{i}", name=p["functionCall"]["name"],
                              arguments=_arguments(p["functionCall"].get("args", {})),
                              signature=p.get("thoughtSignature"))
                     for i, p in enumerate(parts) if "functionCall" in p]
            usage = data.get("usageMetadata", {})
            # Gemini reports thinking tokens apart from candidate tokens; both count as output.
            input_tokens = usage.get("promptTokenCount", 0)
            output_tokens = usage.get("candidatesTokenCount", 0) + usage.get("thoughtsTokenCount", 0)
        else:
            message = data["choices"][0]["message"]
            content = message.get("content") or ""
            calls = [ToolCall(id=c["id"], name=c["function"]["name"],
                              arguments=_arguments(c["function"]["arguments"]))
                     for c in message.get("tool_calls", [])]
            usage = data.get("usage", {})
            input_tokens, output_tokens = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
        info = self.model_info(request.model)
        cost = (input_tokens * info["input_price"] + output_tokens * info["output_price"]) / 1_000_000
        return ChatResponse(content=content, model=request.model, tool_calls=calls, thinking_blocks=thinking,
                            input_tokens=input_tokens, output_tokens=output_tokens, cost=cost)

    @staticmethod
    def _mock(request: ChatRequest) -> ChatResponse:
        last_user = next((i for i in range(len(request.messages) - 1, -1, -1)
                          if request.messages[i].role == "user"), -1)
        query = request.messages[last_user].content if last_user >= 0 else ""
        turn = request.messages[last_user + 1:]
        observations = [m.content for m in turn if m.role == "tool"]
        used = {c.name for m in turn for c in m.tool_calls or []}
        tools = {tool.name: tool for tool in request.tools}
        calls = []
        content = ""
        if "rag_search" in tools and "rag_search" not in used:
            calls = [ToolCall(id="mock-rag-search", name="rag_search", arguments={"query": query})]
        elif "calculator" in tools and "calculator" not in used and (
            match := re.search(r"(?<![\w.])-?\d+(?:\.\d+)?(?:\s*[+\-*/%]\s*-?\d+(?:\.\d+)?)+", query)
        ):
            calls = [ToolCall(id="mock-calculator", name="calculator", arguments={"expression": match.group().strip()})]
        elif "computer" in tools and "computer" not in used:
            # Open the first URL in the request, otherwise look at the current page.
            link = re.search(r"https?://[^\s<>\"')\]]+", query)
            action = {"type": "navigate", "url": link.group().rstrip(".,;:!?")} if link else {
                "type": "screenshot"}
            calls = [ToolCall(id="mock-computer", name="computer", arguments={"actions": [action]})]
        elif request.response_schema is not None:
            content = json.dumps(_sample(request.response_schema), sort_keys=True)
        elif observations:
            content = "Based on the tool results:\n" + "\n".join(observations)
        else:
            content = f"Mock response: {query}" if query else "Mock response: ready."
        return ChatResponse(
            content=content, model="mock", tool_calls=calls,
            input_tokens=sum((len(m.content) + 3) // 4 for m in request.messages),
            output_tokens=(len(content) + len(json.dumps([c.model_dump() for c in calls])) + 3) // 4,
        )

    async def stream(self, request: ChatRequest) -> AsyncIterator[str]:
        """Yield content deltas. Retry/fallback only before emitting any content."""
        request = self.resolve_output_limit(request)
        self._check_request_schemas(request)
        for model in self._candidates(request.model):
            for attempt in range(self.retries + 1):
                emitted = False
                try:
                    provider, name = self._resolve(model)
                    if provider == "mock":
                        content = (await self.chat(request.model_copy(update={"model": model}))).content
                        for offset in range(0, len(content), 24):
                            yield content[offset:offset + 24]
                        return
                    url, headers = self._endpoint(provider, name, stream=True)
                    payload = self._payload(request, provider, name)
                    if provider != "gemini":
                        payload["stream"] = True
                    async with (
                        httpx2.AsyncClient(transport=self.transport, timeout=self.timeout) as client,
                        client.stream("POST", url, headers=headers, json=payload) as response,
                    ):
                        response.raise_for_status()
                        async for event in self._events(response):
                            if "error" in event or event.get("type") == "error":
                                raise GatewayError("Provider reported a stream error")
                            if provider == "anthropic":
                                text = event.get("delta", {}).get("text", "")
                            elif provider == "gemini":
                                text = "".join(p.get("text", "") for candidate in event.get("candidates", [])
                                               for p in candidate.get("content", {}).get("parts", []))
                            else:
                                text = "".join(c.get("delta", {}).get("content") or ""
                                               for c in event.get("choices", []))
                            if text:
                                emitted = True
                                yield text
                    return
                except (httpx2.HTTPError, ValueError, KeyError, TypeError, GatewayError) as exc:
                    if emitted:
                        raise GatewayError("Provider stream interrupted after partial output") from None
                    if not self._retryable(exc):
                        break
                    if attempt < self.retries:
                        await asyncio.sleep(self.backoff * 2**attempt)
        raise GatewayError("All configured model streams failed") from None

    @staticmethod
    async def _events(response: httpx2.Response) -> AsyncIterator[dict[str, Any]]:
        lines: list[str] = []
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                lines.append(line[5:].lstrip())
            elif not line and lines:
                raw = "\n".join(lines)
                lines = []
                if raw == "[DONE]":
                    return
                yield json.loads(raw)
        if lines and "\n".join(lines) != "[DONE]":
            yield json.loads("\n".join(lines))

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        target = _embedding_target()
        if target is None:
            vectors = []
            for text in texts:
                digest = hashlib.shake_256(text.encode()).digest(128)
                vector = [int.from_bytes(digest[i:i + 2], "big") / 32767.5 - 1 for i in range(0, 128, 2)]
                norm = math.sqrt(sum(value * value for value in vector))
                vectors.append([value / norm for value in vector])
            return vectors
        provider, name = target
        dimensions = embedding_dimensions()
        if provider not in ("openai", "compatible"):
            raise GatewayError("Embeddings require an OpenAI-compatible provider")
        url, headers = self._endpoint(provider, name)
        url = url.removesuffix("/chat/completions") + "/embeddings"
        try:
            async with httpx2.AsyncClient(transport=self.transport, timeout=self.timeout) as client:
                body: dict[str, Any] = {"model": name, "input": texts}
                if dimensions:
                    # Only sent when asked for: many models have one fixed length and reject it.
                    body["dimensions"] = dimensions
                response = await client.post(url, headers=headers, json=body)
                response.raise_for_status()
                data = sorted(response.json()["data"], key=lambda row: row["index"])
                vectors = [row["embedding"] for row in data]
                if len(vectors) != len(texts) or [row["index"] for row in data] != list(range(len(texts))):
                    raise GatewayError("Embedding response count or indexes are invalid")
                expected = dimensions or len(vectors[0])
                if not 1 <= expected <= MAX_EMBEDDING_DIMENSIONS or any(
                        len(v) != expected
                        or any(not isinstance(x, (int, float)) or not math.isfinite(x) for x in v)
                        for v in vectors):
                    raise GatewayError(
                        f"Embedding vectors must contain {expected} finite numbers; check that "
                        "the model supports EMBEDDING_DIMENSIONS")
                return vectors
        except (httpx2.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise GatewayError("Embedding provider request failed") from exc
