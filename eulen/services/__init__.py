"""The platform-services tier: the code two or more blocks need and no block owns
(`EULEN_MODULAR_MONOLITH.md` §3.4, D1).

§1's eleven functional areas are the product's domains; a service several of them need equally
belongs to none of them. Left in the block that happened to hold it, every other block imports
*upward* into that block — §17.4's notification deliverer and §16.4.1's diagram renderer each
carry a dozen such edges (B4, B5). Given a package of its own beneath every block, each of them
imports *downward* instead, which is the direction the `layers` contract holds.

**The admission rule, and it is the whole rule.** A service enters only if two or more blocks
need it **and** it needs nothing from any block. The first half is held by
`tests/eulen/test_services.py`, which fails unless every module on the tier's frozen surface is
imported by at least two blocks; the second is held by the `layers` contract, which places this
package beneath every block, so an import from here into one is an upward import. A candidate
failing either half stays where it is: card sets and Library reads need `workspace`'s models and
are reached through D3's injected port, and `workspace.reference_export` reads
`knowledge.models`. Anything else entering the tier is a founder decision (§3.4).

**Built from the kernel, and only the kernel.** The tier may import `inference`, `accounts`,
`security`, `data` and `observability`, plus `eulen.blocks` — the manifest type, which every
package's manifest needs, so it sits above the kernel and this tier sits above it.

**Not an extension point.** An extension point (§3.3) is where interchangeable implementations
plug in behind a protocol; a platform service is one implementation several blocks call. The
diagram renderer is both at once — its port is B5's, and the renderer behind the port is what
moves here.
"""

from __future__ import annotations

__all__: list[str] = []
