"""M4.5.1: in local-only mode what the application sends to its other services does not leave through a proxy
setting, and nothing is downloaded while it runs. With the assistant disabled all of it is as it was.
(docs/local-ai-runtime.md)"""

import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from rag import backup, config, store, target

SECRET_TEXT = [0.125, 0.25]  # stands for a vector: in an upsert the whole text of a passage goes the same way


class _Proxy(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _any(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.command, self.path))
        self.send_response(502)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = do_PUT = do_DELETE = _any


@pytest.fixture
def proxy(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Proxy)
    server.seen = []
    threading.Thread(target=lambda: server.serve_forever(poll_interval=0.02), daemon=True).start()
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{server.server_address[1]}")
    for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def nowhere():
    """The address of a local service that is not there: whatever answers for it is something in between."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return f"http://127.0.0.1:{port}"


@pytest.fixture
def local_only(monkeypatch, nowhere):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)
    monkeypatch.setattr(config, "QDRANT_URL", nowhere)
    store.get_client.cache_clear()
    yield nowhere
    store.get_client.cache_clear()


def attempt(call):
    with pytest.raises(Exception):  # noqa: B017 - nothing listens: the point is who was asked
        call()


def test_the_search_index_is_not_reached_through_a_proxy(local_only, proxy):
    attempt(lambda: store.get_client().query_points("documents", query=SECRET_TEXT, limit=1))
    assert proxy.seen == []


def test_the_client_of_backup_restore_and_reconcile_is_not_either(local_only, proxy, tmp_path):
    where = target.Target("postgresql://x@127.0.0.1:1/x", local_only, "documents", tmp_path)
    attempt(lambda: where.qdrant(timeout=3).query_points("documents", query=SECRET_TEXT, limit=1))
    assert proxy.seen == []


def test_a_snapshot_which_holds_every_text_is_not_moved_through_a_proxy(local_only, proxy, tmp_path):
    assert backup._qdrant_version(local_only) is None
    attempt(lambda: backup._download_snapshot(local_only, "documents", "snapshot", tmp_path / "snapshot"))
    assert proxy.seen == []


def libraries_see(enabled, hub_setting=None):
    """A fresh process as the web server and the worker start: what the model libraries then believe."""
    environment = {k: v for k, v in os.environ.items() if k not in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")}
    environment["RAG_ASSISTANT_ENABLED"] = "1" if enabled else "0"
    if hub_setting is not None:
        environment["HF_HUB_OFFLINE"] = hub_setting
    code = (
        "import os, rag.api, rag.worker, rag.ingest\n"
        "import huggingface_hub.constants as hub\n"
        "print(hub.HF_HUB_OFFLINE, hub.HF_HUB_DISABLE_TELEMETRY, os.environ.get('TRANSFORMERS_OFFLINE'))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=config.ROOT, env=environment, capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.split()


@pytest.mark.parametrize("hub_setting", [None, "0"])
def test_with_the_assistant_no_model_is_downloaded_at_run_time_whatever_the_environment_says(hub_setting):
    pytest.importorskip("huggingface_hub")
    assert libraries_see(True, hub_setting) == ["True", "True", "1"]


@pytest.mark.parametrize("hub_setting", [None, "0"])
def test_without_the_assistant_the_model_libraries_are_offline_all_the_same(hub_setting):
    """M4.5.1.7: Hugging Face is never contacted while the application runs, the assistant enabled or not."""
    pytest.importorskip("huggingface_hub")
    assert libraries_see(False, hub_setting) == ["True", "True", "1"]
