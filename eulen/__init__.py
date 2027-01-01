"""The Eulen backend — a modular monolith, not a service mesh (§2.1, §32.1).

§1's eleven functional areas are eleven of the packages beside this file. They are Python
packages with explicit internal interfaces, not independently deployed services: nothing
in Eulen's scale projection requires scaling one area against another, and a distributed
system would multiply the failure modes one team has to reason about.

The twelfth, `services`, is not a functional area: it is the platform-services tier, holding
the code two or more blocks need and no block owns (`EULEN_MODULAR_MONOLITH.md` §3.4, D1).

| Package | §1 area | Architecture |
|---|---|---|
| `accounts` | Identity, accounts, onboarding, entitlement | §5, §18, §19 |
| `chat` | The conversation system | §7 |
| `inference` | The inference layer | §8, §9, §20 |
| `knowledge` | The retrieval / knowledge layer | §10 |
| `memory` | The contextual memory layer | §11 |
| `agent` | Escalated and agentic capability | §12–§15 |
| `workspace` | The workspace | §16 |
| `retention` | Retention surfaces | §17 |
| `billing` | Billing | §19 |
| `security` | Security and abuse prevention | §6, §21 |
| `analytics` | Platform analytics | §23 |
| `services` | — the platform-services tier, not a §1 area | `EULEN_MODULAR_MONOLITH.md` §3.4 |

`observability` sits beside them and is not one of them: it is the cross-cutting layer
every area emits through (§25), and it imports from none of them. `data` is the second
cross-cutting package, with the same one-way rule. `services` is neither: it is built from
the kernel and reached by the blocks, which is what its admission rule requires (§3.4).

Package names follow the architecture wherever it supplies one — `accounts` (§5.2),
`chat`, `knowledge`, `agent` and `workspace` (§4.2's schema-domain grouping) — so the
directory tree and the schema-ownership table use the same words for the same things.

`config/` is a sibling of this package rather than a member of it, and holds settings
only, never domain code.

One codebase, four process roles (§30.1): `api`, `worker`, `scheduler`, and the separate
batch `ingest` image. `SERVICE_ROLE` says which one a process is; the `Procfile` declares
all four from the first deploy.

`console` is none of the above and no part of the backend: the staff console, a separate
service run from this tree, which reaches the product only over the API's signed operator
surface and imports nothing here but `observability` and `security` (`eulen/console`).
"""

from __future__ import annotations

import sys

# Pillow's `ImageMath` divides in C with no check for the one division that ends the process
# (CVE-2026-137940), and no release fixes it yet (§32.129). Nothing Eulen runs evaluates an
# expression with it, and from here no process of Eulen's can: importing the module, or the
# compiled one it calls, is refused, whoever asks. Every process imports this package first.
# Remove both lines, and the audit's exception, when the lock moves to a fixed Pillow.
sys.modules["PIL.ImageMath"] = None  # type: ignore[assignment]
sys.modules["PIL._imagingmath"] = None  # type: ignore[assignment]

__all__: list[str] = []
