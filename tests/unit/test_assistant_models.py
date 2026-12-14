"""M4.5.2: the assistant has two models of its own, set apart: one plans (RAG_ASSISTANT_PLANNER_MODEL), one words the
answer (RAG_ASSISTANT_SYNTHESIS_MODEL). /api/ask keeps RAG_LLM. A model that is missing is an error of that one step: no
other model takes its place, and the other steps carry on."""
import logging
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from rag import assistant_wiring, config, health, llm
from rag.assistant.approvals import ApprovalStore
from rag.assistant.audit import Audit
from rag.assistant.executor import ToolExecutor
from rag.assistant.orchestrator import Limits, Orchestrator
from rag.assistant.policy import PolicyService
from rag.assistant.registry import ToolRegistry
from rag.assistant_tools import DocumentSearchTool
from tests.assistant_support import context
from tests.auth_support import Events
from tests.fake_ollama import FakeOllama

PLANNER, SYNTHESIS = "planner-model:14b", "synthesis-model:7b"
SEARCH = '{"decision": "tool", "tool": "documents.search", "arguments": {"query": "ta\'til"}}'
CHAT = '{"decision": "answer"}'


# ---------- the settings ----------

def settings_of(**env):
    """(planner, synthesis, RAG_LLM) as a fresh process reads them from this environment."""
    clean = {k: v for k, v in os.environ.items()
             if k not in ("RAG_ASSISTANT_MODEL", "RAG_ASSISTANT_PLANNER_MODEL", "RAG_ASSISTANT_SYNTHESIS_MODEL")}
    code = ("from rag import config; "
            "print(config.ASSISTANT_PLANNER_MODEL, config.ASSISTANT_SYNTHESIS_MODEL, config.LLM_MODEL)")
    run = subprocess.run([sys.executable, "-c", code], cwd=config.ROOT, env={**clean, **env},
                         capture_output=True, text=True, check=True)
    return tuple(run.stdout.split())


def test_without_any_setting_both_assistant_models_are_the_answer_model():
    llm_model = settings_of()[2]
    assert settings_of() == (llm_model, llm_model, llm_model)


def test_each_assistant_model_follows_its_own_setting():
    assert settings_of(RAG_LLM="rag:7b", RAG_ASSISTANT_PLANNER_MODEL="p:14b", RAG_ASSISTANT_SYNTHESIS_MODEL="s:7b") == (
        "p:14b", "s:7b", "rag:7b")
    assert settings_of(RAG_LLM="rag:7b", RAG_ASSISTANT_PLANNER_MODEL="p:14b") == ("p:14b", "rag:7b", "rag:7b")


def test_the_old_single_setting_still_means_both_and_the_new_ones_win_over_it():
    assert settings_of(RAG_LLM="rag:7b", RAG_ASSISTANT_MODEL="old:7b") == ("old:7b", "old:7b", "rag:7b")
    assert settings_of(RAG_LLM="rag:7b", RAG_ASSISTANT_MODEL="old:7b", RAG_ASSISTANT_PLANNER_MODEL="p:14b") == (
        "p:14b", "old:7b", "rag:7b")
    assert settings_of(RAG_ASSISTANT_MODEL="old:7b", RAG_ASSISTANT_PLANNER_MODEL="p:14b",
                       RAG_ASSISTANT_SYNTHESIS_MODEL="s:7b")[:2] == ("p:14b", "s:7b")


@pytest.mark.parametrize("name", ["ASSISTANT_PLANNER_MODEL", "ASSISTANT_SYNTHESIS_MODEL"])
@pytest.mark.parametrize("value", ["", "gpt-oss:120b-cloud", "qwen3:cloud"])
def test_a_missing_or_cloud_model_name_stops_the_start_naming_the_setting(monkeypatch, name, value):
    monkeypatch.setattr(config, name, value)
    with pytest.raises(ValueError, match=f"RAG_{name}"):
        assistant_wiring.check_config()


