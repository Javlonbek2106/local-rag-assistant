"""M4.5.1.1: a Qdrant on this computer is never reached through a proxy, whatever the environment, the operating system
or NO_PROXY say, and whether or not the assistant is enabled. Its requests carry the text of the documents. Since
M4.5.1.2 another machine is used only as the policy allows. Everything here stays on this computer.
(docs/local-ai-runtime.md)"""

import logging
import socket
import threading
import time
import urllib.request

import pytest
from qdrant_client import QdrantClient, models

from rag import answer, backup, config, health, ingest, llm, store, target
from tests.qdrant_proxy_support import VARIABLES, fake_qdrant, recording_proxy, set_proxy, set_system_proxy

TEXT = "SENTINEL-document-text-7f31"  # a passage of a document, as it is stored with its vector
VECTOR = [0.8125, 0.4375, 0.1875, 0.0625]  # the vector of a question: what a search sends
HOSTS = ("127.0.0.1", "localhost", "::1")
SETTINGS = {
    **{name: (name,) for name in VARIABLES},
    "every_variable": VARIABLES,
    "every_variable_and_a_NO_PROXY_without_loopback": (*VARIABLES, "NO_PROXY", "no_proxy"),
    "system_proxy_without_variables": None,
}


@pytest.fixture
def proxy():
    server = recording_proxy()
    yield server
    server.stop()


@pytest.fixture(autouse=True)
def fresh_client(monkeypatch):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", False)  # the default; the rule does not depend on the assistant
    monkeypatch.setattr(config, "COLLECTION", "documents_v2")
    store.get_client.cache_clear()
    yield
    store.get_client.cache_clear()


def configure(monkeypatch, setting, proxy):
    url = f"http://127.0.0.1:{proxy.server_address[1]}"
    names = SETTINGS[setting]
    if names is None:
        set_system_proxy(monkeypatch, url)
        return
    set_proxy(monkeypatch, [n for n in names if n.lower() != "no_proxy"], url)
    for name in names:
        if name.lower() == "no_proxy":
            monkeypatch.setenv(name, "example.com,10.0.0.0/8")  # says nothing about loopback


def first_address(host):
    """Where a server must listen for `host`. For localhost the address tried first: on Windows each refused attempt
    takes two seconds."""
    return socket.getaddrinfo(host, 0, type=socket.SOCK_STREAM)[0][4][0] if host == "localhost" else host


def server_on(host):
    try:
        return fake_qdrant(first_address(host))
    except OSError:
        pytest.skip(f"this computer cannot listen on {host}")


def url_of(host, port, scheme="http"):
    return f"{scheme}://[{host}]:{port}" if ":" in host else f"{scheme}://{host}:{port}"


def settle():
    """The client's version check runs in a thread of its own: give it the time to show itself."""
    for thread in threading.enumerate():
        if thread is not threading.current_thread() and "_check_compatibility" in repr(getattr(thread, "_target", "")):
            thread.join(5)
    time.sleep(0.05)


def every_application_path(url, monkeypatch, folder):
    """Every way the application talks to Qdrant, through its own functions."""
    monkeypatch.setattr(config, "QDRANT_URL", url)
    monkeypatch.setattr(llm, "embed", lambda texts: [VECTOR for _ in texts])
    client = store.get_client()
    store.ensure_collection(client, lambda: len(VECTOR))  # start of the web server and of the worker
    point = models.PointStruct(id=1, vector=VECTOR, payload={"text": TEXT, "source": "doc-1"})
    ingest._upload(client, [point], lambda *_: None)  # indexing: upload_points, with an HTTP client of its own
    assert answer.search("question", client, 3, ["v1"]) == []  # a question, and the assistant's document tool
    assert store.count_version(client, "v1") == 0  # indexing checks what it wrote
    store.delete_version(client, "v1")
    store.tag_legacy(client, "doc-1", "v1")
    assert store.is_indexed(client, "doc-1", "hash") is False
    store.delete_source(client, "doc-1")  # deleting a document
    assert store.indexed_sources(client) == {}  # the worker looks for orphans
    assert health.check_qdrant() == "collection_missing"  # /readyz and /api/status
    where = target.Target("postgresql://x@127.0.0.1:1/x", url, "documents_v2", folder)
    maintenance = where.qdrant(timeout=10)  # backup, restore, reconcile
    assert maintenance.count("documents_v2").count == 0
    snapshot = maintenance.create_snapshot("documents_v2", wait=True)
    assert backup._download_snapshot(url, "documents_v2", snapshot.name, folder / "snapshot")[0] == 8
    assert backup._qdrant_version(url) == "1.20.0"
    backup._upload_snapshot(url, "documents_v2", folder / "snapshot")
    maintenance.delete_snapshot("documents_v2", snapshot.name, wait=True)
    settle()


