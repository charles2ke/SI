"""Small CLI suitable for interactive use and threshold-based CI evaluation."""

import argparse
import base64
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from .client import Client, SIError

ROLES = ["admin", "developer", "viewer"]
SCORERS = ["exact_match", "contains", "regex", "json_schema", "llm_judge"]
RUN_STATUSES = [
    "queued", "running", "waiting_approval", "cancelling",
    "completed", "failed", "interrupted", "cancelled",
]
WEBHOOK_EVENTS = ["run.completed", "run.failed", "eval.completed", "alert.triggered", "*"]
ALERT_METRICS = ["error_rate", "negative_feedback_rate", "cost", "avg_latency_ms"]


def agent_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--file", type=Path, help="JSON agent definition; flags override it")
    command.add_argument("--model")
    command.add_argument("--system-prompt")
    tools = command.add_mutually_exclusive_group()
    tools.add_argument("--tool", action="append", dest="tools", help="Repeat for each tool")
    tools.add_argument("--no-tools", action="store_const", const=[], dest="tools")
    collections = command.add_mutually_exclusive_group()
    collections.add_argument("--collection", action="append", dest="collection_ids",
                             help="Repeat for each collection id")
    collections.add_argument("--no-collections", action="store_const", const=[],
                             dest="collection_ids")
    command.add_argument("--max-steps", type=int)


def enabled_option(command: argparse.ArgumentParser) -> None:
    toggle = command.add_mutually_exclusive_group()
    toggle.add_argument("--enable", action="store_const", const=True, dest="enabled")
    toggle.add_argument("--disable", action="store_const", const=False, dest="enabled")


