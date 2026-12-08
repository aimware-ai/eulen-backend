"""§29.2's reasoning/tool decoupling test, which is not optional (§9.5, §32.33).

**The rule:** the set of tools offered for a turn is identical across every reasoning
level the served model offers, holding every other input fixed. §4.2.4 states it as a hard
architectural requirement precisely so that a future engineer cannot couple "High reasoning" to "web
search enabled", and §32.33 records why the enforcement is a *signature* rather than a
convention — a convention would not survive that change.

**Both halves are here, and the second is the one that lasts.** The behavioural assertion
proves today's tool set does not vary. The source-level assertion proves the tool module
cannot see the reasoning parameter at all, which is what will still be true after Phase 7
registers retrieval tools, Phase 8 registers search, and Phase 10 registers the agentic
surface. Asserting only behaviour would pass a codebase where the coupling exists but is
not yet exercised.

The same rule covers skills (§15.2, §32.50): a skill's content is ordinary user-role
content and the selection function receives no skill-derived input either. Phase 10 adds
that assertion to this module rather than starting a second one.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from eulen.accounts.ledger import Purpose
from eulen.inference import reasoning as reasoning_module
from eulen.inference import tools as tools_module
from eulen.inference.client import InferenceClient, InferenceRequest
from eulen.inference.reasoning import effort_for
from eulen.inference.tools import (
    DuplicateToolError,
    ToolDefinition,
    ToolRegistry,
    select_tools,
)
from eulen.inference.wire import Message
from tests.conftest import REPOSITORY_ROOT
from tests.eulen.inference.conftest import LEVELS, build_client

TOOLS_MODULE = REPOSITORY_ROOT / "eulen" / "inference" / "tools.py"

REASONING_IDENTIFIERS = (
    "reasoning",
    "reasoning_default",
    "reasoning_effort",
    "reasoning_levels",
    "ReasoningLevels",
    "levels",
    "effort_for",
    "temperature",
    "effort",
)
"""Every name by which the reasoning parameter could reach tool selection.

Listed literally rather than inferred. A cleverer check that reasoned about intent would
be one nobody trusts when it fires, which is the same discipline
`tests/eulen/accounts/test_role.py` follows for the two fields that must never acquire
power.
"""


def _identifiers(path: Path) -> set[str]:
    """Every name mentioned in a module, however it is mentioned."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.keyword | ast.arg) and node.arg is not None:
            names.add(node.arg)
    return names


def test_the_tool_module_exists_where_the_sweep_expects_it() -> None:
    """A guard on the sweep: a renamed module would silently stop being checked."""
    assert TOOLS_MODULE.exists()


@pytest.mark.parametrize("identifier", REASONING_IDENTIFIERS)
def test_the_tool_module_never_mentions_the_reasoning_parameter(identifier: str) -> None:
    """§32.33, held against the source tree rather than against behaviour.

    The failure this guards is a *reference* appearing where it should not, which no
    behavioural test catches until somebody writes the branch that uses it.
    """
    assert identifier not in _identifiers(TOOLS_MODULE), (
        f"eulen/inference/tools.py references {identifier!r}; §9.5 and §32.33 keep the "
        "reasoning parameter out of tool selection entirely"
    )


def test_the_tool_module_imports_nothing_from_the_reasoning_module() -> None:
    """A signature cannot express the coupling if the type is not even in scope."""
    source = TOOLS_MODULE.read_text(encoding="utf-8")

    assert "eulen.inference.reasoning" not in source
    assert reasoning_module.__name__ not in getattr(tools_module, "__dict__", {})


def test_the_selection_functions_signature_cannot_carry_a_reasoning_parameter() -> None:
    """§32.33's actual mechanism: a signature that cannot express the coupling."""
    parameters = inspect.signature(select_tools).parameters

    assert list(parameters) == ["registry"]
    assert all(identifier not in parameters for identifier in REASONING_IDENTIFIERS)


