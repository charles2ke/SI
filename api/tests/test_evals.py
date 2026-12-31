import json

import pytest
from jsonschema import ValidationError

from si import events
from si.db import Agent, AgentRelease, Collection, EvalRun, OnlineEvalRule, Run
from si.evals import evaluate, regex_match, score
from si.models import ChatResponse


class Judge:
    async def chat(self, request):
        assert request.response_schema
        return ChatResponse(model="mock", content='{"score": 0.75, "reason": "mostly correct"}')


@pytest.mark.parametrize("scorer,actual,expected,value", [
    ("exact_match", "same", "same", 1),
    ("exact_match", "same ", "same", 0),
    ("contains", "hello world", "world", 1),
    ("contains", "hello", "world", 0),
    ("regex", "value: 123", r"\d+", 1),
    ("json_schema", '{"count":2}', {"type": "object", "required": ["count"], "properties": {"count": {"type": "integer"}}}, 1),
    ("json_schema", '{"count":"bad"}', {"type": "object", "properties": {"count": {"type": "integer"}}}, 0),
    ("json_schema", "not json", {"type": "object"}, 0),
])
async def test_scorers(scorer, actual, expected, value):
    assert await score(scorer, actual, expected) == value


async def test_llm_judge_structured():
    assert await score("llm_judge", "actual", "expected", gateway=Judge()) == 0.75


async def test_llm_judge_rejects_bad_score():
    class InvalidJudge:
        async def chat(self, request):
            return ChatResponse(model="mock", content='{"score": 5, "reason": "bad"}')

    with pytest.raises(ValidationError):
        await score("llm_judge", "actual", "expected", gateway=InvalidJudge())


async def test_regex_deadline():
    with pytest.raises(ValueError, match="timed out"):
        await regex_match("(a+)+$", "a" * 10000 + "!")
    with pytest.raises(ValueError, match="limits"):
        await regex_match("x", "x" * 20001)


async def test_schema_cannot_fetch_remote_references():
    with pytest.raises(ValueError, match="references"):
        await score("json_schema", "{}", {"$ref": "http://127.0.0.1/secret"})
    with pytest.raises(ValueError, match="regex"):
        await score("json_schema", '"aaa"', {"type": "string", "pattern": "(a+)+$"})


@pytest.mark.parametrize("keyword", ["$ref", "$dynamicRef", "$recursiveRef"])
async def test_schema_nested_definitions_cannot_fetch_references(keyword):
    schema = {
        "type": "object",
        "properties": {"nested": {"allOf": [{keyword: "http://127.0.0.1/internal"}]}},
    }
    with pytest.raises(ValueError, match="references"):
        await score("json_schema", "{}", schema)


async def test_evaluation_persists_individual_results(database):
    with database() as session:
        result = await evaluate(
            session, "test-one",
            [
                {"input": "first", "expected": "yes", "output": "yes"},
                {"input": "second", "expected": "yes", "output": "no"},
            ],
            "exact_match", gateway=Judge(),
        )
        assert result.status == "completed"
        assert result.score == 0.5
        assert len(result.results) == 2
        assert result.results[0]["passed"] and not result.results[1]["passed"]
        session.expire_all()
        assert json.loads(json.dumps(result.results))[0]["output"] == "yes"


async def test_agent_eval_runs_are_not_recovered_for_followups(database, monkeypatch):
    from worker.main import startup

    with database() as session:
        agent = Agent(project_id="test-one", name="eval agent")
        session.add(agent)
        session.flush()
        session.add(OnlineEvalRule(
            project_id="test-one", agent_id=agent.id, name="online rule",
            scorer="contains", expected="done", enabled=True,
        ))
        session.commit()
        agent_id = agent.id

        class CompleteRun:
            async def run(self, run_id):
                run = session.get(Run, run_id)
                run.status = "completed"
                run.output = "done"
                session.commit()
                return run

        result = await evaluate(
            session, "test-one", [{"input": "case", "expected": "done"}],
            agent_id=agent_id, gateway=Judge(),
            executor_factory=lambda *_: CompleteRun(),
        )
        run_id = result.results[0]["run_id"]
        assert session.get(Run, run_id).followup_processed is True

    queued = []

    async def enqueue(*args):
        queued.append(args)

    monkeypatch.setattr("worker.main.SessionLocal", database)
    monkeypatch.setattr(events, "enqueue", enqueue)
    await startup({"redis": object()})
    assert queued == []