def expected_option(command: argparse.ArgumentParser) -> None:
    expected = command.add_mutually_exclusive_group()
    expected.add_argument("--expected", help="Expected text, or llm_judge grading criteria")
    expected.add_argument("--expected-json", help="Expected value as JSON, e.g. a JSON schema")


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="si")
    root.add_argument("--api-url", default=None)
    root.add_argument("--api-key", default=None, help="Prefer SI_API_KEY to avoid shell history")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("models", help="List available models")
    commands.add_parser("tools", help="List built-in tools and configured MCP servers")
    commands.add_parser("whoami", help="Show this API key's name, role, project, and expiry")
    commands.add_parser("usage", help="Monthly token/cost budgets and per-minute rate windows")
    audit = commands.add_parser("audit", help="Project audit log, newest first (admin keys)")
    # Not dest="action": that name selects subcommands in execute().
    audit.add_argument("--action", dest="action_prefix", help="Action or prefix, e.g. api_key.")
    audit.add_argument("--key", dest="key_id", help="Only entries made with this key id")
    audit.add_argument("--resource", dest="resource_id")
    audit.add_argument("--before", metavar="ENTRY_ID", help="Older entries; pass the last id seen")
    audit.add_argument("--limit", type=int, default=100)
    analytics = commands.add_parser(
        "analytics", help="Model calls, tokens, cost and latency by model and day")
    analytics.add_argument("--days", type=int, default=30, help="Window in days (1-365)")
    traces = commands.add_parser("traces", help="List recent trace spans")
    traces.add_argument("--run", dest="run_id")
    traces.add_argument("--kind", help="Span kind, e.g. model, tool, gateway, embedding, request")
    traces.add_argument("--before", metavar="SPAN_ID", help="Older spans; pass the last id seen")
    traces.add_argument("--limit", type=int, help="At most this many spans (1-500)")
    otlp = traces.add_subparsers(dest="action").add_parser(
        "otlp", help="Export recent spans as OTLP/HTTP JSON")
    otlp.add_argument("--run-id", dest="otlp_run_id", metavar="RUN_ID")
    otlp.add_argument("--limit", dest="otlp_limit", type=int, metavar="LIMIT", help="At most this many spans (1-1000)")
    otlp.add_argument("--output", type=Path, help="Write to this file instead of stdout")
    chat = commands.add_parser("chat")
    chat.add_argument("input")
    chat.add_argument("--model", default="mock")
    chat.add_argument("--stream", action="store_true")
    ingest = commands.add_parser("ingest", help="Upload a document to a collection")
    ingest.add_argument("file", type=Path)
    ingest.add_argument("--collection", required=True)

    collections = commands.add_parser("collection").add_subparsers(dest="action", required=True)
    collections.add_parser("list")
    collections.add_parser("get").add_argument("collection_id")
    collections.add_parser("create").add_argument("name")
    rename = collections.add_parser("rename")
    rename.add_argument("collection_id")
    rename.add_argument("name")
    collections.add_parser("delete", help="Delete a collection no agent uses").add_argument(
        "collection_id")
    collections.add_parser("documents", help="List a collection's documents").add_argument(
        "collection_id")
    remove = collections.add_parser("delete-document", help="Remove a document and its chunks")
    remove.add_argument("collection_id")
    remove.add_argument("document_id")
    collections.add_parser(
        "reembed", help="Embed chunks made by another model again").add_argument("collection_id")
    ingest_url = collections.add_parser(
        "ingest-url", help="Fetch a URL on the server's HTTP_ALLOWED_HOSTS into a collection")
    ingest_url.add_argument("collection_id")
    ingest_url.add_argument("url")
    search = collections.add_parser("search")
    search.add_argument("collection_id")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=5)

    agents = commands.add_parser("agent").add_subparsers(dest="action", required=True)
    agents.add_parser("list")
    agents.add_parser("get").add_argument("agent_id")
    agents.add_parser("delete", help="Delete an agent and its run history").add_argument(
        "agent_id")
    create = agents.add_parser("create", help="Create an agent from flags and/or a JSON file")
    create.add_argument("name", nargs="?", help="Required unless --file provides one")
    agent_options(create)
    update = agents.add_parser("update", help="Change only the given agent fields")
    update.add_argument("agent_id")
    update.add_argument("--name")
    agent_options(update)
    agents.add_parser("releases", help="Released versions, newest first").add_argument("agent_id")
    release = agents.add_parser("release", help="Freeze the current definition as a version")
    release.add_argument("agent_id")
    release.add_argument("--notes", default="")
    promote = agents.add_parser(
        "label", help="Point a label such as production at a release; an earlier one rolls back")
    promote.add_argument("agent_id")
    promote.add_argument("label")
    promote.add_argument("version", type=int)
    demote = agents.add_parser("unlabel")
    demote.add_argument("agent_id")
    demote.add_argument("label")
    run = agents.add_parser("run")
    run.add_argument("agent_id")
    run.add_argument("input")
    run.add_argument("--session")
    run.add_argument("--browser", help="Browser session for the computer tool")
    run.add_argument("--release", help="Version or label to run instead of the current definition")
    run.add_argument("--no-wait", action="store_true")
    run.add_argument("--timeout", type=float, default=120)

    browsers = commands.add_parser("browser", help="Shared browser sessions for computer use")
    browser = browsers.add_subparsers(dest="action", required=True)
    browser.add_parser("list")
    browser.add_parser("open").add_argument("--url")
    look = browser.add_parser("get", help="Show the page; --screenshot saves it as JPEG")
    look.add_argument("browser_session_id")
    look.add_argument("--screenshot", type=Path, metavar="FILE")
    act = browser.add_parser("act", help="Run a JSON list of actions in the browser")
    act.add_argument("browser_session_id")
    act.add_argument("actions", help='For example \'[{"type": "click", "x": 640, "y": 400}]\'')
    act.add_argument("--screenshot", type=Path, metavar="FILE")
    browser.add_parser("close").add_argument("browser_session_id")

    runs = commands.add_parser("run").add_subparsers(dest="action", required=True)
    listing = runs.add_parser("list", help="Recent runs, newest first")
    listing.add_argument("--agent")
    listing.add_argument("--status", choices=RUN_STATUSES)
    listing.add_argument("--session")
    listing.add_argument("--limit", type=int, default=50)
    for action in ("get", "approve", "reject", "cancel"):
        runs.add_parser(action).add_argument("run_id")
    rate = runs.add_parser("feedback", help="Score a run from 0 (bad) to 1 (good)")
    rate.add_argument("run_id")
    rate.add_argument("--score", type=float, required=True)
    rate.add_argument("--comment")
    events = runs.add_parser("events", help="Stream run events as JSON lines")
    events.add_argument("run_id")
    events.add_argument("--after", type=int, help="Only events after this event index")
    resume = runs.add_parser("resume", help="Requeue an interrupted run")
    resume.add_argument("run_id")
    resume.add_argument("--no-wait", action="store_true")
    resume.add_argument("--timeout", type=float, default=120)

    feedback = commands.add_parser("feedback", help="Review run feedback")
    feedbacks = feedback.add_subparsers(dest="action", required=True)
    recent = feedbacks.add_parser("list", help="Recent feedback, newest first")
    recent.add_argument("--agent")
    recent.add_argument("--run", dest="run_id", help="All feedback for one run")
    recent.add_argument("--limit", type=int, default=100)
    feedbacks.add_parser("delete").add_argument("feedback_id")

    memories = commands.add_parser("memory", help="Browse and forget conversation memory")
    memory = memories.add_subparsers(dest="action", required=True)
    memory.add_parser("sessions", help="Sessions with memory, most recent first").add_argument(
        "--limit", type=int, default=100)
    recall = memory.add_parser("list", help="A session's memories plus long-term ones")
    recall.add_argument("session_id")
    recall.add_argument("--limit", type=int, default=20)
    add = memory.add_parser("add")
    add.add_argument("session_id")
    add.add_argument("content")
    add.add_argument("--role", choices=["user", "assistant"], default="user")
    add.add_argument("--long-term", action="store_true", help="Share with every session")
    memory.add_parser("delete").add_argument("memory_id")
    clear = memory.add_parser("clear", help="Delete a session's memories")
    clear.add_argument("session_id")
    clear.add_argument("--include-long-term", action="store_true",
                       help="Also delete long-term memories created in this session")

    keys = commands.add_parser("key", help="Manage project API keys (admin keys)")
    key = keys.add_subparsers(dest="action", required=True)
    key.add_parser("list")
    issue = key.add_parser("create", help="Issue a key; it is printed only once")
    issue.add_argument("name")
    issue.add_argument("--role", choices=ROLES, default="developer")
    issue.add_argument("--expires-in-days", type=int, metavar="DAYS",
                       help="Expire the key after this many days (1-3650); default never")
    key.add_parser("revoke").add_argument("key_id")

    prompts = commands.add_parser("prompt").add_subparsers(dest="action", required=True)
    prompts.add_parser("list")
    prompts.add_parser("versions").add_argument("name")
    create_prompt = prompts.add_parser("create", help="Create the next version of a prompt")
    create_prompt.add_argument("name")
    source = create_prompt.add_mutually_exclusive_group(required=True)
    source.add_argument("--template")
    source.add_argument("--file", type=Path)
    render = prompts.add_parser("render")
    render.add_argument("name")
    render.add_argument("version", help="Version number, latest, or a label")
    render.add_argument("--var", action="append", default=[], metavar="KEY=VALUE")

    prompts.add_parser("labels").add_argument("name")
    label = prompts.add_parser("label", help="Point a label such as production at a version")
    label.add_argument("name")
    label.add_argument("label")
    label.add_argument("version", type=int)
    unlabel = prompts.add_parser("unlabel")
    unlabel.add_argument("name")
    unlabel.add_argument("label")

    datasets = commands.add_parser("dataset", help="Saved evaluation datasets")
    dataset = datasets.add_subparsers(dest="action", required=True)
    dataset.add_parser("list")
    dataset.add_parser("get").add_argument("dataset_id")
    save = dataset.add_parser("create", help="Save a JSON list of {input, expected} cases")
    save.add_argument("name")
    save.add_argument("--file", type=Path, required=True)
    save.add_argument("--description", default="")
    extend = dataset.add_parser("add", help="Append cases from a JSON file")
    extend.add_argument("dataset_id")
    extend.add_argument("--file", type=Path, required=True)
    dataset.add_parser("delete").add_argument("dataset_id")
    dataset.add_parser("versions", help="A dataset's snapshots, newest first").add_argument(
        "dataset_id")
    for action, text in (("version", "Show one snapshot"),
                         ("restore", "Make a snapshot current again, as a new version")):
        snapshot = dataset.add_parser(action, help=text)
        snapshot.add_argument("dataset_id")
        snapshot.add_argument("version", type=int)

    queues = commands.add_parser("annotation", help="Annotation queues for reviewing runs")
    queue = queues.add_subparsers(dest="action", required=True)
    queue.add_parser("list")
    queue.add_parser("get").add_argument("queue_id")
    open_queue = queue.add_parser("create")
    open_queue.add_argument("name")
    open_queue.add_argument("--description", default="")
    queue.add_parser("delete", help="Delete a queue and its items").add_argument("queue_id")
    enqueue = queue.add_parser("add", help="Queue runs for review")
    enqueue.add_argument("queue_id")
    enqueue.add_argument("run_ids", nargs="+", metavar="RUN_ID")
    items = queue.add_parser("items", help="Queued runs, oldest first")
    items.add_argument("queue_id")
    items.add_argument("--status", choices=["pending", "done", "skipped"])
    items.add_argument("--limit", type=int, default=100)
    queue.add_parser("next", help="The oldest pending item").add_argument("queue_id")
    review = queue.add_parser("submit", help="Score a queued run from 0 to 1, or skip it")
    review.add_argument("queue_id")
    review.add_argument("item_id")
    verdict = review.add_mutually_exclusive_group(required=True)
    verdict.add_argument("--score", type=float)
    verdict.add_argument("--skip", action="store_true")
    review.add_argument("--comment")

    online = commands.add_parser("online-eval", help="Score a sample of live runs")
    online_evals = online.add_subparsers(dest="action", required=True)
    online_evals.add_parser("list").add_argument("--agent")
    rule = online_evals.add_parser("create")
    rule.add_argument("agent_id")
    rule.add_argument("name")
    judged = rule.add_mutually_exclusive_group(required=True)
    judged.add_argument("--scorer", choices=SCORERS)
    judged.add_argument("--template", help="See: si eval templates")
    expected_option(rule)
    rule.add_argument("--model", help="LLM-judge model")
    rule.add_argument("--sample-rate", type=float, help="Fraction of runs to score (0-1)")
    rule.add_argument("--disabled", action="store_true")
    change = online_evals.add_parser("update", help="Change only the given fields")
    change.add_argument("rule_id")
    change.add_argument("--name")
    expected_option(change)
    change.add_argument("--model")
    change.add_argument("--sample-rate", type=float)
    enabled_option(change)
    online_evals.add_parser("delete").add_argument("rule_id")
    scores = online_evals.add_parser("results", help="The rule's scores, newest first")
    scores.add_argument("rule_id")
    scores.add_argument("--limit", type=int, default=100)

    automations = commands.add_parser(
        "automation", help="Route failed or low-scoring runs to a queue or dataset")
    automation = automations.add_subparsers(dest="action", required=True)
    automation.add_parser("list")
    route = automation.add_parser("create")
    route.add_argument("name")
    route.add_argument("--trigger", required=True, choices=["run_failed", "low_score"])
    route.add_argument("--threshold", type=float, help="Scores below this match low_score")
    route.add_argument("--agent", help="Only this agent's runs")
    destination = route.add_mutually_exclusive_group(required=True)
    destination.add_argument("--queue", help="Annotation queue to add runs to")
    destination.add_argument("--dataset", help="Dataset to add run inputs to")
    route.add_argument("--disabled", action="store_true")
    reroute = automation.add_parser("update", help="Change only the given fields")
    reroute.add_argument("rule_id")
    reroute.add_argument("--name")
    reroute.add_argument("--threshold", type=float)
    enabled_option(reroute)
    automation.add_parser("delete").add_argument("rule_id")

    experiments = commands.add_parser("experiment", help="A/B test prompt versions")
    experiment = experiments.add_subparsers(dest="action", required=True)
    experiment.add_parser("list")
    for action in ("get", "start", "stop", "delete"):
        experiment.add_parser(action).add_argument("experiment_id")
    results = experiment.add_parser("results", help="Averages and their statistical significance")
    results.add_argument("experiment_id")
    results.add_argument("--min-samples", type=int, help="Outcomes per variant before a winner")
    results.add_argument("--minimum-effect", type=float, help="Smallest difference worth finding")
    trial = experiment.add_parser("create")
    trial.add_argument("name")
    trial.add_argument("--prompt", required=True)
    trial.add_argument("--variant", action="append", required=True, metavar="NAME=REF[:WEIGHT]",
                       help="Repeat for each variant; REF is a version, latest, or a label")
    assign = experiment.add_parser("render", help="Render the subject's variant")
    assign.add_argument("experiment_id")
    assign.add_argument("subject", help="A stable id such as a user or session id")
    assign.add_argument("--var", action="append", default=[], metavar="KEY=VALUE")
    outcome = experiment.add_parser("outcome", help="Score an exposure from 0 to 1")
    outcome.add_argument("experiment_id")
    outcome.add_argument("exposure_id")
    outcome.add_argument("--score", type=float, required=True)

    hooks = commands.add_parser("webhook", help="Signed event deliveries (admin keys)")
    hook = hooks.add_subparsers(dest="action", required=True)
    hook.add_parser("list")
    subscribe = hook.add_parser("create", help="Its signing secret is printed only once")
    subscribe.add_argument("url")
    subscribe.add_argument("--event", action="append", required=True, choices=WEBHOOK_EVENTS,
                           dest="events", help="Repeat for each event")
    retarget = hook.add_parser("update", help="Change only the given fields")
    retarget.add_argument("webhook_id")
    retarget.add_argument("--url")
    retarget.add_argument("--event", action="append", choices=WEBHOOK_EVENTS, dest="events")
    enabled_option(retarget)
    for action in ("delete", "test"):
        hook.add_parser(action).add_argument("webhook_id")

    deliveries = hook.add_parser("deliveries", help="Deliveries, newest first")
    deliveries.add_argument("webhook_id", nargs="?")
    deliveries.add_argument("--status", choices=["pending", "delivered", "dead"])
    deliveries.add_argument("--before", help="Delivery id to page from")
    deliveries.add_argument("--limit", type=int, default=50)
    hook.add_parser("replay", help="Send a finished delivery again").add_argument("delivery_id")

    members = commands.add_parser("member", help="People with access to the project (admin keys)")
    member = members.add_subparsers(dest="action", required=True)
    member.add_parser("list")
    join = member.add_parser("add")
    join.add_argument("email")
    join.add_argument("--role", default="developer", choices=ROLES)
    role = member.add_parser("role", help="Change a member's role and that of their keys")
    role.add_argument("member_id")
    role.add_argument("role", choices=ROLES)
    member.add_parser("remove", help="Remove a member and revoke their keys").add_argument(
        "member_id")

    projects = commands.add_parser("project", help="Move a project's setup (admin keys)")
    project = projects.add_subparsers(dest="action", required=True)
    project.add_parser("export", help="Agents, prompts, datasets and collection names").add_argument(
        "file", type=Path, nargs="?")
    load = project.add_parser("import", help="Add an exported bundle to this project")
    load.add_argument("file", type=Path)
    load.add_argument("--skip-existing", action="store_true", help="Keep items whose name exists")
    load.add_argument("--dry-run", action="store_true")

    alerts = commands.add_parser("alert", help="Threshold alerts on run and cost metrics")
    alert = alerts.add_subparsers(dest="action", required=True)
    alert.add_parser("list")
    watch = alert.add_parser("create")
    watch.add_argument("name")
    watch.add_argument("--metric", required=True, choices=ALERT_METRICS)
    watch.add_argument("--threshold", type=float, required=True)
    watch.add_argument("--agent", help="Only this agent's runs (not for cost or latency)")
    watch.add_argument("--window-minutes", type=int)
    watch.add_argument("--cooldown-minutes", type=int)
    watch.add_argument("--disabled", action="store_true")
    tune = alert.add_parser("update", help="Change only the given fields")
    tune.add_argument("alert_id")
    tune.add_argument("--name")
    tune.add_argument("--threshold", type=float)
    tune.add_argument("--window-minutes", type=int)
    tune.add_argument("--cooldown-minutes", type=int)
    enabled_option(tune)
    for action in ("delete", "check"):
        alert.add_parser(action).add_argument("alert_id")

    evaluations = commands.add_parser("eval").add_subparsers(dest="action", required=True)
    evaluations.add_parser("list")
    evaluations.add_parser("get").add_argument("eval_id")
    evaluations.add_parser("templates", help="Ready-made evaluators")
    compare = evaluations.add_parser("compare", help="Exit 1 if any case regressed")
    compare.add_argument("eval_id")
    compare.add_argument("baseline_id")
    pairwise = evaluations.add_parser("pairwise", help="Judge two evaluations side by side")
    pairwise.add_argument("eval_id")
    pairwise.add_argument("baseline_id")
    pairwise.add_argument("--model", required=True)
    pairwise.add_argument("--criteria")
    evaluate = evaluations.add_parser("run")
    evaluate.add_argument("dataset", type=Path, nargs="?", help="JSON cases; or use --dataset-id")
    evaluate.add_argument("--dataset-id", help="Evaluate a saved dataset")
    evaluate.add_argument("--dataset-version", type=int,
                          help="Saved dataset snapshot; defaults to the current version")
    target = evaluate.add_mutually_exclusive_group(required=True)
    target.add_argument("--agent")
    target.add_argument("--prompt")
    pinned = evaluate.add_mutually_exclusive_group()
    pinned.add_argument("--version", type=int, help="Prompt version; defaults to the latest")
    pinned.add_argument("--label", help="Prompt label, e.g. production")
    evaluate.add_argument("--model", default="mock", help="Prompt evaluation and LLM-judge model")
    evaluate.add_argument("--release", help="Agent version or label; defaults to the draft")
    judged = evaluate.add_mutually_exclusive_group()
    judged.add_argument("--scorer", choices=SCORERS, help="Defaults to exact_match")
    judged.add_argument("--template", help="See: si eval templates")
    evaluate.add_argument("--threshold", type=float, default=1)
    return root