def test_the_old_setting_alone_is_reported_once_as_old(monkeypatch, caplog):
    monkeypatch.setattr(config, "ASSISTANT_MODEL_LEGACY", "old:7b")
    with caplog.at_level(logging.WARNING):
        assistant_wiring.check_config()
    assert "RAG_ASSISTANT_MODEL is the old name" in caplog.text


# ---------- which model does which step ----------

@pytest.fixture
def ollama(monkeypatch):
    fake = FakeOllama().start()
    monkeypatch.setenv("OLLAMA_HOST", fake.url)
    monkeypatch.setattr(config, "ASSISTANT_PLANNER_MODEL", PLANNER)
    monkeypatch.setattr(config, "ASSISTANT_SYNTHESIS_MODEL", SYNTHESIS)
    monkeypatch.setattr(config, "LLM_MODEL", "rag-model:7b")
    yield fake
    fake.stop()


def orchestrator():
    hits = [SimpleNamespace(payload={"file_name": "hr.pdf", "pages": [1], "text": "21 kun ta'til"}, score=0.8)]
    policy = PolicyService(ToolRegistry([DocumentSearchTool(lambda query: hits, 5)]))
    audit = Audit(Events())
    return Orchestrator(policy, ToolExecutor(policy, audit, 2), ApprovalStore(60), assistant_wiring.local_model, audit,
                        Limits(2000, 30, 30, 2), synthesis_model=assistant_wiring.synthesis_model)


def test_the_planner_uses_its_model_and_the_wording_of_a_document_answer_the_other(ollama):
    ollama.tokens = [SEARCH]
    reply = orchestrator().handle("Ta'til necha kun?", context())
    assert reply["status"] == "completed"
    models = [chat["model"] for chat in ollama.chats()]
    assert models == [PLANNER, SYNTHESIS]
    assert "format" in ollama.chats()[0] and "format" not in ollama.chats()[1]  # the plan is held to its schema


def test_a_plain_conversation_is_planned_by_the_planner_model_and_answered_by_the_other(ollama):
    ollama.tokens = [CHAT]
    assert orchestrator().handle("Salom!", context())["status"] == "completed"
    assert [chat["model"] for chat in ollama.chats()] == [PLANNER, SYNTHESIS]


def test_the_question_answerer_of_api_ask_still_uses_the_answer_model(ollama):
    ollama.tokens = ["Lola"]
    assert "".join(llm.chat_stream([{"role": "user", "content": "?"}])) == "Lola"
    assert [chat["model"] for chat in ollama.chats()] == ["rag-model:7b"]


# ---------- one model missing, Ollama gone ----------

def asked_models(fake):
    return {body.get("model") for _path, body in fake.requests if body.get("model")}


def test_without_the_planner_model_the_request_fails_clearly_and_no_other_model_is_tried(ollama):
    ollama.missing = {PLANNER}
    ollama.tokens = [SEARCH]
    reply = orchestrator().handle("Ta'til necha kun?", context())
    assert reply["status"] == "failed" and reply["error"]["code"] == "model_error"
    assert ollama.chats() == [] and asked_models(ollama) == {PLANNER}  # nothing went to the other models
    ollama.tokens = ["Lola"]  # the rest goes on: the wording model and RAG_LLM answer as before
    word = assistant_wiring.synthesis_model([{"role": "user", "content": "x"}], assistant_wiring.Cancellation())
    assert word == "Lola"
    assert "".join(llm.chat_stream([{"role": "user", "content": "?"}])) == "Lola"


def test_without_the_wording_model_the_plan_is_made_and_the_answer_fails_clearly(ollama):
    ollama.missing = {SYNTHESIS}
    ollama.tokens = [SEARCH]
    reply = orchestrator().handle("Ta'til necha kun?", context())
    assert reply["status"] == "failed" and reply["error"]["code"] == "model_error"
    assert [chat["model"] for chat in ollama.chats()] == [PLANNER]  # the planner was not asked to word it instead
    assert asked_models(ollama) == {PLANNER, SYNTHESIS}


