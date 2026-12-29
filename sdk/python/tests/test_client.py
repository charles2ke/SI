import base64
import json

import httpx
import pytest

from si_sdk import Client, SIError
from si_sdk.cli import parser


def client(handler):
    return Client(api_key="test-key", transport=httpx.MockTransport(handler))


def test_chat_auth_and_payload():
    def handler(request):
        assert request.headers["authorization"] == "Bearer " + "test-key"
        assert request.url.path == "/v1/chat/completions"
        assert json.loads(request.content)["messages"][0]["content"] == "hello"
        return httpx.Response(200, json={"choices": [{"message": {"content": "hello"}}]})
    with client(handler) as sdk:
        assert sdk.chat("hello")["choices"][0]["message"]["content"] == "hello"


def test_stream():
    stream = (
        'data: {"choices":[{"delta":{"content":"héllo"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":" world"}}]}\n\n'
        "data: [DONE]\n\n"
    )
    with client(lambda _: httpx.Response(200, text=stream)) as sdk:
        assert "".join(sdk.stream("hello")) == "héllo world"


def test_errors_are_not_success():
    with client(lambda _: httpx.Response(403, json={"detail": "Forbidden"})) as sdk:
        with pytest.raises(SIError, match="403"):
            sdk.chat("hello")
        with pytest.raises(SIError, match="403"):
            list(sdk.stream("hello"))


def test_stream_error():
    with (
        client(lambda _: httpx.Response(200, text='data: {"error":"failed"}\n\n')) as sdk,
        pytest.raises(SIError, match="failed"),
    ):
        list(sdk.stream("hello"))


def test_run_waits_and_reports_failure(monkeypatch):
    monkeypatch.setattr("si_sdk.client.time.sleep", lambda _: None)
    responses = iter([{"id": "r1", "status": "queued"},
                      {"id": "r1", "status": "failed", "error": "Tool unavailable"}])
    with (
        client(lambda _: httpx.Response(200, json=next(responses))) as sdk,
        pytest.raises(SIError, match="Tool unavailable"),
    ):
        sdk.run_agent("a1", "hello")


def test_interrupted_run_is_not_success():
    interrupted = {"id": "r1", "status": "interrupted", "error": "Worker stopped"}
    with (
        client(lambda _: httpx.Response(200, json=interrupted)) as sdk,
        pytest.raises(SIError, match="interrupted"),
    ):
        sdk.run_agent("a1", "hello")


def test_ingest_closes_file(tmp_path):
    document = tmp_path / "hello.txt"
    document.write_text("hello")
    def handler(request):
        assert request.url.path == "/v1/collections/c1/documents"
        assert b"hello" in request.read()
        return httpx.Response(200, json={"chunks": 1})
    with client(handler) as sdk:
        assert sdk.ingest("c1", document)["chunks"] == 1


def test_cli_target_is_required():
    with pytest.raises(SystemExit):
        parser().parse_args(["eval", "run", "dataset.json"])
    args = parser().parse_args(["eval", "run", "dataset.json", "--agent", "a1"])
    assert args.threshold == 1
    assert args.model == "mock"
    assert parser().parse_args([
        "eval", "run", "dataset.json", "--prompt", "p1", "--model", "openai:gpt-6-luna",
    ]).model == "openai:gpt-6-luna"


def test_approval_payload():
    def handler(request):
        assert json.loads(request.content) == {"approved": True}
        return httpx.Response(200, json={"status": "queued"})
    with client(handler) as sdk:
        assert sdk.approve("r1")["status"] == "queued"


def test_cli_threshold_exit(monkeypatch, tmp_path):
    from si_sdk.cli import main
    dataset = tmp_path / "eval.json"
    dataset.write_text('[{"input":"hi","expected":"hello"}]')
    monkeypatch.setenv("SI_API_KEY", "test-key")
    sent = []
    monkeypatch.setattr(Client, "evaluate",
                        lambda *_args, **kwargs: sent.append(kwargs["threshold"]) or {"score": 0.5})
    monkeypatch.setattr("sys.argv", ["si", "eval", "run", str(dataset),
                                    "--agent", "a1", "--threshold", "0.8"])
    assert main() == 1
    monkeypatch.setattr("sys.argv", ["si", "eval", "run", str(dataset),
                                    "--agent", "a1", "--threshold", "0.4"])
    assert main() == 0
    # The server scores each case against the same threshold the exit code uses.
    assert sent == [0.8, 0.4]


def run_cli(monkeypatch, capsys, handler, *argv):
    from si_sdk import cli
    monkeypatch.setattr(cli, "Client", lambda *_args: client(handler))
    monkeypatch.setattr("sys.argv", ["si", *argv])
    code = cli.main()
    return code, capsys.readouterr()


def test_identifiers_stay_one_path_segment_and_204_is_none():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.raw_path.decode()))
        return httpx.Response(204) if request.method == "DELETE" else httpx.Response(200, json=[])
    with client(handler) as sdk:
        assert sdk.delete_agent("a/b?x") is None
        sdk.prompt_versions("..")
        sdk.render_prompt("greet", 2, {"name": "Ada"})
    assert seen == [
        ("DELETE", "/v1/agents/a%2Fb%3Fx"),
        ("GET", "/v1/prompts/%2E%2E/versions"),
        ("POST", "/v1/prompts/greet/2/render"),
    ]


def test_run_listing_filters_and_waiting_through_cancellation(monkeypatch):
    monkeypatch.setattr("si_sdk.client.time.sleep", lambda _: None)
    statuses = iter(["cancelling", "cancelled"])

    def handler(request):
        if request.url.path == "/v1/runs":
            assert dict(request.url.params) == {"agent_id": "a1", "status": "failed", "limit": "5"}
            return httpx.Response(200, json=[])
        if request.url.path == "/v1/runs/r1/cancel":
            return httpx.Response(200, json={"id": "r1", "status": "cancelling"})
        return httpx.Response(200, json={"id": "r1", "status": next(statuses)})
    with client(handler) as sdk:
        assert sdk.runs(agent_id="a1", status="failed", limit=5) == []
        assert sdk.cancel_run("r1")["status"] == "cancelling"
        assert sdk.wait_for_run("r1")["status"] == "cancelled"


