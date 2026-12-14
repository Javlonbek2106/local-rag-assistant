"""May this tool run for this request? Decided here, from the registration and the server's execution context only: not
from anything the model wrote and not from what a message says about who is asking. No answer is "no"."""

from typing import NamedTuple

from rag.assistant.contracts import LOCAL_PROJECT, Classification, Permission, Resource

# What each kind of principal may do with each resource a request's scope can grant. A kind that is not listed has no
# rights. (Real per-project rules come with project registration, M4.6.)
GRANTS = {
    "local-owner": {
        Resource.DOCUMENTS: frozenset({Permission.DOCUMENTS_READ}),
        Resource.CONNECTION: frozenset(
            {Permission.DATABASE_SCHEMA, Permission.DATABASE_PROPOSE, Permission.DATABASE_EXECUTE}
        ),
    }
}


def grants(principal_kind, project):
    by_resource = GRANTS.get(principal_kind, {})
    return frozenset().union(*(by_resource.get(resource, frozenset()) for resource in project.resources()))


class Decision(NamedTuple):
    allowed: bool
    code: str | None = None


class PolicyService:
    def __init__(self, registry, disabled=frozenset(), allowed_classifications=frozenset({Classification.READ_ONLY})):
        self.registry = registry
        self._disabled = frozenset(disabled)
        self._classifications = frozenset(allowed_classifications)

    def _refusal(self, tool, context):
        """The first thing that stands in the way of running `tool`, approval aside; None when nothing does."""
        if tool is None:
            return "unknown_tool"
        definition = tool.definition
        if definition.enabled is not True or definition.id in self._disabled:
            return "tool_disabled"
        if not context.principal_id or not context.session_ref:
            return "unauthenticated"
        # (written as "is it surely allowed": anything else, also an answer that is not True, refuses)
        if (definition.permissions <= context.permissions) is not True:
            return "permission_denied"
        if context.project.project_id != LOCAL_PROJECT or definition.resource not in context.project.resources():
            return "out_of_scope"
        if definition.classification not in self._classifications:
            return "classification_not_allowed"
        if context.cancellation.cancelled:
            return "cancelled"
        if context.remaining() <= 0:
            return "deadline_exceeded"
        return None

    def decide(self, tool_id, context, arguments=None, approval=None):
        try:
            tool = self.registry.get(tool_id)
            code = self._refusal(tool, context)
            if code:
                return Decision(False, code)
            if tool.definition.requires_approval:
                if approval is None:
                    return Decision(False, "approval_required")
                if approval.covers(tool_id, arguments, context) is not True:
                    return Decision(False, "approval_invalid")
            return Decision(True)
        except Exception:  # noqa: BLE001 - whatever goes wrong while deciding, the answer is no
            return Decision(False, "policy_error")

    def visible(self, context):
        """The tools the planner may be told about for this request, in the registry's order."""
        found = []
        for tool in self.registry.all():
            try:
                usable = tool.definition.planner_visible and self._refusal(tool, context) is None
            except Exception:  # noqa: BLE001
                usable = False
            if usable:
                found.append(tool)
        return tuple(found)