def test_with_ollama_gone_a_request_ends_with_a_controlled_error(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:9")  # nothing listens there
    reply = orchestrator().handle("Salom!", context())
    assert reply["status"] == "failed" and reply["error"]["code"] in ("model_unavailable", "model_error")


# ---------- readiness: each model apart ----------

def test_the_two_assistant_models_are_checked_apart(monkeypatch):
    monkeypatch.setattr(config, "ASSISTANT_PLANNER_MODEL", PLANNER)
    monkeypatch.setattr(config, "ASSISTANT_SYNTHESIS_MODEL", SYNTHESIS)
    monkeypatch.setattr(llm, "installed_models", lambda timeout: [SYNTHESIS])
    assert health.check_assistant() == {"assistant_planner": "model_missing", "assistant_synthesis": "ok"}
    monkeypatch.setattr(llm, "installed_models", lambda timeout: [PLANNER, f"{SYNTHESIS}:latest"])
    assert health.check_assistant() == {"assistant_planner": "ok", "assistant_synthesis": "ok"}


def test_with_ollama_unreachable_both_are_unreachable(monkeypatch):
    def refuse(timeout):
        raise llm.LLMUnavailable("connection refused")

    monkeypatch.setattr(llm, "installed_models", refuse)
    assert health.check_assistant() == {"assistant_planner": "unreachable", "assistant_synthesis": "unreachable"}


@pytest.fixture
def assistant_on(monkeypatch):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)


def test_readyz_names_each_model_apart_and_one_missing_model_only_degrades(client, monkeypatch, assistant_on):
    monkeypatch.setattr(health, "check_ollama", lambda: "ok")
    monkeypatch.setattr(health, "check_assistant",
                        lambda: {"assistant_planner": "model_missing", "assistant_synthesis": "ok"})
    response = client.get("/readyz")
    assert response.status_code == 200 and response.json()["status"] == "degraded"
    assert response.json()["checks"] == {"postgres": "ok", "qdrant": "ok", "ollama": "ok",
                                         "assistant_planner": "model_missing", "assistant_synthesis": "ok"}
    status = client.get("/api/status").json()
    assert status["ready"] == "degraded" and status["dependencies"]["assistant_synthesis"] == "ok"


def test_without_the_assistant_readiness_is_what_it_was(client, monkeypatch):
    monkeypatch.setattr(health, "check_ollama", lambda: "ok")
    monkeypatch.setattr(health, "check_assistant", lambda: pytest.fail("asked although the assistant is off"))
    checks = {"postgres": "ok", "qdrant": "ok", "ollama": "ok"}
    assert client.get("/readyz").json() == {"status": "ready", "checks": checks}


# ---------- warm-up: each model apart ----------

def test_each_assistant_model_is_loaded_apart_with_the_window_of_its_requests(ollama, monkeypatch):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)
    llm.warm_up()
    generated = [body for path, body in ollama.requests if path == "/api/generate"]
    assert [b["model"] for b in generated] == ["rag-model:7b", PLANNER, SYNTHESIS]
    for body in generated[1:]:
        assert body["options"] == {"num_ctx": config.LLM_NUM_CTX} and body["keep_alive"] == config.OLLAMA_KEEP_ALIVE


def test_one_model_that_will_not_load_does_not_stop_the_others(ollama, monkeypatch, caplog):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)
    ollama.missing = {PLANNER}
    llm.warm_up()  # raises nothing
    loaded = [body["model"] for path, body in ollama.requests if path == "/api/generate"]
    assert loaded == ["rag-model:7b", SYNTHESIS]
    assert f"warm-up of {PLANNER} failed" in caplog.text


def test_one_model_means_one_load(ollama, monkeypatch):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)
    monkeypatch.setattr(config, "ASSISTANT_SYNTHESIS_MODEL", PLANNER)
    llm.warm_up()
    assert [b["model"] for p, b in ollama.requests if p == "/api/generate"] == ["rag-model:7b", PLANNER]


def test_with_the_assistant_off_only_the_answer_model_is_loaded(ollama):
    llm.warm_up()
    assert [b["model"] for p, b in ollama.requests if p == "/api/generate"] == ["rag-model:7b"]
