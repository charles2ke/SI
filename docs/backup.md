# Backup, restore and moving a project

## Back up everything

Postgres holds all durable data: projects, users, keys (as hashes), agents, prompts, datasets,
documents with their text and vectors, runs, traces, the audit log and webhook deliveries.

```sh
docker compose exec -T postgres pg_dump -U si -Fc si > si-$(date +%F).dump
```

Keep these separately, as the dump doesn't include them:

- **`.env`**, above all `SI_KEY_HASH_SECRET` (or `SI_BOOTSTRAP_KEY` if that is empty). With another
  value every API key stops working.
- **Redis**, only if you want to keep this month's budget counters. Without it the counters restart
  at zero. Queued runs are kept in Postgres, and a starting worker queues them again.

The dump contains prompts, documents and webhook signing secrets, so encrypt it and limit who can
read it.

## Restore

Restore into an empty database, with the API and worker stopped:

```sh
docker compose stop api worker
docker compose exec postgres dropdb -U si si      # deletes the current data
docker compose exec postgres createdb -U si si
docker compose exec -T postgres pg_restore -U si --exit-on-error -d si < si-2026-01-31.dump
docker compose start api
```

The API applies any newer migrations when it starts, so an older dump works with a newer SI. Check
`/health/ready`, then inspect queued runs and reconcile or cancel them before starting workers.
A run captured as queued may have started after the dump was taken; starting a worker can run it
again and repeat external tool side effects. Runs that were executing when the dump was taken become
`interrupted`; look at their events before resuming them. Webhook deliveries that were waiting are
sent, so receivers may see an event ID again. Practise a restore before you need one.

## Move one project

A bundle is a JSON file with a project's agents (with releases and labels), prompts (with versions
and labels), current dataset cases, and collection names with their document names. URL document
names are replaced with `[URL document]` to avoid exposing credentials in URLs.

```sh
si project export bundle.json                  # an admin key of the source project
si project import bundle.json --dry-run        # an admin key of the target project
si project import bundle.json                  # --skip-existing keeps items whose name exists
```

An import succeeds completely or changes nothing, and creates new IDs. It lists the documents to
upload again, because a bundle has no document contents; URL placeholders do not identify their
original addresses. With `--skip-existing`, an import rejects ambiguous matches when multiple source
or target collections share the name of a collection in the other project. It also leaves out keys,
members, webhooks, alerts, rules, experiments, runs, traces, evaluation results and earlier dataset
versions, so it does not replace a database backup. Prompts and cases can hold sensitive text;
treat the file accordingly.