async def test_release_evaluation_locks_collections_for_each_case(database):
    from sqlalchemy import event, func, select
    from sqlalchemy.dialects import postgresql

    with database() as session:
        collection = Collection(project_id="test-one", name="Docs")
        agent = Agent(project_id="test-one", name="eval agent")
        session.add_all([collection, agent])
        session.flush()
        session.add(AgentRelease(project_id="test-one", agent_id=agent.id, version=1,
                                 config={"collection_ids": [collection.id]}))
        session.commit()
        collection_id, agent_id = collection.id, agent.id
        locks = []

        def capture(execute_state):
            statement = execute_state.statement
            if getattr(statement, "_for_update_arg", None) is not None:
                locks.append(str(statement.compile(dialect=postgresql.dialect())))

        event.listen(session, "do_orm_execute", capture)

        class CompleteRun:
            async def run(self, run_id):
                run = session.get(Run, run_id)
                run.status = "completed"
                run.output = "done"
                session.delete(session.get(Collection, collection_id))
                session.commit()
                return run

        result = await evaluate(
            session, "test-one",
            [{"input": "first", "expected": "done"}, {"input": "second", "expected": "done"}],
            agent_id=agent_id, release_version=1, gateway=Judge(),
            executor_factory=lambda *_: CompleteRun(),
        )
        assert result.results[0]["passed"]
        assert result.results[1]["error"] == "Agent release collection not found"
        assert session.scalar(select(func.count()).select_from(Run)) == 1
        assert len(locks) == 4
        assert all("FROM agents" in sql and "FOR UPDATE" in sql for sql in locks[::2])
        assert all("FROM collections" in sql and "ORDER BY" in sql and "FOR UPDATE" in sql
                   for sql in locks[1::2])


async def test_evaluation_accepts_api_config_and_item_errors(database):
    with database() as session:
        result = await evaluate(
            session, "test-one",
            {"dataset": [{"input": "bad regex", "output": "x", "expected": "["}], "scorer": "regex"},
            gateway=Judge(),
        )
        assert result.score == 0
        assert result.results[0]["error"]


async def test_evaluation_tenant_and_prompt_scope(database):
    with database() as session:
        with pytest.raises(ValueError, match="project"):
            await evaluate(session, "test-one", [{"input": "x", "expected": "x"}], agent_id="missing")
        with pytest.raises(ValueError, match="project"):
            await evaluate(session, "test-one", [{"input": "x", "expected": "x"}], prompt_name="missing")


def test_eval_http_api_dataset(client, redis):
    prompt = client.post("/v1/prompts", json={"name": "echo", "template": "{input}"})
    assert prompt.status_code == 201, prompt.text
    response = client.post(
        "/v1/evals",
        json={
            "dataset": [{"input": "hello", "expected": "Mock response: hello"}],
            "scorer": "exact_match", "prompt_name": "echo", "prompt_version": 1,
        },
    )
    assert response.status_code == 201, response.text
    assert response.json()["status"] == "completed"
    assert response.json()["score"] == 1
    assert redis.usage[0] > 0


def test_eval_completion_and_outbox_share_commit(client, database, monkeypatch):
    client.post("/v1/prompts", json={"name": "echo", "template": "{input}"})

    def reject_outbox(*args, **kwargs):
        raise RuntimeError("outbox unavailable")

    monkeypatch.setattr(events, "queue_event", reject_outbox)
    with pytest.raises(RuntimeError, match="outbox unavailable"):
        client.post("/v1/evals", json={
            "dataset": [{"input": "hello", "expected": "Mock response: hello"}],
            "scorer": "exact_match", "prompt_name": "echo", "prompt_version": 1,
        })

    with database() as session:
        evaluation = session.query(EvalRun).one()
        assert evaluation.status == "running"
