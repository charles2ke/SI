import json
from typing import Any

import httpx2
import pytest

from si.models import (
    ChatRequest,
    Gateway,
    GatewayError,
    Message,
    ToolCall,
    ToolSpec,
    embedding_model,
)


def request(**kwargs):
    return ChatRequest(messages=[Message(role="user", content="Find notes and compute 2 + 3")], **kwargs)


@pytest.fixture(autouse=True)
def clear_credentials(monkeypatch):
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY",
                "OPENAI_COMPATIBLE_BASE_URL", "OPENAI_COMPATIBLE_API_KEY", "EMBEDDING_MODEL", "EMBEDDING_DIMENSIONS",
                "OPENAI_MODEL", "ANTHROPIC_MODEL", "GEMINI_MODEL", "OPENAI_COMPATIBLE_MODEL",
                "ERGO_API_KEY", "ERGO_BASE_URL", "ERGO_MODEL", "ERGO_REASONING_EFFORT",
                "ANTHROPIC_BASE_URL", "SI_ALLOWED_PROVIDERS"):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.asyncio
async def test_mock_tool_plan_and_final():
    gateway = Gateway()
    tools = [ToolSpec(name=name, description=name, parameters={"type": "object"})
             for name in ("calculator", "rag_search")]
    req = request(tools=tools)
    first = await gateway.chat(req)
    assert first.tool_calls[0].name == "rag_search"
    assert first.tool_calls[0].arguments == {"query": req.messages[0].content}
    req.messages.extend([
        Message(role="assistant", content="", tool_calls=first.tool_calls),
        Message(role="tool", content="Relevant notes", tool_call_id=first.tool_calls[0].id),
    ])
    second = await gateway.chat(req)
    assert second.tool_calls[0].arguments == {"expression": "2 + 3"}
    req.messages.extend([
        Message(role="assistant", content="", tool_calls=second.tool_calls),
        Message(role="tool", content="5", tool_call_id=second.tool_calls[0].id),
    ])
    final = await gateway.chat(req)
    assert not final.tool_calls
    assert "Relevant notes" in final.content and "5" in final.content
    assert final.cost == 0 and final.input_tokens > 0


@pytest.mark.asyncio
async def test_mock_structured_stream_and_embeddings():
    gateway = Gateway()
    schema = {"type": "object", "required": ["answer"], "properties": {
        "answer": {"type": "integer", "minimum": 3},
    }}
    response = await gateway.chat(request(response_schema=schema))
    assert json.loads(response.content) == {"answer": 3}
    assert "".join([chunk async for chunk in gateway.stream(request())]) == (await gateway.chat(request())).content
    vectors = await gateway.embed(["hello", "hello", "world"])
    assert vectors[0] == vectors[1] != vectors[2]
    assert len(vectors[0]) == 64
    assert sum(value * value for value in vectors[0]) == pytest.approx(1)
    assert await gateway.embed([]) == []


def test_routing(monkeypatch):
    gateway = Gateway()
    assert gateway.route() == "mock"
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    assert gateway.route("cheapest").startswith("openai:")
    assert gateway.route("fastest").startswith("openai:")
    assert gateway.route("best").startswith("anthropic:")
    assert gateway.model_info("openai:custom")["available"]
    assert len(gateway.list_models()) == 6


def test_cache_eligibility_uses_supported_sampling(monkeypatch):
    gateway = Gateway()
    assert gateway.can_cache("mock")
    assert gateway.can_cache("openai:gpt-6-luna")
    assert gateway.can_cache("anthropic:claude-sonnet-4-20250514")
    assert not gateway.can_cache("anthropic:claude-sonnet-5-5")
    assert gateway.can_cache("gemini:gemini-2.5-flash")
    assert not gateway.can_cache("gemini:gemini-3.5-flash-lite")
    assert not gateway.can_cache("ergo:global.amazon.ergo-1.0")

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    assert not gateway.can_cache("auto")


