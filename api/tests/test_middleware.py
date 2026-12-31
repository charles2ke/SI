import json
import re
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from starlette.responses import PlainTextResponse

from si.config import settings
from si.db import get_session
from si.main import UPLOAD_LIMIT, app, request_body_limit
from si.middleware import RequestContextMiddleware

GENERATED_ID = re.compile(r"[0-9a-f]{32}")


def test_responses_carry_security_headers_and_request_ids(client):
    response = client.get("/health")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"
    assert "strict-transport-security" not in response.headers
    assert GENERATED_ID.fullmatch(response.headers["x-request-id"])
    traced = client.get("/health", headers={"x-request-id": "edge-1.2:3"})
    assert traced.headers["x-request-id"] == "edge-1.2:3"
    untrusted = client.get("/health", headers={"x-request-id": "bad id"})
    assert GENERATED_ID.fullmatch(untrusted.headers["x-request-id"])
    # Swagger UI loads its own scripts and styles.
    assert "content-security-policy" not in client.get("/docs").headers


def test_production_adds_hsts():
    wrapped = RequestContextMiddleware(PlainTextResponse("ok"), hsts=True)
    assert TestClient(wrapped).get("/").headers["strict-transport-security"] == "max-age=31536000"


def test_request_bodies_over_the_limit_are_rejected(client, monkeypatch):
    monkeypatch.setattr("si.main.settings", replace(settings, max_request_bytes=100))
    body = json.dumps({"name": "x" * 200}).encode()
    headers = {"content-type": "application/json"}
    declared = client.post("/v1/agents", content=body, headers=headers)
    assert declared.status_code == 413
    assert declared.json() == {"detail": "Request body exceeds 100 bytes"}
    # Chunked bodies carry no Content-Length, so they are counted as they arrive.
    streamed = client.post("/v1/agents", content=iter([body]), headers=headers)
    assert streamed.status_code == 413
    assert client.post("/v1/agents", json={"name": "small"}).status_code == 201
    collection = client.post("/v1/collections", json={"name": "Docs"}).json()
    upload = client.post(f"/v1/collections/{collection['id']}/documents",
                         files={"file": ("notes.txt", b"words " * 100, "text/plain")})
    assert upload.status_code == 200, upload.text


@pytest.mark.parametrize("limit", [100, 2 * UPLOAD_LIMIT, 0])
def test_project_import_uses_configured_request_bound(client, monkeypatch, limit):
    monkeypatch.setattr("si.main.settings", replace(settings, max_request_bytes=limit))
    assert request_body_limit({"method": "POST", "path": "/v1/project/import"}) == limit
    bundle = client.get("/v1/project/export").json()
    body = json.dumps(bundle).encode()
    body += b" " * (100 if limit == 100 else UPLOAD_LIMIT + 1)
    headers = {"content-type": "application/json"}
    for content in (body, iter([body])):
        response = client.post("/v1/project/import", params={"dry_run": True},
                               content=content, headers=headers)
        assert response.status_code == (413 if limit == 100 else 200)


def test_unhandled_errors_return_json_with_the_request_id(client):
    def broken_session():
        raise RuntimeError("connection string with secrets")
        yield

    app.dependency_overrides[get_session] = broken_session
    response = TestClient(app, raise_server_exceptions=False).get(
        "/v1/agents", headers={"x-api-key": "admin", "origin": "http://localhost:3000"})
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error",
                               "request_id": response.headers["x-request-id"]}
    # CORS headers let the console read the error and its request ID.
    assert response.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert "secrets" not in response.text


def test_large_responses_are_compressed_but_event_streams_are_not(client):
    for index in range(20):
        client.post("/v1/prompts", json={"name": f"prompt-{index}", "template": "Answer: {input}"})
    listing = client.get("/v1/prompts", headers={"accept-encoding": "gzip"})
    assert listing.headers["content-encoding"] == "gzip"
    assert len(listing.json()) == 20
    body = {"model": "mock", "stream": True, "messages": [{"role": "user", "content": "Hello"}]}
    stream = client.post("/v1/chat/completions", json=body, headers={"accept-encoding": "gzip"})
    assert stream.headers["content-type"].startswith("text/event-stream")
    assert "content-encoding" not in stream.headers