@pytest.mark.parametrize("final, error", [("completed", None), ("failed", "boom")])
def test_resume_waits_and_reports_outcome(monkeypatch, final, error):
    monkeypatch.setattr("si_sdk.client.time.sleep", lambda _: None)
    polls = iter(["running", final])

    def handler(request):
        if request.method == "POST":
            assert request.url.path == "/v1/runs/r1/resume"
            assert json.loads(request.content) == {"background": True}
            return httpx.Response(200, json={"id": "r1", "status": "queued"})
        return httpx.Response(200, json={"id": "r1", "status": next(polls), "error": error})
    with client(handler) as sdk:
        if error:
            with pytest.raises(SIError, match="failed: boom"):
                sdk.resume_run("r1")
        else:
            assert sdk.resume_run("r1")["status"] == "completed"


def test_run_events_stream_until_done():
    stream = (
        'id: 3\ndata: {"type":"started","data":{"steps":0}}\n\n'
        ": heartbeat\n\n"
        'id: 4\ndata: {"type":"cancelled","data":{"previous_status":"running"}}\n\n'
        "data: [DONE]\n\n"
        'data: {"type":"never"}\n\n'
    )

    def handler(request):
        assert request.url.path == "/v1/runs/r1/events"
        assert request.headers["last-event-id"] == "2"
        return httpx.Response(200, text=stream)
    with client(handler) as sdk:
        events = list(sdk.run_events("r1", last_event_id=2))
    assert [event["type"] for event in events] == ["started", "cancelled"]


def test_cli_eval_prompt_version_defaults_to_latest(monkeypatch, tmp_path):
    from si_sdk.cli import main
    dataset = tmp_path / "eval.json"
    dataset.write_text('[{"input":"hi","expected":"hi"}]')
    calls = []

    def evaluate(_self, _dataset, _scorer, **target):
        calls.append(target)
        return {"score": 1}
    monkeypatch.setenv("SI_API_KEY", "test-key")
    monkeypatch.setattr(Client, "evaluate", evaluate)
    for extra in ([], ["--version", "3"]):
        monkeypatch.setattr("sys.argv", ["si", "eval", "run", str(dataset), "--prompt", "p", *extra])
        assert main() == 0
    assert calls == [{"model": "mock", "threshold": 1, "prompt_name": "p"},
                     {"model": "mock", "threshold": 1, "prompt_name": "p", "prompt_version": 3}]
    monkeypatch.setattr("sys.argv", ["si", "eval", "run", str(dataset), "--agent", "a",
                                    "--version", "2"])
    with pytest.raises(SystemExit) as exited:
        main()
    assert exited.value.code == 2


def test_cli_prompt_render_variables(monkeypatch, capsys):
    def handler(request):
        assert json.loads(request.content) == {"variables": {"name": "Ada", "eq": "a=b"}}
        return httpx.Response(200, json={"text": "Hello Ada"})
    code, output = run_cli(monkeypatch, capsys, handler, "prompt", "render", "greet", "1",
                           "--var", "name=Ada", "--var", "eq=a=b")
    assert code == 0 and json.loads(output.out) == {"text": "Hello Ada"}
    code, output = run_cli(monkeypatch, capsys, handler, "prompt", "render", "greet", "1",
                           "--var", "missing")
    assert code == 2 and "KEY=VALUE" in output.err


def test_cli_traces_filters(monkeypatch, capsys):
    def handler(request):
        assert request.url.path == "/v1/traces"
        assert dict(request.url.params) == {"run_id": "r1", "kind": "tool"}
        return httpx.Response(200, json=[{"kind": "tool"}])
    code, output = run_cli(monkeypatch, capsys, handler, "traces", "--run", "r1", "--kind", "tool")
    assert code == 0 and json.loads(output.out) == [{"kind": "tool"}]


def test_cli_traces_pages(monkeypatch, capsys):
    def handler(request):
        assert dict(request.url.params) == {"before": "s9", "limit": "50"}
        return httpx.Response(200, json=[])
    code, _ = run_cli(monkeypatch, capsys, handler, "traces", "--before", "s9", "--limit", "50")
    assert code == 0


@pytest.mark.parametrize("argv, run, code", [
    (["run", "approve", "r1"], {"id": "r1", "status": "completed"}, 0),
    (["run", "reject", "r1"], {"id": "r1", "status": "waiting_approval"}, 2),
    (["run", "approve", "r1"], {"id": "r1", "status": "failed", "error": "boom"}, 2),
    (["run", "cancel", "r1"], {"id": "r1", "status": "cancelling"}, 0),
    (["run", "resume", "r1", "--no-wait"], {"id": "r1", "status": "queued"}, 0),
])
def test_cli_run_actions_exit_codes(monkeypatch, capsys, argv, run, code):
    requests = []

    def handler(request):
        requests.append((request.url.path, request.content))
        return httpx.Response(200, json=run)
    result, output = run_cli(monkeypatch, capsys, handler, *argv)
    assert result == code and json.loads(output.out) == run
    path, body = requests[0]
    if argv[1] == "reject":
        assert (path, json.loads(body)) == ("/v1/runs/r1/approve", {"approved": False})
    else:
        assert path == f"/v1/runs/r1/{argv[1]}"
    if run["status"] == "waiting_approval":
        assert "si run approve r1" in output.err


def test_account_usage_and_audit_requests():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, dict(request.url.params)))
        return httpx.Response(200, json=[])
    with client(handler) as sdk:
        sdk.me()
        sdk.usage()
        sdk.audit(action="api_key.", before="a9", limit=5)
    assert seen == [
        ("GET", "/v1/me", {}),
        ("GET", "/v1/usage", {}),
        ("GET", "/v1/audit", {"action": "api_key.", "before": "a9", "limit": "5"}),
    ]