@pytest.mark.parametrize(("provider", "env", "policy"), [
    ("openai", "OPENAI_MODEL", "fastest"),
    ("anthropic", "ANTHROPIC_MODEL", "best"),
    ("gemini", "GEMINI_MODEL", "cheapest"),
    ("ergo", "ERGO_MODEL", "cheapest"),
    ("compatible", "OPENAI_COMPATIBLE_MODEL", "cheapest"),
])
@pytest.mark.asyncio
async def test_provider_catalog_defaults_are_environment_configurable(monkeypatch, provider, env, policy):
    monkeypatch.setenv(env, "account-supported-model")
    if provider == "compatible":
        monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://local.example/v1")
    else:
        monkeypatch.setenv(f"{provider.upper()}_API_KEY", "test-key")
    def handle(req):
        payload = json.loads(req.content)
        if provider == "gemini":
            assert "account-supported-model:generateContent" in str(req.url)
            assert "temperature" not in payload["generationConfig"]
            return httpx2.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})
        assert payload["model"] == "account-supported-model"
        if provider == "anthropic":
            assert "temperature" not in payload and "thinking" not in payload
            return httpx2.Response(200, json={"content": [{"type": "text", "text": "ok"}]})
        if provider == "ergo":  # Ergo payload rules are covered by the Ergo tests.
            return httpx2.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        limit = "max_completion_tokens" if provider == "openai" else "max_tokens"
        assert {"max_tokens", "max_completion_tokens"} & set(payload) == {limit}
        assert payload[limit] == 512 and payload["temperature"] == 0
        assert "reasoning_effort" not in payload
        return httpx2.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
    gateway = Gateway(transport=httpx2.MockTransport(handle))
    expected = f"{provider}:account-supported-model"
    assert gateway.route(policy) == expected
    assert expected in {item["id"] for item in gateway.list_models()}
    assert gateway.model_info(expected)["provider"] == provider
    response = await gateway.chat(request(model="auto"))
    assert response.model == expected
    assert response.content == "ok"


@pytest.mark.asyncio
async def test_openai_payload_usage_and_function_result(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    def handle(req):
        data = json.loads(req.content)
        assert req.headers["Authorization"] == "Bearer " + "test-key"
        assert data["messages"][-1] == {"role": "tool", "content": "5", "tool_call_id": "calc-1"}
        assert data["messages"][-2]["tool_calls"][0]["function"]["arguments"] == '{"expression": "2+3"}'
        assert data["tools"][0]["function"]["parameters"]["type"] == "object"
        assert data["response_format"]["json_schema"]["schema"] == {"type": "object"}
        assert data["reasoning_effort"] == "none" and data["temperature"] == 0
        assert data["max_completion_tokens"] == 512 and "max_tokens" not in data
        return httpx2.Response(200, json={"choices": [{"message": {
            "content": None, "tool_calls": [{
                "id": "calc-2", "function": {"name": "calculator", "arguments": '{"expression":"3+4"}'},
            }],
        }}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    req = request(
        model="openai:gpt-6-luna", response_schema={"type": "object"},
        tools=[ToolSpec(name="calculator", description="math", parameters={"type": "object"})],
    )
    req.messages += [
        Message(role="assistant", content="", tool_calls=[ToolCall(id="calc-1", name="calculator", arguments={"expression": "2+3"})]),
        Message(role="tool", content="5", tool_call_id="calc-1"),
    ]
    response = await Gateway(transport=httpx2.MockTransport(handle)).chat(req)
    assert response.tool_calls[0].arguments == {"expression": "3+4"}
    assert response.content == ""
    assert response.input_tokens == 10 and response.output_tokens == 5
    assert response.cost == pytest.approx(3.5 / 1_000_000)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["anthropic", "gemini"])
async def test_provider_function_normalization(monkeypatch, provider):
    monkeypatch.setenv(f"{provider.upper()}_API_KEY", "test-key")
    def handle(req):
        data = json.loads(req.content)
        if provider == "anthropic":
            assert data["messages"][-1]["content"][0]["type"] == "tool_result"
            assert data["tools"][0]["input_schema"] == {"type": "object"}
            return httpx2.Response(200, json={
                "content": [{"type": "text", "text": "done"}, {
                    "type": "tool_use", "id": "a1", "name": "calculator", "input": {"expression": "1+1"},
                }], "usage": {"input_tokens": 2, "output_tokens": 3},
            })
        assert data["contents"][-1]["parts"][0]["functionResponse"]["name"] == "calculator"
        assert data["generationConfig"]["responseMimeType"] == "application/json"
        assert data["generationConfig"]["responseJsonSchema"] == {"type": "object"}
        assert data["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"] == {"type": "object"}
        return httpx2.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": "done"}, {
                "functionCall": {"name": "calculator", "args": {"expression": "1+1"}},
            }]}}], "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 1, "thoughtsTokenCount": 2},
        })
    req = request(model=f"{provider}:custom", response_schema={"type": "object"},
                  tools=[ToolSpec(name="calculator", description="math", parameters={"type": "object"})])
    req.messages += [
        Message(role="assistant", content="", tool_calls=[ToolCall(id="c1", name="calculator", arguments={})]),
        Message(role="tool", content="2", tool_call_id="c1"),
    ]
    response = await Gateway(transport=httpx2.MockTransport(handle)).chat(req)
    assert response.content == "done"
    assert response.tool_calls[0].name == "calculator"
    assert response.input_tokens == 2 and response.output_tokens == 3


