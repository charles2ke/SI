from sqlalchemy import event, func, select

from si.db import ExperimentExposure, Feedback, OnlineEvalClaim, Run, Span

VIEWER = {"x-api-key": "viewer"}
OTHER = {"x-api-key": "other"}


def run_once(client, text="hi"):
    agent = client.post("/v1/agents", json={"name": "Rated"}).json()
    run = client.post(f"/v1/agents/{agent['id']}/runs", json={"input": text, "background": False}).json()
    return agent, run


def test_run_feedback_create_list_and_delete(client, database):
    agent, run = run_once(client)
    path = f"/v1/runs/{run['id']}/feedback"
    assert client.post(path, json={"score": 1}, headers=VIEWER).status_code == 403
    assert client.post(path, json={"score": 1}, headers=OTHER).status_code == 404
    assert client.post(path, json={"score": 2}).status_code == 422
    created = client.post(path, json={"score": 1, "comment": "Great"})
    assert created.status_code == 201, created.text
    client.post(path, json={"score": 0})
    assert sorted(item["score"] for item in client.get(path).json()) == [0, 1]
    assert client.get(path, headers=OTHER).status_code == 404
    listed = client.get("/v1/feedback", params={"agent_id": agent["id"]}).json()
    assert len(listed) == 2 and {item["agent_id"] for item in listed} == {agent["id"]}
    assert listed[0]["run_input"] == "hi"
    assert client.get("/v1/feedback", headers=OTHER).json() == []
    feedback_id = created.json()["id"]
    assert client.delete(f"/v1/feedback/{feedback_id}", headers=OTHER).status_code == 404
    assert client.delete(f"/v1/feedback/{feedback_id}").status_code == 204
    assert len(client.get(path).json()) == 1
    # Deleting the agent removes its runs' feedback too.
    assert client.delete(f"/v1/agents/{agent['id']}").status_code == 204
    with database() as session:
        assert session.scalar(select(func.count()).select_from(Feedback)) == 0


def test_feedback_requires_final_run(client, database):
    _, run = run_once(client)
    path = f"/v1/runs/{run['id']}/feedback"
    with database() as session:
        stored_run = session.get(Run, run["id"])
        stored_run.status = "running"
        session.commit()
    rejected = client.post(path, json={"score": 1})
    assert rejected.status_code == 409
    with database() as session:
        assert session.scalar(select(func.count()).select_from(Feedback)) == 0


def test_online_eval_claims_are_removed_before_rule_and_agent_deletion(client, database):
    agent, run = run_once(client)

    def create_rule(name):
        response = client.post("/v1/online-evals", json={
            "agent_id": agent["id"], "name": name, "scorer": "exact_match", "expected": "hi"})
        assert response.status_code == 201, response.text
        return response.json()["id"]

    def add_claim(rule_id):
        with database() as session:
            session.add(OnlineEvalClaim(rule_id=rule_id, run_id=run["id"], token="claim"))
            session.commit()

    rule_id = create_rule("Rule")
    add_claim(rule_id)
    assert client.delete(f"/v1/online-evals/{rule_id}").status_code == 204
    with database() as session:
        assert session.scalar(select(func.count()).select_from(OnlineEvalClaim)) == 0

    remaining_rule = create_rule("Agent rule")
    add_claim(remaining_rule)
    assert client.delete(f"/v1/agents/{agent['id']}").status_code == 204
    with database() as session:
        assert session.scalar(select(func.count()).select_from(OnlineEvalClaim)) == 0


