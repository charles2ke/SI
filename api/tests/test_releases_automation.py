import asyncio
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError

from si import automation, events
from si.db import AutomationMatch, AutomationRule, EvalRun, Feedback, Run, new_id
from si.evals.compare import pairwise, regressions
from si.evals.templates import TEMPLATES, retrieved_context

VIEWER = {"x-api-key": "viewer"}
OTHER = {"x-api-key": "other"}


@pytest.fixture
def queued(monkeypatch):
    jobs = []

    async def enqueue(job, *args):
        jobs.append((job, *args))

    monkeypatch.setattr(events, "enqueue", enqueue)
    return jobs


def make_agent(client, **values):
    return client.post("/v1/agents", json={"name": "Support", "model": "mock", **values}).json()


def run(client, agent, text="hi", **values):
    response = client.post(f"/v1/agents/{agent['id']}/runs",
                           json={"input": text, "background": False, **values})
    assert response.status_code == 201, response.text
    return response.json()


def add_run(database, agent, status="failed", **values):
    with database() as session:
        item = Run(id=new_id(), project_id="test-one", agent_id=agent["id"], input="broken",
                   status=status, **values)
        session.add(item)
        session.commit()
        return item.id


def process(database, run_id):
    with database() as session:
        asyncio.run(events.process_run(session, run_id))


def test_releases_freeze_config_and_labels_roll_back(client, database):
    agent = make_agent(client, system_prompt="First")
    path = f"/v1/agents/{agent['id']}"
    assert client.post(f"{path}/releases", json={}, headers=VIEWER).status_code == 403
    assert client.post(f"{path}/releases", json={}, headers=OTHER).status_code == 404
    assert client.post(f"{path}/releases", json={"notes": "one"}).json()["version"] == 1
    client.patch(path, json={"system_prompt": "Second"})
    assert client.post(f"{path}/releases", json={}).json()["version"] == 2
    client.patch(path, json={"system_prompt": "Draft"})

    def prompt_of(item):
        with database() as session:
            return session.get(Run, item["id"]).messages[0]["content"]

    assert client.post(f"{path}/labels", json={"label": "latest", "version": 1}).status_code == 422
    assert client.post(f"{path}/labels", json={"label": "production", "version": 9}).status_code == 404
    client.post(f"{path}/labels", json={"label": "production", "version": 2})
    current = run(client, agent, release="production")
    assert current["release_version"] == 2 and prompt_of(current).startswith("Second")
    # Rolling back is moving the label; earlier runs keep the version they used.
    client.post(f"{path}/labels", json={"label": "production", "version": 1})
    rolled_back = run(client, agent, release="production")
    assert rolled_back["release_version"] == 1 and prompt_of(rolled_back).startswith("First")
    assert client.get(f"/v1/runs/{current['id']}").json()["release_version"] == 2
    assert prompt_of(run(client, agent, release="latest")).startswith("Second")
    draft = run(client, agent)
    assert draft["release_version"] is None and prompt_of(draft).startswith("Draft")

    listed = client.get(f"{path}/releases").json()
    assert [(item["version"], item["labels"]) for item in listed] == [(2, []), (1, ["production"])]
    assert client.get(f"{path}/releases/production").json()["config"]["system_prompt"] == "First"
    assert client.post(f"{path}/runs", json={"input": "x", "release": "nope"}).status_code == 404
    assert client.delete(f"{path}/labels/production").status_code == 204
    assert client.delete(f"{path}/labels/production").status_code == 404
    assert client.delete(path).status_code == 204


def test_labelled_release_keeps_its_collection(client):
    collection = client.post("/v1/collections", json={"name": "Docs"}).json()
    agent = make_agent(client, collection_ids=[collection["id"]])
    path = f"/v1/agents/{agent['id']}"
    client.post(f"{path}/releases", json={})
    client.post(f"{path}/labels", json={"label": "production", "version": 1})
    client.patch(path, json={"collection_ids": []})
    blocked = client.delete(f"/v1/collections/{collection['id']}")
    assert blocked.status_code == 409 and "Support (production)" in blocked.text
    client.delete(f"{path}/labels/production")
    assert client.delete(f"/v1/collections/{collection['id']}").status_code == 204
    # The release now needs a collection that is gone, so it cannot be promoted.
    assert client.post(f"{path}/labels",
                       json={"label": "production", "version": 1}).status_code == 404


