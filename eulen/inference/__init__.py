"""The inference layer.

§1 area 3 — §8, §9, §20. Established in Phase 5; context assembly in Phase 6.

Context assembly against one shared budget, the Eulen-owned serialization layer over
the managed provider, reasoning temperature, and admission control.

Two structural rules govern this package and are enforced by test rather than by review:

- **Reasoning is decoupled from tools** (§9.5, §32.33). The tool-selection function's
  signature does not receive the reasoning parameter at all, so a future change cannot
  couple "High reasoning" to "web search enabled" even by accident.
- **Auxiliary calls append, never prepend** (§9.4, §32.32). Prepending invalidates the
  provider's prefix cache before the shared content, which is the single largest
  identified input-token lever in the product.

Every module here that contributes model-visible content carries a `## Model Experience`
block, lint-enforced (§9.8, §32.36).

No code yet: Phase 1 establishes the boundary, not the contents.
"""