def test_document_and_memory_management_requests():
    seen = []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.raw_path.decode(), body))
        if request.method == "DELETE" and request.url.path != "/v1/memory":
            return httpx.Response(204)
        return httpx.Response(200, json={"deleted": 2} if request.method == "DELETE" else [])
    with client(handler) as sdk:
        sdk.rename_collection("c/1", "Renamed")
        sdk.documents("c/1")
        assert sdk.delete_document("c/1", "d1") is None
        sdk.memory("s1", limit=50)
        sdk.memory_sessions()
        assert sdk.delete_memory("m1") is None
        assert sdk.clear_memory("s1", include_long_term=True) == {"deleted": 2}
    assert seen == [
        ("PATCH", "/v1/collections/c%2F1", {"name": "Renamed"}),
        ("GET", "/v1/collections/c%2F1/documents", None),
        ("DELETE", "/v1/collections/c%2F1/documents/d1", None),
        ("GET", "/v1/memory?session_id=s1&limit=50", None),
        ("GET", "/v1/memory/sessions?limit=100", None),
        ("DELETE", "/v1/memory/m1", None),
        ("DELETE", "/v1/memory?session_id=s1&include_long_term=true", None),
    ]


def test_errors_expose_status_and_retry_after():
    limited = httpx.Response(429, headers={"Retry-After": "30"}, json={"detail": "Slow down"})
    with client(lambda _: limited) as sdk, pytest.raises(SIError, match="retry after 30s") as raised:
        sdk.usage()
    assert (raised.value.status_code, raised.value.retry_after) == (429, 30)
    with (
        client(lambda _: httpx.Response(404, json={"detail": "Missing"})) as sdk,
        pytest.raises(SIError) as raised,
    ):
        sdk.me()
    assert (raised.value.status_code, raised.value.retry_after) == (404, None)
    assert "retry after" not in str(raised.value)


def test_cli_account_and_audit_commands(monkeypatch, capsys):
    def handler(request):
        if request.url.path == "/v1/audit":
            assert dict(request.url.params) == {"action": "api_key.", "key_id": "k1", "limit": "5"}
            return httpx.Response(200, json=[{"action": "api_key.create"}])
        return httpx.Response(200, json={"path": request.url.path})
    code, output = run_cli(monkeypatch, capsys, handler,
                           "audit", "--action", "api_key.", "--key", "k1", "--limit", "5")
    assert code == 0 and json.loads(output.out) == [{"action": "api_key.create"}]
    for command, path in [("whoami", "/v1/me"), ("usage", "/v1/usage")]:
        code, output = run_cli(monkeypatch, capsys, handler, command)
        assert code == 0 and json.loads(output.out) == {"path": path}


def test_cli_key_memory_and_document_commands(monkeypatch, capsys):
    requests = []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.path, dict(request.url.params), body))
        if request.method == "DELETE" and request.url.path != "/v1/memory":
            return httpx.Response(204)
        if request.url.path == "/v1/api-keys":
            return httpx.Response(201, json={"id": "k2", "key": "si_secret"})
        return httpx.Response(200, json={"deleted": 3})

    code, output = run_cli(monkeypatch, capsys, handler, "key", "create", "ci", "--role", "viewer")
    assert code == 0 and json.loads(output.out)["key"] == "si_secret"
    assert "will not show it again" in output.err
    code, _ = run_cli(monkeypatch, capsys, handler, "key", "create", "temp", "--expires-in-days", "30")
    assert code == 0
    for argv, message in [(["key", "revoke", "k2"], "Revoked key k2"),
                          (["memory", "delete", "m1"], "Deleted memory m1"),
                          (["collection", "delete-document", "c1", "d1"], "Deleted document d1")]:
        code, output = run_cli(monkeypatch, capsys, handler, *argv)
        assert (code, output.out) == (0, "") and message in output.err
    code, output = run_cli(monkeypatch, capsys, handler,
                           "memory", "clear", "s1", "--include-long-term")
    assert code == 0 and json.loads(output.out) == {"deleted": 3}
    assert requests == [
        ("POST", "/v1/api-keys", {}, {"name": "ci", "role": "viewer"}),
        ("POST", "/v1/api-keys", {}, {"name": "temp", "role": "developer", "expires_in_days": 30}),
        ("DELETE", "/v1/api-keys/k2", {}, None),
        ("DELETE", "/v1/memory/m1", {}, None),
        ("DELETE", "/v1/collections/c1/documents/d1", {}, None),
        ("DELETE", "/v1/memory", {"session_id": "s1", "include_long_term": "true"}, None),
    ]


def test_cli_agent_create_from_file_and_partial_update(monkeypatch, capsys, tmp_path):
    definition = tmp_path / "agent.json"
    definition.write_text(json.dumps({"name": "From file", "tools": ["calculator"]}))
    sent = []

    def handler(request):
        sent.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"id": "a1"})
    code, _ = run_cli(monkeypatch, capsys, handler,
                      "agent", "create", "--file", str(definition), "--max-steps", "3")
    assert code == 0
    code, _ = run_cli(monkeypatch, capsys, handler,
                      "agent", "update", "a1", "--name", "Renamed", "--no-tools")
    assert code == 0
    assert sent == [
        ("POST", "/v1/agents", {"name": "From file", "tools": ["calculator"], "max_steps": 3}),
        ("PATCH", "/v1/agents/a1", {"name": "Renamed", "tools": []}),
    ]
    code, output = run_cli(monkeypatch, capsys, handler, "agent", "create")
    assert code == 2 and "name required" in output.err
    code, output = run_cli(monkeypatch, capsys, handler, "agent", "update", "a1")
    assert code == 2 and "Nothing to update" in output.err
    assert len(sent) == 2