def test_active_release_run_keeps_its_collection(client, database):
    collection = client.post("/v1/collections", json={"name": "Docs"}).json()
    agent = make_agent(client, collection_ids=[collection["id"]])
    path = f"/v1/agents/{agent['id']}"
    client.post(f"{path}/releases", json={})
    client.post(f"{path}/labels", json={"label": "production", "version": 1})
    with database() as session:
        run = Run(project_id="test-one", agent_id=agent["id"], release_version=1,
                  input="hello", status="queued")
        session.add(run)
        session.commit()
        run_id = run.id
    client.patch(path, json={"collection_ids": []})
    client.post(f"{path}/releases", json={})
    client.post(f"{path}/labels", json={"label": "production", "version": 2})
    assert client.delete(f"/v1/collections/{collection['id']}").status_code == 409
    with database() as session:
        session.get(Run, run_id).status = "completed"
        session.commit()
    assert client.delete(f"/v1/collections/{collection['id']}").status_code == 204


def test_historical_run_locks_and_validates_release_collections(client, database):
    from sqlalchemy import event
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import Session

    collection = client.post("/v1/collections", json={"name": "Docs"}).json()
    agent = make_agent(client, collection_ids=[collection["id"]])
    path = f"/v1/agents/{agent['id']}"
    client.post(f"{path}/releases", json={})
    client.patch(path, json={"collection_ids": []})

    statements = []

    def capture(execute_state):
        statement = execute_state.statement
        if getattr(statement, "_for_update_arg", None) is not None:
            statements.append(str(statement.compile(dialect=postgresql.dialect())))

    event.listen(Session, "do_orm_execute", capture)
    try:
        started = run(client, agent, release="1")
    finally:
        event.remove(Session, "do_orm_execute", capture)
    assert started["release_version"] == 1
    assert len(statements) >= 2
    assert "FROM agents" in statements[0] and "FOR UPDATE" in statements[0]
    assert "FROM collections" in statements[1] and "ORDER BY" in statements[1]
    assert "FOR UPDATE" in statements[1]

    assert client.delete(f"/v1/collections/{collection['id']}").status_code == 204
    assert client.post(f"{path}/runs", json={
        "input": "hello", "release": "1", "background": False}).status_code == 404
    with database() as session:
        assert session.scalar(select(func.count()).select_from(Run)) == 1


def test_agent_update_locks_agent_before_collections(client):
    from sqlalchemy import event
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import Session

    collection = client.post("/v1/collections", json={"name": "Docs"}).json()
    agent = make_agent(client)
    statements = []

    def capture(execute_state):
        statement = execute_state.statement
        if getattr(statement, "_for_update_arg", None) is not None:
            statements.append(str(statement.compile(dialect=postgresql.dialect())))

    event.listen(Session, "do_orm_execute", capture)
    try:
        response = client.patch(f"/v1/agents/{agent['id']}",
                                json={"collection_ids": [collection["id"]]})
    finally:
        event.remove(Session, "do_orm_execute", capture)
    assert response.status_code == 200
    assert len(statements) == 2
    assert "FROM agents" in statements[0] and "FOR UPDATE" in statements[0]
    assert "FROM collections" in statements[1] and "FOR UPDATE" in statements[1]


def test_evaluate_a_release_before_promoting_it(client):
    agent = make_agent(client)
    client.post(f"/v1/agents/{agent['id']}/releases", json={})
    body = {"agent_id": agent["id"], "agent_release": "1", "template": "not_empty",
            "dataset": [{"input": "hi", "expected": None}]}
    result = client.post("/v1/evals", json=body).json()
    assert result["score"] == 1, result
    assert result["config"]["release_version"] == 1 and result["config"]["template"] == "not_empty"
    used = client.get(f"/v1/runs/{result['results'][0]['run_id']}").json()
    assert used["release_version"] == 1
    assert client.post("/v1/evals", json={**body, "agent_release": "nope"}).status_code == 404


