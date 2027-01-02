# Security

## Reporting a vulnerability

Please do not disclose vulnerabilities, credentials, or customer data in a public
issue. Report them privately through
[GitHub's security advisory form](https://github.com/charles2ke/SI/security/advisories/new).
Include the affected version, steps to reproduce, impact, and any suggested fix;
do not include real secrets or sensitive data. If private reporting is unavailable,
contact a repository maintainer privately before sharing details.

## Deployment

See the [production deployment](README.md#production-deployment) and
[security boundaries](README.md#security-boundaries) guidance before exposing SI.
The local demo credentials in `.env.example` are not for deployment. Supply
unique secrets through your deployment's secret management system, restrict access
to them, and rotate any credential that may have been exposed.