@pytest.mark.parametrize(("model", "sampled"), [
    ("anthropic:claude-sonnet-5-5", False), ("anthropic:claude-opus-4-7", False),
    ("anthropic:claude-sonnet-4-6", True), ("anthropic:claude-haiku-4-5-20251001", True),
    ("anthropic:claude-sonnet-4-20250514", True), ("anthropic:claude-3-5-haiku-20241022", True),
    ("gemini:gemini-3.5-flash-lite", False), ("gemini:gemini-2.5-flash", True),
    ("ergo:global.amazon.ergo-1.0", False),
])
def test_temperature_sent_only_to_models_that_honour_it(model, sampled):
    provider, name = model.split(":")
    payload = Gateway()._payload(request(temperature=0.2), provider, name)
    assert ("temperature" in (payload["generationConfig"] if provider == "gemini" else payload)) is sampled


@pytest.mark.asyncio
async def test_ergo_defaults_to_bedrock_with_a_reasoning_budget(monkeypatch):
    monkeypatch.setenv("ERGO_API_KEY", "test-key")
    payloads = []
    def handle(req):
        assert str(req.url) == "https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1/chat/completions"
        assert req.headers["Authorization"] == "Bearer " + "test-key"
        payloads.append(json.loads(req.content))
        return httpx2.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                          "usage": {"prompt_tokens": 1000, "completion_tokens": 2000}})
    gateway = Gateway(transport=httpx2.MockTransport(handle))
    response = await gateway.chat(request(model="ergo:global.amazon.ergo-1.0"))
    await gateway.chat(request(model="ergo:global.amazon.ergo-1.0", max_tokens=1024))
    # Reasoning counts toward the limit: unset max_tokens gets 8,192, explicit limits are kept.
    assert [payload["max_completion_tokens"] for payload in payloads] == [8192, 1024]
    assert all("max_tokens" not in payload and payload["reasoning_effort"] == "low" for payload in payloads)
    assert response.content == "ok"
    assert response.cost == pytest.approx((1000 * 1.0 + 2000 * 3.0) / 1_000_000)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("limit,expected", [(None, 8192), (512, 512), (1024, 1024)])