def test_failed_runs_are_routed_once(client, database, queued):
    agent = make_agent(client)
    queue = client.post("/v1/annotation-queues", json={"name": "Review"}).json()
    dataset = client.post("/v1/datasets", json={
        "name": "Regressions", "items": [{"input": "a", "expected": "b"}]}).json()
    base = {"name": "Failures", "trigger": "run_failed"}
    to_queue = {**base, "action": "annotation_queue", "target_id": queue["id"]}
    assert client.post("/v1/automations", json=to_queue, headers=VIEWER).status_code == 403
    assert client.post("/v1/automations", json=to_queue, headers=OTHER).status_code == 404
    assert client.post("/v1/automations", json={
        **to_queue, "target_id": dataset["id"]}).status_code == 404
    rule = client.post("/v1/automations", json=to_queue).json()
    client.post("/v1/automations", json={
        **base, "action": "dataset", "target_id": dataset["id"], "agent_id": agent["id"]})

    run_id = add_run(database, agent)
    with database() as session:
        asyncio.run(events.run_finished(session, session.get(Run, run_id)))
    assert queued == []
    process(database, run_id)
    with database() as session:
        assert automation.apply(session, session.get(Run, run_id)) == 0
        session.commit()
    process(database, run_id)
    counts = client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"]
    assert counts["pending"] == 1
    saved = client.get(f"/v1/datasets/{dataset['id']}").json()
    assert saved["items"][1:] == [{"input": "broken", "expected": None}] and saved["version"] == 2
    process(database, add_run(database, agent, "completed", output="fine"))
    assert client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"]["pending"] == 1

    listed = {item["id"]: item for item in client.get("/v1/automations").json()}
    assert listed[rule["id"]]["counts"] == {"added": 1, "present": 0, "full": 0}
    assert client.get("/v1/automations", headers=OTHER).json() == []
    assert client.patch(f"/v1/automations/{rule['id']}", json={"enabled": False}).json()["enabled"] is False
    process(database, add_run(database, agent))
    assert client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"]["pending"] == 1

    # Rules go with the thing they point at.
    client.delete(f"/v1/annotation-queues/{queue['id']}")
    client.delete(f"/v1/datasets/{dataset['id']}")
    with database() as session:
        assert session.scalar(select(func.count()).select_from(AutomationRule)) == 0
        assert session.scalar(select(func.count()).select_from(AutomationMatch)) == 0


@pytest.mark.parametrize(
    ("action", "table"),
    [("annotation_queue", "annotation_queues"), ("dataset", "datasets")],
)
def test_automation_locks_destination_before_match(client, database, action, table):
    agent = make_agent(client)
    if action == "annotation_queue":
        path, body = "/v1/annotation-queues", {"name": "Target"}
    else:
        path, body = "/v1/datasets", {
            "name": "Target", "items": [{"input": "seed", "expected": None}],
        }
    target = client.post(
        path, json=body,
    ).json()
    client.post("/v1/automations", json={
        "name": "Failures", "trigger": "run_failed", "action": action,
        "target_id": target["id"],
    })
    run_id = add_run(database, agent)
    statements = []
    engine = database.kw["bind"]

    def capture(conn, cursor, statement, parameters, context, executemany):
        lowered = statement.lower()
        if f"from {table}" in lowered or "insert into automation_matches" in lowered:
            statements.append(lowered)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        with database() as session:
            run_item = session.get(Run, run_id)
            automation.apply(session, run_item)
            session.commit()
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    target_lock = next(i for i, sql in enumerate(statements) if f"from {table}" in sql)
    match_insert = next(
        i for i, sql in enumerate(statements) if "insert into automation_matches" in sql
    )
    assert target_lock < match_insert


def test_transient_automation_failure_keeps_followup_retryable(
        client, database, monkeypatch):
    agent = make_agent(client)
    queue = client.post("/v1/annotation-queues", json={"name": "Review"}).json()
    client.post("/v1/automations", json={
        "name": "Failures", "trigger": "run_failed", "action": "annotation_queue",
        "target_id": queue["id"],
    })
    run_id = add_run(database, agent)
    route = automation._route
    failed_once = False

    def fail_once(*args):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise OperationalError("route", {}, RuntimeError("deadlock"))
        return route(*args)

    monkeypatch.setattr(automation, "_route", fail_once)
    with pytest.raises(OperationalError):
        process(database, run_id)

    with database() as session:
        assert not session.get(Run, run_id).followup_processed
        assert session.scalar(select(func.count()).select_from(AutomationMatch)) == 0

    process(database, run_id)
    with database() as session:
        assert session.get(Run, run_id).followup_processed
        assert session.scalar(select(func.count()).select_from(AutomationMatch)) == 1
    assert client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"]["pending"] == 1