def show(value: Any) -> None:
    print(json.dumps(value, indent=2))


def variables(pairs: list[str]) -> dict[str, str]:
    values = {}
    for pair in pairs:
        name, separator, value = pair.partition("=")
        if not separator or not name:
            raise ValueError(f"--var expects KEY=VALUE, got {pair!r}")
        values[name] = value
    return values


def agent_fields(args: argparse.Namespace) -> dict[str, Any]:
    """Agent fields from --file, overridden by any flags given on the command line."""
    fields: Any = json.loads(args.file.read_text()) if args.file else {}
    if not isinstance(fields, dict):
        # The CLI reports ValueError as a usage error (exit 2); TypeError would escape.
        raise ValueError(f"{args.file} must contain a JSON object")  # noqa: TRY004
    flags = {
        "name": args.name, "model": args.model, "system_prompt": args.system_prompt,
        "tools": args.tools, "collection_ids": args.collection_ids, "max_steps": args.max_steps,
    }
    fields.update({name: value for name, value in flags.items() if value is not None})
    if args.action == "create" and not fields.get("name"):
        raise ValueError("Agent name required: pass NAME or a --file that sets name")
    if args.action == "update" and not fields:
        raise ValueError("Nothing to update: pass --file or at least one field flag")
    return fields


def cases(path: Path) -> list[dict[str, Any]]:
    items: Any = json.loads(path.read_text())
    if not isinstance(items, list):
        raise ValueError(f"{path} must contain a JSON list of cases")  # noqa: TRY004
    return items


