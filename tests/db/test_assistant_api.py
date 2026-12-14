"""M4.5 through the real HTTP layer and the real wiring: sign-in, the server's own scope, the two routes, bounded
bodies, errors, and cancellation of the model. The local model, the retrieval and the external database are
stand-ins."""

import json
import logging
import threading

import pytest

pytest.importorskip("cryptography")
pytest.importorskip("sqlglot")

from rag import assistant_wiring, config, db, llm  # noqa: E402
from rag.api import create_app  # noqa: E402
from tests.assistant_support import FakeModel, plan  # noqa: E402
from tests.connector_support import PASSWORD  # noqa: E402
from tests.db.test_assistant_database import proposal  # noqa: E402
from tests.db.test_connector_api import BASE, clean, create, driver, env, keys  # noqa: E402, F401
from tests.db.test_connector_sqlgen_service import FakeModel as SqlModel  # noqa: E402

# ruff: noqa: F811

pytestmark = pytest.mark.db
MESSAGES = "/api/v1/assistant/messages"
APPROVALS = "/api/v1/assistant/approvals"


@pytest.fixture
def model(monkeypatch):
    fake = FakeModel(plan("answer"), "Salom!")
    monkeypatch.setattr(assistant_wiring, "local_model", fake)
    monkeypatch.setattr(assistant_wiring, "synthesis_model", fake)  # one script for both: the order of its replies
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)
    return fake


@pytest.fixture
def assistant(model, env):  # (the settings are in place before the application is built)
    return env


@pytest.fixture
def cid(assistant):
    sql_model = SqlModel()
    sql_model.text = proposal()
    assistant.service._sql_completer = sql_model
    made = create(assistant)
    assert assistant.call("POST", f"{BASE}/{made['id']}/schema/discover").status_code == 200
    items = [{"kind": "table", "schema": "sales", "object": "customer"}]
    body = {"items": items, "base_revision": 0}
    assert assistant.call("PUT", f"{BASE}/{made['id']}/schema/selections", json=body).status_code == 200
    return made["id"]


def ask(env, message="salom", **more):
    return env.call("POST", MESSAGES, json={"message": message, **more})


def test_a_message_is_answered_with_the_one_response_shape(assistant, model):
    answered = ask(assistant)
    assert answered.status_code == 200 and answered.headers["cache-control"] == "no-store"
    body = answered.json()
    assert (body["status"], body["answer"], body["grounded"]) == ("completed", "Salom!", False)
    assert set(body) == {
        "correlation_id",
        "status",
        "answer",
        "grounded",
        "synthesis",
        "sources",
        "tools_used",
        "tool_status",
        "truncated",
        "clarification",
        "approval",
        "data",
        "error",
        "duration_ms",
    }


@pytest.mark.parametrize("path,body", [(MESSAGES, {"message": "q"}), (f"{APPROVALS}/abc", {"decision": "approve"})])
def test_without_a_session_there_is_no_assistant(assistant, model, path, body):
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        assert assistant.client.post(path, json=body, headers=headers).status_code == 401
    assert model.calls == []


def test_the_routes_do_not_exist_unless_the_assistant_is_enabled(env, monkeypatch):
    assert config.ASSISTANT_ENABLED is False  # off unless asked for
    assert env.call("POST", MESSAGES, json={"message": "q"}).status_code in (404, 405)


def test_the_assistant_cannot_be_enabled_without_authentication(monkeypatch):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)
    monkeypatch.setattr(config, "CONNECTOR_ENABLED", False)
    with pytest.raises(ValueError, match="RAG_CONNECTOR_ENABLED"):
        create_app(db)


@pytest.mark.parametrize(
    "extra",
    [
        {"project_id": "another"},
        {"permissions": ["database.execute_read"]},
        {"principal_id": "6f9619ff-8b86-d011-b42d-00c04fc964ff"},
        {"tool": "database.execute_query"},
        {"tool_arguments": {"sql": "SELECT 1"}},
        {"approved": True},
        {"timeout_s": 9999},
    ],
)
def test_a_request_cannot_say_its_project_rights_tool_or_limits(assistant, model, extra):
    answered = ask(assistant, "secret-marker-in-body", **extra)
    assert answered.status_code == 422
    assert answered.json() == {"error": {"code": "invalid_request", "fields": [next(iter(extra))]}}
    assert "secret-marker-in-body" not in answered.text and model.calls == []


@pytest.mark.parametrize(
    "body", [{}, {"message": ""}, {"message": 5}, {"message": "x" * 9000}, {"message": "q", "conversation_id": "x"}]
)
def test_a_malformed_or_oversized_message_is_refused(assistant, model, body):
    assert assistant.call("POST", MESSAGES, json=body).status_code == 422 and model.calls == []