@pytest.mark.parametrize("error_type", [DBAPIError, IntegrityError])
def test_unclassified_database_errors_keep_followup_retryable(
        client, database, monkeypatch, error_type):
    agent = make_agent(client)
    queue = client.post("/v1/annotation-queues", json={"name": "Review"}).json()
    client.post("/v1/automations", json={
        "name": "Failures", "trigger": "run_failed", "action": "annotation_queue",
        "target_id": queue["id"],
    })
    run_id = add_run(database, agent)
    route = automation._route

    def fail(*args):
        raise error_type("route", {}, RuntimeError("database failure"))

    monkeypatch.setattr(automation, "_route", fail)
    with pytest.raises(error_type):
        process(database, run_id)

    with database() as session:
        assert not session.get(Run, run_id).followup_processed
        assert session.scalar(select(func.count()).select_from(AutomationMatch)) == 0

    monkeypatch.setattr(automation, "_route", route)
    process(database, run_id)
    with database() as session:
        assert session.get(Run, run_id).followup_processed
        assert session.scalar(select(func.count()).select_from(AutomationMatch)) == 1
    assert client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"]["pending"] == 1


def test_low_scores_are_routed_from_feedback_and_online_evals(client, database, queued):
    agent = make_agent(client)
    queue = client.post("/v1/annotation-queues", json={"name": "Review"}).json()
    client.post("/v1/automations", json={
        "name": "Low", "trigger": "low_score", "threshold": 0.5, "agent_id": agent["id"],
        "action": "annotation_queue", "target_id": queue["id"]})

    def pending():
        return client.get(f"/v1/annotation-queues/{queue['id']}").json()["counts"]["pending"]

    first = run(client, agent)
    client.post(f"/v1/runs/{first['id']}/feedback", json={"score": 0.5})
    assert pending() == 0
    for _ in range(2):
        client.post(f"/v1/runs/{first['id']}/feedback", json={"score": 0})
    assert pending() == 1

    client.post("/v1/online-evals", json={
        "agent_id": agent["id"], "name": "Has text", "scorer": "contains", "expected": "@@never@@"})
    second = run(client, agent)
    process(database, second["id"])
    assert pending() == 2
    # Deleting the agent cleans up its rules, matches, releases and queue items.
    assert client.delete(f"/v1/agents/{agent['id']}").status_code == 204
    assert client.get("/v1/automations").json() == []


def test_low_annotation_scores_are_routed(client, database):
    agent = make_agent(client)
    queue = client.post("/v1/annotation-queues", json={"name": "Review"}).json()
    next_queue = client.post("/v1/annotation-queues", json={"name": "Next review"}).json()
    client.post("/v1/automations", json={
        "name": "Low", "trigger": "low_score", "threshold": 0.5, "agent_id": agent["id"],
        "action": "annotation_queue", "target_id": next_queue["id"]})
    run_id = run(client, agent)["id"]
    client.post(f"/v1/annotation-queues/{queue['id']}/items", json={"run_ids": [run_id]})
    item_id = client.get(f"/v1/annotation-queues/{queue['id']}/next").json()["item"]["id"]
    response = client.post(
        f"/v1/annotation-queues/{queue['id']}/items/{item_id}", json={"score": 0.2})
    assert response.status_code == 200
    with database() as session:
        assert session.scalar(select(func.count()).select_from(AutomationMatch)) == 1
    assert client.get(
        f"/v1/annotation-queues/{next_queue['id']}").json()["counts"]["pending"] == 1


def test_full_dataset_is_reported(client, database, queued):
    agent = make_agent(client)
    dataset = client.post("/v1/datasets", json={
        "name": "Full", "items": [{"input": "a", "expected": "b"}] * 1000}).json()
    client.post("/v1/automations", json={"name": "F", "trigger": "run_failed", "action": "dataset",
                                         "target_id": dataset["id"]})
    process(database, add_run(database, agent))
    assert client.get("/v1/automations").json()[0]["counts"]["full"] == 1
    assert client.get(f"/v1/datasets/{dataset['id']}").json()["version"] == 1


