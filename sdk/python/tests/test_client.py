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