def test_feedback_labels_datasets_and_analytics_requests():
    requests = []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.path, dict(request.url.params), body))
        return httpx.Response(204) if request.method == "DELETE" else httpx.Response(200, json={})

    with client(handler) as sdk:
        sdk.add_feedback("r1", 1, "Good")
        sdk.add_feedback("r1", 0)
        sdk.run_feedback("r1")
        sdk.feedback(agent_id="a1", limit=5)
        assert sdk.delete_feedback("f1") is None
        sdk.analytics(7)
        sdk.set_prompt_label("greet", "production", 2)
        sdk.prompt_labels("greet")
        sdk.delete_prompt_label("greet", "production")
        sdk.render_prompt("greet", "production", {"name": "Ada"})
        sdk.render_prompt("greet", 3, {})
        sdk.create_dataset("Smoke", [{"input": "hi"}])
        sdk.add_dataset_items("d1", [{"input": "yo"}])
        sdk.update_dataset("d1", name="Renamed")
        sdk.datasets()
        sdk.get_dataset("d1")
        sdk.delete_dataset("d1")
        sdk.evaluate(dataset_id="d1", prompt_name="greet", prompt_label="production")
    assert requests == [
        ("POST", "/v1/runs/r1/feedback", {}, {"score": 1, "comment": "Good"}),
        ("POST", "/v1/runs/r1/feedback", {}, {"score": 0}),
        ("GET", "/v1/runs/r1/feedback", {}, None),
        ("GET", "/v1/feedback", {"limit": "5", "agent_id": "a1"}, None),
        ("DELETE", "/v1/feedback/f1", {}, None),
        ("GET", "/v1/analytics", {"days": "7"}, None),
        ("POST", "/v1/prompts/greet/labels", {}, {"label": "production", "version": 2}),
        ("GET", "/v1/prompts/greet/labels", {}, None),
        ("DELETE", "/v1/prompts/greet/labels/production", {}, None),
        ("POST", "/v1/prompts/greet/production/render", {}, {"variables": {"name": "Ada"}}),
        ("POST", "/v1/prompts/greet/3/render", {}, {"variables": {}}),
        ("POST", "/v1/datasets", {}, {"name": "Smoke", "description": "", "items": [{"input": "hi"}]}),
        ("POST", "/v1/datasets/d1/items", {}, {"items": [{"input": "yo"}]}),
        ("PATCH", "/v1/datasets/d1", {}, {"name": "Renamed"}),
        ("GET", "/v1/datasets", {}, None),
        ("GET", "/v1/datasets/d1", {}, None),
        ("DELETE", "/v1/datasets/d1", {}, None),
        ("POST", "/v1/evals", {}, {"scorer": "exact_match", "dataset_id": "d1",
                                   "prompt_name": "greet", "prompt_label": "production"}),
    ]


def test_cli_feedback_label_dataset_and_analytics_commands(monkeypatch, capsys, tmp_path):
    requests = []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.path, dict(request.url.params), body))
        return httpx.Response(204) if request.method == "DELETE" else httpx.Response(200, json={})

    cases = tmp_path / "cases.json"
    cases.write_text('[{"input": "hi", "expected": "hi"}]')
    for argv in (["run", "feedback", "r1", "--score", "0.5", "--comment", "Meh"],
                 ["feedback", "list", "--agent", "a1"], ["feedback", "list", "--run", "r1"],
                 ["analytics", "--days", "3"], ["prompt", "label", "greet", "staging", "2"],
                 ["prompt", "labels", "greet"], ["prompt", "render", "greet", "latest"],
                 ["dataset", "create", "Smoke", "--file", str(cases)],
                 ["dataset", "add", "d1", "--file", str(cases)], ["dataset", "list"]):
        code, output = run_cli(monkeypatch, capsys, handler, *argv)
        assert code == 0 and json.loads(output.out) == {}
    for argv, message in [(["feedback", "delete", "f1"], "Deleted feedback f1"),
                          (["prompt", "unlabel", "greet", "staging"], "Removed label staging"),
                          (["dataset", "delete", "d1"], "Deleted dataset d1")]:
        code, output = run_cli(monkeypatch, capsys, handler, *argv)
        assert (code, output.out) == (0, "") and message in output.err
    assert requests == [
        ("POST", "/v1/runs/r1/feedback", {}, {"score": 0.5, "comment": "Meh"}),
        ("GET", "/v1/feedback", {"limit": "100", "agent_id": "a1"}, None),
        ("GET", "/v1/runs/r1/feedback", {}, None),
        ("GET", "/v1/analytics", {"days": "3"}, None),
        ("POST", "/v1/prompts/greet/labels", {}, {"label": "staging", "version": 2}),
        ("GET", "/v1/prompts/greet/labels", {}, None),
        ("POST", "/v1/prompts/greet/latest/render", {}, {"variables": {}}),
        ("POST", "/v1/datasets", {}, {"name": "Smoke", "description": "",
                                      "items": [{"input": "hi", "expected": "hi"}]}),
        ("POST", "/v1/datasets/d1/items", {}, {"items": [{"input": "hi", "expected": "hi"}]}),
        ("GET", "/v1/datasets", {}, None),
        ("DELETE", "/v1/feedback/f1", {}, None),
        ("DELETE", "/v1/prompts/greet/labels/staging", {}, None),
        ("DELETE", "/v1/datasets/d1", {}, None),
    ]
    not_a_list = tmp_path / "object.json"
    not_a_list.write_text('{"input": "hi"}')
    code, output = run_cli(monkeypatch, capsys, handler, "dataset", "create", "X", "--file",
                           str(not_a_list))
    assert code == 2 and "JSON list" in output.err


def test_cli_eval_saved_dataset_and_label(monkeypatch, tmp_path):
    from si_sdk.cli import main
    calls = []

    def evaluate(_self, dataset, _scorer, **target):
        calls.append((dataset, target))
        return {"score": 1}
    monkeypatch.setenv("SI_API_KEY", "test-key")
    monkeypatch.setattr(Client, "evaluate", evaluate)
    monkeypatch.setattr("sys.argv", ["si", "eval", "run", "--dataset-id", "d1", "--prompt", "p",
                                    "--label", "production"])
    assert main() == 0
    assert calls == [(None, {"model": "mock", "threshold": 1, "prompt_name": "p",
                             "dataset_id": "d1", "prompt_label": "production"})]
    dataset = tmp_path / "eval.json"
    dataset.write_text("[]")
    for argv in (["eval", "run", "--prompt", "p"],
                 ["eval", "run", str(dataset), "--dataset-id", "d1", "--prompt", "p"],
                 ["eval", "run", "--dataset-id", "d1", "--agent", "a", "--label", "x"],
                 ["eval", "run", "--dataset-id", "d1", "--prompt", "p", "--label", "x",
                  "--version", "1"]):
        monkeypatch.setattr("sys.argv", ["si", *argv])
        with pytest.raises(SystemExit) as exited:
            main()
        assert exited.value.code == 2