def test_prompt_labels_pin_versions_for_rendering(client):
    client.post("/v1/prompts", json={"name": "greet", "template": "Hi {name}"})
    client.post("/v1/prompts", json={"name": "greet", "template": "Hello {name}"})
    labels = "/v1/prompts/greet/labels"
    assert client.post(labels, json={"label": "production", "version": 1}, headers=VIEWER).status_code == 403
    assert client.post(labels, json={"label": "latest", "version": 1}).status_code == 422
    assert client.post(labels, json={"label": "1st", "version": 1}).status_code == 422
    assert client.post(labels, json={"label": "production", "version": 9}).status_code == 404
    assert client.post(labels, json={"label": "production", "version": 1}).status_code == 200
    render = client.post("/v1/prompts/greet/production/render", json={"variables": {"name": "Ada"}}).json()
    assert render["version"] == 1 and render["rendered"] == "Hi Ada"
    latest = client.post("/v1/prompts/greet/latest/render", json={"variables": {"name": "Ada"}}).json()
    assert latest["version"] == 2
    assert client.post("/v1/prompts/greet/staging/render", json={"variables": {}}).status_code == 404
    for ref in ("\u00b2", "9" * 40):  # Unicode digit; beyond an integer column
        assert client.post(f"/v1/prompts/greet/{ref}/render", json={"variables": {}}).status_code == 404
    bad_label = {"dataset": [{"input": "x", "expected": "x"}], "scorer": "exact_match",
                 "prompt_name": "greet", "prompt_label": "\u00b2"}
    assert client.post("/v1/evals", json=bad_label).status_code == 422
    assert client.post("/v1/prompts/greet/production/render", json={"variables": {"name": "A"}},
                       headers=OTHER).status_code == 404
    # Moving a label repoints it rather than adding a second row.
    client.post(labels, json={"label": "production", "version": 2})
    assert [(item["label"], item["version"]) for item in client.get(labels).json()] == [("production", 2)]
    versions = {item["version"]: item["labels"] for item in client.get("/v1/prompts/greet/versions").json()}
    assert versions == {1: [], 2: ["production"]}
    assert client.delete(f"{labels}/production").status_code == 204
    assert client.delete(f"{labels}/production").status_code == 404
    assert client.get(labels).json() == []


def test_datasets_crud_append_and_evals(client):
    client.post("/v1/prompts", json={"name": "echo", "template": "{input}"})
    client.post("/v1/prompts", json={"name": "echo", "template": "Echo: {input}"})
    client.post("/v1/prompts/echo/labels", json={"label": "stable", "version": 1})
    assert client.post("/v1/datasets", json={"name": "Smoke", "items": [{"input": "x"}]},
                       headers=VIEWER).status_code == 403
    created = client.post("/v1/datasets", json={
        "name": "Smoke", "description": "Basics", "items": [{"input": "hi", "expected": "hi"}]})
    assert created.status_code == 201, created.text
    dataset = created.json()
    assert client.get("/v1/datasets").json()[0]["item_count"] == 1
    assert client.get(f"/v1/datasets/{dataset['id']}", headers=OTHER).status_code == 404
    appended = client.post(f"/v1/datasets/{dataset['id']}/items",
                           json={"items": [{"input": "yo", "expected": "yo"}]}).json()
    assert appended["item_count"] == 2
    too_many = client.post(f"/v1/datasets/{dataset['id']}/items",
                           json={"items": [{"input": "z"}] * 999})
    assert too_many.status_code == 422
    patched = client.patch(f"/v1/datasets/{dataset['id']}", json={"name": "Smoke v2"}).json()
    assert (patched["name"], patched["description"], len(patched["items"])) == ("Smoke v2", "Basics", 2)
    assert client.patch(f"/v1/datasets/{dataset['id']}", json={"name": None}).status_code == 422

    evaluation = client.post("/v1/evals", json={
        "prompt_name": "echo", "prompt_label": "stable", "scorer": "exact_match",
        "dataset_id": dataset["id"]})
    assert evaluation.status_code == 201, evaluation.text
    config = evaluation.json()["config"]
    assert (config["prompt_version"], config["cases"], config["dataset_id"], config["dataset_name"],
            config["prompt_label"]) == (1, 2, dataset["id"], "Smoke v2", "stable")
    assert client.post("/v1/evals", json={"prompt_name": "echo", "scorer": "contains"}).status_code == 422
    assert client.post("/v1/evals", json={
        "prompt_name": "echo", "scorer": "contains", "dataset_id": dataset["id"],
        "dataset": [{"input": "x"}]}).status_code == 422
    assert client.post("/v1/evals", json={
        "prompt_name": "echo", "prompt_label": "stable", "prompt_version": 1, "scorer": "contains",
        "dataset_id": dataset["id"]}).status_code == 422
    assert client.post("/v1/evals", json={
        "prompt_name": "echo", "scorer": "contains", "dataset_id": dataset["id"]}, headers=OTHER).status_code == 404
    assert client.post("/v1/evals", json={
        "prompt_name": "echo", "scorer": "contains", "dataset_id": ""}).status_code == 422
    assert client.delete(f"/v1/datasets/{dataset['id']}").status_code == 204
    assert client.get("/v1/datasets").json() == []