def given(**fields: Any) -> dict[str, Any]:
    """Only the fields set on the command line."""
    return {name: value for name, value in fields.items() if value is not None}


def changes(**fields: Any) -> dict[str, Any]:
    values = given(**fields)
    if not values:
        raise ValueError("Nothing to update: pass at least one field flag")
    return values


def expected(args: argparse.Namespace) -> dict[str, Any]:
    if args.expected_json is not None:
        return {"expected": json.loads(args.expected_json)}
    return given(expected=args.expected)


def variants(specs: list[str]) -> list[dict[str, Any]]:
    """Parse NAME=REF[:WEIGHT] experiment variants."""
    parsed = []
    for spec in specs:
        name, separator, ref = spec.partition("=")
        ref, colon, weight = ref.partition(":")
        if not separator or not name or not ref or (colon and not weight):
            raise ValueError(f"--variant expects NAME=REF[:WEIGHT], got {spec!r}")
        variant: dict[str, Any] = {"name": name, "ref": ref}
        if colon:
            variant["weight"] = float(weight)
        parsed.append(variant)
    return parsed


def export_otlp(client: Client, args: argparse.Namespace) -> None:
    traces = client.otlp_traces(args.otlp_run_id, args.otlp_limit)
    if args.output is None:
        show(traces)
        return
    args.output.write_text(json.dumps(traces, indent=2))
    count = sum(len(scope.get("spans", [])) for resource in traces.get("resourceSpans", [])
                for scope in resource.get("scopeSpans", []))
    print(f"Wrote {count} spans to {args.output}", file=sys.stderr)