EXPECTED = {
    ("GET", "/collections/documents_v2/exists"),
    ("PUT", "/collections/documents_v2"),
    ("PUT", "/collections/documents_v2/index"),
    ("PUT", "/collections/documents_v2/points"),
    ("POST", "/collections/documents_v2/points/query"),
    ("POST", "/collections/documents_v2/points/count"),
    ("POST", "/collections/documents_v2/points/delete"),
    ("POST", "/collections/documents_v2/points/payload"),
    ("POST", "/collections/documents_v2/points/scroll"),
    ("POST", "/collections/documents_v2/facet"),
    ("POST", "/collections/documents_v2/snapshots"),
    ("GET", "/collections/documents_v2/snapshots/s1"),
    ("GET", "/"),
    ("POST", "/collections/documents_v2/snapshots/upload"),
    ("DELETE", "/collections/documents_v2/snapshots/s1"),
}


@pytest.mark.parametrize("setting", SETTINGS)
@pytest.mark.parametrize("host", HOSTS)
def test_every_path_to_a_local_qdrant_goes_there_directly_and_nothing_reaches_the_proxy(
    monkeypatch, proxy, tmp_path, host, setting
):
    qdrant = server_on(host)
    try:
        configure(monkeypatch, setting, proxy)
        every_application_path(url_of(host, qdrant.server_address[1]), monkeypatch, tmp_path)
    finally:
        qdrant.stop()
    assert proxy.seen == []  # not one request, so no passage, vector or query either
    assert EXPECTED <= set(qdrant.requests())
    upserts = [body for method, path, body in qdrant.seen if method == "PUT" and "/points" in path]
    assert any(TEXT.encode() in body for body in upserts)  # the text did travel: straight to Qdrant


def test_the_client_makes_no_version_request_of_its_own_to_a_local_qdrant(monkeypatch, proxy):
    """qdrant-client's version check ignores trust_env and goes through the proxy by itself."""
    qdrant = server_on("127.0.0.1")
    try:
        configure(monkeypatch, "every_variable", proxy)
        monkeypatch.setattr(config, "QDRANT_URL", url_of("127.0.0.1", qdrant.server_address[1]))
        store.get_client()
        target.Target("x", config.QDRANT_URL, "documents_v2", config.ROOT).qdrant(timeout=3)
        settle()
        assert proxy.seen == [] and qdrant.seen == []
    finally:
        qdrant.stop()


def test_the_version_read_for_a_backup_still_comes_straight_from_qdrant(monkeypatch, proxy):
    qdrant = server_on("127.0.0.1")
    try:
        configure(monkeypatch, "every_variable", proxy)
        assert backup._qdrant_version(url_of("127.0.0.1", qdrant.server_address[1])) == "1.20.0"
    finally:
        qdrant.stop()
    assert proxy.seen == [] and qdrant.requests() == [("GET", "/")]