async def test_ergo_fallback_uses_resolved_limit_for_every_attempt(monkeypatch, stream, limit, expected):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("ERGO_API_KEY", "test-key")
    payloads = []

    def handle(req):
        payloads.append(json.loads(req.content))
        if req.url.host == "api.openai.com":
            return httpx2.Response(500)
        if stream:
            return httpx2.Response(200, text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')
        return httpx2.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    gateway = Gateway(transport=httpx2.MockTransport(handle), retries=0)
    req = request(model="auto", **({} if limit is None else {"max_tokens": limit}))
    if stream:
        assert "".join([chunk async for chunk in gateway.stream(req)]) == "ok"
    else:
        assert (await gateway.chat(req)).content == "ok"
    assert [payload["max_completion_tokens"] for payload in payloads] == [expected, expected]


def test_output_limit_resolution_includes_explicit_fallbacks():
    gateway = Gateway(fallback_models=["ergo:custom"])
    assert gateway.resolve_output_limit(request(model="mock")).max_tokens == 8192
    assert gateway.resolve_output_limit(request(model="mock", max_tokens=512)).max_tokens == 512
    assert Gateway().resolve_output_limit(request(model="mock")).max_tokens == 512


@pytest.mark.asyncio
async def test_ergo_self_hosted_url_and_reasoning_effort(monkeypatch):
    monkeypatch.setenv("ERGO_BASE_URL", "http://ergo.internal:8000/v1/")
    monkeypatch.setenv("ERGO_REASONING_EFFORT", "high")
    def handle(req):
        assert str(req.url) == "http://ergo.internal:8000/v1/chat/completions"
        assert "Authorization" not in req.headers
        data = json.loads(req.content)
        assert data["reasoning_effort"] == "high"
        assert data["tools"][0]["function"]["name"] == "calculator"
        assert data["response_format"]["json_schema"]["schema"] == {"type": "object"}
        return httpx2.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
    gateway = Gateway(transport=httpx2.MockTransport(handle))
    # A base URL alone configures Ergo, for servers that need no key.
    assert gateway.route("best") == "ergo:global.amazon.ergo-1.0"
    response = await gateway.chat(request(
        model="best", response_schema={"type": "object"},
        tools=[ToolSpec(name="calculator", description="math", parameters={"type": "object"})],
    ))
    assert response.model == "ergo:global.amazon.ergo-1.0" and response.content == "{}"


@pytest.mark.asyncio
async def test_anthropic_default_replays_thinking_blocks(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    thinking = [{"type": "thinking", "thinking": "", "signature": "sig"}, {"type": "redacted_thinking", "data": "x"}]
    text = {"type": "text", "text": "checking"}
    late = {"type": "thinking", "thinking": "", "signature": "late"}
    tool_use = {"type": "tool_use", "id": "t1", "name": "calculator", "input": {"expression": "1+1"}}
    payloads = []
    def handle(req):
        payloads.append(json.loads(req.content))
        return httpx2.Response(200, json={"content": [*thinking, text, late, tool_use]})
    gateway = Gateway(transport=httpx2.MockTransport(handle))
    req = request(model="anthropic:claude-sonnet-5-5")
    first = await gateway.chat(req)
    # A block after text would get a different prefix in the rebuilt turn, so it is not kept.
    assert first.thinking_blocks == thinking and first.content == "checking"
    req.messages += [
        Message(role="assistant", content=first.content, tool_calls=first.tool_calls,
                thinking_blocks=[*first.thinking_blocks, {"type": "document"}]),
        Message(role="tool", content="2", tool_call_id="t1"),
    ]
    await gateway.chat(req)
    assert payloads[0]["thinking"] == {"type": "between_tools"} and "temperature" not in payloads[0]
    assert payloads[1]["messages"][1] == {"role": "assistant", "content": [*thinking, text, tool_use]}


@pytest.mark.asyncio
async def test_gemini_thought_signatures_round_trip(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    payloads = []
    def handle(req):
        payloads.append(json.loads(req.content))
        return httpx2.Response(200, json={"candidates": [{"content": {"parts": [
            {"functionCall": {"name": "calculator", "args": {"expression": "1+1"}}, "thoughtSignature": "c2ln"},
            {"functionCall": {"name": "calculator", "args": {"expression": "2+2"}}},
        ]}}]})
    gateway = Gateway(transport=httpx2.MockTransport(handle))
    req = request(model="gemini:gemini-3.5-flash-lite")
    req.messages += [
        Message(role="assistant", content="", tool_calls=[ToolCall(id="other-1", name="calculator")]),
        Message(role="tool", content="5", tool_call_id="other-1"),
    ]
    first = await gateway.chat(req)
    assert [call.signature for call in first.tool_calls] == ["c2ln", None]
    req.messages += [
        Message(role="assistant", content="", tool_calls=first.tool_calls),
        *[Message(role="tool", content="2", tool_call_id=call.id) for call in first.tool_calls],
    ]
    await gateway.chat(req)
    assert payloads[0]["contents"][1]["parts"][0]["thoughtSignature"] == "skip_thought_signature_validator"
    signed, parallel = payloads[1]["contents"][3]["parts"]
    assert signed["thoughtSignature"] == "c2ln" and "thoughtSignature" not in parallel


@pytest.mark.asyncio
async def test_retries_fallback_and_safe_errors(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    attempts = []
    def handle(req):
        attempts.append(req)
        return httpx2.Response(503, text="private provider response")
    gateway = Gateway(transport=httpx2.MockTransport(handle), retries=1, backoff=0, fallback_models=["mock"])
    assert (await gateway.chat(request(model="openai:test"))).model == "mock"
    assert len(attempts) == 2
    with pytest.raises(GatewayError, match="All configured"):
        await Gateway(transport=httpx2.MockTransport(handle), retries=0).chat(request(model="openai:test"))


@pytest.mark.asyncio
async def test_no_retry_on_auth_error(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    attempts = []
    def handle(req):
        attempts.append(req)
        return httpx2.Response(401)
    with pytest.raises(GatewayError):
        await Gateway(transport=httpx2.MockTransport(handle), retries=3).chat(request(model="openai:test"))
    assert len(attempts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "anthropic", "gemini", "ergo"])
async def test_real_stream_payload_and_deltas(monkeypatch, provider):
    monkeypatch.setenv(f"{provider.upper()}_API_KEY", "test-key")
    def handle(req):
        data = json.loads(req.content)
        events: list[dict[str, Any]]
        if provider == "anthropic":
            assert data["stream"] is True
            events = [{"type": "content_block_delta", "delta": {"text": text}} for text in ("one", "two")]
        elif provider == "gemini":
            assert "alt=sse" in str(req.url)
            events = [{"candidates": [{"content": {"parts": [{"text": text}]}}]} for text in ("one", "two")]
        else:
            assert data["stream"] is True
            events = [{"choices": [{"delta": {"content": text}}]} for text in ("one", "two")]
        return httpx2.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n")
    chunks = [chunk async for chunk in Gateway(transport=httpx2.MockTransport(handle)).stream(request(model=f"{provider}:test"))]
    assert chunks == ["one", "two"]


@pytest.mark.asyncio
async def test_compatible_embedding_dimensions_and_order(monkeypatch):
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://local.example/v1")
    monkeypatch.setenv("EMBEDDING_MODEL", "compatible:embed")
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "64")
    requests = []
    def handle(req):
        assert str(req.url) == "https://local.example/v1/embeddings"
        assert json.loads(req.content)["dimensions"] == 64
        requests.append(req)
        return httpx2.Response(200, json={"data": [
            {"index": 1, "embedding": [1.0] * 64}, {"index": 0, "embedding": [0.0] * 64},
        ]})
    assert await Gateway(transport=httpx2.MockTransport(handle)).embed(["a", "b"]) == [[0.0] * 64, [1.0] * 64]
    transport = httpx2.MockTransport(lambda req: httpx2.Response(200, json={
        "data": [{"index": 0, "embedding": [1.0] * 128}],
    }))
    with pytest.raises(GatewayError, match="64 finite"):
        await Gateway(transport=transport).embed(["a"])


@pytest.mark.asyncio
async def test_remote_json_schema_is_rejected_without_network():
    with pytest.raises(GatewayError, match="local schema"):
        await Gateway().chat(request(response_schema={"$ref": "https://example.com/schema"}))


@pytest.mark.asyncio
@pytest.mark.parametrize("keyword", ["$ref", "$dynamicRef", "$recursiveRef"])
@pytest.mark.parametrize("location", ["root", "properties", "defs", "array"])
@pytest.mark.parametrize("target", ["response", "tool"])
@pytest.mark.parametrize("mode", ["chat", "stream"])
async def test_nested_remote_schema_refs_never_fetch(monkeypatch, keyword, location, target, mode):
    def unexpected_network(*args, **kwargs):
        raise AssertionError("Untrusted schema caused a network request")
    monkeypatch.setattr("urllib.request.urlopen", unexpected_network)
    monkeypatch.setattr("socket.create_connection", unexpected_network)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    remote: dict[str, Any] = {keyword: "https://untrusted.example/schema"}
    schema = {
        "root": remote,
        "properties": {"type": "object", "properties": {"value": remote}},
        "defs": {"type": "object", "$defs": {"unused": remote}},
        "array": {"type": "array", "items": {"allOf": [remote]}},
    }[location]
    options: dict[str, Any] = {"response_schema": schema} if target == "response" else {
        "tools": [ToolSpec(name="tool", description="test", parameters=schema)],
    }
    req = request(model="openai:test", **options)
    gateway = Gateway(transport=httpx2.MockTransport(unexpected_network))
    with pytest.raises(GatewayError, match="Only local schema"):
        if mode == "chat":
            await gateway.chat(req)
        else:
            _ = [chunk async for chunk in gateway.stream(req)]


@pytest.mark.parametrize("schema", [
    {"description": "x" * 65537},
    {"description": "é" * 20000},
    {"enum": list(range(2050))},
])
def test_schema_size_and_node_bounds(schema):
    with pytest.raises(GatewayError, match="limits"):
        Gateway._check_schema(schema)


@pytest.mark.parametrize("cyclic", [False, True])
def test_schema_depth_and_cycles_are_bounded(cyclic):
    schema: dict[str, Any] = {"type": "object"}
    nested = schema
    for _ in range(40):
        child: dict[str, Any] = {}
        nested["properties"] = {"nested": child}
        nested = child
    if cyclic:
        nested["loop"] = schema
    with pytest.raises(GatewayError, match="nesting"):
        Gateway._check_schema(schema)


@pytest.mark.asyncio
async def test_local_schema_refs_work_without_fetch(monkeypatch):
    def unexpected_network(*args, **kwargs):
        raise AssertionError("Local schema should not fetch resources")
    monkeypatch.setattr("urllib.request.urlopen", unexpected_network)
    schema = {"type": "object", "$defs": {"answer": {"type": "integer", "minimum": 7}},
              "properties": {"answer": {"$ref": "#/$defs/answer"}}, "required": ["answer"]}
    assert json.loads((await Gateway().chat(request(response_schema=schema))).content) == {"answer": 7}


@pytest.mark.asyncio
@pytest.mark.parametrize("schema", [
    {"type": "array", "minItems": 10**9},
    {"type": "string", "minLength": 10**9},
])
async def test_mock_schema_cannot_allocate_unbounded_samples(schema):
    with pytest.raises(GatewayError):
        await Gateway().chat(request(response_schema=schema))


@pytest.mark.asyncio
async def test_gemini_tool_ids_are_unique_across_responses(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    payload = {"candidates": [{"content": {"parts": [
        {"functionCall": {"name": "calculator", "args": {"expression": "1+1"}}},
        {"functionCall": {"name": "calculator", "args": {"expression": "2+2"}}},
    ]}}]}
    gateway = Gateway(transport=httpx2.MockTransport(lambda req: httpx2.Response(200, json=payload)))
    first = await gateway.chat(request(model="gemini:test"))
    second = await gateway.chat(request(model="gemini:test"))
    identifiers = [call.id for response in (first, second) for call in response.tool_calls]
    assert len(identifiers) == len(set(identifiers)) == 4
    assert all(identifier.startswith("gemini-") for identifier in identifiers)
    assert first.tool_calls[0].name == second.tool_calls[0].name == "calculator"
    assert first.tool_calls[0].arguments == second.tool_calls[0].arguments == {"expression": "1+1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("schema", [
    {"$dynamicAnchor": "node", "$dynamicRef": "#node"},
    {"$recursiveAnchor": True, "$recursiveRef": "#"},
    {"type": "string", "pattern": "(a+)+$"},
    {"type": "object", "patternProperties": {"(a+)+$": {"type": "string"}}},
    {"type": "object", "$defs": {"unused": {"pattern": "a*a*a*a*b"}}},
])
@pytest.mark.parametrize("target", ["response", "tool"])
async def test_unsafe_schema_features_rejected_before_provider(monkeypatch, schema, target):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    def unexpected_network(req):
        raise AssertionError("Unsafe schema reached a provider")
    options: dict[str, Any] = {"response_schema": schema} if target == "response" else {
        "tools": [ToolSpec(name="tool", description="test", parameters=schema)],
    }
    gateway = Gateway(transport=httpx2.MockTransport(unexpected_network))
    with pytest.raises(GatewayError, match="not supported"):
        await gateway.chat(request(model="openai:test", **options))


@pytest.mark.asyncio
async def test_automatic_routing_falls_back_to_other_configured_provider(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    def handle(req):
        if "openai" in req.url.host:
            return httpx2.Response(503)
        return httpx2.Response(200, json={"candidates": [{"content": {"parts": [{"text": "fallback"}]}}]})
    result = await Gateway(transport=httpx2.MockTransport(handle), retries=0).chat(request(model="cheapest"))
    assert result.model.startswith("gemini:")
    assert result.content == "fallback"


@pytest.mark.asyncio
async def test_stream_does_not_silently_hide_provider_error(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    body = 'data: {"error": {"message": "private"}}\n\n'
    transport = httpx2.MockTransport(lambda req: httpx2.Response(200, text=body))
    with pytest.raises(GatewayError, match="streams failed"):
        _ = [chunk async for chunk in Gateway(transport=transport).stream(request(model="openai:test"))]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_anthropic_default_endpoint_is_unchanged(monkeypatch, stream):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    def handle(req):
        assert str(req.url) == "https://api.anthropic.com/v1/messages"
        assert (req.headers["x-api-key"], req.headers["anthropic-version"]) == ("test-key", "2023-06-01")
        if stream:
            return httpx2.Response(200, text='data: {"type": "content_block_delta", "delta": {"text": "ok"}}\n\n')
        return httpx2.Response(200, json={"content": [{"type": "text", "text": "ok"}]})
    gateway = Gateway(transport=httpx2.MockTransport(handle), retries=0)
    if stream:
        assert [chunk async for chunk in gateway.stream(request(model="anthropic:test"))] == ["ok"]
    else:
        assert (await gateway.chat(request(model="anthropic:test"))).content == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_anthropic_base_url_targets_bedrock_messages_api(monkeypatch, stream):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "bedrock-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://bedrock-runtime.us-east-1.amazonaws.com/anthropic/v1/")
    monkeypatch.setenv("ANTHROPIC_MODEL", "us.anthropic.claude-sonnet-5")
    def handle(req):
        assert str(req.url) == "https://bedrock-runtime.us-east-1.amazonaws.com/anthropic/v1/messages"
        assert (req.headers["x-api-key"], req.headers["anthropic-version"]) == ("bedrock-key", "2023-06-01")
        payload = json.loads(req.content)
        assert payload["model"] == "us.anthropic.claude-sonnet-5" and payload.get("stream", False) is stream
        assert "temperature" not in payload and "thinking" not in payload
        if stream:
            return httpx2.Response(200, text='data: {"type": "content_block_delta", "delta": {"text": "ok"}}\n\n')
        return httpx2.Response(200, json={"content": [{"type": "text", "text": "ok"}]})
    gateway = Gateway(transport=httpx2.MockTransport(handle), retries=0)
    assert gateway.route("best") == "anthropic:us.anthropic.claude-sonnet-5"
    if stream:
        assert [chunk async for chunk in gateway.stream(request(model="best"))] == ["ok"]
    else:
        assert (await gateway.chat(request(model="best"))).content == "ok"


def configure_every_provider(monkeypatch):
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "ERGO_API_KEY"):
        monkeypatch.setenv(key, "test-key")
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://factory.internal/v1")


def test_allowlist_limits_listing_and_routing(monkeypatch):
    configure_every_provider(monkeypatch)
    gateway = Gateway()
    assert {item["provider"] for item in gateway.list_models() if item["available"]} == {
        "mock", "openai", "anthropic", "gemini", "ergo", "compatible"}
    monkeypatch.setenv("SI_ALLOWED_PROVIDERS", " Anthropic , compatible")
    assert {item["provider"] for item in gateway.list_models() if item["available"]} == {
        "mock", "anthropic", "compatible"}
    assert not gateway.model_info("openai:gpt-6-luna")["available"]
    assert gateway.route("cheapest").startswith("compatible:")
    assert gateway.route("fastest").startswith("compatible:")
    assert gateway.route("best").startswith("anthropic:")
    # No allowed provider is configured: routing uses the in-process mock, as with no keys.
    monkeypatch.setenv("SI_ALLOWED_PROVIDERS", "ergo")
    monkeypatch.delenv("ERGO_API_KEY")
    assert gateway.route("cheapest") == "mock"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model", ["auto", "cheapest", "fastest", "best", "openai:gpt-6-luna",
                                   "gemini:test", "ergo:test", "claude-test"])
async def test_allowlist_blocks_every_request_outside_it(monkeypatch, stream, model):
    configure_every_provider(monkeypatch)
    monkeypatch.setenv("SI_ALLOWED_PROVIDERS", "compatible")
    hosts = []
    def handle(req):
        hosts.append(req.url.host)
        if stream:
            return httpx2.Response(200, text='data: {"choices": [{"delta": {"content": "ok"}}]}\n\n')
        return httpx2.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
    # Disallowed explicit models and fallbacks are skipped without any network call.
    gateway = Gateway(transport=httpx2.MockTransport(handle), retries=0,
                      fallback_models=["anthropic:test", "openai:test", "compatible:local"])
    if stream:
        assert [chunk async for chunk in gateway.stream(request(model=model))] == ["ok"]
    else:
        assert (await gateway.chat(request(model=model))).model.startswith("compatible:")
    assert hosts == ["factory.internal"]


@pytest.mark.asyncio
async def test_allowlist_without_allowed_fallback_fails_closed(monkeypatch):
    configure_every_provider(monkeypatch)
    monkeypatch.setenv("SI_ALLOWED_PROVIDERS", "anthropic")
    def unexpected_network(req):
        raise AssertionError(f"Unexpected provider call to {req.url.host}")
    gateway = Gateway(transport=httpx2.MockTransport(unexpected_network), retries=2,
                      fallback_models=["openai:test", "gemini:test"])
    with pytest.raises(GatewayError, match="All configured model attempts"):
        await gateway.chat(request(model="openai:gpt-6-luna"))
    with pytest.raises(GatewayError, match="All configured model streams"):
        _ = [chunk async for chunk in gateway.stream(request(model="ergo:test"))]


@pytest.mark.asyncio
async def test_embeddings_accept_the_models_own_length(monkeypatch):
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://local.example/v1")
    monkeypatch.setenv("EMBEDDING_MODEL", "nomic-embed-text")
    monkeypatch.delenv("EMBEDDING_DIMENSIONS", raising=False)
    rows = [[0.5] * 768, [0.1] * 768]

    def handle(req):
        assert "dimensions" not in json.loads(req.content)
        return httpx2.Response(200, json={"data": [
            {"index": index, "embedding": row} for index, row in enumerate(rows)]})
    gateway = Gateway(transport=httpx2.MockTransport(handle))
    assert [len(vector) for vector in await gateway.embed(["a", "b"])] == [768, 768]
    assert embedding_model() == "compatible:nomic-embed-text"
    rows[1] = [0.1] * 767
    with pytest.raises(GatewayError, match="768 finite"):
        await gateway.embed(["a", "b"])
    monkeypatch.setenv("EMBEDDING_DIMENSIONS", "20000")
    with pytest.raises(GatewayError, match="between 1 and 16000"):
        await gateway.embed(["a", "b"])


@pytest.mark.parametrize("configured_model", ["openai:text-embedding-3-small", "text-embedding-3-small"])
async def test_allowlist_blocks_embeddings_outside_it(monkeypatch, configured_model):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("EMBEDDING_MODEL", configured_model)
    monkeypatch.setenv("SI_ALLOWED_PROVIDERS", "anthropic,compatible")
    def unexpected_network(req):
        raise AssertionError(f"Unexpected provider call to {req.url.host}")
    with pytest.raises(GatewayError, match="not allowed by SI_ALLOWED_PROVIDERS"):
        await Gateway(transport=httpx2.MockTransport(unexpected_network)).embed(["a"])


@pytest.mark.asyncio
async def test_allowlist_permits_in_factory_embeddings(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "http://embeddings.factory.internal:8000/v1")
    monkeypatch.setenv("EMBEDDING_MODEL", "embed")
    monkeypatch.setenv("SI_ALLOWED_PROVIDERS", "compatible")
    def handle(req):
        assert str(req.url) == "http://embeddings.factory.internal:8000/v1/embeddings"
        return httpx2.Response(200, json={"data": [{"index": 0, "embedding": [0.5] * 64}]})
    assert await Gateway(transport=httpx2.MockTransport(handle)).embed(["a"]) == [[0.5] * 64]
