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

    def reembed_collection(self, collection_id: str, *, limit: int = 256) -> Iterator[dict[str, Any]]:
        """Re-embed chunks made by another model, yielding ``remaining`` after each batch."""
        while True:
            batch = self.request("POST", f"/v1/collections/{_segment(collection_id)}/reembed",
                                 params={"limit": limit})
            yield batch
            if not batch["remaining"]:
                return
            if not batch["reembedded"]:
                raise SIError(f"Re-embedding stopped with {batch['remaining']} chunks left")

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

    def agent_releases(self, agent_id: str) -> list[dict[str, Any]]:
        """Frozen versions of the agent with their labels, newest first."""
        return self.request("GET", f"/v1/agents/{_segment(agent_id)}/releases")

    def get_agent_release(self, agent_id: str, release: int | str) -> dict[str, Any]:
        """``release`` is a version number, ``latest``, or a label."""
        return self.request(
            "GET", f"/v1/agents/{_segment(agent_id)}/releases/{_segment(str(release))}")

    def release_agent(self, agent_id: str, notes: str = "") -> dict[str, Any]:
        """Freeze the agent's current definition as its next version."""
        return self.request("POST", f"/v1/agents/{_segment(agent_id)}/releases",
                            json={"notes": notes})

    def set_agent_label(self, agent_id: str, label: str, version: int) -> dict[str, Any]:
        """Point a label at a release; an earlier version rolls back."""
        return self.request("POST", f"/v1/agents/{_segment(agent_id)}/labels",
                            json={"label": label, "version": version})

    def delete_agent_label(self, agent_id: str, label: str) -> None:
        self.request("DELETE", f"/v1/agents/{_segment(agent_id)}/labels/{_segment(label)}")

    def run_agent(
        self, agent_id: str, content: str, *, session_id: str | None = None,
        browser_session_id: str | None = None, release: int | str | None = None,
        wait: bool = True, timeout: float = 120,
    ) -> dict[str, Any]:
        """Start a run; ``browser_session_id`` names the shared browser its computer tool drives.

        ``release`` runs a released version or label instead of the current definition.
        """
        payload: dict[str, Any] = {"input": content, "background": True}
        if session_id:
            payload["session_id"] = session_id
        if browser_session_id:
            payload["browser_session_id"] = browser_session_id
        if release is not None:
            payload["release"] = str(release)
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

    def browser_sessions(self) -> list[dict[str, Any]]:
        """Open shared browser sessions, without screenshots."""
        return self.request("GET", "/v1/browser-sessions")["data"]

    def open_browser(self, url: str | None = None) -> dict[str, Any]:
        """Open a shared browser session for people and agents' computer tool."""
        return self.request("POST", "/v1/browser-sessions", json={} if url is None else {"url": url})

    def get_browser(self, browser_session_id: str, *, screenshot: bool = True) -> dict[str, Any]:
        """The page URL, title and, unless disabled, a JPEG screenshot as a data URL."""
        return self.request(
            "GET", f"/v1/browser-sessions/{_segment(browser_session_id)}",
            params={"screenshot": str(screenshot).lower()},
        )

    def browser_act(
        self, browser_session_id: str, actions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Run up to 10 actions such as {"type": "click", "x": 10, "y": 20}; returns the new state."""
        return self.request(
            "POST", f"/v1/browser-sessions/{_segment(browser_session_id)}/actions",
            json={"actions": actions},
        )

    def close_browser(self, browser_session_id: str) -> None:
        self.request("DELETE", f"/v1/browser-sessions/{_segment(browser_session_id)}")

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

    def otlp_traces(self, run_id: str | None = None, limit: int | None = None) -> dict[str, Any]:
        """Recent spans as an OTLP/HTTP JSON ``ExportTraceServiceRequest`` (up to 1000)."""
        filters = {"run_id": run_id, "limit": limit}
        params = {key: value for key, value in filters.items() if value is not None and value != ""}
        return self.request("GET", "/v1/otel/traces", params=params or None)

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
        self, dataset: list[dict[str, Any]] | None = None, scorer: str | None = None,
        **target: Any,
    ) -> dict[str, Any]:
        """Pass an inline ``dataset`` or a saved one with ``dataset_id=...``.

        Pin a saved dataset's snapshot with ``dataset_version=...``; the current one is default.
        The scorer is ``exact_match`` unless you name one or a ``template=...``.
        """
        body: dict[str, Any] = dict(target)
        if scorer or not target.get("template"):
            body["scorer"] = scorer or "exact_match"
        if dataset is not None:
            body["dataset"] = dataset
        return self.request("POST", "/v1/evals", json=body)

    def evals(self) -> Any:
        return self.request("GET", "/v1/evals")

    def get_eval(self, eval_id: str) -> dict[str, Any]:
        return self.request("GET", f"/v1/evals/{_segment(eval_id)}")

    def evaluator_templates(self) -> list[dict[str, Any]]:
        """Ready-made evaluators, such as RAG faithfulness, to pass as ``template``."""
        return self.request("GET", "/v1/evaluator-templates")

    def compare_evals(self, eval_id: str, baseline_id: str) -> dict[str, Any]:
        """Per-case score changes from a baseline evaluation of the same cases."""
        return self.request(
            "GET", f"/v1/evals/{_segment(eval_id)}/compare/{_segment(baseline_id)}")

    def pairwise_eval(
        self, eval_id: str, baseline_id: str, model: str, criteria: str | None = None,
    ) -> dict[str, Any]:
        """Have a model judge which evaluation answered each case better."""
        body = {"baseline_id": baseline_id, "model": model}
        if criteria:
            body["criteria"] = criteria
        return self.request("POST", f"/v1/evals/{_segment(eval_id)}/pairwise", json=body)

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

    def dataset_versions(self, dataset_id: str) -> list[dict[str, Any]]:
        """Snapshots of a dataset, newest first; evaluate one with ``dataset_version=...``."""
        return self.request("GET", f"/v1/datasets/{_segment(dataset_id)}/versions")

    def get_dataset_version(self, dataset_id: str, version: int) -> dict[str, Any]:
        return self.request(
            "GET", f"/v1/datasets/{_segment(dataset_id)}/versions/{_segment(str(version))}",
        )

    def restore_dataset_version(self, dataset_id: str, version: int) -> dict[str, Any]:
        """Make an earlier snapshot current again, saved as a new version."""
        return self.request(
            "POST",
            f"/v1/datasets/{_segment(dataset_id)}/versions/{_segment(str(version))}/restore",
        )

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

    def annotation_queues(self) -> list[dict[str, Any]]:
        """Review queues with their pending, done and skipped counts."""
        return self.request("GET", "/v1/annotation-queues")

    def get_annotation_queue(self, queue_id: str) -> dict[str, Any]:
        return self.request("GET", f"/v1/annotation-queues/{_segment(queue_id)}")

    def create_annotation_queue(self, name: str, description: str = "") -> dict[str, Any]:
        return self.request(
            "POST", "/v1/annotation-queues", json={"name": name, "description": description},
        )

    def delete_annotation_queue(self, queue_id: str) -> None:
        self.request("DELETE", f"/v1/annotation-queues/{_segment(queue_id)}")

    def enqueue_annotations(self, queue_id: str, run_ids: list[str]) -> dict[str, Any]:
        """Queue runs for review; runs already in the queue are skipped."""
        return self.request(
            "POST", f"/v1/annotation-queues/{_segment(queue_id)}/items",
            json={"run_ids": run_ids},
        )

    def annotation_items(
        self, queue_id: str, *, status: str | None = None, limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Queued runs, oldest first; ``status`` is pending, done or skipped."""
        params: dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        return self.request(
            "GET", f"/v1/annotation-queues/{_segment(queue_id)}/items", params=params,
        )

    def next_annotation(self, queue_id: str) -> dict[str, Any]:
        """The oldest pending item (``item`` is None when the queue is done) and pending count."""
        return self.request("GET", f"/v1/annotation-queues/{_segment(queue_id)}/next")

    def submit_annotation(
        self, queue_id: str, item_id: str, score: float | None = None,
        comment: str | None = None, *, skip: bool = False,
    ) -> dict[str, Any]:
        """Score a queued run from 0 to 1 (also saved as run feedback), or skip it."""
        body: dict[str, Any] = {"skip": skip}
        if score is not None:
            body["score"] = score
        if comment:
            body["comment"] = comment
        return self.request(
            "POST", f"/v1/annotation-queues/{_segment(queue_id)}/items/{_segment(item_id)}",
            json=body,
        )

    def online_evals(self, agent_id: str | None = None) -> list[dict[str, Any]]:
        """Online evaluation rules with how many runs each scored and their average score."""
        params = {"agent_id": agent_id} if agent_id else None
        return self.request("GET", "/v1/online-evals", params=params)

    def create_online_eval(
        self, agent_id: str, name: str, scorer: str | None = None, expected: Any = None,
        **options: Any,
    ) -> dict[str, Any]:
        """Score a sample of the agent's completed runs with a scorer or a ``template=...``.

        Other options: model, sample_rate, enabled.
        """
        return self.request("POST", "/v1/online-evals", json={
            "agent_id": agent_id, "name": name, "scorer": scorer, "expected": expected,
            **options,
        })

    def update_online_eval(self, rule_id: str, **changes: Any) -> dict[str, Any]:
        return self.request("PATCH", f"/v1/online-evals/{_segment(rule_id)}", json=changes)

    def delete_online_eval(self, rule_id: str) -> None:
        self.request("DELETE", f"/v1/online-evals/{_segment(rule_id)}")

    def online_eval_results(self, rule_id: str, limit: int = 100) -> list[dict[str, Any]]:
        """The rule's scores, saved as run feedback, newest first."""
        return self.request(
            "GET", f"/v1/online-evals/{_segment(rule_id)}/results", params={"limit": limit},
        )

    def automations(self) -> list[dict[str, Any]]:
        """Rules that send failed or low-scoring runs to a queue or dataset, with counts."""
        return self.request("GET", "/v1/automations")

    def create_automation(
        self, name: str, trigger: str, action: str, target_id: str, **options: Any,
    ) -> dict[str, Any]:
        """``trigger``: run_failed or low_score; ``action``: annotation_queue or dataset.

        Options: agent_id, threshold (for low_score), enabled.
        """
        return self.request("POST", "/v1/automations", json={
            "name": name, "trigger": trigger, "action": action, "target_id": target_id, **options,
        })

    def update_automation(self, rule_id: str, **changes: Any) -> dict[str, Any]:
        return self.request("PATCH", f"/v1/automations/{_segment(rule_id)}", json=changes)

    def delete_automation(self, rule_id: str) -> None:
        self.request("DELETE", f"/v1/automations/{_segment(rule_id)}")

    def experiments(self) -> list[dict[str, Any]]:
        return self.request("GET", "/v1/experiments")

    def get_experiment(self, experiment_id: str) -> dict[str, Any]:
        return self.request("GET", f"/v1/experiments/{_segment(experiment_id)}")

    def create_experiment(
        self, name: str, prompt_name: str, variants: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """A/B test prompt versions; each variant has a ``name``, ``ref`` and optional ``weight``."""
        return self.request("POST", "/v1/experiments", json={
            "name": name, "prompt_name": prompt_name, "variants": variants,
        })

    def update_experiment(self, experiment_id: str, status: str) -> dict[str, Any]:
        """Set ``status`` to ``"running"`` or ``"stopped"``."""
        return self.request(
            "PATCH", f"/v1/experiments/{_segment(experiment_id)}", json={"status": status},
        )

    def delete_experiment(self, experiment_id: str) -> None:
        self.request("DELETE", f"/v1/experiments/{_segment(experiment_id)}")

    def render_experiment(
        self, experiment_id: str, subject: str, variables: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Render the subject's variant; the same subject always gets the same variant."""
        return self.request(
            "POST", f"/v1/experiments/{_segment(experiment_id)}/render",
            json={"subject": subject, "variables": variables or {}},
        )

    def record_experiment_outcome(
        self, experiment_id: str, exposure_id: str, score: float,
    ) -> dict[str, Any]:
        """Score an exposure from 0 (bad) to 1 (good)."""
        return self.request(
            "POST",
            f"/v1/experiments/{_segment(experiment_id)}/exposures/{_segment(exposure_id)}/outcome",
            json={"score": score},
        )

    def experiment_results(
        self, experiment_id: str, *, min_samples: int | None = None,
        minimum_effect: float | None = None,
    ) -> dict[str, Any]:
        """Averages per variant and the ``significance`` of their differences.

        ``winner`` stays None below ``min_samples`` scored outcomes per variant.
        ``minimum_effect`` is the smallest difference worth detecting, for the suggested size.
        """
        options = {"min_samples": min_samples, "minimum_effect": minimum_effect}
        return self.request("GET", f"/v1/experiments/{_segment(experiment_id)}/results",
                            params={k: v for k, v in options.items() if v is not None})

    def webhooks(self) -> list[dict[str, Any]]:
        """Admin only. Signing secrets are not included."""
        return self.request("GET", "/v1/webhooks")

    def create_webhook(self, url: str, events: list[str]) -> dict[str, Any]:
        """Admin only. The returned signing ``secret`` is shown once; store it securely."""
        return self.request("POST", "/v1/webhooks", json={"url": url, "events": events})

    def update_webhook(self, webhook_id: str, **changes: Any) -> dict[str, Any]:
        """Admin only. Change ``url``, ``events`` or ``enabled``."""
        return self.request("PATCH", f"/v1/webhooks/{_segment(webhook_id)}", json=changes)

    def delete_webhook(self, webhook_id: str) -> None:
        self.request("DELETE", f"/v1/webhooks/{_segment(webhook_id)}")

    def test_webhook(self, webhook_id: str) -> dict[str, Any]:
        """Deliver a ``webhook.test`` event now; ``delivered`` reports the receiver's answer."""
        return self.request("POST", f"/v1/webhooks/{_segment(webhook_id)}/test")

    def webhook_deliveries(
        self, webhook_id: str | None = None, status: str | None = None, *,
        before: str | None = None, limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Admin only. Newest first; ``status="dead"`` lists the ones SI gave up on."""
        options = {"webhook_id": webhook_id, "status": status, "before": before, "limit": limit}
        return self.request("GET", "/v1/webhook-deliveries",
                            params={k: v for k, v in options.items() if v is not None})

    def replay_delivery(self, delivery_id: str) -> dict[str, Any]:
        """Admin only. Send a finished delivery again under its original event ID."""
        return self.request("POST", f"/v1/webhook-deliveries/{_segment(delivery_id)}/replay")

    def members(self) -> list[dict[str, Any]]:
        """Admin only. People with access to this project."""
        return self.request("GET", "/v1/members")

    def add_member(self, email: str, role: str = "developer") -> dict[str, Any]:
        return self.request("POST", "/v1/members", json={"email": email, "role": role})

    def update_member(self, member_id: str, role: str) -> dict[str, Any]:
        """Change a person's role, including on the keys they already hold."""
        return self.request("PATCH", f"/v1/members/{_segment(member_id)}", json={"role": role})

    def remove_member(self, member_id: str) -> None:
        """Remove a person and revoke every key they hold in this project."""
        self.request("DELETE", f"/v1/members/{_segment(member_id)}")

    def export_project(self) -> dict[str, Any]:
        """Admin only. Agents, prompts, datasets and collection names; no keys or documents."""
        return self.request("GET", "/v1/project/export")

    def import_project(
        self, bundle: dict[str, Any], *, on_conflict: str = "fail", dry_run: bool = False,
    ) -> dict[str, Any]:
        """Admin only. Add a bundle to this project; ``on_conflict="skip"`` keeps existing names."""
        return self.request("POST", "/v1/project/import", json=bundle, params={
            "on_conflict": on_conflict, "dry_run": dry_run})

    def alerts(self) -> list[dict[str, Any]]:
        return self.request("GET", "/v1/alerts")

    def create_alert(
        self, name: str, metric: str, threshold: float, **options: Any,
    ) -> dict[str, Any]:
        """Options: agent_id, window_minutes, cooldown_minutes, enabled."""
        return self.request("POST", "/v1/alerts", json={
            "name": name, "metric": metric, "threshold": threshold, **options,
        })

    def update_alert(self, alert_id: str, **changes: Any) -> dict[str, Any]:
        return self.request("PATCH", f"/v1/alerts/{_segment(alert_id)}", json=changes)

    def delete_alert(self, alert_id: str) -> None:
        self.request("DELETE", f"/v1/alerts/{_segment(alert_id)}")

    def check_alert(self, alert_id: str) -> dict[str, Any]:
        """Evaluate the rule now; a breach outside the cooldown fires ``alert.triggered``."""
        return self.request("POST", f"/v1/alerts/{_segment(alert_id)}/check")