@pytest.mark.parametrize("setting", ["HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "every_variable"])
@pytest.mark.parametrize("host", HOSTS)
def test_a_local_https_qdrant_is_connected_to_directly(monkeypatch, proxy, host, setting):
    """No TLS server is needed to see where the connection goes: the destination only counts who knocks."""
    try:
        address = first_address(host)
        listener = socket.create_server((address, 0), family=socket.AF_INET6 if ":" in address else socket.AF_INET)
    except OSError:
        pytest.skip(f"this computer cannot listen on {host}")
    knocks = []

    def serve():
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            knocks.append(connection.recv(1))
            connection.close()

    threading.Thread(target=serve, daemon=True).start()
    try:
        configure(monkeypatch, setting, proxy)
        url = url_of(host, listener.getsockname()[1], "https")
        monkeypatch.setattr(config, "QDRANT_URL", url)
        for call in (
            lambda: store.get_client().query_points("documents_v2", query=VECTOR, limit=1),
            lambda: target.Target("x", url, "documents_v2", config.ROOT).qdrant(timeout=3).count("documents_v2"),
            lambda: backup._download_snapshot(url, "documents_v2", "s1", config.ROOT / "never-written"),
        ):
            with pytest.raises(Exception):  # noqa: B017 - the listener does not speak TLS
                call()
        settle()
    finally:
        listener.close()
    assert proxy.seen == [] and len(knocks) >= 3 and set(knocks) == {b"\x16"}  # TLS handshakes, no CONNECT


# ---------- the control: these settings DO send an ordinary client to the proxy ----------


@pytest.mark.parametrize("setting", [s for s in SETTINGS if "https" not in s.lower()])
def test_control_without_the_rule_the_same_setting_sends_the_text_to_the_proxy(monkeypatch, proxy, setting):
    qdrant = server_on("127.0.0.1")
    try:
        configure(monkeypatch, setting, proxy)
        client = QdrantClient(url=url_of("127.0.0.1", qdrant.server_address[1]))
        point = models.PointStruct(id=1, vector=VECTOR, payload={"text": TEXT})
        with pytest.raises(Exception):  # noqa: B017 - the proxy answers 502
            client.upsert("documents_v2", [point])
        settle()
    finally:
        qdrant.stop()
    assert qdrant.seen == []
    assert any(TEXT.encode() in whole for _method, _path, whole in proxy.seen)
    assert "GET" in {method for method, _path, _ in proxy.seen}  # its version check as well


@pytest.mark.parametrize("setting", ["HTTPS_PROXY", "https_proxy"])
def test_control_an_https_proxy_setting_does_reach_an_ordinary_https_client(monkeypatch, proxy, setting):
    configure(monkeypatch, setting, proxy)
    client = QdrantClient(url="https://127.0.0.1:9", check_compatibility=False)
    with pytest.raises(Exception):  # noqa: B017
        client.count("documents_v2")
    assert [method for method, _path, _ in proxy.seen] == ["CONNECT"]


def test_control_urllib_alone_would_use_the_proxy_for_loopback(monkeypatch, proxy):
    configure(monkeypatch, "HTTP_PROXY", proxy)
    with pytest.raises(Exception):  # noqa: B017
        urllib.request.urlopen("http://127.0.0.1:9/collections/documents_v2/snapshots/s1", timeout=3)
    assert proxy.seen


# ---------- another machine ----------
# Which addresses are accepted at all is the policy's business since M4.5.1.2 (tests/unit/test_qdrant_policy.py).


@pytest.mark.parametrize("assistant", [False, True])
def test_a_qdrant_on_another_machine_that_is_not_listed_is_sent_nothing_not_even_through_the_proxy(
    monkeypatch, proxy, assistant
):
    configure(monkeypatch, "every_variable", proxy)
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", assistant)
    monkeypatch.setattr(config, "QDRANT_URL", "http://qdrant.example.test:6333")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("a name was looked up"))
    with pytest.raises(ValueError):
        store.get_client()
    with pytest.raises(ValueError):
        target.Target("x", config.QDRANT_URL, "documents_v2", config.ROOT).qdrant(timeout=3)
    settle()
    assert proxy.seen == []


# ---------- the records ----------


def test_neither_the_text_nor_the_vector_is_logged(monkeypatch, proxy, tmp_path, caplog):
    qdrant = server_on("127.0.0.1")
    try:
        configure(monkeypatch, "every_variable", proxy)
        caplog.set_level(logging.DEBUG)
        every_application_path(url_of("127.0.0.1", qdrant.server_address[1]), monkeypatch, tmp_path)
    finally:
        qdrant.stop()
    assert caplog.records and TEXT not in caplog.text and str(VECTOR[0]) not in caplog.text
