"""Tool definitions, and the selection function that cannot see the reasoning dial
(§9.5, §32.33, §15.2).

## Model Experience

**Model-visible text:** every selected tool's `name`, `description` and JSON-schema
`parameters`, serialized into the request's `tools` array. Nothing else — this module
contributes no prose to any message.

**Token effect:** proportional to the registered tool set, paid on every request that
offers tools and on none that does not. A tool's description is written once and read by
the model on every turn for the life of the product, which is why it belongs in a
reviewed declaration rather than beside the code that implements the tool.

**KV cache effect:** none, when the set is stable. The `tools` array sits in the request
prefix ahead of the message surface, so an unchanged set is cached exactly like an
unchanged system prompt — and a set that varies per turn invalidates the prefix for every
turn it varies on. Selection is therefore deterministic in its inputs, and the inputs
deliberately exclude anything that changes turn to turn for reasons unrelated to which
tools exist.

---

**The reasoning parameter is absent from this module, and that is the enforcement.**
§4.2.4 states the decoupling as a hard architectural requirement precisely so a future
engineer cannot couple "High reasoning" to "web search enabled", and §32.33 records why
it is a signature rather than a convention: a convention would not survive that change,
and a signature that cannot express the coupling does. `select_tools` therefore takes the
registry and nothing else. `tests/eulen/inference/test_reasoning_decoupling.py` holds
that against the source tree as well as against behaviour, because the failure this rule
guards is a *reference* appearing where it should not.

**The same rule covers skills** (§15.2, §32.50). A skill's content enters the request as
ordinary user-role content; the tool-selection function receives no skill-derived input,
for the same reason it receives no reasoning-derived input. Phase 10 adds skills without
adding a parameter here.

**No tool is registered at this phase, and the registry is not therefore decorative.**
Phase 7 registers retrieval, Phase 8 web search and the source stack, Phase 10 the
agentic surface. What exists now is the shape they register into and the rule they
inherit — established here because §29.2's decoupling test is not optional and a rule
introduced alongside its first violation-shaped feature is a rule introduced too late.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """One tool, as the model is told about it (§9.3).

    A value object rather than a callable: this is the *declaration* the request carries,
    and what a tool does when invoked is the concern of the package that owns it. Keeping
    them apart is what lets the retrieval layer own its implementation while the
    inference layer owns what the model sees — and it is why a tool's model-visible text
    is reviewable here under one `Model Experience` block rather than scattered.
    """

    name: str
    description: str
    """What the model reads to decide whether to call it. Model-visible on every request
    that offers the tool, so it is authored text with a token cost, not a code comment."""

    parameters: dict[str, Any] = field(default_factory=dict)
    """JSON Schema for the tool's arguments, serialized verbatim onto the wire."""

    def as_wire(self) -> dict[str, Any]:
        """The provider's tool shape."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class DuplicateToolError(ValueError):
    """Two tools were registered under one name.

    A programming error, and a loud one: the provider addresses a tool call by name, so
    two definitions sharing a name means a call whose destination is whichever
    registration happened to be last.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"A tool named {name!r} is already registered.")


class ToolRegistry:
    """Every tool this deployment can offer, in registration order.

    Order is preserved because it reaches the model: a stable order is a stable request
    prefix, and a set that reordered itself between turns would invalidate the provider's
    prefix cache on every turn for no behavioural gain (§32.32's cost lever, one layer
    out).
    """

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> None:
        """Add a tool. Registering one name twice is a programming error."""
        if tool.name in self._tools:
            raise DuplicateToolError(tool.name)
        self._tools[tool.name] = tool

    @property
    def tools(self) -> tuple[ToolDefinition, ...]:
        """Everything registered, in registration order."""
        return tuple(self._tools.values())


def select_tools(registry: ToolRegistry) -> tuple[ToolDefinition, ...]:
    """The tools offered on a turn (§9.5, §32.33).

    **The signature is the architecture.** Whatever later phases add as inputs to this
    decision — a turn's scope, an entitlement, a source's health — the reasoning
    temperature is never one of them, and it cannot be smuggled in as part of something
    else: a parameter that carried it would be a parameter this function's own test
    rejects.

    Today the answer is everything registered. That is not a placeholder for a policy
    nobody has written; it is the correct answer while every registered tool is available
    to every turn, and inventing a filter with no input to filter on would be inventing
    the coupling this module exists to prevent.
    """
    return registry.tools
