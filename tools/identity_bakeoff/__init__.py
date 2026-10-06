"""A practical comparison of three identity providers against Eulen's own token verifier.

```
uv run --no-project --python 3.13 --with httpx2 --with "pyjwt[crypto]" \
    python -m tools.identity_bakeoff.run <supabase|keycloak|logto> --out <dir>
```

**What it measures.** Each candidate is started as a container beside a plain Postgres, a mail
sink, and one mock server that answers as Google, Apple, Facebook, Microsoft, X and Cloudflare
Turnstile. The candidate's *own, unmodified* provider code is the thing under test: the
containers resolve the real provider hostnames to the mock and trust its CA, so nothing is
reconfigured to point somewhere friendly. Every token a candidate issues is then handed to
`eulen/accounts/identity.py`'s `OidcIdentityProvider`, loaded from the repository file as it is,
and the harness records what that verifier accepts, what it refuses, and the CPU and memory the
candidate consumed doing it.

**What it cannot measure, stated once.** The five real providers are never contacted, so what is
proven about a provider is the candidate's handling of that provider's *documented wire
behaviour* (each mock cites the page it follows), not that a live app registration works.

Nothing here is imported by application code or shipped in a process role (§30.1).
"""

from __future__ import annotations

__all__: list[str] = []