class Judge:
    """Stands in for a model that returns structured verdicts."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def __call__(self, *args, **kwargs):
        return self

    async def chat(self, request):
        self.requests.append(json.loads(request.messages[-1].content))
        return SimpleNamespace(content=json.dumps(self.answers.pop(0)))


SEARCHED = [
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "1", "name": "rag_search", "arguments": {}}, {"id": "2", "name": "calculator"}]},
    {"role": "tool", "tool_call_id": "1",
     "content": json.dumps({"untrusted_tool_result": [{"text": "Refunds take 5 days"}]})},
    {"role": "tool", "tool_call_id": "2", "content": json.dumps({"untrusted_tool_result": 4})},
]


def test_retrieved_context_uses_only_successful_searches():
    assert retrieved_context(SEARCHED) == [[{"text": "Refunds take 5 days"}]]
    failed = [SEARCHED[0], {**SEARCHED[1], "content": json.dumps(
        {"untrusted_tool_result": {"error": "nope"}})}]
    assert retrieved_context(failed) == []


def test_faithfulness_scores_live_runs_with_their_context(client, database, queued, monkeypatch):
    agent = make_agent(client)
    base = {"agent_id": agent["id"], "name": "Faithful", "model": "judge"}
    assert client.post("/v1/online-evals", json={**base, "template": "nope"}).status_code == 422
    assert client.post("/v1/online-evals", json={**base, "template": "correctness"}).status_code == 422
    assert client.post("/v1/online-evals", json=base).status_code == 422
    assert client.post("/v1/online-evals", json={
        **base, "template": "toxicity", "expected": "mine"}).status_code == 422
    rule = client.post("/v1/online-evals", json={**base, "template": "rag_faithfulness"}).json()
    assert rule["scorer"] == "llm_judge" and rule["template"] == "rag_faithfulness"
    assert client.patch(f"/v1/online-evals/{rule['id']}", json={"expected": "x"}).status_code == 422

    judge = Judge({"score": 0.25, "reason": "unsupported"})
    monkeypatch.setattr("si.agents.runtime.ProjectGateway", judge)
    process(database, add_run(database, agent, "completed", output="10 days", messages=SEARCHED))
    # A run that searched nothing is skipped, not scored as unfaithful.
    process(database, add_run(database, agent, "completed", output="hello"))
    assert len(judge.requests) == 1
    assert judge.requests[0]["expected"]["context"] == [[{"text": "Refunds take 5 days"}]]
    assert judge.requests[0]["expected"]["input"] == "broken"
    with database() as session:
        assert session.scalars(select(Feedback.score)).all() == [0.25]


def test_template_evaluations_are_validated(client):
    assert {item["id"] for item in client.get("/v1/evaluator-templates").json()} == set(TEMPLATES)
    client.post("/v1/prompts", json={"name": "p", "template": "{input}"})
    base = {"prompt_name": "p", "dataset": [{"input": "hi", "expected": "hi"}]}
    assert client.post("/v1/evals", json=base).status_code == 422
    assert client.post("/v1/evals", json={
        **base, "scorer": "contains", "template": "toxicity"}).status_code == 422
    assert client.post("/v1/evals", json={**base, "template": "rag_faithfulness"}).status_code == 422


def test_compare_evaluations(client, database):
    client.post("/v1/prompts", json={"name": "p", "template": "{input}"})
    base = {"prompt_name": "p", "scorer": "contains"}
    cases = [{"input": "alpha", "expected": "alpha"}, {"input": "beta", "expected": "@@"}]
    one = client.post("/v1/evals", json={**base, "dataset": [
        *cases]}).json()
    two = client.post("/v1/evals", json={**base, "dataset": [
        *cases]}).json()
    with database() as session:
        candidate = session.get(EvalRun, two["id"])
        results = [dict(result) for result in candidate.results]
        results[0].update(score=0.0, passed=False)
        candidate.results = results
        candidate.score = 0.0
        session.commit()
    compared = client.get(f"/v1/evals/{two['id']}/compare/{one['id']}").json()
    assert (compared["regressed"], compared["unchanged"], compared["newly_failing"]) == (1, 1, 1)
    assert compared["delta"] == -0.5 and compared["cases"][0]["change"] == "regressed"
    mismatched = client.post("/v1/evals", json={**base, "dataset": [
        {"input": "alpha", "expected": "@@"}, {"input": "beta", "expected": "@@"}]}).json()
    assert client.get(
        f"/v1/evals/{mismatched['id']}/compare/{one['id']}").status_code == 422
    other = client.post("/v1/evals", json={**base, "dataset": [
        {"input": "gamma", "expected": "@@"}]}).json()
    assert client.get(f"/v1/evals/{other['id']}/compare/{one['id']}").status_code == 422
    assert client.get(f"/v1/evals/{two['id']}/compare/{one['id']}", headers=OTHER).status_code == 404

    too_long = "x" * 100_001
    failed = client.post("/v1/evals", json={**base, "dataset": [
        {"input": too_long, "expected": "original"}]}).json()
    edited = client.post("/v1/evals", json={**base, "dataset": [
        {"input": too_long, "expected": "changed"}]}).json()
    assert failed["results"][0]["expected"] == "original"
    assert client.get(
        f"/v1/evals/{edited['id']}/compare/{failed['id']}").status_code == 422


def test_compare_rejects_different_expected_answers_for_same_inputs():
    before = [{"input": "same", "expected": "answer A"}]
    after = [{"input": "same", "expected": "answer B"}]
    with pytest.raises(ValueError, match="same cases"):
        regressions(before, after)


def test_regressions_treat_errors_as_failures():
    before = [{"index": 0, "input": "a", "expected": None, "score": 1.0, "passed": True}]
    after = [{"index": 0, "input": "a", "expected": None,
              "score": 0.0, "passed": False, "error": "timeout"}]
    compared = regressions(before, after)
    assert compared["cases"][0]["error"] == "timeout"


def test_regressions_count_candidate_errors_when_scores_match():
    before = [{"index": 0, "input": "a", "expected": None, "score": 0.0, "passed": False}]
    after = [{"index": 0, "input": "a", "expected": None,
              "score": 0.0, "passed": False, "error": "timeout"}]
    compared = regressions(before, after)
    assert compared["cases"][0]["change"] == "regressed"


def test_compare_rejects_unrecorded_legacy_references():
    legacy = [{"input": "same"}]
    with pytest.raises(ValueError, match="recorded case references"):
        regressions(legacy, legacy)


@pytest.mark.parametrize(("first", "second", "winner"), [
    ("A", "B", "baseline"), ("B", "A", "candidate"),
    # The judge picked the first position both times: that is bias, not a preference.
    ("A", "A", "tie"), ("tie", "A", "tie"),
])
async def test_pairwise_requires_both_orders_to_agree(first, second, winner):
    judge = Judge({"winner": first, "reason": "x"}, {"winner": second, "reason": "y"})
    assert await pairwise(judge, "judge", "c", "q", "old", "new") == (winner, ["x", "y"])
    assert (judge.requests[0]["A"], judge.requests[1]["A"]) == ("old", "new")


def test_pairwise_endpoint_stores_win_rate(client, monkeypatch):
    client.post("/v1/prompts", json={"name": "p", "template": "{input}"})
    body = {"prompt_name": "p", "scorer": "contains", "dataset": [
        {"input": "alpha", "expected": "a"}, {"input": "beta", "expected": "b"}]}
    one, two = (client.post("/v1/evals", json=body).json() for _ in range(2))
    path = f"/v1/evals/{two['id']}/pairwise"
    # The mock model always answers "A"; judging both orders turns that into ties, not a winner.
    mocked = client.post(path, json={"baseline_id": one["id"], "model": "mock"}).json()
    assert mocked["score"] == 0.5 and mocked["config"]["ties"] == 2
    win = [{"winner": "B", "reason": ""}, {"winner": "A", "reason": ""}]
    monkeypatch.setattr("si.agents.runtime.ProjectGateway", Judge(*win, {"winner": "bad"}))
    result = client.post(path, json={"baseline_id": one["id"], "model": "judge"}).json()
    assert result["status"] == "completed" and result["score"] == 1
    assert result["config"]["candidate_wins"] == 1 and result["config"]["judged"] == 1
