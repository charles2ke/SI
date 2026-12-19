"""Small CLI suitable for interactive use and threshold-based CI evaluation."""

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from .client import Client, SIError

SCORERS = ["exact_match", "contains", "regex", "json_schema", "llm_judge"]
RUN_STATUSES = [
    "queued", "running", "waiting_approval", "cancelling",
    "completed", "failed", "interrupted", "cancelled",
]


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
    run = agents.add_parser("run")
    run.add_argument("agent_id")
    run.add_argument("input")
    run.add_argument("--session")
    run.add_argument("--no-wait", action="store_true")
    run.add_argument("--timeout", type=float, default=120)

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
    issue.add_argument("--role", choices=["admin", "developer", "viewer"], default="developer")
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

    evaluations = commands.add_parser("eval").add_subparsers(dest="action", required=True)
    evaluations.add_parser("list")
    evaluations.add_parser("get").add_argument("eval_id")
    evaluate = evaluations.add_parser("run")
    evaluate.add_argument("dataset", type=Path, nargs="?", help="JSON cases; or use --dataset-id")
    evaluate.add_argument("--dataset-id", help="Evaluate a saved dataset")
    target = evaluate.add_mutually_exclusive_group(required=True)
    target.add_argument("--agent")
    target.add_argument("--prompt")
    pinned = evaluate.add_mutually_exclusive_group()
    pinned.add_argument("--version", type=int, help="Prompt version; defaults to the latest")
    pinned.add_argument("--label", help="Prompt label, e.g. production")
    evaluate.add_argument("--model", default="mock", help="Prompt evaluation and LLM-judge model")
    evaluate.add_argument("--scorer", default="exact_match", choices=SCORERS)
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
    if args.version is not None:
        target["prompt_version"] = args.version
    if args.label:
        target["prompt_label"] = args.label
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
        ("eval", "list"): client.evals,
        ("eval", "get"): lambda: client.get_eval(args.eval_id),
    }
    if command in printed:
        show(printed[command]())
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
                                           wait=not args.no_wait, timeout=args.timeout))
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


def main() -> int:
    root = parser()
    args = root.parse_args()
    if args.command == "eval" and args.action == "run":
        if args.agent and (args.version is not None or args.label):
            root.error("--version and --label apply only to --prompt evaluations")
        if (args.dataset is None) == (args.dataset_id is None):
            root.error("pass exactly one of DATASET or --dataset-id")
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
