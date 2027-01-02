# Contributing

Please describe the problem and intended behavior in an issue or pull request.
Keep changes focused and add tests for behavior changes. Do not include secrets,
private data, or production credentials in commits, fixtures, logs, or reports.
Report security issues privately as described in [SECURITY.md](SECURITY.md).

## Checks

Follow the [development and CI instructions](README.md#development-and-ci) for
the API, SDK, and web application. Run the relevant checks locally; CI also
requires PostgreSQL and Redis for integration tests and builds the Compose stack.
For the Workflow Builder integration, run:

```sh
cd integrations/workflowbuilder
pnpm install --frozen-lockfile
pnpm typecheck
pnpm build
pnpm test
```

Commit lockfile updates alongside dependency changes and use frozen installs to
verify them. Review dependency updates for compatibility and security before
merging. See [production deployment](README.md#production-deployment) for the
operational responsibilities that are not provided by local development.
