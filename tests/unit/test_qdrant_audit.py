"""M4.5.1.3: every refusal of the Qdrant policy is written into the security log as one fixed reason and nothing else,
at most once a minute per reason in a process, whatever happens to the log: the refusal itself never changes.
(docs/local-ai-runtime.md)"""

import json
import logging
import socket
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("cryptography")

from qdrant_client import models  # noqa: E402

from rag import backup, config, health, ingest, qdrant_endpoint, store  # noqa: E402
from rag.auth import events as security_log  # noqa: E402
from rag.auth import secretfiles  # noqa: E402
from tests.auth_support import Events  # noqa: E402
from tests.qdrant_proxy_support import fake_qdrant  # noqa: E402
from tests.tls_support import Authority, RawTlsServer  # noqa: E402

KEY = "qk-AUDIT-SENTINEL-3b8d0f6a2c"
TEXT = "SENTINEL-passage-audit-55c1"
EVENT = "qdrant_endpoint_refused"
REASONS = {"not_local", "tls_failed", "auth_failed", "connection_failed", "redirect_rejected", "response_rejected"}


@pytest.fixture(scope="module")
def authority():
    return Authority()


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    for name, value in (
        ("SECURITY_LOG_DIR", tmp_path / "state" / "security"),
        ("QDRANT_URL", "http://127.0.0.1:6333"),
        ("QDRANT_TRUSTED_ENDPOINTS", ()),
        ("QDRANT_API_KEY", ""),
        ("QDRANT_API_KEY_FILE", ""),
        ("QDRANT_CA_FILE", ""),
        ("COLLECTION", "documents_v2"),
    ):
        monkeypatch.setattr(config, name, value)
    qdrant_endpoint.audit_to(None)
    store.get_client.cache_clear()
    yield monkeypatch
    store.get_client.cache_clear()
    qdrant_endpoint.audit_to(None)


def log_text():
    path = config.SECURITY_LOG_DIR / security_log.FILE_NAME
    return path.read_text(encoding="utf-8") if path.exists() else ""


def records():
    return [json.loads(line) for line in log_text().splitlines()]


def reasons():
    return [r["reason"] for r in records()]


def closed_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# ---------- one way to reach each refusal ----------


@pytest.fixture
def refusal(settings, authority, tmp_path):
    """refusal(reason) sets the settings that make the policy refuse for `reason`; returns what must not be logged."""
    made = []

    def prepare(reason):
        ca = tmp_path / "ca.pem"
        ca.write_bytes(authority.pem())
        hidden = [KEY, TEXT, "documents_v2", "http", "127.0.0.1"]
        if reason == "not_local":
            settings.setattr(config, "QDRANT_URL", "http://93.184.216.34:6333/PRIVATE-PATH")
            hidden += ["93.184.216.34", "PRIVATE-PATH"]
        elif reason == "connection_failed":
            settings.setattr(config, "QDRANT_URL", f"http://127.0.0.1:{closed_port()}")
        else:
            if reason == "tls_failed":
                server = fake_qdrant(tls=authority.server(self_signed=True), folder=tmp_path)
            elif reason == "response_rejected":
                server = RawTlsServer(*authority.server(), tmp_path)
                body = f'{{"result":"{KEY}"}}'.encode()
                server.response = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
            else:
                server = fake_qdrant(tls=authority.server(), folder=tmp_path, api_key=KEY)
                if reason == "auth_failed":
                    server.api_key = "the-server-wants-another-key-000"
                else:
                    server.redirect_to = f"http://93.184.216.34/{KEY}"
                    hidden += ["93.184.216.34"]
            made.append(server)
            port = getattr(server, "port", None) or server.server_address[1]
            settings.setattr(config, "QDRANT_URL", f"https://127.0.0.1:{port}")
            settings.setattr(config, "QDRANT_API_KEY", KEY)
            settings.setattr(config, "QDRANT_CA_FILE", str(ca))
            hidden += [str(port), "ca.pem", "rag test private CA", "certificate"]
        store.get_client.cache_clear()
        return hidden

    yield prepare
    for server in made:
        server.stop()


def attempt():
    """Search, index and the readiness check, as the application does them; every one of them fails here."""
    point = models.PointStruct(id=1, vector=[0.1, 0.2], payload={"text": TEXT})
    failures = []
    for call in (
        lambda: store.get_client().collection_exists("documents_v2"),
        lambda: ingest._upload(store.get_client(), [point], lambda *_: None),
    ):
        with pytest.raises(Exception) as raised:  # noqa: B017
            call()
        failures.append(getattr(raised.value, "source", raised.value))
    assert health.check_qdrant() == "unreachable"
    return failures


@pytest.mark.parametrize("reason", sorted(REASONS))
def test_each_refusal_is_recorded_by_its_fixed_word_and_nothing_else(refusal, reason):
    hidden = refusal(reason)
    attempt()
    (record,) = records()
    assert {k: record[k] for k in record if k != "ts"} == {
        "event": EVENT,
        "reason": reason,
        "principal_id": None,
        "event_ref": None,
    }
    for word in hidden:
        assert word not in log_text(), word


def test_the_backup_and_restore_requests_are_recorded_too(refusal, tmp_path):
    refusal("auth_failed")
    (tmp_path / "snapshot").write_bytes(b"SNAPSHOT")
    for call in (
        lambda: backup._download_snapshot(config.QDRANT_URL, "documents_v2", "s1", tmp_path / "out"),
        lambda: backup._upload_snapshot(config.QDRANT_URL, "documents_v2", tmp_path / "snapshot"),
    ):
        with pytest.raises(qdrant_endpoint.QdrantAuthFailed):
            call()
    assert reasons() == ["auth_failed"]