def test_the_configured_message_limit_and_the_body_limit_hold(assistant, model, monkeypatch):
    too_long = ask(assistant, "x" * (config.ASSISTANT_MESSAGE_MAX_CHARS + 1))
    assert (too_long.status_code, too_long.json()) == (400, {"error": {"code": "invalid_message"}})
    huge = assistant.call("POST", MESSAGES, content=b'{"message": "' + b"x" * 200_000 + b'"}')
    assert huge.status_code == 413 and model.calls == []


def test_a_connection_is_only_put_in_scope_after_the_server_checked_it(assistant, model, cid):
    for connection_id, status, code in (
        ("00000000-0000-0000-0000-000000000000", 404, "not_found"),
        ("not-an-id", 404, "not_found"),
    ):
        answered = ask(assistant, connection_id=connection_id)
        assert (answered.status_code, answered.json()["error"]["code"]) == (status, code)
    assert model.calls == []
    assistant.service.set_enabled(assistant.ctx.local_owner()["id"], cid, False)
    answered = ask(assistant, connection_id=cid)
    assert (answered.status_code, answered.json()["error"]["code"]) == (409, "connection_disabled")


def test_without_a_connection_the_planner_hears_of_no_database_tool(assistant, model, cid):
    ask(assistant)
    assert "documents.search" in model.calls[0]["messages"][1]["content"]
    assert "database." not in model.calls[0]["messages"][1]["content"]
    model.answers = [plan("answer"), "Salom!"]
    ask(assistant, connection_id=cid)
    assert "database.propose_query" in model.calls[-2]["messages"][1]["content"]
    assert "database.execute_query" not in model.calls[-2]["messages"][1]["content"]


def test_propose_approve_and_run_over_http(assistant, model, cid, driver):
    model.answers = [plan("tool", tool="database.propose_query", arguments={}), "Natija jadvalda."]
    asked = ask(assistant, "mijozlar", connection_id=cid).json()
    assert asked["status"] == "approval_required" and [c for c in driver.calls if c[0] == "run"] == []
    approval = asked["approval"]
    assert approval["preview"]["sql"].startswith("SELECT")
    assert assistant.call("POST", f"{APPROVALS}/{approval['id']}", json={"decision": "maybe"}).status_code == 422
    tampered = {"decision": "approve", "sql": "DELETE FROM sales.customer"}
    assert assistant.call("POST", f"{APPROVALS}/{approval['id']}", json=tampered).status_code == 422
    done = assistant.call("POST", f"{APPROVALS}/{approval['id']}", json={"decision": "approve"})
    body = done.json()
    assert done.status_code == 200 and body["status"] == "completed" and body["data"]["row_count"] == 2
    assert body["correlation_id"] == asked["correlation_id"]
    (run,) = [c for c in driver.calls if c[0] == "run"]
    assert run[3] == approval["preview"]["sql"]
    assert PASSWORD not in done.text and "db.example.org" not in done.text
    again = assistant.call("POST", f"{APPROVALS}/{approval['id']}", json={"decision": "approve"})
    assert (again.status_code, again.json()) == (404, {"error": {"code": "approval_not_found"}})


def test_another_session_cannot_use_an_approval(assistant, model, cid, driver):
    model.answers = [plan("tool", tool="database.propose_query", arguments={})]
    approval = ask(assistant, "mijozlar", connection_id=cid).json()["approval"]
    first = assistant.token
    assistant.sign_in()
    assert assistant.token != first
    answered = assistant.call("POST", f"{APPROVALS}/{approval['id']}", json={"decision": "approve"})
    assert answered.status_code == 404 and [c for c in driver.calls if c[0] == "run"] == []


def test_the_events_of_a_run_through_the_real_security_log_are_all_in_its_vocabulary(assistant, model, cid, tmp_path):
    """The fake sink of the other tests accepts anything: here the real SecurityLog judges every record."""
    from rag.auth import secretfiles
    from rag.auth.events import SecurityLog

    directory = tmp_path / "security"
    secretfiles.ensure_private_dir(directory)
    real = SecurityLog(directory)
    fake_emit = assistant.events.emit

    def both(event, reason, **fields):
        fields.setdefault("failed", ())
        assert real.emit(event, reason, **fields)
        return fake_emit(event, reason, **fields)

    assistant.events.emit = both
    model.answers = [
        plan("tool", tool="database.propose_query", arguments={}),
        "ok",
        plan("tool", tool="no.such_tool", arguments={}),
        "x",
    ]
    asked = ask(assistant, "marker-question-zz", connection_id=cid).json()
    assistant.call("POST", f"{APPROVALS}/{asked['approval']['id']}", json={"decision": "approve"})
    ask(assistant, "q")
    text = (directory / "events.log").read_text(encoding="utf-8")
    assert "assistant_tool_finished" in text and "unknown_tool" in text
    for secret in ("marker-question-zz", "SELECT", PASSWORD, "db.example.org"):
        assert secret not in text


