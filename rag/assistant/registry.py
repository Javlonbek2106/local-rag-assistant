"""The tools of the application: given once, at composition time, each definition checked; then only read. The registry
runs nothing, loads nothing by name and cannot be changed afterwards."""

import math
import re

from rag.assistant.contracts import (
    PERMISSIONS,
    Classification,
    Resource,
    Tool,
    ToolDefinition,
    ToolInput,
    ToolOutput,
)

TOOL_ID = re.compile(r"[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,2}")
MAX_NAME, MAX_DESCRIPTION = 80, 500
MAX_TIMEOUT_S = 300
MAX_OUTPUT_CHARS = 4_000_000
SCALARS = frozenset({"string", "integer", "number", "boolean"})
# An argument of these names would let whoever writes the arguments (the model) choose the scope, the rights or the
# limits. They come from the execution context and the definition only.
RESERVED_ARGUMENTS = frozenset(
    {
        "approval",
        "approved",
        "connection",
        "connection_id",
        "owner",
        "owner_id",
        "permission",
        "permissions",
        "principal",
        "principal_id",
        "project",
        "project_id",
        "scope",
        "timeout",
        "timeout_s",
        "user_id",
    }
)


class RegistryError(Exception):
    pass


def _input_problem(model):
    if not (isinstance(model, type) and issubclass(model, ToolInput)):
        return "must be a ToolInput class"
    if model.model_config.get("extra") != "forbid" or not model.model_config.get("strict"):
        return "must refuse unknown fields and not convert types"
    schema = model.model_json_schema()
    for name, spec in schema.get("properties", {}).items():
        if name.lower() in RESERVED_ARGUMENTS:
            return f"the argument {name} is reserved for the execution context"
        choices = spec.get("anyOf", [spec])
        for choice in choices:
            kind = choice.get("type")
            if kind == "null":
                continue
            if kind not in SCALARS:
                return f"the argument {name} is not a plain value"
            if kind == "string" and not (choice.get("maxLength") or choice.get("enum") or "const" in choice):
                return f"the argument {name} has no maximum length"
    return None


def _text(value, limit):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def check(definition):
    """Raise RegistryError with the reason when a definition is not acceptable."""
    if not isinstance(definition, ToolDefinition):
        raise RegistryError("a tool needs a ToolDefinition")
    tool_id = definition.id
    if not isinstance(tool_id, str) or not TOOL_ID.fullmatch(tool_id):
        raise RegistryError(f"invalid tool id: {tool_id!r}")

    def refuse(reason):
        raise RegistryError(f"{tool_id}: {reason}")

    if not _text(definition.name, MAX_NAME):
        refuse("invalid name")
    if not _text(definition.description, MAX_DESCRIPTION):
        refuse("invalid description")
    problem = _input_problem(definition.input_model)
    if problem:
        refuse(f"invalid input schema: {problem}")
    if not (isinstance(definition.output_model, type) and issubclass(definition.output_model, ToolOutput)):
        refuse("invalid output contract: it must be a ToolOutput class")
    needed = definition.permissions
    if not isinstance(needed, frozenset) or not needed or not needed <= PERMISSIONS:
        refuse("missing or unknown required permission")
    if definition.resource not in (Resource.DOCUMENTS, Resource.CONNECTION):
        refuse("unknown resource")
    if definition.classification not in (Classification.READ_ONLY, Classification.ACTION):
        refuse("unsupported classification")
    for flag in ("requires_approval", "planner_visible", "enabled"):
        if not isinstance(getattr(definition, flag), bool):
            refuse(f"{flag} must be true or false")
    if definition.classification == Classification.ACTION and not definition.requires_approval:
        refuse("an action needs approval")
    timeout = definition.timeout_s
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or not 0 < timeout <= MAX_TIMEOUT_S
    ):
        refuse(f"invalid timeout: it must be above 0 and at most {MAX_TIMEOUT_S} seconds")
    size = definition.max_output_chars
    if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_OUTPUT_CHARS:
        refuse("invalid output limit")
    if definition.audit != "required":
        refuse("unsupported audit policy")
    if not isinstance(definition.may_request, frozenset):
        refuse("invalid follow-up list")


class ToolRegistry:
    def __init__(self, tools):
        found = {}
        for tool in tools:
            if not isinstance(tool, Tool):
                raise RegistryError("only a Tool can be registered")
            check(tool.definition)
            if tool.definition.id in found:
                raise RegistryError(f"duplicate tool id: {tool.definition.id}")
            found[tool.definition.id] = tool
        for tool in found.values():
            for next_id in tool.definition.may_request:
                follow = found.get(next_id)
                if follow is None or not follow.definition.requires_approval:
                    raise RegistryError(
                        f"{tool.definition.id}: the follow-up {next_id} must be a registered tool that needs approval"
                    )
        self._tools = {tool_id: found[tool_id] for tool_id in sorted(found)}

    def get(self, tool_id):
        return self._tools.get(tool_id) if isinstance(tool_id, str) else None

    def all(self):
        """Every registered tool, in the order of the ids."""
        return tuple(self._tools.values())
