"""Stand-ins for the assistant tests: execution contexts, small typed tools that record what they were asked, and a
language model a test controls. Nothing here is registered in the application."""

import json
import threading
import time
import uuid

from rag.assistant.contracts import (
    LOCAL_PROJECT,
    Classification,
    Composition,
    ExecutionContext,
    Permission,
    ProjectScope,
    Resource,
    Source,
    Tool,
    ToolDefinition,
    ToolInput,
    ToolOutput,
    ToolResult,
)

OWNER = "6f9619ff-8b86-d011-b42d-00c04fc964ff"
CONNECTION = "11111111-2222-3333-4444-555555555555"
ALL_PERMISSIONS = frozenset(
    {Permission.DOCUMENTS_READ, Permission.DATABASE_SCHEMA, Permission.DATABASE_PROPOSE, Permission.DATABASE_EXECUTE}
)


def context(**changes):
    values = {
        "project": ProjectScope(LOCAL_PROJECT, documents=True, connection_id=None),
        "principal_id": OWNER,
        "principal_kind": "local-owner",
        "session_ref": "session-1",
        "permissions": ALL_PERMISSIONS,
        "correlation_id": str(uuid.uuid4()),
        "deadline": time.monotonic() + 60,
        "request_text": "what is in the documents?",
    }
    values.update(changes)
    return ExecutionContext(**values)


class Query(ToolInput):
    from pydantic import Field

    query: str = Field(min_length=1, max_length=200)


class Text(ToolOutput):
    text: str


def definition(tool_id="test.echo", **changes):
    values = {
        "id": tool_id,
        "name": "Echo",
        "description": "Repeats the query.",
        "input_model": Query,
        "output_model": Text,
        "permissions": frozenset({Permission.DOCUMENTS_READ}),
        "resource": Resource.DOCUMENTS,
        "classification": Classification.READ_ONLY,
        "timeout_s": 5.0,
        "max_output_chars": 1000,
        "requires_approval": False,
    }
    values.update(changes)
    return ToolDefinition(**values)


class EchoTool(Tool):
    """Records every run; does what a test says."""

    def __init__(self, tool_id="test.echo", behaviour=None, **changes):
        self.definition = definition(tool_id, **changes)
        self.calls = []
        self.behaviour = behaviour

    def run(self, arguments, context, binding=None):
        self.calls.append((arguments, context, binding))
        if self.behaviour:
            return self.behaviour(arguments, context)
        return ToolResult(Text(text=arguments.query), (Source("document", "a.pdf", {"file": "a.pdf"}),))

    def compose(self, question, result):
        messages = [{"role": "user", "content": f"{question}\n{result.output.text}"}]
        return Composition(messages=messages, fallback=f"result: {result.output.text}")


class FakeModel:
    """`answers` are given out in order (the last one repeats); an exception among them is raised."""

    def __init__(self, *answers):
        self.answers, self.calls, self.gate = list(answers) or ['{"decision": "answer"}'], [], None
        self.cancelled = threading.Event()

    def __call__(self, messages, cancellation, response_format=None):
        self.calls.append({"messages": messages, "format": response_format})
        cancellation.on_cancel(self.cancelled.set)
        if self.gate:
            self.gate.wait(10)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def plan(decision, **fields):
    return json.dumps({"decision": decision, **fields})


__all__ = ["CONNECTION", "OWNER", "EchoTool", "FakeModel", "Query", "Text", "context", "definition", "plan"]
