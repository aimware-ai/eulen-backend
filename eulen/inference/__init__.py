"""The inference layer.

§1 area 3 — §8, §9, §20. Established in Phase 5; context assembly in Phase 6.

The Eulen-owned serialization layer over the managed provider, reasoning temperature,
admission control, context assembly (§8) and the metered path that composes them.

Four structural rules govern this package and each is enforced by test rather than by
review:

- **Reasoning is decoupled from tools** (§9.5, §32.33). `select_tools` does not receive
  the reasoning parameter, `tools.py` does not import `reasoning.py`, and a test holds
  both against the source tree as well as against behaviour.
- **Auxiliary calls append, never prepend** (§9.4, §32.32). Prepending invalidates the
  provider's prefix cache before the shared content, which is the single largest
  identified input-token lever in the product — which is why `structured.py` writes its
  own JSON-object retry rather than using the library's, whose mode mutates the system
  message.
- **Nothing calls the provider except through `MeteredInference`** (§0.3 of the
  implementation plan). Metering precedes inference so that no model call is ever made on
  an unmetered path.
- **Saturation queues, it never fails** (§20.1), and a queued turn carries no ETA and no
  position (§20.3) — the numbers are not produced, so no future client can render one.

Every module here that contributes model-visible content carries a `## Model Experience`
block, lint-enforced (§9.8, §32.36).
"""