def report_run(run: dict[str, Any]) -> int:
    """Print the run; exit 2 when it needs a human or did not finish successfully."""
    show(run)
    if run["status"] == "waiting_approval":
        print(f"Approval required: si run approve {run['id']} (or si run reject {run['id']})",
              file=sys.stderr)
        return 2
    if run["status"] in {"failed", "interrupted", "cancelled"}:
        print(f"si: run {run['id']} {run['status']}: {run.get('error')}", file=sys.stderr)
        return 2
    return 0


def evaluate(client: Client, args: argparse.Namespace) -> int:
    if not 0 <= args.threshold <= 1:
        raise ValueError("Threshold must be between 0 and 1")
    dataset = json.loads(args.dataset.read_text()) if args.dataset else None
    target: dict[str, Any] = {"agent_id": args.agent} if args.agent else {
        "prompt_name": args.prompt,
    }
    if args.dataset_id:
        target["dataset_id"] = args.dataset_id
    if args.dataset_version is not None:
        target["dataset_version"] = args.dataset_version
    if args.version is not None:
        target["prompt_version"] = args.version
    if args.label:
        target["prompt_label"] = args.label
    if args.release:
        target["agent_release"] = args.release
    if args.template:
        target["template"] = args.template
    result = client.evaluate(dataset, args.scorer, model=args.model, threshold=args.threshold,
                             **target)
    show(result)
    return 0 if result["score"] >= args.threshold else 1


