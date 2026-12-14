"""M4.5.1.3 in the real processes: the worker (`python -m rag.worker`) and the web server (`python -m rag api`) started
as they are in production, against a throw-away database schema. Each writes its Qdrant refusals into the security log,
and what they print never holds the API key. Needs RAG_TEST_DATABASE_URL (not the three-role mode)."""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

pytest.importorskip("cryptography")

from rag import config  # noqa: E402
from tests.qdrant_proxy_support import fake_qdrant  # noqa: E402
from tests.tls_support import Authority  # noqa: E402

pytestmark = [pytest.mark.db, pytest.mark.skipif(os.getenv("RAG_TEST_HARDENED") == "1", reason="single-role mode only")]

KEY = "qk-PROCESS-SENTINEL-6e2a9d4b1f"
TEXT_KEY_ECHO = "the key must not be printed"


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def environment(database, tmp_path):
    """The environment of a process of the application: its own security log, storage and throw-away schema."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("RAG_QDRANT")}
    env.update(
        RAG_DATABASE_URL=os.environ["RAG_TEST_DATABASE_URL"],
        RAG_DB_SCHEMA=database,
        RAG_SECURITY_LOG_DIR=str(tmp_path / "state" / "security"),
        RAG_STORAGE=str(tmp_path / "storage"),
        RAG_REPORT_DIR=str(tmp_path / "reports"),
        RAG_ASSISTANT_ENABLED="0",
        RAG_CONNECTOR_ENABLED="0",
        RAG_WARMUP="0",
        RAG_PORT=str(free_port()),
        OLLAMA_HOST=f"127.0.0.1:{free_port()}",
        RAG_QDRANT_API_KEY=KEY,
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONIOENCODING="utf-8",
    )
    return env


def records(env):
    path = os.path.join(env["RAG_SECURITY_LOG_DIR"], "events.log")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as log:
        return [json.loads(line) for line in log]


def settings_for(kind, env, tmp_path):
    """The RAG_QDRANT_* settings of one refusal; returns the fake server to stop, or None."""
    if kind == "not_local":
        env["RAG_QDRANT_URL"] = "http://93.184.216.34:6333"
    elif kind == "connection_failed":
        env["RAG_QDRANT_URL"] = f"http://127.0.0.1:{free_port()}"
    else:
        authority = Authority()
        (tmp_path / "ca.pem").write_bytes(authority.pem())
        server = fake_qdrant(tls=authority.server(), folder=tmp_path, api_key="another-key-the-server-wants-000")
        env["RAG_QDRANT_URL"] = f"https://127.0.0.1:{server.server_address[1]}"
        env["RAG_QDRANT_CA_FILE"] = str(tmp_path / "ca.pem")
        return server
    return None


def run(env, *arguments, timeout=120):
    return subprocess.run(
        [sys.executable, *arguments],
        cwd=config.ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


@pytest.mark.parametrize("kind", ["not_local", "connection_failed", "auth_failed"])
def test_the_worker_process_records_why_it_could_not_use_qdrant(environment, tmp_path, kind):
    server = settings_for(kind, environment, tmp_path)
    try:
        done = run(environment, "-m", "rag.worker")
    finally:
        if server:
            server.stop()
    assert done.returncode != 0, done.stderr[-2000:]
    found = records(environment)
    assert [(r["event"], r["reason"]) for r in found] == [("qdrant_endpoint_refused", kind)], done.stderr[-2000:]
    assert KEY not in done.stdout + done.stderr and KEY not in json.dumps(found)


@pytest.mark.parametrize("command", ["reconcile", "backup"])
def test_the_command_lines_that_read_qdrant_stop_at_a_refused_address_and_record_it(environment, tmp_path, command):
    settings_for("not_local", environment, tmp_path)
    arguments = ["--no-save"] if command == "reconcile" else ["--to", str(tmp_path / "backups")]
    done = run(environment, "-m", "rag", command, *arguments)
    assert done.returncode != 0, done.stdout + done.stderr
    assert [r["reason"] for r in records(environment)] == ["not_local"]
    assert KEY not in done.stdout + done.stderr
    assert not (tmp_path / "backups").exists() or not any((tmp_path / "backups").iterdir())  # nothing was begun


def test_the_web_server_records_a_refused_start(environment, tmp_path):
    settings_for("not_local", environment, tmp_path)
    done = run(environment, "-m", "rag", "api")
    assert done.returncode != 0 and "RAG_QDRANT_URL" in done.stderr
    assert [r["reason"] for r in records(environment)] == ["not_local"]
    assert KEY not in done.stdout + done.stderr


@pytest.mark.parametrize("kind", ["connection_failed", "auth_failed"])
def test_a_running_web_server_records_what_its_readiness_checks_meet_once(environment, tmp_path, kind):
    server = settings_for(kind, environment, tmp_path)
    output = tmp_path / "server-output.txt"
    base = f"http://127.0.0.1:{environment['RAG_PORT']}"
    with open(output, "w", encoding="utf-8") as sink:
        process = subprocess.Popen(
            [sys.executable, "-m", "rag", "api"], cwd=config.ROOT, env=environment, stdout=sink, stderr=sink
        )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        answers, deadline = [], time.monotonic() + 90
        while len(answers) < 5:
            assert process.poll() is None and time.monotonic() < deadline, output.read_text("utf-8", "replace")[-2000:]
            try:
                with opener.open(f"{base}/readyz", timeout=20) as response:
                    answers.append(json.load(response))
            except urllib.error.HTTPError as error:
                answers.append(json.load(error))
            except OSError:
                time.sleep(0.3)  # not listening yet
    finally:
        process.terminate()  # our own process, by its handle
        process.wait(30)
        if server:
            server.stop()
    assert all(a["checks"]["qdrant"] == "unreachable" for a in answers)
    found = records(environment)
    assert [r["reason"] for r in found if r["event"] == "qdrant_endpoint_refused"] == [kind]
    # (the model server of this environment is not running either: recorded now, the assistant on or not)
    assert [r["reason"] for r in found if r["event"] == "model_endpoint_refused"] == ["connection_failed"]
    printed = output.read_text("utf-8", "replace")
    assert KEY not in printed and KEY not in json.dumps(answers) + json.dumps(records(environment))
