import copy
import json
import time
from dataclasses import replace

from sqlalchemy import select

from si.config import settings
from si.db import Span
from si.main import app

VIEWER = {"x-api-key": "viewer"}
OTHER = {"x-api-key": "other"}
URL = "/v1/otel/traces"
TRACE = "0af7651916cd43dd8448eb211c80319c"


def attribute(key, value):
    kind = "intValue" if isinstance(value, int) else "stringValue"
    return {"key": key, "value": {kind: str(value)}}


def payload(*spans):
    return {"resourceSpans": [{
        "resource": {"attributes": [attribute("service.name", "shop")]},
        "scopeSpans": [{"scope": {"name": "langchain"}, "spans": list(spans)}]}]}


def span(identity="b7ad6b7169203331", **changes):
    end = time.time_ns()
    return {"traceId": TRACE, "spanId": identity, "name": "ChatOpenAI", "kind": 1,
            "startTimeUnixNano": str(end - 250_000_000), "endTimeUnixNano": str(end),
            "attributes": [attribute("gen_ai.usage.input_tokens", 7),
                           attribute("gen_ai.usage.output_tokens", 5),
                           attribute("input.value", "secret question\x00")],
            "status": {}, **changes}


def test_received_spans_form_one_trace_and_are_stored_once(client, database):
    child = span("00f067aa0ba902b7", parentSpanId="b7ad6b7169203331", name="tool",
                 attributes=[], status={"code": 2, "message": "Tool timed out"})
    body = payload(span(), child)
    assert client.post(URL, json=body, headers=VIEWER).status_code == 403
    for _ in range(2):  # Exporters resend a batch when the answer is lost.
        response = client.post(URL, json=body)
        assert (response.status_code, response.json()) == (200, {"partialSuccess": {}})
    stored = {item["name"]: item for item in client.get("/v1/traces", params={"run_id": TRACE}).json()}
    assert set(stored) == {"ChatOpenAI", "tool"}
    parent = stored["ChatOpenAI"]
    assert (parent["kind"], parent["tokens"], parent["cost"]) == ("external", 12, 0)
    assert round(parent["latency_ms"]) == 250
    assert parent["inputs"]["service"] == "shop"
    assert parent["inputs"]["attributes"]["input.value"] == "secret question"
    assert stored["tool"]["inputs"]["parent_span_id"] == "b7ad6b7169203331"
    assert stored["tool"]["outputs"] == {"error": "Tool timed out"}
    assert client.get("/v1/traces", params={"run_id": TRACE}, headers=OTHER).json() == []
    # The same IDs from another project are that project's own spans.
    assert client.post(URL, json=body, headers=OTHER).status_code == 200
    assert len(client.get("/v1/traces", params={"run_id": TRACE}, headers=OTHER).json()) == 2

    exported = client.get(URL, params={"run_id": TRACE}).json()
    spans = {item["spanId"]: item for item in exported["resourceSpans"][0]["scopeSpans"][0]["spans"]}
    assert spans["00f067aa0ba902b7"]["parentSpanId"] == "b7ad6b7169203331"
    assert {item["traceId"] for item in spans.values()} == {TRACE}
    with database() as session:
        received = session.scalars(select(Span).where(Span.kind == "external")).all()
        assert all(item.otlp_exported for item in received)  # Never pushed back out.


def test_otlp_request_schema_accepts_standard_resource_fields():
    schema = app.openapi()["paths"][URL]["post"]["requestBody"][
        "content"]["application/json"]["schema"]["properties"]["resourceSpans"]["items"]
    assert schema["additionalProperties"] is True


def test_content_is_redacted_when_trace_content_is_off(client, monkeypatch):
    private = replace(settings, trace_content=False)
    monkeypatch.setattr("si.tracing.settings", private)
    monkeypatch.setattr("si.otel_ingest.settings", private)
    failed = span(status={"code": "STATUS_CODE_ERROR", "message": "secret answer"})
    assert client.post(URL, json=payload(failed)).status_code == 200
    stored = client.get("/v1/traces", params={"run_id": TRACE})
    assert "secret" not in stored.text
    assert stored.json()[0]["outputs"] == {"error": "failed"}
    assert stored.json()[0]["tokens"] == 12


def test_malformed_spans_are_rejected_without_losing_the_rest(client):
    bad = [span(traceId="xyz"), span(spanId="0" * 16), span(endTimeUnixNano="1"),
           span(startTimeUnixNano=None), span(endTimeUnixNano="9" * 40),
           span(endTimeUnixNano="221845392000000000000")]
    future = span("1111111111111111", endTimeUnixNano=str(time.time_ns() + 10**18))
    result = client.post(URL, json=payload(*bad, future)).json()
    assert result["partialSuccess"]["rejectedSpans"] == len(bad)
    stored = client.get("/v1/traces", params={"run_id": TRACE}).json()
    assert [item["inputs"]["span_id"] for item in stored] == ["1111111111111111"]
    assert stored[0]["created_at"] < f"{time.gmtime().tm_year + 1}"

    assert client.post(URL, json={"spans": []}).status_code == 400
    assert client.post(URL, json=payload(*[copy.copy(bad[0])] * 2001)).status_code == 400
    headers = {"Content-Type": "application/json"}
    assert client.post(URL, content=b"{", headers=headers).status_code == 400
    assert client.post(URL, content=b"[" * 200_000, headers=headers).status_code == 400
    assert client.post(URL, content=b"x", headers={"Content-Type": "application/x-protobuf"}).status_code == 415
    assert client.post(URL, content=b"x", headers={**headers, "Content-Encoding": "gzip"}).status_code == 415


def test_unusual_attributes_are_stored_as_text(client):
    odd = [{"key": "bad", "value": {"intValue": "many"}}, {"key": "nan", "value": {"doubleValue": "NaN"}},
           {"key": "half", "value": {"stringValue": "\ud800"}}, {"key": "list", "value": {"arrayValue": []}},
           {"key": "map", "value": {"kvlistValue": {"values": [attribute("x", 1)]}}}, "junk"]
    body = payload(span(attributes=odd, name="\ud800"))
    body["resourceSpans"][0]["resource"]["attributes"] = [
        {"key": "service.name", "value": {"intValue": ["x"]}}]
    response = client.post(URL, content=json.dumps(body), headers={"Content-Type": "application/json"})
    assert response.json() == {"partialSuccess": {}}
    stored = client.get("/v1/traces", params={"run_id": TRACE}).json()[0]
    assert stored["inputs"]["attributes"] == {
        "bad": "many", "nan": "NaN", "half": "?", "list": [], "map": {"x": 1}}


def test_oversized_integer_attributes_fall_back_to_text(client):
    oversized = 2**1000
    body = payload(span())
    body["resourceSpans"][0]["resource"]["attributes"] = [
        {"key": "service.name", "value": {"intValue": oversized}}]
    response = client.post(URL, json=body)
    assert response.status_code == 200
    stored = client.get("/v1/traces", params={"run_id": TRACE}).json()[0]
    assert stored["inputs"]["service"] == str(oversized)[:200]


def test_otlp_int_values_observe_signed_64_bit_range():
    from si.otel_ingest import _value

    assert _value({"intValue": str(2**63 - 1)}) == 2**63 - 1
    assert _value({"intValue": str(-(2**63))}) == -(2**63)
    assert _value({"intValue": str(2**63)}) == str(2**63)
    assert _value({"intValue": str(-(2**63) - 1)}) == str(-(2**63) - 1)
