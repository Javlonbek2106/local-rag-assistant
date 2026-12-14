"""M4.5 regression with the REAL local model: the tool calls it writes keep to each tool's declared input contract.

Seen with qwen2.5:7b: for tools that take no arguments it added its own SQL ({"query": "SELECT ..."}), which the
strict check refuses, so the request failed. The prompt and the schemas were changed to fix that; nothing in the server
drops or repairs arguments. The first two messages below are the ones that failed. What the model wrote is judged as
written,
both as production asks for it (constrained to the tools' schemas) and as plain JSON (the prompt alone).
Needs RAG_INTEGRATION=1 and Ollama with the configured model."""

import time
import uuid

import pytest

from rag import assistant_wiring, config, llm
from rag.assistant import planner
from rag.assistant.contracts import LOCAL_PROJECT, Cancellation, ExecutionContext, ProjectScope
from rag.assistant.policy import PolicyService, grants
from rag.assistant.registry import ToolRegistry
from rag.assistant_tools import DocumentSearchTool, database_tools

pytestmark = pytest.mark.integration

# message -> the tool the model chose for it when the problem was seen (all must still be chosen, with valid arguments)
REGRESSIONS = {
    "O'tgan oyda nechta buyurtma tushgan?": None,  # (a clarification is as good as a proposal here)
    "Show me the 10 newest customers from the database": "database.propose_query",
    "Bazadagi mijozlar sonini ko'rsat": "database.propose_query",
    "Bazada qanday jadvallar bor?": "database.schema",
    "Mehnat shartnomasida ta'til necha kun deb yozilgan?": "documents.search",
}


@pytest.fixture(scope="module")
def visible():
    registry = ToolRegistry([DocumentSearchTool(lambda query: [], 10), *database_tools(None, 10)])
    project = ProjectScope(LOCAL_PROJECT, documents=True, connection_id=str(uuid.uuid4()))
    context = ExecutionContext(
        project=project,
        principal_id=str(uuid.uuid4()),
        principal_kind="local-owner",
        session_ref="regression",
        permissions=grants("local-owner", project),
        correlation_id=str(uuid.uuid4()),
        deadline=time.monotonic() + 3600,
    )
    found = PolicyService(registry).visible(context)
    assert [t.definition.id for t in found] == ["database.propose_query", "database.schema", "documents.search"]
    return found


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    """As in production: the real server is also asked what the model is before a text is sent to it."""
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)


@pytest.fixture(scope="module")
def ollama():
    try:
        assistant_wiring.local_model([{"role": "user", "content": "ok"}], Cancellation())
    except Exception:  # noqa: BLE001
        pytest.skip(f"Ollama with {config.ASSISTANT_PLANNER_MODEL} is not available at {llm.ollama_base()}")


@pytest.mark.parametrize("constrained", [True, False], ids=["schema-constrained", "prompt-only"])
@pytest.mark.parametrize("message", REGRESSIONS)
def test_the_real_model_calls_each_tool_with_exactly_its_declared_arguments(ollama, visible, message, constrained):
    wanted = REGRESSIONS[message]
    response_format = planner.output_schema(visible) if constrained else "json"
    raw = assistant_wiring.local_model(
        planner.messages(visible, message), Cancellation(), response_format=response_format
    )
    plan = planner.parse(raw)  # no unknown field, no unknown decision
    if plan.decision != "tool":
        assert wanted is None and plan.decision == "clarify", raw
        return
    offered = {tool.definition.id: tool for tool in visible}
    assert plan.tool in offered, raw
    # exactly as written: strict validation of the declared contract (an extra property fails it)
    offered[plan.tool].definition.input_model.model_validate(plan.arguments, strict=True)
    if wanted:
        assert plan.tool == wanted, raw
    if plan.tool != "documents.search":
        assert plan.arguments == {}, raw
