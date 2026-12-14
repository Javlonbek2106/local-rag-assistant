"""M4.5.1.7 in the real processes: the worker (`python -m rag.worker`) and the web server (`python -m rag api`) started
as in production, against a throw-away schema, with a Hugging Face cache that has nothing in it and an environment that
says nothing about Hugging Face. Neither looks up a name or opens a connection that is not to this computer; the worker
says which model is missing and how to get it. Needs RAG_TEST_DATABASE_URL (not the three-role mode)."""

import importlib.util
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

pytest.importorskip("cryptography")

from rag import config  # noqa: E402
from tests.db.test_qdrant_audit_processes import environment, free_port, run  # noqa: E402, F401
from tests.fake_ollama import FakeOllama  # noqa: E402
from tests.hf_support import clean_environment, watched  # noqa: E402

# ruff: noqa: F811
from tests.qdrant_proxy_support import fake_qdrant  # noqa: E402

pytestmark = [pytest.mark.db, pytest.mark.skipif(os.getenv("RAG_TEST_HARDENED") == "1", reason="single-role mode only")]
NEEDS_LIBRARIES = pytest.mark.skipif(  # (the worker loads the real model libraries; the CI installs neither)
    any(importlib.util.find_spec(name) is None for name in ("docling", "transformers")),
    reason="needs docling and transformers (requirements.txt)",
)
ASSISTANT = pytest.mark.parametrize("assistant", ["0", "1"], ids=["assistant-off", "assistant-on"])


@pytest.fixture
def hf(environment, tmp_path):
    """The environment of a process of the application, with nothing about Hugging Face in it and the watch on."""
    def make(assistant, hf_online=None):
        quiet = clean_environment(tmp_path, assistant, hf_online)
        for name in ("HF_HOME", "NETWATCH_LOG", "PYTHONPATH", "RAG_ASSISTANT_ENABLED", "RAG_HF_ONLINE"):
            if name in quiet:
                environment[name] = quiet[name]
            else:
                environment.pop(name, None)
        for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_HUB_DISABLE_TELEMETRY"):
            environment.pop(name, None)
        return environment

    return make


@NEEDS_LIBRARIES
@ASSISTANT
@pytest.mark.parametrize("hf_online", [None, "1", "true"], ids=["default", "permission-given", "invalid-value"])
def test_the_worker_without_its_models_stops_with_a_clear_message_and_connects_to_nothing(
    hf, tmp_path, assistant, hf_online
):
    """The worker's last step of the start is loading the tokenizer. Even with RAG_HF_ONLINE=1 it does not download."""
    env = hf(assistant, hf_online)
    ollama, qdrant = FakeOllama().start(), fake_qdrant(folder=tmp_path)
    env["OLLAMA_HOST"] = ollama.url
    env["RAG_QDRANT_URL"] = f"http://127.0.0.1:{qdrant.server_address[1]}"
    try:
        done = run(env, "-m", "rag.worker")
    finally:
        qdrant.stop()
        ollama.stop()
    assert done.returncode != 0, done.stderr[-2000:]
    said = done.stdout + done.stderr
    assert config.TOKENIZER in said and "python -m rag models download" in said and "RAG_HF_ONLINE=1" in said
    assert watched(env) == []
    assert not list((tmp_path / "empty-hf").rglob("*.json"))  # and nothing was put into the cache either
    if hf_online == "1":
        assert "only allows `python -m rag models download`" in said  # said at the start: this one stays offline
    if hf_online == "true":
        assert "neither 0 nor 1" in said


def test_the_web_server_and_its_readiness_check_do_not_need_the_models_and_connect_to_nothing(hf, tmp_path):
    env = hf("0")
    ollama = FakeOllama().start()
    ollama.installed = [config.EMBED_MODEL, config.LLM_MODEL]
    env.update(OLLAMA_HOST=ollama.url, RAG_QDRANT_URL=f"http://127.0.0.1:{free_port()}")  # (no Qdrant: not ready)
    output = tmp_path / "server-output.txt"
    base = f"http://127.0.0.1:{env['RAG_PORT']}"
    with open(output, "w", encoding="utf-8") as sink:
        process = subprocess.Popen(
            [sys.executable, "-m", "rag", "api"], cwd=config.ROOT, env=env, stdout=sink, stderr=sink
        )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        answers, deadline = {}, time.monotonic() + 90
        while len(answers) < 3:
            assert process.poll() is None and time.monotonic() < deadline, output.read_text("utf-8", "replace")[-2000:]
            for path in ("/readyz", "/api/documents", "/healthz"):
                try:
                    with opener.open(base + path, timeout=20) as response:
                        answers[path] = (response.status, json.load(response))
                except urllib.error.HTTPError as error:
                    answers[path] = (error.code, json.load(error))
                except OSError:
                    time.sleep(0.3)  # not listening yet
    finally:
        process.terminate()  # our own process, by its handle
        process.wait(30)
        ollama.stop()
    assert answers["/readyz"][1]["checks"]["ollama"] == "ok" and answers["/healthz"][0] == 200
    assert watched(env) == []