def test_review_evaluation_and_experiment_requests():
    requests = []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.raw_path.decode(), body))
        return httpx.Response(204) if request.method == "DELETE" else httpx.Response(200, json={})

    with client(handler) as sdk:
        sdk.annotation_queues()
        sdk.create_annotation_queue("Triage")
        sdk.get_annotation_queue("q/1")
        sdk.enqueue_annotations("q1", ["r1", "r2"])
        sdk.annotation_items("q1", status="pending", limit=5)
        sdk.next_annotation("q1")
        sdk.submit_annotation("q1", "i1", 0.5, "Close")
        sdk.submit_annotation("q1", "i2", skip=True)
        assert sdk.delete_annotation_queue("q1") is None
        sdk.online_evals(agent_id="a1")
        sdk.create_online_eval("a1", "Polite", "llm_judge", "Is it polite?", sample_rate=0.1)
        sdk.update_online_eval("o1", enabled=False)
        sdk.online_eval_results("o1", limit=10)
        assert sdk.delete_online_eval("o1") is None
        sdk.create_experiment("Tone", "greet", [{"name": "a", "ref": "1"},
                                                {"name": "b", "ref": "production", "weight": 2}])
        sdk.experiments()
        sdk.get_experiment("e1")
        sdk.update_experiment("e1", "stopped")
        sdk.render_experiment("e1", "user-7", {"name": "Ada"})
        sdk.render_experiment("e1", "user-8")
        sdk.record_experiment_outcome("e1", "x1", 1)
        sdk.experiment_results("e1")
        assert sdk.delete_experiment("e1") is None
        sdk.dataset_versions("d1")
        sdk.get_dataset_version("d1", 2)
        sdk.restore_dataset_version("d1", 2)
        sdk.evaluate(dataset_id="d1", dataset_version=2, agent_id="a1")
    assert requests == [
        ("GET", "/v1/annotation-queues", None),
        ("POST", "/v1/annotation-queues", {"name": "Triage", "description": ""}),
        ("GET", "/v1/annotation-queues/q%2F1", None),
        ("POST", "/v1/annotation-queues/q1/items", {"run_ids": ["r1", "r2"]}),
        ("GET", "/v1/annotation-queues/q1/items?limit=5&status=pending", None),
        ("GET", "/v1/annotation-queues/q1/next", None),
        ("POST", "/v1/annotation-queues/q1/items/i1",
         {"skip": False, "score": 0.5, "comment": "Close"}),
        ("POST", "/v1/annotation-queues/q1/items/i2", {"skip": True}),
        ("DELETE", "/v1/annotation-queues/q1", None),
        ("GET", "/v1/online-evals?agent_id=a1", None),
        ("POST", "/v1/online-evals", {"agent_id": "a1", "name": "Polite", "scorer": "llm_judge",
                                      "expected": "Is it polite?", "sample_rate": 0.1}),
        ("PATCH", "/v1/online-evals/o1", {"enabled": False}),
        ("GET", "/v1/online-evals/o1/results?limit=10", None),
        ("DELETE", "/v1/online-evals/o1", None),
        ("POST", "/v1/experiments", {"name": "Tone", "prompt_name": "greet", "variants": [
            {"name": "a", "ref": "1"}, {"name": "b", "ref": "production", "weight": 2}]}),
        ("GET", "/v1/experiments", None),
        ("GET", "/v1/experiments/e1", None),
        ("PATCH", "/v1/experiments/e1", {"status": "stopped"}),
        ("POST", "/v1/experiments/e1/render", {"subject": "user-7", "variables": {"name": "Ada"}}),
        ("POST", "/v1/experiments/e1/render", {"subject": "user-8", "variables": {}}),
        ("POST", "/v1/experiments/e1/exposures/x1/outcome", {"score": 1}),
        ("GET", "/v1/experiments/e1/results", None),
        ("DELETE", "/v1/experiments/e1", None),
        ("GET", "/v1/datasets/d1/versions", None),
        ("GET", "/v1/datasets/d1/versions/2", None),
        ("POST", "/v1/datasets/d1/versions/2/restore", None),
        ("POST", "/v1/evals", {"scorer": "exact_match", "dataset_id": "d1", "dataset_version": 2,
                               "agent_id": "a1"}),
    ]


def test_webhook_alert_and_otlp_requests():
    requests = []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.raw_path.decode(), body))
        return httpx.Response(204) if request.method == "DELETE" else httpx.Response(200, json={})

    with client(handler) as sdk:
        sdk.webhooks()
        sdk.create_webhook("https://example.com/hook", ["run.failed"])
        sdk.update_webhook("w1", enabled=False)
        sdk.test_webhook("w1")
        assert sdk.delete_webhook("w1") is None
        sdk.alerts()
        sdk.create_alert("Errors", "error_rate", 0.2, agent_id="a1", window_minutes=30)
        sdk.update_alert("al1", threshold=0.3)
        sdk.check_alert("al1")
        assert sdk.delete_alert("al1") is None
        sdk.otlp_traces()
        sdk.otlp_traces("r1", limit=10)
    assert requests == [
        ("GET", "/v1/webhooks", None),
        ("POST", "/v1/webhooks", {"url": "https://example.com/hook", "events": ["run.failed"]}),
        ("PATCH", "/v1/webhooks/w1", {"enabled": False}),
        ("POST", "/v1/webhooks/w1/test", None),
        ("DELETE", "/v1/webhooks/w1", None),
        ("GET", "/v1/alerts", None),
        ("POST", "/v1/alerts", {"name": "Errors", "metric": "error_rate", "threshold": 0.2,
                                "agent_id": "a1", "window_minutes": 30}),
        ("PATCH", "/v1/alerts/al1", {"threshold": 0.3}),
        ("POST", "/v1/alerts/al1/check", None),
        ("DELETE", "/v1/alerts/al1", None),
        ("GET", "/v1/otel/traces", None),
        ("GET", "/v1/otel/traces?run_id=r1&limit=10", None),
    ]


