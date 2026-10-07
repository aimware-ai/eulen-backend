"""Third-party software Eulen operates, as distinct from software Eulen wrote.

Three directories hold code that ships, and the split is by *who owns the behaviour*:

- `eulen/` — the product. Every line is ours, and a change needs a release.
- `deploy/` — our own supporting services, built from our own code (`deploy/diagram-browser/`
  wraps a vendored Playwright server).
- `vendors/` — third-party services we run ourselves instead of buying. Upstream owns the
  behaviour; we own the version we pin, the configuration we give it, the glue that keeps it
  running, and the upgrade procedure.

A vendor package is importable — `vendors.supabase_auth` — rather than hyphenated, because a
hyphenated directory is invisible to `ruff`, `mypy`, `pytest` and the coverage floor. An
integration this consequential is production code, and production code in this repository is
linted, typed, measured and tested by the same gates as everything else.
"""
