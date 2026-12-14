"""M4.5.1.4: every refusal of the model server's policy is recorded by one fixed reason and nothing else, by every
process that talks to the model server, with nothing to set up. The unit tests here go through the real code paths;
the processes themselves are in tests/db/test_ollama_audit_processes.py. (docs/local-ai-runtime.md)"""

import json
import socket

import pytest

pytest.importorskip("cryptography")

from rag import config, llm  # noqa: E402
from rag.auth import events as security_log  # noqa: E402
from tests.tls_support import Authority, RawTlsServer  # noqa: E402
from tests.unit.test_ollama_redaction import SHOWN, answer  # noqa: E402

TOKEN = "ot-AUDIT-SENTINEL-4f9a2c71d0b5"
REASONS = {"not_local", "tls_failed", "auth_failed", "connection_failed", "redirect_rejected"}


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)
    monkeypatch.setattr(config, "SECURITY_LOG_DIR", tmp_path / "state" / "security")
    for name, value in (("OLLAMA_TRUSTED_ENDPOINTS", ()), ("OLLAMA_TOKEN", TOKEN), ("OLLAMA_CA_FILE", "")):
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(config, "OLLAMA_CONNECT_TIMEOUT_S", 3.0)
    monkeypatch.setattr(config, "OLLAMA_PROBE_INTERVAL_S", 0.5)
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    llm.report_refusals(None)
    yield
    llm.report_refusals(None)


def records():
    path = config.SECURITY_LOG_DIR / security_log.FILE_NAME
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def closed_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def secured(tmp_path, monkeypatch):
    """A TLS server of this computer whose certificate the application trusts; `answers(bytes)` sets what it says
    after the preflight."""
    authority = Authority()
    (tmp_path / "ca.pem").write_bytes(authority.pem())
    server = RawTlsServer(*authority.server(), tmp_path)
    monkeypatch.setattr(config, "OLLAMA_URL", f"https://127.0.0.1:{server.port}")
    monkeypatch.setattr(config, "OLLAMA_CA_FILE", str(tmp_path / "ca.pem"))

    def answers(hostile):
        server.respond = lambda request: answer(body=SHOWN) if b" /api/show " in request.split(b"\r\n")[0] else hostile

    yield answers, authority
    server.stop()


def provoke(reason, secured, tmp_path, monkeypatch):
    answers, _authority = secured
    if reason == "not_local":
        monkeypatch.setattr(config, "OLLAMA_URL", "http://93.184.216.34:11434/PRIVATE-PATH")
    elif reason == "connection_failed":
        monkeypatch.setattr(config, "OLLAMA_URL", f"http://127.0.0.1:{closed_port()}")
    elif reason == "tls_failed":
        other = tmp_path / "other-ca.pem"
        other.write_bytes(Authority("somebody else").pem())
        monkeypatch.setattr(config, "OLLAMA_CA_FILE", str(other))
    elif reason == "auth_failed":
        answers(answer("401 no", [], b"{}"))
    else:
        answers(answer("307 moved", ["Location: http://93.184.216.34/"], b""))
    with pytest.raises(llm.LLMError):
        llm.embed(["a passage of a document"])


@pytest.mark.parametrize("reason", sorted(REASONS))
def test_each_refusal_is_recorded_by_its_fixed_word_and_nothing_else(reason, secured, tmp_path, monkeypatch):
    provoke(reason, secured, tmp_path, monkeypatch)
    (record,) = records()
    assert {k: record[k] for k in record if k != "ts"} == {
        "event": "model_endpoint_refused",
        "reason": reason,
        "principal_id": None,
        "event_ref": None,
    }
    written = (config.SECURITY_LOG_DIR / security_log.FILE_NAME).read_text(encoding="utf-8")
    for hidden in (TOKEN, "127.0.0.1", "93.184", "PRIVATE-PATH", "passage", "ca.pem", "11434"):
        assert hidden not in written, hidden


def test_the_same_refusal_again_and_again_is_written_once_a_minute(secured, tmp_path, monkeypatch):
    now = [500.0]
    llm.report_refusals(None, clock=lambda: now[0])
    for _ in range(15):
        provoke("not_local", secured, tmp_path, monkeypatch)
    assert [r["reason"] for r in records()] == ["not_local"]
    provoke("connection_failed", secured, tmp_path, monkeypatch)
    now[0] += 61
    provoke("not_local", secured, tmp_path, monkeypatch)
    assert [r["reason"] for r in records()] == ["not_local", "connection_failed", "not_local"]


def test_a_model_server_that_is_down_is_recorded_the_same_way_without_the_assistant(monkeypatch):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", False)
    monkeypatch.setattr(config, "OLLAMA_URL", "")
    monkeypatch.setenv("OLLAMA_HOST", f"127.0.0.1:{closed_port()}")
    with pytest.raises(llm.LLMUnavailable):
        llm.embed(["x"])
    assert [r["reason"] for r in records()] == ["connection_failed"]