def test_cli_annotation_online_eval_and_experiment_commands(monkeypatch, capsys):
    requests = []

    def handler(request):
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.raw_path.decode(), body))
        return httpx.Response(204) if request.method == "DELETE" else httpx.Response(200, json={})

    for argv in (["annotation", "create", "Triage", "--description", "Bad runs"],
                 ["annotation", "add", "q1", "r1", "r2"],
                 ["annotation", "items", "q1", "--status", "done"],
                 ["annotation", "next", "q1"],
                 ["annotation", "submit", "q1", "i1", "--score", "1", "--comment", "Great"],
                 ["annotation", "submit", "q1", "i2", "--skip"],
                 ["online-eval", "list", "--agent", "a1"],
                 ["online-eval", "create", "a1", "Schema", "--scorer", "json_schema",
                  "--expected-json", '{"type": "object"}', "--sample-rate", "0.5", "--disabled"],
                 ["online-eval", "update", "o1", "--expected", "hello", "--enable"],
                 ["online-eval", "results", "o1"],
                 ["experiment", "create", "Tone", "--prompt", "greet",
                  "--variant", "a=1", "--variant", "b=production:3"],
                 ["experiment", "stop", "e1"], ["experiment", "start", "e1"],
                 ["experiment", "render", "e1", "user-7", "--var", "name=Ada"],
                 ["experiment", "outcome", "e1", "x1", "--score", "0"],
                 ["experiment", "results", "e1"],
                 ["dataset", "versions", "d1"], ["dataset", "version", "d1", "2"],
                 ["dataset", "restore", "d1", "1"]):
        code, output = run_cli(monkeypatch, capsys, handler, *argv)
        assert code == 0 and json.loads(output.out) == {}
    for argv, message in [(["annotation", "delete", "q1"], "Deleted annotation queue q1"),
                          (["online-eval", "delete", "o1"], "Deleted online eval o1"),
                          (["experiment", "delete", "e1"], "Deleted experiment e1")]:
        code, output = run_cli(monkeypatch, capsys, handler, *argv)
        assert (code, output.out) == (0, "") and message in output.err
    assert requests == [
        ("POST", "/v1/annotation-queues", {"name": "Triage", "description": "Bad runs"}),
        ("POST", "/v1/annotation-queues/q1/items", {"run_ids": ["r1", "r2"]}),
        ("GET", "/v1/annotation-queues/q1/items?limit=100&status=done", None),
        ("GET", "/v1/annotation-queues/q1/next", None),
        ("POST", "/v1/annotation-queues/q1/items/i1",
         {"skip": False, "score": 1, "comment": "Great"}),
        ("POST", "/v1/annotation-queues/q1/items/i2", {"skip": True}),
        ("GET", "/v1/online-evals?agent_id=a1", None),
        ("POST", "/v1/online-evals", {"agent_id": "a1", "name": "Schema", "scorer": "json_schema",
                                      "expected": {"type": "object"}, "sample_rate": 0.5,
                                      "enabled": False}),
        ("PATCH", "/v1/online-evals/o1", {"enabled": True, "expected": "hello"}),
        ("GET", "/v1/online-evals/o1/results?limit=100", None),
        ("POST", "/v1/experiments", {"name": "Tone", "prompt_name": "greet", "variants": [
            {"name": "a", "ref": "1"}, {"name": "b", "ref": "production", "weight": 3}]}),
        ("PATCH", "/v1/experiments/e1", {"status": "stopped"}),
        ("PATCH", "/v1/experiments/e1", {"status": "running"}),
        ("POST", "/v1/experiments/e1/render", {"subject": "user-7", "variables": {"name": "Ada"}}),
        ("POST", "/v1/experiments/e1/exposures/x1/outcome", {"score": 0}),
        ("GET", "/v1/experiments/e1/results", None),
        ("GET", "/v1/datasets/d1/versions", None),
        ("GET", "/v1/datasets/d1/versions/2", None),
        ("POST", "/v1/datasets/d1/versions/1/restore", None),
        ("DELETE", "/v1/annotation-queues/q1", None),
        ("DELETE", "/v1/online-evals/o1", None),
        ("DELETE", "/v1/experiments/e1", None),
    ]
    for argv, message in [(["experiment", "create", "T", "--prompt", "p", "--variant", "a"],
                           "NAME=REF"),
                          (["online-eval", "update", "o1"], "Nothing to update")]:
        code, output = run_cli(monkeypatch, capsys, handler, *argv)
        assert code == 2 and message in output.err
    assert len(requests) == 22
    with pytest.raises(SystemExit):
        parser().parse_args(["annotation", "submit", "q1", "i1"])


