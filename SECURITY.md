# Security policy

Srezix runs code that a language model writes from a user's prompt, so we
take reports about the platform's isolation, authentication and data handling
seriously.

## Reporting a vulnerability

Please report privately through GitHub:
**Security → Report a vulnerability** on this repository
(<https://github.com/Srezuhara/Srezix/security/advisories/new>).

Please do not open a public issue for a security problem, and do not test
against the live site at srezix.vercel.app beyond what is needed to show the
issue: no denial of service, no access to other people's accounts or builds,
and no automated scanning.

Include what you found, how to reproduce it, and what an attacker could do
with it. You should get a first reply within a week.

## Scope

In scope: the API (`api_platform/`), the build pipeline and its sandbox
(`agents/`, `tools/`, `docker/`), the web app (`frontend/`) and the deployment
configuration in this repository.

Out of scope: code that Srezix *generated* for a user (it is the user's own
app), and findings that need a compromised account or device to begin with.

## Supported versions

Only the current `main` branch, which is what the live site runs.
