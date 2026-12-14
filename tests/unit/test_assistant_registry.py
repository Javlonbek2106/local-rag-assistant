"""M4.5: tool definitions are validated when they are registered; the registry is deterministic and runs nothing."""

import pytest
from pydantic import BaseModel, Field

from rag.assistant.contracts import (
    Cancellation,
    Classification,
    Permission,
    Tool,
    ToolInput,
)
from rag.assistant.registry import RegistryError, ToolRegistry
from tests.assistant_support import EchoTool, context


def test_tools_are_found_by_their_id_and_listed_in_one_order_whatever_the_order_of_registration():
    first, second = EchoTool("test.alpha"), EchoTool("test.beta")
    for tools in ([first, second], [second, first]):
        registry = ToolRegistry(tools)
        assert [t.definition.id for t in registry.all()] == ["test.alpha", "test.beta"]
        assert registry.get("test.beta") is second and registry.get("test.gamma") is None
    assert first.calls == [] and second.calls == []  # registering and listing run nothing


def test_the_registry_cannot_be_changed_after_it_was_built():
    registry = ToolRegistry([EchoTool()])
    assert not [name for name in dir(registry) if name.startswith(("register", "add", "remove"))]
    registry.all().clear() if isinstance(registry.all(), list) else None
    assert [t.definition.id for t in registry.all()] == ["test.echo"]


def test_a_second_tool_with_the_same_id_is_refused():
    with pytest.raises(RegistryError, match="duplicate"):
        ToolRegistry([EchoTool("test.echo"), EchoTool("test.echo")])


@pytest.mark.parametrize("tool_id", ["", " ", "echo", "Test.Echo", "test.", ".echo", "test echo.x", "a.b.c.d", None, 5])
def test_an_empty_or_malformed_id_is_refused(tool_id):
    with pytest.raises(RegistryError, match="id"):
        ToolRegistry([EchoTool(tool_id)])


class Loose(BaseModel):  # accepts unknown fields silently: not a tool input
    query: str = Field(max_length=10)


class Unbounded(ToolInput):
    query: str


class Nested(ToolInput):
    options: dict


class Overrides(ToolInput):
    connection_id: str = Field(max_length=36)


class Permissive(ToolInput):
    model_config = {"extra": "allow"}
    query: str = Field(max_length=10)


@pytest.mark.parametrize("model", [Loose, Unbounded, Nested, Overrides, Permissive, dict, None])
def test_an_input_schema_that_is_open_unbounded_untyped_or_lets_a_caller_choose_the_scope_is_refused(model):
    with pytest.raises(RegistryError, match="input"):
        ToolRegistry([EchoTool(input_model=model)])


@pytest.mark.parametrize(
    "changes,word",
    [
        ({"output_model": dict}, "output"),
        ({"permissions": frozenset()}, "permission"),
        ({"permissions": None}, "permission"),
        ({"permissions": frozenset({"admin.everything"})}, "permission"),
        ({"resource": "everything"}, "resource"),
        ({"classification": "maybe"}, "classification"),
        ({"classification": Classification.ACTION, "requires_approval": False}, "approval"),
        ({"timeout_s": 0}, "timeout"),
        ({"timeout_s": -1}, "timeout"),
        ({"timeout_s": 100000}, "timeout"),
        ({"timeout_s": True}, "timeout"),
        ({"timeout_s": float("nan")}, "timeout"),
        ({"max_output_chars": 0}, "output"),
        ({"max_output_chars": 10**9}, "output"),
        ({"name": ""}, "name"),
        ({"description": "  "}, "description"),
        ({"description": "x" * 600}, "description"),
        ({"audit": "none"}, "audit"),
        ({"enabled": "yes"}, "enabled"),
    ],
)
def test_an_invalid_definition_is_refused_with_the_reason(changes, word):
    with pytest.raises(RegistryError, match=word):
        ToolRegistry([EchoTool(**changes)])


def test_only_a_tool_with_a_definition_can_be_registered():
    class NoDefinition(Tool):
        pass

    for thing in (object(), NoDefinition(), {"id": "test.echo"}):
        with pytest.raises(RegistryError):
            ToolRegistry([thing])


def test_a_follow_up_a_tool_may_ask_for_must_exist_and_must_need_approval():
    with pytest.raises(RegistryError, match="follow"):
        ToolRegistry([EchoTool(may_request=frozenset({"test.missing"}))])
    with pytest.raises(RegistryError, match="follow"):
        ToolRegistry([EchoTool(may_request=frozenset({"test.other"})), EchoTool("test.other")])
    ToolRegistry([EchoTool(may_request=frozenset({"test.other"})), EchoTool("test.other", requires_approval=True)])


def test_a_cancellation_reaches_its_children_and_every_registered_action_once_also_when_registered_late():
    parent = Cancellation()
    child = parent.child()
    fired = []
    child.on_cancel(lambda: fired.append("child"))
    parent.on_cancel(lambda: 1 / 0)  # an action that fails must not stop the others
    parent.on_cancel(lambda: fired.append("parent"))
    assert not child.cancelled
    parent.cancel()
    parent.cancel()
    assert child.cancelled and sorted(fired) == ["child", "parent"]
    late = []
    parent.on_cancel(lambda: late.append(1))
    assert late == [1] and parent.child().cancelled


def test_cancelling_a_child_does_not_cancel_the_request():
    parent = Cancellation()
    parent.child().cancel()
    assert not parent.cancelled


def test_the_execution_context_cannot_be_changed_by_whoever_receives_it():
    ctx = context()
    with pytest.raises(AttributeError):
        ctx.permissions = frozenset({Permission.DATABASE_EXECUTE})
    with pytest.raises(AttributeError):
        ctx.project.connection_id = "other"
    assert isinstance(ctx.permissions, frozenset)