@pytest.fixture
def registry() -> ToolRegistry:
    """Two real tool declarations, so the behavioural assertion is not vacuous.

    Registered by the test rather than by the application because no tool exists until
    Phase 7 — and a decoupling assertion over an empty set would pass for the wrong
    reason and keep passing after the coupling arrived.
    """
    built = ToolRegistry()
    built.register(
        ToolDefinition(
            name="search_course_material",
            description="Search the student's own course material.",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        )
    )
    built.register(
        ToolDefinition(
            name="search_web",
            description="Search the public web.",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        )
    )
    return built


def test_the_tool_set_is_identical_across_every_reasoning_level(
    registry: ToolRegistry,
) -> None:
    """§29.2's assertion, at the level a caller actually sees."""
    offered = {level: select_tools(registry) for level in LEVELS.levels}

    # Compared by name and by declaration, not by identity: what must be identical is
    # what the model is told, and a `ToolDefinition` carries a schema dict that no set
    # can hold.
    rendered = {repr([tool.as_wire() for tool in tools]) for tools in offered.values()}
    assert len(rendered) == 1
    assert all(len(tools) == 2 for tools in offered.values())


def test_the_serialised_request_offers_the_same_tools_at_every_setting(
    registry: ToolRegistry,
) -> None:
    """The same assertion against the bytes, which is what the model actually receives.

    Holding everything else fixed: the same messages, the same purpose, the same tools.
    Only `reasoning_effort` differs between the payloads, and that difference is the entire
    permitted effect of the level.
    """
    client = build_client()
    messages = (Message.system("prefix"), Message.user("question"))

    payloads = {
        temperature: client.payload(
            _request(messages, registry, temperature),
        )
        for temperature in LEVELS.levels
    }

    tool_payloads = {temperature: body["tools"] for temperature, body in payloads.items()}
    assert len({repr(tools) for tools in tool_payloads.values()}) == 1

    efforts = {body["extra_body"]["reasoning_effort"] for body in payloads.values()}
    assert efforts == set(LEVELS.levels)
    assert len(efforts) == len(LEVELS.levels), "one behaviour per level, none aliased"


def _request(
    messages: tuple[Message, ...],
    registry: ToolRegistry,
    temperature: str,
) -> InferenceRequest:
    return InferenceRequest(
        messages=messages,
        purpose=Purpose.CHAT,
        effort=effort_for(Purpose.CHAT, temperature, LEVELS),
        tools=select_tools(registry),
    )


def test_a_client_is_constructible_without_naming_a_reasoning_setting() -> None:
    """A last structural check: the client's own construction chooses no level.

    A level reaches the wire only through an `InferenceRequest`'s already-decided `effort`,
    so there is no per-process default anybody could set and forget. The client is given the
    *set* of levels it may send (`levels`, which readiness compares with the provider's), and
    nothing it sends is read from it.
    """
    parameters = inspect.signature(InferenceClient.__init__).parameters

    assert all(
        identifier not in parameters
        for identifier in REASONING_IDENTIFIERS
        if identifier not in {"levels", "ReasoningLevels"}
    )
    assert "credential" in parameters


def test_two_tools_cannot_share_a_name() -> None:
    """The provider addresses a tool call by name, so a duplicate is a call with two
    destinations and whichever registration happened last wins."""
    built = ToolRegistry()
    built.register(ToolDefinition(name="search_web", description="Search the web."))

    with pytest.raises(DuplicateToolError):
        built.register(ToolDefinition(name="search_web", description="Search it again."))


def test_registration_order_is_preserved_because_it_reaches_the_model() -> None:
    """A set that reordered itself between turns would invalidate the prefix cache on
    every turn for no behavioural gain (§32.32, one layer out)."""
    built = ToolRegistry()
    for name in ("a_tool", "b_tool", "c_tool"):
        built.register(ToolDefinition(name=name, description=f"Does {name}."))

    assert [tool.name for tool in select_tools(built)] == ["a_tool", "b_tool", "c_tool"]
