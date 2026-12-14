"""M4.5.1.5 in the real worker: with the assistant DISABLED (and enabled), the text of a document cannot be sent to a
model server the policy does not allow.

The proof is not a replaced function. A listener stands at an address of this very computer that is private and not
listed, where an old deployment would have its Ollama (OLLAMA_HOST=http://<that address>:<port>); the worker is a real
process, or the real worker code with a real database. What the listener counts - connections and bytes - is what
reached the disallowed server. It is first shown to count (one control connection), then it must stay at zero."""

import ipaddress
import json
import socket
import threading

import pytest

from rag import config, ingest, llm
from tests.db.test_worker import make_worker, queue, row  # noqa: F401
from tests.fake_ollama import FakeOllama

pytestmark = pytest.mark.db

DOCUMENT_TEXT = "DOCUMENT-TEXT-SENTINEL-for-the-worker-5e1b"


def private_address():
    """An address of this computer that is private and not loopback; None when it has none."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("10.255.255.255", 9))  # a route is chosen; nothing is sent
            address = probe.getsockname()[0]
        except OSError:
            return None
    found = ipaddress.ip_address(address)
    return address if found.is_private and not found.is_loopback and not found.is_link_local else None


class Listener:
    """Counts what is sent to it, on every address of this computer."""

    def __init__(self):
        self.socket = socket.socket()
        self.socket.bind(("0.0.0.0", 0))
        self.socket.listen(16)
        self.port = self.socket.getsockname()[1]
        self.connections, self.received = 0, bytearray()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                peer, _ = self.socket.accept()
            except OSError:
                return
            self.connections += 1
            peer.settimeout(0.5)
            try:
                while chunk := peer.recv(65536):
                    self.received += chunk
            except OSError:
                pass
            peer.close()

    def reset(self):
        self.connections, self.received = 0, bytearray()

    def stop(self):
        self.socket.close()


@pytest.fixture
def old_ollama():
    """Where an old deployment keeps its Ollama: an address that is private, not listed, and answers (a control)."""
    address = private_address()
    if address is None:
        pytest.skip("this computer has no private address of its own")
    listener = Listener()
    with socket.create_connection((address, listener.port), timeout=3) as control:
        control.sendall(b"control")
    deadline = 50
    while (listener.connections, bytes(listener.received)) != (1, b"control") and deadline:
        threading.Event().wait(0.1)
        deadline -= 1
    assert (listener.connections, bytes(listener.received)) == (1, b"control"), "the listener cannot count"
    listener.reset()
    yield address, listener
    listener.stop()


@pytest.fixture(params=[False, True], ids=["assistant-off", "assistant-on"])
def assistant(request, monkeypatch, old_ollama, tmp_path):
    address, listener = old_ollama
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", request.param)
    monkeypatch.setattr(config, "SECURITY_LOG_DIR", tmp_path / "state" / "security")
    monkeypatch.setattr(config, "OLLAMA_URL", "")
    monkeypatch.setenv("OLLAMA_HOST", f"http://{address}:{listener.port}")
    llm.report_refusals(None)
    yield request.param
    llm.report_refusals(None)


def test_a_queued_document_is_not_embedded_at_a_server_the_policy_does_not_allow(
    assistant, old_ollama, tmp_path, monkeypatch, storage_dir
):  # (storage_dir: the documents are kept beside the temporary files, not in the project folder)
    _address, listener = old_ollama
    queue(tmp_path, "a.txt", DOCUMENT_TEXT.encode())
    monkeypatch.setattr(ingest, "extract_items", lambda *args, **kwargs: [(DOCUMENT_TEXT, [1], "")])
    make_worker().run_once()
    assert row("a.txt")["state"] != "done"
    assert listener.connections == 0 and bytes(listener.received) == b""
    assert DOCUMENT_TEXT not in json.dumps(str(row("a.txt")["error"]))


def test_the_worker_does_not_start_with_a_server_the_policy_does_not_allow(assistant, old_ollama, monkeypatch):
    from rag.worker import Worker

    _address, listener = old_ollama
    reached = []
    monkeypatch.setattr("rag.worker.store.get_client", lambda: reached.append("qdrant"))
    with pytest.raises(ValueError, match="OLLAMA_HOST"):
        Worker(worker_id="w1").setup()
    assert reached == [] and listener.connections == 0  # not even the database or the index was touched


def test_the_same_document_is_embedded_at_an_allowed_server(assistant, tmp_path, monkeypatch):
    """The other side of the proof: what the policy allows works, with the assistant enabled or not."""
    fake = FakeOllama().start()
    try:
        monkeypatch.setenv("OLLAMA_HOST", fake.url)
        assert llm.embed([DOCUMENT_TEXT]) == [[0.1, 0.2, 0.3]]
        assert [path for path, _body in fake.requests] == ["/api/show", "/api/embed"]
    finally:
        fake.stop()