def test_the_message_does_not_reach_the_application_log(assistant, model, caplog):
    caplog.set_level(logging.DEBUG)
    ask(assistant, "marker-question-qq")
    assert "marker-question-qq" not in caplog.text


# ---------- the real model adapter ----------


def test_the_model_adapter_uses_the_local_client_with_the_configured_model_only(monkeypatch):
    from rag.assistant.contracts import Cancellation

    calls = []

    def chat(messages, **options):
        calls.append(options)
        yield "a"
        yield "b"

    monkeypatch.setattr(llm, "chat_stream", chat)
    monkeypatch.setattr(config, "ASSISTANT_PLANNER_MODEL", "local-model:7b")
    assert (
        assistant_wiring.local_model(
            [{"role": "user", "content": "x"}], Cancellation(), response_format={"type": "object"}
        )
        == "ab"
    )
    assert calls == [
        {"model": "local-model:7b", "num_predict": config.ASSISTANT_NUM_PREDICT, "response_format": {"type": "object"}}
    ]


@pytest.mark.parametrize(
    "error,code",
    [
        (llm.LLMUnavailable("x"), "model_unavailable"),
        (llm.LLMTimeout("x"), "model_timeout"),
        (llm.LLMError("secret"), "model_error"),
        (llm.LLMNotLocal("x"), "model_not_local"),
        (llm.LLMTLSFailed("x"), "model_tls_failed"),
        (llm.LLMAuthFailed("x"), "model_auth_failed"),
    ],
)
def test_a_failure_of_the_local_model_is_one_fixed_code_and_there_is_no_second_try(monkeypatch, error, code):
    from rag.assistant.contracts import Cancellation, ModelFailure

    calls = []

    def chat(messages, **options):
        calls.append(1)
        raise error
        yield

    monkeypatch.setattr(llm, "chat_stream", chat)
    with pytest.raises(ModelFailure) as failed:
        assistant_wiring.local_model([], Cancellation())
    assert failed.value.code == code and calls == [1] and failed.value.__cause__ is None


def test_cancelling_reaches_the_connection_to_the_local_model(monkeypatch):
    from rag.assistant.contracts import Cancellation

    seen, started, release = [], threading.Event(), threading.Event()

    def chat(messages, **options):
        seen.append(llm.current_scope())
        started.set()
        release.wait(5)
        yield "x"

    monkeypatch.setattr(llm, "chat_stream", chat)
    cancel = Cancellation()
    thread = threading.Thread(target=assistant_wiring.local_model, args=([], cancel))
    thread.start()
    assert started.wait(5)
    cancel.cancel()
    assert seen[0].cancelled
    release.set()
    thread.join(5)


# ---------- configuration ----------


@pytest.mark.parametrize(
    "name,value",
    [
        ("ASSISTANT_MESSAGE_MAX_CHARS", 0),
        ("ASSISTANT_MESSAGE_MAX_CHARS", 100_000),
        ("ASSISTANT_PLANNER_TIMEOUT_S", 0),
        ("ASSISTANT_SYNTHESIS_TIMEOUT_S", 10_000),
        ("ASSISTANT_TOOL_TIMEOUT_S", 301),
        ("ASSISTANT_REQUEST_TIMEOUT_S", -5),
        ("ASSISTANT_MAX_CONCURRENT", 0),
        ("ASSISTANT_MAX_CONCURRENT", 100),
        ("ASSISTANT_APPROVAL_TTL_S", 100_000),
        ("ASSISTANT_NUM_PREDICT", 0),
        ("ASSISTANT_DISABLED_TOOLS", ("documents.serach",)),
        ("ASSISTANT_PLANNER_MODEL", ""),
        ("ASSISTANT_PLANNER_MODEL", "gpt-oss:120b-cloud"),
        ("ASSISTANT_SYNTHESIS_MODEL", ""),
        ("ASSISTANT_SYNTHESIS_MODEL", "qwen3:cloud"),
    ],
)
def test_a_setting_out_of_its_bounds_stops_the_start_with_its_name(monkeypatch, name, value):
    monkeypatch.setattr(config, name, value)
    with pytest.raises(ValueError, match=f"RAG_{name}"):
        assistant_wiring.check_config()


