"""M4.5.1.4 and M4.5.1.5: the model server's refusals in the real processes, with the assistant disabled and
enabled. The worker (`python -m rag.worker`) is started as in
production against a throw-away schema and a small Qdrant of its own; a command line (a process that only embeds) is the
other. Each writes the refusal into the security log, and what they print never holds the token. Needs
RAG_TEST_DATABASE_URL (not the three-role mode)."""

import json
import os

import pytest

pytest.importorskip("cryptography")

from tests.db.test_ollama_policy_worker import Listener, private_address  # noqa: E402
from tests.db.test_qdrant_audit_processes import environment, records, run  # noqa: E402, F401

# ruff: noqa: F811
from tests.qdrant_proxy_support import fake_qdrant  # noqa: E402

pytestmark = [pytest.mark.db, pytest.mark.skipif(os.getenv("RAG_TEST_HARDENED") == "1", reason="single-role mode only")]

TOKEN = "ot-PROCESS-SENTINEL-6e2a9d4b1f33"


@pytest.fixture(params=["0", "1"], ids=["assistant-off", "assistant-on"])
def assistant(request):
    return request.param


def local_only_environment(env, refusal, assistant="1"):
    env.update(RAG_ASSISTANT_ENABLED=assistant, RAG_OLLAMA_TOKEN=TOKEN, RAG_CONNECTOR_ENABLED="0")
    env.pop("OLLAMA_HOST", None)
    env["RAG_OLLAMA_URL"] = {
        "not_local": "http://93.184.216.34:11434",
        "connection_failed": f"http://127.0.0.1:{env['RAG_PORT']}",  # (a port nobody listens on)
    }[refusal]


@pytest.mark.parametrize("refusal", ["not_local", "connection_failed"])
def test_the_worker_records_why_it_could_not_use_the_model_server(environment, tmp_path, refusal, assistant):
    """The worker's first step with an empty Qdrant is to ask the model how long a vector is."""
    local_only_environment(environment, refusal, assistant)
    qdrant = fake_qdrant(folder=tmp_path)  # a collection that does not exist yet: the worker must embed a probe
    environment["RAG_QDRANT_URL"] = f"http://127.0.0.1:{qdrant.server_address[1]}"
    try:
        done = run(environment, "-m", "rag.worker")
    finally:
        qdrant.stop()
    assert done.returncode != 0, done.stderr[-2000:]
    found = records(environment)
    assert [(r["event"], r["reason"]) for r in found] == [("model_endpoint_refused", refusal)], done.stderr[-2000:]
    assert TOKEN not in done.stdout + done.stderr + json.dumps(found)


@pytest.mark.parametrize("refusal", ["not_local", "connection_failed"])
def test_a_command_line_that_embeds_records_it_too(environment, refusal, assistant):
    local_only_environment(environment, refusal, assistant)
    done = run(environment, "-c", "from rag import llm; llm.embed(['a passage'])")
    assert done.returncode != 0
    assert ("LLMNotLocal" if refusal == "not_local" else "LLMUnavailable") in done.stderr
    assert [(r["event"], r["reason"]) for r in records(environment)] == [("model_endpoint_refused", refusal)]
    assert TOKEN not in done.stdout + done.stderr


def test_the_worker_does_not_start_with_an_old_ollama_setting_and_nothing_reaches_it(
    environment, tmp_path, assistant
):
    """An old deployment: OLLAMA_HOST names an Ollama on another machine of the network, no RAG_OLLAMA_URL, the
    assistant off. The worker stops at its start with a message that says what to change, and the listener standing at
    that address - which would have been sent the probe and then the text of every document - saw nothing."""
    address = private_address()
    if address is None:
        pytest.skip("this computer has no private address of its own")
    listener = Listener()
    environment.update(RAG_ASSISTANT_ENABLED=assistant, RAG_CONNECTOR_ENABLED="0", OLLAMA_HOST=f"http://{address}:{listener.port}")
    environment.pop("RAG_OLLAMA_URL", None)
    qdrant = fake_qdrant(folder=tmp_path)  # a collection that does not exist yet: the old worker would embed a probe
    environment["RAG_QDRANT_URL"] = f"http://127.0.0.1:{qdrant.server_address[1]}"
    try:
        done = run(environment, "-m", "rag.worker")
    finally:
        qdrant.stop()
        listener.stop()
    assert done.returncode != 0, done.stderr[-2000:]
    assert "OLLAMA_HOST is not allowed" in done.stderr and "RAG_OLLAMA_TRUSTED_ENDPOINTS" in done.stderr
    assert listener.connections == 0 and bytes(listener.received) == b""
    assert [r["reason"] for r in records(environment)] == ["not_local"]


def test_the_web_server_does_not_start_with_it_either(environment, assistant):
    environment.update(RAG_ASSISTANT_ENABLED=assistant, RAG_CONNECTOR_ENABLED="0", OLLAMA_HOST="http://93.184.216.34:11434")
    done = run(environment, "-m", "rag", "api")
    assert done.returncode != 0 and "OLLAMA_HOST is not allowed" in done.stderr
    assert [r["reason"] for r in records(environment)] == ["not_local"]
