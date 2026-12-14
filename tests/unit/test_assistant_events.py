"""M4.5: the orchestrator's records in the security log keep its rule: fixed words and ids only, never free text."""

import json
import uuid

import pytest

from rag import assistant_wiring, config
from rag.auth import events as module
from rag.auth import secretfiles

OWNER = "6f9619ff-8b86-d011-b42d-00c04fc964ff"
REQUEST = str(uuid.uuid4())
CONNECTION = str(uuid.uuid4())


@pytest.fixture
def log(tmp_path):
    directory = tmp_path / "security"
    secretfiles.ensure_private_dir(directory)
    return module.SecurityLog(directory)


def lines(log):
    return [json.loads(line) for line in (log.directory / module.FILE_NAME).read_text(encoding="utf-8").splitlines()]


def test_an_orchestration_event_carries_the_request_the_tool_the_scope_the_time_and_a_fixed_category(log):
    assert log.emit(
        "assistant_tool_finished",
        "failed",
        principal_id=OWNER,
        event_ref=REQUEST,
        tool="database.execute_query",
        duration_ms=42,
        scope_ref=CONNECTION,
        category="execution_timeout",
    )
    (record,) = lines(log)
    assert {k: record[k] for k in record if k != "ts"} == {
        "event": "assistant_tool_finished",
        "reason": "failed",
        "principal_id": OWNER,
        "event_ref": REQUEST,
        "tool": "database.execute_query",
        "duration_ms": 42,
        "scope_ref": CONNECTION,
        "category": "execution_timeout",
    }


def test_the_fields_that_are_not_given_are_not_written(log):
    log.emit("assistant_started", "ok", principal_id=OWNER, event_ref=REQUEST)
    assert set(lines(log)[0]) == {"ts", "event", "reason", "principal_id", "event_ref"}


@pytest.mark.parametrize(
    "extra",
    [
        {"tool": "SELECT password FROM users"},
        {"tool": "documents.search; secret"},
        {"tool": "test.echo"},
        {"category": "the password was hunter2"},
        {"category": "SELECT 1"},
        {"scope_ref": "postgresql://reader:secret@host/db"},
        {"duration_ms": "fast"},
        {"duration_ms": -1},
        {"duration_ms": True},
        {"duration_ms": 10**12},
    ],
)
def test_anything_that_is_not_in_the_fixed_vocabulary_is_refused_and_nothing_is_written(log, extra):
    with pytest.raises(ValueError):
        log.emit("assistant_tool_started", "ok", principal_id=OWNER, **extra)
    assert not (log.directory / module.FILE_NAME).exists()


@pytest.mark.parametrize("reason", ["not_local", "tls_failed", "auth_failed"])
def test_a_refused_model_server_is_recorded_by_a_fixed_word_and_nothing_else(log, reason):
    assistant_wiring.refusal_reporter(log)(reason)
    (record,) = lines(log)
    assert {k: record[k] for k in record if k != "ts"} == {
        "event": "model_endpoint_refused",
        "reason": reason,
        "principal_id": None,
        "event_ref": None,
    }


def test_a_repeating_refusal_does_not_fill_the_log_but_each_reason_is_seen(log):
    """The readiness check and every request meet the same broken server again and again."""
    now = [1000.0]
    report = assistant_wiring.refusal_reporter(log, clock=lambda: now[0])
    for _ in range(50):
        report("auth_failed")
    report("tls_failed")
    now[0] += assistant_wiring.REFUSAL_RECORD_EVERY_S - 1
    report("auth_failed")
    assert [r["reason"] for r in lines(log)] == ["auth_failed", "tls_failed"]
    now[0] += 2
    report("auth_failed")
    assert [r["reason"] for r in lines(log)] == ["auth_failed", "tls_failed", "auth_failed"]


def test_a_refusal_cannot_carry_free_text_into_the_log(log):
    with pytest.raises(ValueError):
        assistant_wiring.refusal_reporter(log)("https://10.20.30.40 token=abc")
    assert not (log.directory / module.FILE_NAME).exists()


def test_a_failed_write_of_an_orchestration_event_is_reported(log, monkeypatch):
    monkeypatch.setattr(config, "SECURITY_LOG_MAX_BYTES", 10**6)
    monkeypatch.setattr(module.os, "open", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert log.emit("assistant_tool_started", "ok", principal_id=OWNER) is False and not log.healthy
