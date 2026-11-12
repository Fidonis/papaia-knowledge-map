# Security policy

We take the security of `papaia-knowledge-map` seriously. Thanks for helping
us keep it safe.

## Supported versions

Security fixes are issued for the latest published `0.x` release.
Older `0.x` releases receive only critical-severity fixes on a
best-effort basis.

| Version | Status |
|---|---|
| `0.x` (latest) | ✅ supported |
| Older `0.x` | 🟡 critical fixes only |

A separate policy will be added once a stable `1.0` ships.

## Reporting a vulnerability

**Do not open a public issue for security problems.**

Please report vulnerabilities through GitHub's
[Private Vulnerability Reporting](https://github.com/Fidonis/papaia-knowledge-map/security/advisories/new).
This routes the report directly to the maintainers in a private
advisory.

If for some reason you cannot use the private reporting flow, contact
the maintainers at `security@fidonis.de` and we will open the private
advisory on your behalf.

Please include:

- A clear description of the vulnerability and its impact
- Steps to reproduce (a minimal proof of concept is ideal)
- The version / commit affected
- Any suggested mitigation or fix, if you have one

## What to expect

- We acknowledge new reports within **7 days**.
- We aim to provide an assessment (accepted / declined / needs more
  information) within **14 days** of acknowledgement.
- Accepted vulnerabilities are fixed in a patch release as soon as
  practical; we coordinate the disclosure timeline with the reporter.

## Scope notes

The server trusts the rendered map directory as platform-controlled input,
but map entries originate from third-party add-on manifests: anything that
lets instruction-shaped or access-widening content pass the platform's
intake validation and reach a model is in scope, as is anything that lets a
caller see or infer a source outside their realm roles.