def execute(client: Client, args: argparse.Namespace) -> int:
    command = (args.command, getattr(args, "action", None))
    printed: dict[tuple[str, str | None], Callable[[], Any]] = {
        ("models", None): client.models,
        ("tools", None): client.tools,
        ("whoami", None): client.me,
        ("usage", None): client.usage,
        ("audit", None): lambda: client.audit(
            action=args.action_prefix, key_id=args.key_id, resource_id=args.resource_id,
            before=args.before, limit=args.limit),
        ("analytics", None): lambda: client.analytics(args.days),
        ("traces", None): lambda: client.traces(args.run_id, args.kind, before=args.before,
                                                limit=args.limit),
        ("ingest", None): lambda: client.ingest(args.collection, args.file),
        ("collection", "list"): client.collections,
        ("collection", "get"): lambda: client.get_collection(args.collection_id),
        ("collection", "create"): lambda: client.create_collection(args.name),
        ("collection", "rename"): lambda: client.rename_collection(args.collection_id, args.name),
        ("collection", "documents"): lambda: client.documents(args.collection_id),
        ("collection", "ingest-url"): lambda: client.ingest_url(args.collection_id, args.url),
        ("collection", "search"): lambda: client.search(args.collection_id, args.query,
                                                         args.limit),
        ("agent", "list"): client.agents,
        ("agent", "get"): lambda: client.get_agent(args.agent_id),
        ("agent", "create"): lambda: client.create_agent(**agent_fields(args)),
        ("agent", "releases"): lambda: client.agent_releases(args.agent_id),
        ("agent", "release"): lambda: client.release_agent(args.agent_id, args.notes),
        ("agent", "label"): lambda: client.set_agent_label(args.agent_id, args.label,
                                                           args.version),
        ("agent", "update"): lambda: client.update_agent(args.agent_id, **agent_fields(args)),
        ("run", "list"): lambda: client.runs(agent_id=args.agent, status=args.status,
                                             session_id=args.session, limit=args.limit),
        ("run", "get"): lambda: client.get_run(args.run_id),
        ("run", "cancel"): lambda: client.cancel_run(args.run_id),
        ("run", "feedback"): lambda: client.add_feedback(args.run_id, args.score, args.comment),
        ("feedback", "list"): lambda: client.run_feedback(args.run_id) if args.run_id
        else client.feedback(args.agent, args.limit),
        ("memory", "sessions"): lambda: client.memory_sessions(args.limit),
        ("memory", "list"): lambda: client.memory(args.session_id, limit=args.limit),
        ("memory", "add"): lambda: client.remember(args.session_id, args.content,
                                                   role=args.role, long_term=args.long_term),
        ("memory", "clear"): lambda: client.clear_memory(
            args.session_id, include_long_term=args.include_long_term),
        ("key", "list"): client.api_keys,
        ("prompt", "list"): client.prompts,
        ("prompt", "versions"): lambda: client.prompt_versions(args.name),
        ("prompt", "create"): lambda: client.create_prompt(
            args.name, args.template if args.template is not None else args.file.read_text()),
        ("prompt", "render"): lambda: client.render_prompt(args.name, args.version,
                                                           variables(args.var)),
        ("prompt", "labels"): lambda: client.prompt_labels(args.name),
        ("prompt", "label"): lambda: client.set_prompt_label(args.name, args.label, args.version),
        ("dataset", "list"): client.datasets,
        ("dataset", "get"): lambda: client.get_dataset(args.dataset_id),
        ("dataset", "create"): lambda: client.create_dataset(
            args.name, cases(args.file), args.description),
        ("dataset", "add"): lambda: client.add_dataset_items(args.dataset_id, cases(args.file)),
        ("dataset", "versions"): lambda: client.dataset_versions(args.dataset_id),
        ("dataset", "version"): lambda: client.get_dataset_version(args.dataset_id, args.version),
        ("dataset", "restore"): lambda: client.restore_dataset_version(args.dataset_id,
                                                                      args.version),
        ("eval", "list"): client.evals,
        ("eval", "templates"): client.evaluator_templates,
        ("eval", "pairwise"): lambda: client.pairwise_eval(
            args.eval_id, args.baseline_id, args.model, args.criteria),
        ("eval", "get"): lambda: client.get_eval(args.eval_id),
        ("annotation", "list"): client.annotation_queues,
        ("annotation", "get"): lambda: client.get_annotation_queue(args.queue_id),
        ("annotation", "create"): lambda: client.create_annotation_queue(args.name,
                                                                        args.description),
        ("annotation", "add"): lambda: client.enqueue_annotations(args.queue_id, args.run_ids),
        ("annotation", "items"): lambda: client.annotation_items(
            args.queue_id, status=args.status, limit=args.limit),
        ("annotation", "next"): lambda: client.next_annotation(args.queue_id),
        ("annotation", "submit"): lambda: client.submit_annotation(
            args.queue_id, args.item_id, args.score, args.comment, skip=args.skip),
        ("online-eval", "list"): lambda: client.online_evals(args.agent),
        ("online-eval", "create"): lambda: client.create_online_eval(
            args.agent_id, args.name, args.scorer, **expected(args),
            **given(template=args.template, model=args.model, sample_rate=args.sample_rate,
                    enabled=False if args.disabled else None)),
        ("online-eval", "update"): lambda: client.update_online_eval(args.rule_id, **changes(
            name=args.name, model=args.model, sample_rate=args.sample_rate, enabled=args.enabled,
            **expected(args))),
        ("online-eval", "results"): lambda: client.online_eval_results(args.rule_id, args.limit),
        ("automation", "list"): client.automations,
        ("automation", "create"): lambda: client.create_automation(
            args.name, args.trigger, "annotation_queue" if args.queue else "dataset",
            args.queue or args.dataset, **given(
                agent_id=args.agent, threshold=args.threshold,
                enabled=False if args.disabled else None)),
        ("automation", "update"): lambda: client.update_automation(args.rule_id, **changes(
            name=args.name, threshold=args.threshold, enabled=args.enabled)),
        ("experiment", "list"): client.experiments,
        ("experiment", "get"): lambda: client.get_experiment(args.experiment_id),
        ("experiment", "create"): lambda: client.create_experiment(
            args.name, args.prompt, variants(args.variant)),
        ("experiment", "start"): lambda: client.update_experiment(args.experiment_id, "running"),
        ("experiment", "stop"): lambda: client.update_experiment(args.experiment_id, "stopped"),
        ("experiment", "render"): lambda: client.render_experiment(
            args.experiment_id, args.subject, variables(args.var)),
        ("experiment", "outcome"): lambda: client.record_experiment_outcome(
            args.experiment_id, args.exposure_id, args.score),
        ("experiment", "results"): lambda: client.experiment_results(
            args.experiment_id, min_samples=args.min_samples, minimum_effect=args.minimum_effect),
        ("webhook", "list"): client.webhooks,
        ("webhook", "update"): lambda: client.update_webhook(args.webhook_id, **changes(
            url=args.url, events=args.events, enabled=args.enabled)),
        ("webhook", "deliveries"): lambda: client.webhook_deliveries(
            args.webhook_id, args.status, before=args.before, limit=args.limit),
        ("webhook", "replay"): lambda: client.replay_delivery(args.delivery_id),
        ("member", "list"): client.members,
        ("member", "add"): lambda: client.add_member(args.email, args.role),
        ("member", "role"): lambda: client.update_member(args.member_id, args.role),
        ("project", "import"): lambda: client.import_project(
            json.loads(args.file.read_text(encoding="utf-8")), dry_run=args.dry_run,
            on_conflict="skip" if args.skip_existing else "fail"),
        ("alert", "list"): client.alerts,
        ("alert", "create"): lambda: client.create_alert(
            args.name, args.metric, args.threshold, **given(
                agent_id=args.agent, window_minutes=args.window_minutes,
                cooldown_minutes=args.cooldown_minutes,
                enabled=False if args.disabled else None)),
        ("alert", "update"): lambda: client.update_alert(args.alert_id, **changes(
            name=args.name, threshold=args.threshold, window_minutes=args.window_minutes,
            cooldown_minutes=args.cooldown_minutes, enabled=args.enabled)),
        ("alert", "check"): lambda: client.check_alert(args.alert_id),
    }
    deleted: dict[tuple[str, str | None], tuple[Callable[[str], None], str, str]] = {
        ("annotation", "delete"): (client.delete_annotation_queue, "annotation queue", "queue_id"),
        ("online-eval", "delete"): (client.delete_online_eval, "online eval", "rule_id"),
        ("automation", "delete"): (client.delete_automation, "automation", "rule_id"),
        ("member", "remove"): (client.remove_member, "member", "member_id"),
        ("experiment", "delete"): (client.delete_experiment, "experiment", "experiment_id"),
        ("webhook", "delete"): (client.delete_webhook, "webhook", "webhook_id"),
        ("alert", "delete"): (client.delete_alert, "alert", "alert_id"),
    }
    if command in printed:
        show(printed[command]())
    elif command in deleted:
        remove, noun, field = deleted[command]
        remove(getattr(args, field))
        print(f"Deleted {noun} {getattr(args, field)}", file=sys.stderr)
    elif command == ("traces", "otlp"):
        export_otlp(client, args)
    elif command == ("webhook", "create"):
        show(client.create_webhook(args.url, args.events))
        print("Store the signing secret now; SI will not show it again.", file=sys.stderr)
    elif command == ("webhook", "test"):
        result = client.test_webhook(args.webhook_id)
        show(result)
        if not result["delivered"]:
            print(f"si: webhook {args.webhook_id} delivery failed", file=sys.stderr)
            return 1
    elif command == ("chat", None):
        if args.stream:
            for chunk in client.stream(args.input, args.model):
                print(chunk, end="", flush=True)
            print()
        else:
            print(client.chat(args.input, args.model)["choices"][0]["message"]["content"])
    elif command == ("collection", "delete"):
        client.delete_collection(args.collection_id)
        print(f"Deleted collection {args.collection_id}", file=sys.stderr)
    elif command == ("collection", "delete-document"):
        client.delete_document(args.collection_id, args.document_id)
        print(f"Deleted document {args.document_id}", file=sys.stderr)
    elif command == ("feedback", "delete"):
        client.delete_feedback(args.feedback_id)
        print(f"Deleted feedback {args.feedback_id}", file=sys.stderr)
    elif command == ("collection", "reembed"):
        for batch in client.reembed_collection(args.collection_id):
            print(f"{batch['remaining']} chunks left", file=sys.stderr)
    elif command == ("agent", "unlabel"):
        client.delete_agent_label(args.agent_id, args.label)
        print(f"Removed label {args.label} from {args.agent_id}", file=sys.stderr)
    elif command == ("project", "export"):
        bundle = client.export_project()
        if args.file is None:
            show(bundle)
        else:
            args.file.write_text(json.dumps(bundle, indent=2, ensure_ascii=False) + "\n",
                                 encoding="utf-8")
            print(f"Wrote {args.file}", file=sys.stderr)
    elif command == ("eval", "compare"):
        comparison = client.compare_evals(args.eval_id, args.baseline_id)
        show(comparison)
        return 1 if comparison["regressed"] else 0
    elif command == ("prompt", "unlabel"):
        client.delete_prompt_label(args.name, args.label)
        print(f"Removed label {args.label} from {args.name}", file=sys.stderr)
    elif command == ("dataset", "delete"):
        client.delete_dataset(args.dataset_id)
        print(f"Deleted dataset {args.dataset_id}", file=sys.stderr)
    elif command == ("memory", "delete"):
        client.delete_memory(args.memory_id)
        print(f"Deleted memory {args.memory_id}", file=sys.stderr)
    elif command == ("key", "create"):
        show(client.create_api_key(args.name, args.role, args.expires_in_days))
        print("Store this key now; SI will not show it again.", file=sys.stderr)
    elif command == ("key", "revoke"):
        client.revoke_api_key(args.key_id)
        print(f"Revoked key {args.key_id}", file=sys.stderr)
    elif command == ("agent", "delete"):
        client.delete_agent(args.agent_id)
        print(f"Deleted agent {args.agent_id}", file=sys.stderr)
    elif command == ("agent", "run"):
        return report_run(client.run_agent(args.agent_id, args.input, session_id=args.session,
                                           browser_session_id=args.browser, release=args.release,
                                           wait=not args.no_wait, timeout=args.timeout))
    elif command == ("browser", "list"):
        show(client.browser_sessions())
    elif command == ("browser", "open"):
        show(browser_state(client.open_browser(args.url), None))
    elif command == ("browser", "get"):
        show(browser_state(client.get_browser(
            args.browser_session_id, screenshot=args.screenshot is not None), args.screenshot))
    elif command == ("browser", "act"):
        state = client.browser_act(args.browser_session_id, json.loads(args.actions))
        show(browser_state(state, args.screenshot))
        if state.get("error"):
            print(f"si: {state['error']}", file=sys.stderr)
            return 1
    elif command == ("browser", "close"):
        client.close_browser(args.browser_session_id)
        print(f"Closed browser session {args.browser_session_id}", file=sys.stderr)
    elif command in {("run", "approve"), ("run", "reject")}:
        return report_run(client.approve(args.run_id, approved=args.action == "approve"))
    elif command == ("run", "resume"):
        return report_run(client.resume_run(args.run_id, wait=not args.no_wait,
                                            timeout=args.timeout))
    elif command == ("run", "events"):
        for event in client.run_events(args.run_id, last_event_id=args.after):
            print(json.dumps(event), flush=True)
    elif command == ("eval", "run"):
        return evaluate(client, args)
    return 0


def browser_state(state: dict[str, Any], screenshot: Path | None) -> dict[str, Any]:
    """Save the screenshot to a file if asked; never print the base64 image."""
    image = state.pop("screenshot", None)
    if screenshot is not None and image:
        screenshot.write_bytes(base64.b64decode(image.split(",", 1)[1]))
        state["screenshot_file"] = str(screenshot)
    return state


def main() -> int:
    root = parser()
    args = root.parse_args()
    if args.command == "eval" and args.action == "run":
        if args.agent and (args.version is not None or args.label):
            root.error("--version and --label apply only to --prompt evaluations")
        if (args.dataset is None) == (args.dataset_id is None):
            root.error("pass exactly one of DATASET or --dataset-id")
        if args.dataset_version is not None and args.dataset_id is None:
            root.error("--dataset-version applies only to --dataset-id")
    try:
        with Client(args.api_url, args.api_key) as client:
            return execute(client, args)
    except (SIError, ValueError, OSError, TimeoutError, httpx.HTTPError) as error:
        print(f"si: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
