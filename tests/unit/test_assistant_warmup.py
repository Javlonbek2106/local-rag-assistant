"""M4.5.2: the planner's own prompt is read by the model once at start, so the first user request does not wait for it
(on a 14B model on a CPU that is about 25 s). The warm-up asks the model what a request asks, and executes nothing."""
from types import SimpleNamespace

import pytest

from rag import api, assistant_wiring, config, llm
from rag.assistant import planner
from rag.assistant.policy import PolicyService
from rag.assistant.registry import ToolRegistry
from rag.assistant_tools import DocumentSearchTool, database_tools
from tests.fake_ollama import FakeOllama


@pytest.fixture
def ollama(monkeypatch):
    fake = FakeOllama().start()
    fake.tokens = ['{"decision": "answer"}']
    monkeypatch.setenv("OLLAMA_HOST", fake.url)
    monkeypatch.setattr(config, "ASSISTANT_PLANNER_MODEL", "big-model:14b")
    yield fake
    fake.stop()


def policy_with_tools():
    searched = []
    search = DocumentSearchTool(lambda query: searched.append(query) or [], 5)
    registry = ToolRegistry([search, *database_tools(None, 5)])
    return PolicyService(registry), searched


def test_the_warm_up_sends_the_planner_prompt_of_the_assistant_model_and_executes_nothing(ollama):
    policy, searched = policy_with_tools()
    assistant_wiring.warm_up_planner(policy)
    [chat] = ollama.chats()
    assert chat["model"] == "big-model:14b"
    visible = assistant_wiring.warm_up_tools(policy)
    assert {tool.definition.id for tool in visible} == {"documents.search", "database.schema", "database.propose_query"}
    assert chat["messages"][0] == planner.messages(visible, "x")[0]  # the rules and tools a request starts with
    assert chat["format"] == planner.output_schema(visible)
    assert searched == []  # nothing was run: the model's answer is not even read


def test_a_warm_up_that_fails_is_only_logged(ollama, caplog):
    ollama.chat_status = 500
    policy, _ = policy_with_tools()
    assistant_wiring.warm_up_planner(policy)  # raises nothing
    assert "assistant warm-up failed" in caplog.text


def test_the_server_warms_the_models_first_and_then_the_planner(monkeypatch):
    calls = []
    monkeypatch.setattr(llm, "warm_up", lambda: calls.append("models"))
    app = SimpleNamespace(state=SimpleNamespace(assistant_warm_up=lambda: calls.append("planner")))
    api.warm_models(app)
    assert calls == ["models", "planner"]
    api.warm_models(SimpleNamespace(state=SimpleNamespace()))  # the assistant is off: only the models
    assert calls == ["models", "planner", "models"]


def test_the_database_rules_are_in_the_prompt_only_when_database_tools_are_listed():
    policy, _ = policy_with_tools()
    visible = assistant_wiring.warm_up_tools(policy)
    documents = [tool for tool in visible if tool.definition.id == "documents.search"]
    assert planner.messages(documents, "x")[0]["content"] == planner.RULES  # nothing about tools that are not there
    assert planner.messages(visible, "x")[0]["content"] == f"{planner.RULES}\n\n{planner.DATABASE_RULES}"
