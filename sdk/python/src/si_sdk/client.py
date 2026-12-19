"""Synchronous, project-scoped SI client. API errors are never hidden."""

import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Self
from urllib.parse import quote

import httpx

PENDING_RUN_STATUSES = frozenset({"queued", "running", "cancelling"})


class SIError(RuntimeError):
    """An SI failure. API errors carry the HTTP status and any Retry-After seconds."""

    def __init__(
        self, message: str, *, status_code: int | None = None, retry_after: int | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


def _segment(value: str) -> str:
    """Quote an identifier so it always stays one path segment."""
    encoded = quote(str(value), safe="")
    # HTTP clients collapse literal dot segments, which would change the endpoint.
    return encoded.replace(".", "%2E") if encoded in {".", ".."} else encoded


class Client:
    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        *,
        timeout: float = 60,
        transport: httpx.BaseTransport | None = None,
    ):
        key = api_key or os.getenv("SI_API_KEY")
        if not key:
            raise ValueError("Set SI_API_KEY or pass api_key")
        self.http = httpx.Client(
            base_url=(base_url or os.getenv("SI_API_URL") or "http://localhost:8000").rstrip("/"),
            headers={"Authorization": "Bearer " + key},
            timeout=timeout,
            transport=transport,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self.http.close()

    @staticmethod
    def _check(response: httpx.Response) -> None:
        if response.is_error:
            header = response.headers.get("retry-after", "")
            retry_after = int(header) if header.isdigit() else None
            hint = f" (retry after {retry_after}s)" if retry_after is not None else ""
            raise SIError(
                f"SI returned HTTP {response.status_code}: {response.text[:1000]}{hint}",
                status_code=response.status_code, retry_after=retry_after,
            )

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self.http.request(method, path, **kwargs)
        self._check(response)
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    def _events(self, method: str, path: str, **kwargs: Any) -> Iterator[dict[str, Any]]:
        """Yield server-sent JSON events until the [DONE] sentinel."""
        with self.http.stream(method, path, **kwargs) as response:
            if response.is_error:
                response.read()
                self._check(response)
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                yield json.loads(data)

    def models(self) -> Any:
        return self.request("GET", "/v1/models")

    def me(self) -> dict[str, Any]:
        """The calling key's id, name, role, and project."""
        return self.request("GET", "/v1/me")

    def usage(self) -> dict[str, Any]:
        """This month's token/cost budgets and the current per-minute rate windows."""
        return self.request("GET", "/v1/usage")

    def audit(
        self, *, action: str | None = None, key_id: str | None = None,
        resource_id: str | None = None, before: str | None = None, limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Admin only. Newest first; ``action`` matches a prefix such as ``"api_key."``.

        Pass the last entry's id as ``before`` to fetch the next, older page.
        """
        filters = {"action": action, "key_id": key_id, "resource_id": resource_id,
                   "before": before}
        params = {name: value for name, value in filters.items() if value is not None}
        return self.request("GET", "/v1/audit", params={**params, "limit": limit})

    def chat(self, content: str, model: str = "mock", **options: Any) -> dict[str, Any]:
        return self.request(
            "POST", "/v1/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": content}], **options},
        )

    def stream(self, content: str, model: str = "mock") -> Iterator[str]:
        for event in self._events(
            "POST", "/v1/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": content}], "stream": True},
        ):
            if "error" in event:
                raise SIError(str(event["error"]))
            for choice in event.get("choices", []):
                text = choice.get("delta", {}).get("content")
                if text:
                    yield text

    def collections(self) -> Any:
        return self.request("GET", "/v1/collections")

    def get_collection(self, collection_id: str) -> dict[str, Any]:
        return self.request("GET", f"/v1/collections/{_segment(collection_id)}")

    def create_collection(self, name: str) -> dict[str, Any]:
        return self.request("POST", "/v1/collections", json={"name": name})

    def rename_collection(self, collection_id: str, name: str) -> dict[str, Any]:
        return self.request(
            "PATCH", f"/v1/collections/{_segment(collection_id)}", json={"name": name},
        )

    def delete_collection(self, collection_id: str) -> None:
        self.request("DELETE", f"/v1/collections/{_segment(collection_id)}")

    def documents(self, collection_id: str) -> list[dict[str, Any]]:
        """Documents indexed into a collection, newest first."""
        return self.request("GET", f"/v1/collections/{_segment(collection_id)}/documents")

    def delete_document(self, collection_id: str, document_id: str) -> None:
        """Remove a document and its chunks from search."""
        self.request(
            "DELETE",
            f"/v1/collections/{_segment(collection_id)}/documents/{_segment(document_id)}",
        )

    def ingest(self, collection_id: str, file: str | Path) -> Any:
        path = Path(file)
        with path.open("rb") as document:
            return self.request(
                "POST", f"/v1/collections/{_segment(collection_id)}/documents",
                files={"file": (path.name, document)},
            )

    def ingest_url(self, collection_id: str, url: str) -> dict[str, Any]:
        """Fetch a page server-side; its host must be on the server's HTTP_ALLOWED_HOSTS."""
        return self.request(
            "POST", f"/v1/collections/{_segment(collection_id)}/urls", json={"url": url},
        )

    def search(self, collection_id: str, query: str, limit: int = 5) -> Any:
        return self.request(
            "POST", f"/v1/collections/{_segment(collection_id)}/search",
            json={"query": query, "limit": limit},
        )

    def tools(self) -> dict[str, Any]:
        return self.request("GET", "/v1/tools")

    def agents(self) -> Any:
        return self.request("GET", "/v1/agents")

    def get_agent(self, agent_id: str) -> dict[str, Any]:
        return self.request("GET", f"/v1/agents/{_segment(agent_id)}")

    def create_agent(self, **definition: Any) -> dict[str, Any]:
        return self.request("POST", "/v1/agents", json=definition)

    def update_agent(self, agent_id: str, **changes: Any) -> dict[str, Any]:
        return self.request("PATCH", f"/v1/agents/{_segment(agent_id)}", json=changes)

    def delete_agent(self, agent_id: str) -> None:
        """Delete an agent with its run history; fails while it has active runs."""
        self.request("DELETE", f"/v1/agents/{_segment(agent_id)}")

    def run_agent(
        self, agent_id: str, content: str, *, session_id: str | None = None,
        wait: bool = True, timeout: float = 120,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"input": content, "background": True}
        if session_id:
            payload["session_id"] = session_id
        run = self.request("POST", f"/v1/agents/{_segment(agent_id)}/runs", json=payload)
        return self._settled(self.wait_for_run(run, timeout=timeout)) if wait else run

    def runs(
        self, *, agent_id: str | None = None, status: str | None = None,
        session_id: str | None = None, limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Newest first, without transcripts or events; use get_run for details."""
        filters = {"agent_id": agent_id, "status": status, "session_id": session_id}
        params = {name: value for name, value in filters.items() if value is not None}
        return self.request("GET", "/v1/runs", params={**params, "limit": limit})

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self.request("GET", f"/v1/runs/{_segment(run_id)}")

    def wait_for_run(
        self, run: str | dict[str, Any], *, timeout: float = 120, interval: float = 0.25,
    ) -> dict[str, Any]:
        """Poll until the run stops progressing on its own; the outcome is not judged."""
        current = self.get_run(run) if isinstance(run, str) else run
        deadline = time.monotonic() + timeout
        while current["status"] in PENDING_RUN_STATUSES:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Run {current['id']} is still {current['status']}")
            time.sleep(interval)
            current = self.get_run(current["id"])
        return current

    @staticmethod
    def _settled(run: dict[str, Any]) -> dict[str, Any]:
        if run["status"] not in {"completed", "waiting_approval"}:
            raise SIError(f"Run {run['id']} {run['status']}: {run.get('error')}")
        return run

    def run_events(
        self, run_id: str, *, last_event_id: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Stream persisted run events until the run completes, pauses, or stops."""
        headers = {} if last_event_id is None else {"Last-Event-ID": str(last_event_id)}
        yield from self._events("GET", f"/v1/runs/{_segment(run_id)}/events", headers=headers)

    def approve(self, run_id: str, approved: bool = True) -> Any:
        return self.request(
            "POST", f"/v1/runs/{_segment(run_id)}/approve", json={"approved": approved},
        )

    def reject(self, run_id: str) -> Any:
        return self.approve(run_id, approved=False)

    def cancel_run(self, run_id: str) -> dict[str, Any]:
        """Paused runs cancel at once; running ones report "cancelling" until they stop."""
        return self.request("POST", f"/v1/runs/{_segment(run_id)}/cancel")

    def resume_run(
        self, run_id: str, *, wait: bool = True, timeout: float = 120,
    ) -> dict[str, Any]:
        """Requeue an interrupted run. Sensitive tools in flight need approval again."""
        run = self.request(
            "POST", f"/v1/runs/{_segment(run_id)}/resume", json={"background": True},
        )
        return self._settled(self.wait_for_run(run, timeout=timeout)) if wait else run

    def memory(self, session_id: str, limit: int | None = None) -> Any:
        """A session's newest memories plus long-term ones, oldest first (20 by default)."""
        params: dict[str, Any] = {"session_id": session_id}
        if limit is not None:
            params["limit"] = limit
        return self.request("GET", "/v1/memory", params=params)

    def memory_sessions(self, limit: int = 100) -> list[dict[str, Any]]:
        """Sessions that hold memory, most recently active first."""
        return self.request("GET", "/v1/memory/sessions", params={"limit": limit})

    def remember(
        self, session_id: str, content: str, *, role: str = "user", long_term: bool = False,
    ) -> Any:
        return self.request("POST", "/v1/memory", json={
            "session_id": session_id, "content": content, "role": role, "long_term": long_term,
        })

    def delete_memory(self, memory_id: str) -> None:
        self.request("DELETE", f"/v1/memory/{_segment(memory_id)}")

    def clear_memory(
        self, session_id: str, *, include_long_term: bool = False,
    ) -> dict[str, Any]:
        """Delete a session's memories; long-term ones are kept unless included."""
        return self.request("DELETE", "/v1/memory", params={
            "session_id": session_id, "include_long_term": include_long_term,
        })

    def traces(
        self, run_id: str | None = None, kind: str | None = None, *,
        before: str | None = None, limit: int | None = None,
    ) -> Any:
        """Newest first, up to 500 spans; pass the last span's id as ``before`` for older ones."""
        filters = {"run_id": run_id, "kind": kind, "before": before, "limit": limit}
        params = {key: value for key, value in filters.items() if value is not None and value != ""}
        return self.request("GET", "/v1/traces", params=params or None)

    def prompts(self) -> Any:
        return self.request("GET", "/v1/prompts")

    def prompt_versions(self, name: str) -> Any:
        return self.request("GET", f"/v1/prompts/{_segment(name)}/versions")

    def create_prompt(self, name: str, template: str) -> Any:
        return self.request("POST", "/v1/prompts", json={"name": name, "template": template})

    def render_prompt(self, name: str, version: int | str, variables: dict[str, Any]) -> Any:
        """``version`` is a number, ``"latest"`` or a label such as ``"production"``."""
        return self.request(
            "POST", f"/v1/prompts/{_segment(name)}/{_segment(str(version))}/render",
            json={"variables": variables},
        )

    def prompt_labels(self, name: str) -> list[dict[str, Any]]:
        return self.request("GET", f"/v1/prompts/{_segment(name)}/labels")

    def set_prompt_label(self, name: str, label: str, version: int) -> dict[str, Any]:
        """Point a label such as ``production`` at a version, moving it if already set."""
        return self.request(
            "POST", f"/v1/prompts/{_segment(name)}/labels",
            json={"label": label, "version": version},
        )

    def delete_prompt_label(self, name: str, label: str) -> None:
        self.request("DELETE", f"/v1/prompts/{_segment(name)}/labels/{_segment(label)}")

    def evaluate(
        self, dataset: list[dict[str, Any]] | None = None, scorer: str = "exact_match",
        **target: Any,
    ) -> dict[str, Any]:
        """Pass an inline ``dataset`` or a saved one with ``dataset_id=...``."""
        body: dict[str, Any] = {"scorer": scorer, **target}
        if dataset is not None:
            body["dataset"] = dataset
        return self.request("POST", "/v1/evals", json=body)

    def evals(self) -> Any:
        return self.request("GET", "/v1/evals")

    def get_eval(self, eval_id: str) -> dict[str, Any]:
        return self.request("GET", f"/v1/evals/{_segment(eval_id)}")

    def datasets(self) -> list[dict[str, Any]]:
        return self.request("GET", "/v1/datasets")

    def get_dataset(self, dataset_id: str) -> dict[str, Any]:
        return self.request("GET", f"/v1/datasets/{_segment(dataset_id)}")

    def create_dataset(
        self, name: str, items: list[dict[str, Any]], description: str = "",
    ) -> dict[str, Any]:
        return self.request("POST", "/v1/datasets", json={
            "name": name, "description": description, "items": items,
        })

    def update_dataset(self, dataset_id: str, **changes: Any) -> dict[str, Any]:
        return self.request("PATCH", f"/v1/datasets/{_segment(dataset_id)}", json=changes)

    def add_dataset_items(self, dataset_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        return self.request(
            "POST", f"/v1/datasets/{_segment(dataset_id)}/items", json={"items": items},
        )

    def delete_dataset(self, dataset_id: str) -> None:
        self.request("DELETE", f"/v1/datasets/{_segment(dataset_id)}")

    def add_feedback(
        self, run_id: str, score: float, comment: str | None = None,
    ) -> dict[str, Any]:
        """Score a run from 0 (bad) to 1 (good), optionally with a comment."""
        body: dict[str, Any] = {"score": score}
        if comment:
            body["comment"] = comment
        return self.request("POST", f"/v1/runs/{_segment(run_id)}/feedback", json=body)

    def run_feedback(self, run_id: str) -> list[dict[str, Any]]:
        return self.request("GET", f"/v1/runs/{_segment(run_id)}/feedback")

    def feedback(self, agent_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit}
        if agent_id:
            params["agent_id"] = agent_id
        return self.request("GET", "/v1/feedback", params=params)

    def delete_feedback(self, feedback_id: str) -> None:
        self.request("DELETE", f"/v1/feedback/{_segment(feedback_id)}")

    def analytics(self, days: int = 30) -> dict[str, Any]:
        """Model calls, tokens, cost and latency by model and day, plus run and feedback totals."""
        return self.request("GET", "/v1/analytics", params={"days": days})

    def api_keys(self) -> Any:
        return self.request("GET", "/v1/api-keys")

    def create_api_key(
        self, name: str, role: str = "developer", expires_in_days: int | None = None,
    ) -> dict[str, Any]:
        """The returned key is shown once; store it securely. Keys never expire by default."""
        body: dict[str, Any] = {"name": name, "role": role}
        if expires_in_days is not None:
            body["expires_in_days"] = expires_in_days
        return self.request("POST", "/v1/api-keys", json=body)

    def revoke_api_key(self, key_id: str) -> None:
        self.request("DELETE", f"/v1/api-keys/{_segment(key_id)}")