def test_cli_webhook_alert_and_otlp_commands(monkeypatch, capsys, tmp_path):
    requests = []
    otlp = {"resourceSpans": [{"scopeSpans": [{"spans": [{"name": "a"}, {"name": "b"}]}]}]}

    def handler(request):
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.raw_path.decode(), body))
        if request.url.path == "/v1/otel/traces":
            return httpx.Response(200, json=otlp)
        if request.url.path.endswith("/test"):
            return httpx.Response(200, json={"delivered": request.url.path.startswith(
                "/v1/webhooks/ok"), "status": 500, "error": None})
        if request.method == "POST" and request.url.path == "/v1/webhooks":
            return httpx.Response(201, json={"id": "w1", "secret": "whsec"})
        return httpx.Response(204) if request.method == "DELETE" else httpx.Response(200, json={})

    code, output = run_cli(monkeypatch, capsys, handler, "webhook", "create",
                           "https://example.com/hook", "--event", "run.failed", "--event", "*")
    assert code == 0 and json.loads(output.out)["secret"] == "whsec"
    assert "will not show it again" in output.err
    code, output = run_cli(monkeypatch, capsys, handler, "webhook", "test", "ok")
    assert code == 0 and json.loads(output.out)["delivered"] is True
    code, output = run_cli(monkeypatch, capsys, handler, "webhook", "test", "down")
    assert code == 1 and "delivery failed" in output.err
    for argv in (["webhook", "update", "w1", "--disable"],
                 ["alert", "create", "Spend", "--metric", "cost", "--threshold", "10",
                  "--window-minutes", "1440"],
                 ["alert", "update", "al1", "--threshold", "0.4", "--enable"],
                 ["alert", "check", "al1"]):
        code, output = run_cli(monkeypatch, capsys, handler, *argv)
        assert code == 0 and json.loads(output.out) == {}
    for argv, message in [(["webhook", "delete", "w1"], "Deleted webhook w1"),
                          (["alert", "delete", "al1"], "Deleted alert al1")]:
        code, output = run_cli(monkeypatch, capsys, handler, *argv)
        assert (code, output.out) == (0, "") and message in output.err
    code, output = run_cli(monkeypatch, capsys, handler, "traces", "otlp")
    assert code == 0 and json.loads(output.out) == otlp
    exported = tmp_path / "traces.json"
    code, output = run_cli(monkeypatch, capsys, handler, "traces", "otlp", "--run-id", "r1",
                           "--limit", "5", "--output", str(exported))
    assert (code, output.out) == (0, "") and "Wrote 2 spans" in output.err
    assert json.loads(exported.read_text()) == otlp
    assert requests == [
        ("POST", "/v1/webhooks", {"url": "https://example.com/hook",
                                  "events": ["run.failed", "*"]}),
        ("POST", "/v1/webhooks/ok/test", None),
        ("POST", "/v1/webhooks/down/test", None),
        ("PATCH", "/v1/webhooks/w1", {"enabled": False}),
        ("POST", "/v1/alerts", {"name": "Spend", "metric": "cost", "threshold": 10,
                                "window_minutes": 1440}),
        ("PATCH", "/v1/alerts/al1", {"threshold": 0.4, "enabled": True}),
        ("POST", "/v1/alerts/al1/check", None),
        ("DELETE", "/v1/webhooks/w1", None),
        ("DELETE", "/v1/alerts/al1", None),
        ("GET", "/v1/otel/traces", None),
        ("GET", "/v1/otel/traces?run_id=r1&limit=5", None),
    ]
    code, output = run_cli(monkeypatch, capsys, handler, "alert", "update", "al1")
    assert code == 2 and "Nothing to update" in output.err
    with pytest.raises(SystemExit):
        parser().parse_args(["webhook", "create", "https://example.com", "--event", "nope"])


def test_cli_eval_dataset_version(monkeypatch):
    from si_sdk.cli import main
    calls = []
    monkeypatch.setenv("SI_API_KEY", "test-key")
    monkeypatch.setattr(Client, "evaluate",
                        lambda _self, _dataset, _scorer, **target: calls.append(target)
                        or {"score": 1})
    monkeypatch.setattr("sys.argv", ["si", "eval", "run", "--dataset-id", "d1",
                                    "--dataset-version", "3", "--agent", "a"])
    assert main() == 0
    assert calls == [{"model": "mock", "threshold": 1, "agent_id": "a", "dataset_id": "d1",
                      "dataset_version": 3}]
    monkeypatch.setattr("sys.argv", ["si", "eval", "run", "cases.json", "--dataset-version", "3",
                                    "--agent", "a"])
    with pytest.raises(SystemExit) as exited:
        main()
    assert exited.value.code == 2


def test_verify_webhook_signature_and_age():
    import hashlib
    import hmac
    import time

    from si_sdk import verify_webhook
    body = b'{"event": "run.completed"}'
    timestamp = str(int(time.time()))
    # Mirrors api/si/events.py sign().
    signature = "sha256=" + hmac.new(b"whsec", timestamp.encode() + b"." + body,
                                     hashlib.sha256).hexdigest()
    assert verify_webhook("whsec", timestamp, body, signature)
    assert not verify_webhook("whsec", timestamp, body + b" ", signature)
    assert not verify_webhook("other", timestamp, body, signature)
    tampered = signature[:-1] + ("1" if signature[-1] == "0" else "0")
    assert not verify_webhook("whsec", timestamp, body, tampered)
    assert not verify_webhook("whsec", "not-a-time", body, signature)
    stale = str(int(time.time()) - 301)
    stale_signature = "sha256=" + hmac.new(b"whsec", stale.encode() + b"." + body,
                                           hashlib.sha256).hexdigest()
    assert not verify_webhook("whsec", stale, body, stale_signature)
    assert verify_webhook("whsec", stale, body, stale_signature, tolerance=600)


