"""`python -m eulen.accounts.pricing --check | --lock` — the catalog lock (`catalog.main`).

The entry point is the package rather than `catalog` itself: importing `eulen.accounts`
already imports `catalog`, so running that module as `__main__` would execute a second copy
of it beside the one every other module holds.
"""

from __future__ import annotations

from eulen.accounts.pricing.catalog import main

if __name__ == "__main__":
    raise SystemExit(main())