@pytest.mark.parametrize("name", ["SQL_MODEL", "LLM_MODEL", "EMBED_MODEL"])
def test_a_cloud_model_in_any_setting_the_assistant_can_reach_stops_the_start(monkeypatch, name):
    monkeypatch.setattr(config, name, "gpt-oss:120b-cloud")
    with pytest.raises(ValueError, match="cloud model"):
        assistant_wiring.check_config()


@pytest.mark.parametrize("remote", ["http://93.184.216.34:11434", "https://ollama.com", "http://ollama.corp:11434"])
def test_the_application_does_not_start_with_the_assistant_and_a_remote_model_server(
    model, keys, driver, monkeypatch, remote
):
    from tests.db.test_connector_api import Env

    monkeypatch.setenv("OLLAMA_HOST", remote)
    with pytest.raises(ValueError, match="OLLAMA_HOST is not allowed"):
        Env(keys, driver, monkeypatch)
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", False)  # M4.5.1.5: the policy does not depend on the assistant
    with pytest.raises(ValueError, match="OLLAMA_HOST is not allowed"):
        Env(keys, driver, monkeypatch)


def test_a_listed_server_of_the_local_network_lets_the_application_start(model, keys, driver, monkeypatch):
    from tests.db.test_connector_api import Env

    monkeypatch.setattr(config, "OLLAMA_URL", "https://10.20.30.40:11434")
    with pytest.raises(ValueError, match="RAG_OLLAMA_TRUSTED_ENDPOINTS"):
        Env(keys, driver, monkeypatch)
    monkeypatch.setattr(config, "OLLAMA_TRUSTED_ENDPOINTS", ("10.20.30.40:11434",))
    with pytest.raises(ValueError, match="RAG_OLLAMA_TOKEN"):  # listed, but without a credential: no start
        Env(keys, driver, monkeypatch)
    monkeypatch.setattr(config, "OLLAMA_TOKEN", "a-long-enough-test-token-123")
    Env(keys, driver, monkeypatch)
    monkeypatch.setattr(config, "OLLAMA_URL", "http://10.20.30.40:11434")
    with pytest.raises(ValueError, match="https"):
        Env(keys, driver, monkeypatch)
    monkeypatch.setattr(config, "OLLAMA_URL", "https://10.20.30.40:11434")
    monkeypatch.setattr(config, "OLLAMA_TRUSTED_ENDPOINTS", ("93.184.216.34:11434",))
    with pytest.raises(ValueError, match="RAG_OLLAMA_TRUSTED_ENDPOINTS"):
        Env(keys, driver, monkeypatch)


def test_a_refused_model_server_reaches_the_security_log_of_the_running_application(model, keys, driver, monkeypatch):
    from tests.db.test_connector_api import Env

    application = Env(keys, driver, monkeypatch)
    monkeypatch.setattr(config, "OLLAMA_URL", "https://93.184.216.34")  # changed while it runs
    try:
        for _ in range(3):
            with pytest.raises(llm.LLMNotLocal):
                llm.embed(["a question"])
    finally:
        llm.report_refusals(None)
    refusals = [item for item in application.events.items if item["event"] == "model_endpoint_refused"]
    assert [item["reason"] for item in refusals] == ["not_local"]


def test_the_model_adapter_names_a_refused_server_with_its_own_code(monkeypatch):
    from rag.assistant.contracts import Cancellation, ModelFailure

    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)
    monkeypatch.setenv("OLLAMA_HOST", "http://93.184.216.34:11434")
    with pytest.raises(ModelFailure) as failed:
        assistant_wiring.local_model([{"role": "user", "content": "x"}], Cancellation())
    assert failed.value.code == "model_not_local"


def test_the_defaults_are_acceptable_and_a_disabled_tool_is_not_offered(model, monkeypatch, env):
    assistant_wiring.check_config()
    monkeypatch.setattr(config, "ASSISTANT_DISABLED_TOOLS", ("documents.search",))
    registry = assistant_wiring.build_registry(env.service, db)
    assert [t.definition.id for t in registry.all()] == [
        "database.execute_query",
        "database.propose_query",
        "database.schema",
        "documents.search",
    ]


def test_a_disabled_tool_is_not_offered_over_http(monkeypatch, model, keys, driver):
    from tests.db.test_connector_api import Env

    monkeypatch.setattr(config, "ASSISTANT_DISABLED_TOOLS", ("documents.search",))
    env = Env(keys, driver, monkeypatch)
    env.sign_in()
    model.answers = [json.dumps({"decision": "tool", "tool": "documents.search", "arguments": {"query": "x"}})]
    body = ask(env).json()
    assert (body["status"], body["error"]) == ("unavailable", {"code": "tool_unavailable"})
    assert "documents.search" not in model.calls[0]["messages"][1]["content"]