def test_cli_browser_commands(monkeypatch, capsys, tmp_path):
    requests = []
    image = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8shot").decode()

    def handler(request):
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.path, dict(request.url.params), body))
        if request.method == "DELETE":
            return httpx.Response(204)
        if request.url.path == "/v1/browser-sessions" and request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "b1"}], "configured": True})
        if request.url.path.endswith("/runs"):
            return httpx.Response(201, json={"id": "r1", "status": "waiting_approval"})
        error = "Action 1 (navigate) was blocked" if body and "navigate" in json.dumps(body) else None
        return httpx.Response(200, json={"id": "b1", "url": "https://example.com",
                                         "screenshot": image, "error": error})

    code, output = run_cli(monkeypatch, capsys, handler, "browser", "list")
    assert code == 0 and json.loads(output.out) == [{"id": "b1"}]
    code, output = run_cli(monkeypatch, capsys, handler, "browser", "open", "--url", "https://example.com")
    assert code == 0 and "screenshot" not in json.loads(output.out)
    shot = tmp_path / "page.jpg"
    code, output = run_cli(monkeypatch, capsys, handler, "browser", "get", "b1", "--screenshot", str(shot))
    assert code == 0 and shot.read_bytes() == b"\xff\xd8shot"
    assert json.loads(output.out)["screenshot_file"] == str(shot)
    code, output = run_cli(monkeypatch, capsys, handler, "browser", "act", "b1",
                           '[{"type": "click", "x": 1, "y": 2}]')
    assert code == 0 and "base64" not in output.out
    code, output = run_cli(monkeypatch, capsys, handler, "browser", "act", "b1",
                           '[{"type": "navigate", "url": "http://10.0.0.1"}]')
    assert code == 1 and "blocked" in output.err
    code, output = run_cli(monkeypatch, capsys, handler, "browser", "close", "b1")
    assert code == 0 and "Closed browser session b1" in output.err
    code, output = run_cli(monkeypatch, capsys, handler, "agent", "run", "a1", "go", "--browser", "b1")
    assert code == 2 and "si run approve r1" in output.err
    assert requests == [
        ("GET", "/v1/browser-sessions", {}, None),
        ("POST", "/v1/browser-sessions", {}, {"url": "https://example.com"}),
        ("GET", "/v1/browser-sessions/b1", {"screenshot": "true"}, None),
        ("POST", "/v1/browser-sessions/b1/actions", {}, {"actions": [{"type": "click", "x": 1, "y": 2}]}),
        ("POST", "/v1/browser-sessions/b1/actions", {},
         {"actions": [{"type": "navigate", "url": "http://10.0.0.1"}]}),
        ("DELETE", "/v1/browser-sessions/b1", {}, None),
        ("POST", "/v1/agents/a1/runs", {}, {"input": "go", "background": True, "browser_session_id": "b1"}),
    ]


def test_cli_release_automation_member_and_project_commands(monkeypatch, capsys, tmp_path):
    requests = []
    left = iter([3, 0])

    def handler(request):
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.raw_path.decode(), body))
        if request.url.path.endswith("/reembed"):
            return httpx.Response(200, json={"reembedded": 256, "remaining": next(left)})
        if "/compare/" in request.url.path:
            return httpx.Response(200, json={"regressed": 1})
        return httpx.Response(204) if request.method == "DELETE" else httpx.Response(
            200, json={"version": 1})

    bundle = tmp_path / "bundle.json"
    commands = [
        (["agent", "releases", "a"], ("GET", "/v1/agents/a/releases", None)),
        (["agent", "release", "a", "--notes", "n"], ("POST", "/v1/agents/a/releases", {"notes": "n"})),
        (["agent", "label", "a", "production", "2"],
         ("POST", "/v1/agents/a/labels", {"label": "production", "version": 2})),
        (["agent", "unlabel", "a", "production"], ("DELETE", "/v1/agents/a/labels/production", None)),
        (["automation", "create", "Failures", "--trigger", "run_failed", "--queue", "q"],
         ("POST", "/v1/automations", {"name": "Failures", "trigger": "run_failed",
                                      "action": "annotation_queue", "target_id": "q"})),
        (["automation", "create", "Low", "--trigger", "low_score", "--threshold", "0.3",
          "--dataset", "d", "--disabled"],
         ("POST", "/v1/automations", {"name": "Low", "trigger": "low_score", "action": "dataset",
                                      "target_id": "d", "threshold": 0.3, "enabled": False})),
        (["automation", "update", "r", "--enable"], ("PATCH", "/v1/automations/r", {"enabled": True})),
        (["automation", "delete", "r"], ("DELETE", "/v1/automations/r", None)),
        (["member", "add", "a@example.com"],
         ("POST", "/v1/members", {"email": "a@example.com", "role": "developer"})),
        (["member", "role", "m", "viewer"], ("PATCH", "/v1/members/m", {"role": "viewer"})),
        (["member", "remove", "m"], ("DELETE", "/v1/members/m", None)),
        (["webhook", "deliveries", "w", "--status", "dead"],
         ("GET", "/v1/webhook-deliveries?webhook_id=w&status=dead&limit=50", None)),
        (["webhook", "replay", "d"], ("POST", "/v1/webhook-deliveries/d/replay", None)),
        (["experiment", "results", "e", "--min-samples", "50"],
         ("GET", "/v1/experiments/e/results?min_samples=50", None)),
        (["eval", "templates"], ("GET", "/v1/evaluator-templates", None)),
        (["eval", "pairwise", "e2", "e1", "--model", "m"],
         ("POST", "/v1/evals/e2/pairwise", {"baseline_id": "e1", "model": "m"})),
        (["project", "export", str(bundle)], ("GET", "/v1/project/export", None)),
        (["project", "import", str(bundle), "--skip-existing", "--dry-run"],
         ("POST", "/v1/project/import?on_conflict=skip&dry_run=true", {"version": 1})),
    ]
    for argv, expected in commands:
        code, _ = run_cli(monkeypatch, capsys, handler, *argv)
        assert (code, requests.pop()) == (0, expected)
    # A regression fails the command, so it can gate a deployment.
    assert run_cli(monkeypatch, capsys, handler, "eval", "compare", "e2", "e1")[0] == 1
    code, output = run_cli(monkeypatch, capsys, handler, "collection", "reembed", "c")
    assert code == 0 and output.err.splitlines() == ["3 chunks left", "0 chunks left"]


def test_templates_replace_the_default_scorer_and_releases_are_sent():
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(201, json={"id": "r", "status": "queued"})

    with client(handler) as sdk:
        sdk.evaluate([], agent_id="a", template="rag_faithfulness", agent_release="production")
        sdk.evaluate([], agent_id="a")
        sdk.run_agent("a", "hi", release=2, wait=False)
    assert bodies == [
        {"dataset": [], "agent_id": "a", "template": "rag_faithfulness",
         "agent_release": "production"},
        {"dataset": [], "agent_id": "a", "scorer": "exact_match"},
        {"input": "hi", "background": True, "release": "2"},
    ]


def test_reembedding_that_makes_no_progress_stops():
    with (
        client(lambda _: httpx.Response(200, json={"reembedded": 0, "remaining": 4})) as sdk,
        pytest.raises(SIError, match="4 chunks left"),
    ):
        list(sdk.reembed_collection("c"))
