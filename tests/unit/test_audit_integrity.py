"""M4.5.1.4: the refusals of the Qdrant policy and of the model server's policy are recorded the same way and
survive the same troubles of the log: no directory, a directory that may not be used, a file that cannot be written, a
recorder that fails, many refusals at once. Whatever happens to the log, the refusal itself is not changed, and nothing
is written into the ordinary log in place of what could not be written. (docs/local-ai-runtime.md)"""

import json
import logging
import os
import threading

import pytest

pytest.importorskip("cryptography")

from rag import config, llm, qdrant_endpoint, store  # noqa: E402
from rag.auth import events as security_log  # noqa: E402
from rag.auth import secretfiles  # noqa: E402
from tests.auth_support import Events  # noqa: E402

PRIVATE = "10.77.88.99"  # an address that must never appear in a record
COMPONENTS = ("qdrant", "ollama")


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SECURITY_LOG_DIR", tmp_path / "state" / "security")
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)
    monkeypatch.setattr(config, "QDRANT_URL", f"http://{PRIVATE}:6333/PRIVATE-PATH")
    monkeypatch.setattr(config, "OLLAMA_URL", f"http://{PRIVATE}:11434/PRIVATE-PATH")
    monkeypatch.setattr(config, "QDRANT_API_KEY", "")
    monkeypatch.setattr(config, "OLLAMA_TOKEN", "")
    qdrant_endpoint.audit_to(None)
    llm.report_refusals(None)
    store.get_client.cache_clear()
    yield
    store.get_client.cache_clear()


def refuse(component):
    """One refusal of this component, as the application meets it (not the same address in either)."""
    call = (lambda: store.get_client()) if component == "qdrant" else (lambda: llm.embed(["a passage of a document"]))
    with pytest.raises(Exception) as raised:  # noqa: B017
        call()
    return raised.value


def set_clock(component, clock):
    if component == "qdrant":
        qdrant_endpoint.audit_to(None, clock=clock)
    else:
        llm.report_refusals(None, clock=clock)


def log_path():
    return config.SECURITY_LOG_DIR / security_log.FILE_NAME


def records():
    if not log_path().exists():
        return []
    return [json.loads(line) for line in log_path().read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("component", COMPONENTS)
def test_a_refusal_makes_the_missing_directory_private_and_is_recorded(component):
    assert not config.SECURITY_LOG_DIR.exists()
    refuse(component)
    secretfiles.verify_private(config.SECURITY_LOG_DIR)
    secretfiles.verify_private(log_path())
    (record,) = records()
    assert record["reason"] == "not_local"
    assert PRIVATE not in log_path().read_text(encoding="utf-8") and "PRIVATE-PATH" not in log_path().read_text("utf-8")


def test_both_components_write_records_of_the_same_shape():
    shapes = {}
    for component in COMPONENTS:
        refuse(component)
        shapes[component] = records()[-1]
    assert {k for k in shapes["qdrant"] if k != "ts"} == {k for k in shapes["ollama"] if k != "ts"}
    assert {s["event"] for s in shapes.values()} == {"qdrant_endpoint_refused", "model_endpoint_refused"}
    # the reasons of the model server are all reasons of Qdrant too
    assert security_log.EVENTS["model_endpoint_refused"] <= security_log.EVENTS["qdrant_endpoint_refused"]


@pytest.mark.parametrize("component", COMPONENTS)
def test_a_directory_that_may_not_be_used_changes_nothing_and_is_said_once_without_the_secret(
    component, monkeypatch, caplog
):
    good = config.SECURITY_LOG_DIR
    inside = config.ROOT / "a-log-inside-the-project"  # never acceptable
    monkeypatch.setattr(config, "SECURITY_LOG_DIR", inside)
    now = [10.0]
    set_clock(component, lambda: now[0])
    caplog.set_level(logging.DEBUG)
    kinds = {type(refuse(component)) for _ in range(8)}
    assert len(kinds) == 1 and not inside.exists()
    said = [r.getMessage() for r in caplog.records if "could not be written" in r.getMessage()]
    assert len(said) == 1 and PRIVATE not in said[0] and "PRIVATE-PATH" not in said[0]
    monkeypatch.setattr(config, "SECURITY_LOG_DIR", good)
    refuse(component)
    assert [r["reason"] for r in records()] == ["not_local"]  # tried again, and counted only once written


@pytest.mark.parametrize("component", COMPONENTS)
def test_a_file_that_cannot_be_written_changes_nothing_and_is_written_again_when_it_can(component, caplog):
    refuse(component)
    now = [100.0]
    set_clock(component, lambda: now[0])
    os.chmod(log_path(), 0o444)
    try:
        if os.access(log_path(), os.W_OK):
            pytest.skip("this account can write to a read-only file")
        caplog.set_level(logging.WARNING)
        refuse(component)
        assert len(records()) == 1
        assert sum("could not be written" in r.getMessage() for r in caplog.records) == 1
    finally:
        os.chmod(log_path(), 0o600)
    refuse(component)
    assert [r["reason"] for r in records()] == ["not_local", "not_local"]


@pytest.mark.parametrize("component", COMPONENTS)
def test_a_recorder_that_fails_changes_nothing_and_leaks_nothing(component, caplog):
    class Broken:
        def emit(self, *args, **kwargs):
            raise RuntimeError(f"broken with {PRIVATE} and a secret")

    if component == "qdrant":
        qdrant_endpoint.audit_to(Broken())
    else:
        llm.report_refusals(security_log.refusal_recorder(Broken(), "model_endpoint_refused"))
    caplog.set_level(logging.DEBUG)
    kinds = {type(refuse(component)) for _ in range(3)}
    assert len(kinds) == 1
    assert "secret" not in caplog.text and PRIVATE not in caplog.text


@pytest.mark.parametrize("component", COMPONENTS)
def test_refusals_at_the_same_moment_make_one_record(component):
    start = threading.Barrier(12)

    def work():
        start.wait()
        refuse(component)

    threads = [threading.Thread(target=work) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(records()) == 1


@pytest.mark.parametrize("component", COMPONENTS)
def test_the_connectors_log_is_used_when_it_is_handed_over_and_a_lost_write_makes_it_unhealthy(component):
    events = Events()
    events.lost = True
    if component == "qdrant":
        qdrant_endpoint.audit_to(events)
    else:
        llm.report_refusals(security_log.refusal_recorder(events, "model_endpoint_refused"))
    refuse(component)
    assert events.healthy is False and not log_path().exists()
    events.lost = False
    refuse(component)
    assert [(i["event"], i["reason"]) for i in events.items] and events.healthy is True


def test_without_the_assistant_the_model_server_is_judged_and_the_refusal_is_recorded_all_the_same(monkeypatch):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", False)
    monkeypatch.setattr(config, "OLLAMA_URL", "")
    monkeypatch.setenv("OLLAMA_HOST", f"http://{PRIVATE}:11434")  # an old deployment: Ollama on another machine
    with pytest.raises(llm.LLMNotLocal):
        llm.embed(["x"])
    assert [(r["event"], r["reason"]) for r in records()] == [("model_endpoint_refused", "not_local")]
    assert PRIVATE not in (config.SECURITY_LOG_DIR / security_log.FILE_NAME).read_text(encoding="utf-8")