def test_dataset_list_counts_items_in_sql_without_loading_json(client, database):
    created = client.post("/v1/datasets", json={
        "name": "Counts", "items": [{"input": "a", "expected": "a"}] * 2}).json()
    engine = database.kw["bind"]
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        lowered = statement.lower()
        if "from datasets" in lowered or "from dataset_versions" in lowered:
            statements.append(lowered)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        listed = client.get("/v1/datasets")
        versions = client.get(f"/v1/datasets/{created['id']}/versions")
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert listed.json()[0]["item_count"] == 2
    assert versions.json()[0]["item_count"] == 2
    dataset_sql = next(sql for sql in statements if "from datasets" in sql)
    version_sql = next(sql for sql in statements if "from dataset_versions" in sql)
    assert "json_array_length(datasets.items)" in dataset_sql
    assert "json_array_length(dataset_versions.items)" in version_sql
    assert ", datasets.items" not in dataset_sql
    assert ", dataset_versions.items" not in version_sql


def test_exposure_identity_includes_prompt_version(client, database):
    client.post("/v1/prompts", json={"name": "variant", "template": "v1 {name}"})
    experiment = client.post("/v1/experiments", json={
        "name": "Versions", "prompt_name": "variant",
        "variants": [{"name": "control", "ref": "latest", "weight": 1},
                     {"name": "treatment", "ref": "latest", "weight": 1}],
    }).json()
    path = f"/v1/experiments/{experiment['id']}/render"
    body = {"subject": "same-subject", "variables": {"name": "Ada"}}
    first = client.post(path, json=body).json()
    repeated = client.post(path, json=body).json()
    assert (first["version"], first["exposure_id"]) == (1, repeated["exposure_id"])

    client.post("/v1/prompts", json={"name": "variant", "template": "v2 {name}"})
    revised = client.post(path, json=body).json()
    assert revised["version"] == 2
    assert revised["exposure_id"] != first["exposure_id"]
    with database() as session:
        exposures = session.scalars(select(ExperimentExposure).where(
            ExperimentExposure.experiment_id == experiment["id"])).all()
    assert {(item.version, item.subject, item.variant) for item in exposures} == {
        (1, body["subject"], first["variant"]),
        (2, body["subject"], revised["variant"]),
    }


def test_analytics_summarises_model_usage_and_feedback(client, database):
    _, run = run_once(client)
    client.post(f"/v1/runs/{run['id']}/feedback", json={"score": 1})
    client.post(f"/v1/runs/{run['id']}/feedback", json={"score": 0})
    client.post("/v1/chat/completions", json={"model": "mock", "messages": [{"role": "user", "content": "hi"}]})
    with database() as session:
        calls = session.scalar(select(func.count()).select_from(Span).where(
            Span.project_id == "test-one", Span.kind.in_(["gateway", "embedding"])))
    body = client.get("/v1/analytics", params={"days": 7}).json()
    assert body["days"] == 7
    assert body["totals"]["calls"] == calls > 0
    assert sum(item["calls"] for item in body["by_model"]) == calls
    assert sum(item["calls"] for item in body["by_day"]) == calls
    assert body["runs"]["total"] == 1
    assert (body["feedback"]["count"], body["feedback"]["positive"]) == (2, 1)
    assert client.get("/v1/analytics", headers=OTHER).json()["totals"]["calls"] == 0
    assert client.get("/v1/analytics", params={"days": 0}).status_code == 422