def test_a_request_for_another_address_than_the_clients_is_recorded(settings, tmp_path):
    url = f"http://127.0.0.1:{closed_port()}"
    settings.setattr(config, "QDRANT_URL", url)
    with qdrant_endpoint.http_client(url, timeout=5) as client:
        with pytest.raises(qdrant_endpoint.QdrantNotAllowed):
            client.get("http://93.184.216.34/PRIVATE-PATH")
    assert reasons() == ["not_local"] and "93.184" not in log_text() and "PRIVATE" not in log_text()


def test_the_same_refusal_again_and_again_is_written_once_a_minute_and_each_reason_is_seen(refusal):
    now = [1000.0]
    qdrant_endpoint.audit_to(None, clock=lambda: now[0])
    refusal("not_local")
    for _ in range(20):
        attempt()
    refusal("connection_failed")
    attempt()
    assert reasons() == ["not_local", "connection_failed"]
    now[0] += 59
    attempt()
    assert reasons() == ["not_local", "connection_failed"]
    now[0] += 2
    attempt()
    assert reasons() == ["not_local", "connection_failed", "connection_failed"]


def test_refusals_at_the_same_moment_make_one_record(refusal):
    refusal("not_local")
    start = threading.Barrier(16)

    def work():
        start.wait()
        with pytest.raises(qdrant_endpoint.QdrantNotAllowed):
            qdrant_endpoint.server_for(config.QDRANT_URL)

    threads = [threading.Thread(target=work) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert reasons() == ["not_local"]


def test_a_working_qdrant_writes_nothing_and_makes_no_directory(settings, tmp_path):
    server = fake_qdrant(folder=tmp_path)
    try:
        settings.setattr(config, "QDRANT_URL", f"http://127.0.0.1:{server.server_address[1]}")
        for _ in range(3):
            assert store.get_client().collection_exists("documents_v2") is False
    finally:
        server.stop()
    assert not config.SECURITY_LOG_DIR.exists()


def test_the_directory_made_for_the_first_record_is_private(refusal):
    refusal("not_local")
    attempt()
    secretfiles.verify_private(config.SECURITY_LOG_DIR)
    secretfiles.verify_private(config.SECURITY_LOG_DIR / security_log.FILE_NAME)


def test_a_log_that_cannot_be_written_changes_no_refusal_is_said_once_and_is_tried_again(
    refusal, settings, tmp_path, caplog
):
    good = config.SECURITY_LOG_DIR
    settings.setattr(config, "SECURITY_LOG_DIR", config.ROOT / "a-log-inside-the-project")  # never acceptable
    now = [50.0]
    qdrant_endpoint.audit_to(None, clock=lambda: now[0])
    refusal("not_local")
    caplog.set_level(logging.WARNING)
    for _ in range(10):
        failures = attempt()
        assert all(isinstance(f, qdrant_endpoint.QdrantNotAllowed) for f in failures)
    assert not (config.ROOT / "a-log-inside-the-project").exists()
    said = [r.getMessage() for r in caplog.records if "could not be written" in r.getMessage()]
    assert len(said) == 1 and "not_local" in said[0] and "93.184" not in said[0]
    settings.setattr(config, "SECURITY_LOG_DIR", good)
    attempt()  # the very next one is written: a refusal that could not be recorded is not counted as recorded
    assert reasons() == ["not_local"]


def test_a_recorder_that_fails_changes_no_refusal(refusal, caplog):
    class Broken:
        def emit(self, *args, **kwargs):
            raise RuntimeError(f"broken, with {KEY}")

    qdrant_endpoint.audit_to(Broken())
    refusal("not_local")
    caplog.set_level(logging.DEBUG)
    failures = attempt()
    assert all(isinstance(f, qdrant_endpoint.QdrantNotAllowed) for f in failures)
    assert KEY not in caplog.text


def test_the_vocabulary_is_closed(tmp_path):
    assert security_log.EVENTS[EVENT] == REASONS
    directory = tmp_path / "security"
    secretfiles.ensure_private_dir(directory)
    log = security_log.SecurityLog(directory)
    for free in ("http://10.0.0.5:6333", KEY, "tls failed: certificate has expired", "other"):
        with pytest.raises(ValueError):
            log.emit(EVENT, free)
    assert not (directory / security_log.FILE_NAME).exists()


def test_the_web_server_with_the_connector_writes_into_the_connectors_log(refusal):
    from rag.api import create_app

    refusal("not_local")
    security = SimpleNamespace(events=Events())
    with pytest.raises(ValueError, match="RAG_QDRANT_URL"):
        create_app(object(), security=security)  # the start is refused, and that is recorded
    assert [(i["event"], i["reason"]) for i in security.events.items] == [(EVENT, "not_local")]
    assert log_text() == ""


def test_a_failed_write_into_the_connectors_log_leaves_it_unhealthy(refusal):
    events = Events()
    events.lost = True  # as a full disk would
    qdrant_endpoint.audit_to(events)
    refusal("not_local")
    attempt()
    assert events.healthy is False and events.check() is False  # the connector's readiness then says unavailable


def test_the_web_server_without_the_connector_uses_this_processes_own_log(refusal):
    from rag.api import create_app

    events = Events()
    qdrant_endpoint.audit_to(events)  # what an earlier application in this process set
    refusal("not_local")
    with pytest.raises(ValueError, match="RAG_QDRANT_URL"):
        create_app(object())
    assert events.items == [] and reasons() == ["not_local"]
