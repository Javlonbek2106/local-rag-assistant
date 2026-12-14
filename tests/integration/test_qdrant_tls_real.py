"""M4.5.1.2 with a REAL Qdrant that speaks https and wants an API key: indexing, retrieval, readiness, a snapshot, its
download and its restore work through the policy while every proxy setting points at a recording proxy, and a wrong
key, an untrusted certificate and plain http are refused. Needs RAG_INTEGRATION=1.

By default the Qdrant is a throw-away container published on loopback only, reached both as this computer and as a
server of the local network (a private test address whose TCP is bent to the container; TLS still checks the address).
To run it against a real server of the local network instead, set

    RAG_TEST_LAN_QDRANT_URL      https://<private address>:<port>
    RAG_TEST_LAN_QDRANT_API_KEY  its API key
    RAG_TEST_LAN_QDRANT_CA       the private authority's PEM file (leave out for a certificate the system trusts)

Only a collection of its own, with a random name, is made there, and removed again."""

import http.client
import os
import secrets
import subprocess
import time
import uuid
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from qdrant_client import models

from rag import answer, backup, config, health, ingest, llm, qdrant_endpoint, store, target
from tests import stack as stack_tools
from tests.qdrant_proxy_support import VARIABLES, recording_proxy, set_proxy

pytestmark = pytest.mark.integration

EXTERNAL = os.getenv("RAG_TEST_LAN_QDRANT_URL", "")
TEXT = "SENTINEL-passage-77d1: every employee has twenty one days of leave"
VECTOR = [0.8125, 0.4375, 0.1875, 0.0625]


@pytest.fixture(scope="module")
def container(tmp_path_factory):
    """A throw-away Qdrant with TLS and an API key, published on loopback only."""
    if EXTERNAL:
        yield None
        return
    if not stack_tools.docker_available():
        pytest.skip("needs Docker")
    pytest.importorskip("cryptography")
    from tests.tls_support import Authority

    folder = tmp_path_factory.mktemp("qdrant-tls")
    authority = Authority()
    certificate, private = authority.server()  # for the test address of the local network and for 127.0.0.1
    (folder / "cert.pem").write_bytes(certificate)
    (folder / "key.pem").write_bytes(private)
    (folder / "ca.pem").write_bytes(authority.pem())
    key, name, port = secrets.token_hex(32), f"ragtest-qdtls-{uuid.uuid4().hex[:8]}", stack_tools.free_port()
    settings = {
        "QDRANT__SERVICE__ENABLE_TLS": "true",
        "QDRANT__TLS__CERT": "/tls/cert.pem",
        "QDRANT__TLS__KEY": "/tls/key.pem",
        "QDRANT__SERVICE__API_KEY": key,
        "QDRANT__TELEMETRY_DISABLED": "true",
    }
    command = ["docker", "run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{port}:6333"]
    for variable, value in settings.items():
        command += ["-e", f"{variable}={value}"]
    command += ["-v", f"{folder}:/tls:ro", stack_tools.Stack.QDRANT_IMAGE]
    started = subprocess.run(command, capture_output=True, text=True)
    assert started.returncode == 0, started.stderr[:300]
    try:
        yield SimpleNamespace(port=port, key=key, ca=str(folder / "ca.pem"))
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


@pytest.fixture(params=["external"] if EXTERNAL else ["this_computer", "local_network"])
def server(request, container, monkeypatch):
    """The settings of one way of reaching the real server; yields (url, key, ca)."""
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", False)
    monkeypatch.setattr(llm, "embed", lambda texts: [VECTOR for _ in texts])  # the models are not what is tested
    if request.param == "external":
        url, key = EXTERNAL, os.getenv("RAG_TEST_LAN_QDRANT_API_KEY", "")
        ca = os.getenv("RAG_TEST_LAN_QDRANT_CA", "")
        parts = urlsplit(url)
        trusted = (f"{parts.hostname}:{parts.port or 6333}",)
        route = None
    else:
        from tests.tls_support import LAN, lan_routes_here

        host = "127.0.0.1" if request.param == "this_computer" else LAN
        url, key, ca = f"https://{host}:{container.port}", container.key, container.ca
        trusted = () if request.param == "this_computer" else (f"{LAN}:{container.port}",)
        route = lan_routes_here(monkeypatch) if request.param == "local_network" else None
    for name, value in (
        ("QDRANT_URL", url),
        ("QDRANT_TRUSTED_ENDPOINTS", trusted),
        ("QDRANT_API_KEY", key),
        ("QDRANT_API_KEY_FILE", ""),
        ("QDRANT_CA_FILE", ca),
        ("COLLECTION", f"rag_policy_test_{uuid.uuid4().hex[:10]}"),
    ):
        monkeypatch.setattr(config, name, value)
    store.get_client.cache_clear()
    if route:
        route.__enter__()
    deadline = time.monotonic() + 90
    while True:
        try:
            store.get_client().get_collections()
            break
        except Exception:  # noqa: BLE001 - the container may still be starting
            if time.monotonic() > deadline:
                raise
            time.sleep(1)
    yield SimpleNamespace(url=url, key=key, ca=ca, kind=request.param)
    if route:
        route.__exit__(None, None, None)
    store.get_client.cache_clear()


@pytest.fixture
def proxy(monkeypatch):
    recorder = recording_proxy()
    set_proxy(monkeypatch, VARIABLES, f"http://127.0.0.1:{recorder.server_address[1]}")
    yield recorder
    recorder.stop()


def test_the_application_works_with_the_real_server_and_the_proxy_sees_nothing(server, proxy, tmp_path):
    collection = config.COLLECTION
    client = store.get_client()
    store.ensure_collection(client, lambda: len(VECTOR))
    try:
        payload = {
            "text": TEXT,
            "source": "doc-1",
            "document_id": "doc-1",
            "version_id": "v1",
            "file_hash": "h",
            "chunks_total": 1,
        }
        ingest._upload(client, [models.PointStruct(id=1, vector=VECTOR, payload=payload)], lambda *_: None)
        (hit,) = answer.search("question", client, 3, ["v1"])
        assert hit.payload["text"] == TEXT
        assert store.count_version(client, "v1") == 1 and store.is_indexed(client, "doc-1", "h")
        assert store.indexed_sources(client) == {"doc-1": 1}
        store.tag_legacy(client, "doc-1", "v1")
        assert health.check_qdrant() == "ok"

        where = target.Target("postgresql://x@127.0.0.1:1/x", server.url, collection, tmp_path)
        maintenance = where.qdrant(timeout=60)
        snapshot = maintenance.create_snapshot(collection, wait=True)
        size, _digest = backup._download_snapshot(server.url, collection, snapshot.name, tmp_path / "snapshot")
        assert size > 0 and backup._qdrant_version(server.url)
        maintenance.delete_snapshot(collection, snapshot.name, wait=True)
        maintenance.delete_collection(collection)
        backup._upload_snapshot(server.url, collection, tmp_path / "snapshot")  # restore
        assert maintenance.count(collection, exact=True).count == 1
        store.delete_version(client, "v1")
        store.delete_source(client, "doc-1")
        assert maintenance.count(collection, exact=True).count == 0
    finally:
        client.delete_collection(collection)
    assert proxy.seen == []


def test_the_server_itself_lets_nobody_read_without_the_key(server):
    """A server that answers without a key is misconfigured, whatever the client does."""
    parts = urlsplit(server.url)
    for headers in ({}, {"api-key": "wrong-key-0123456789abcdef"}):
        connection = http.client.HTTPSConnection(
            parts.hostname,
            parts.port or 6333,
            timeout=20,
            context=qdrant_endpoint.netpolicy.tls_context(server.ca, "CA", ValueError),
        )
        try:
            connection.request("GET", "/collections", headers=headers)
            assert connection.getresponse().status in (401, 403), headers
        finally:
            connection.close()


def refused(kind):
    with pytest.raises(Exception) as raised:  # noqa: B017
        store.get_client().collection_exists(config.COLLECTION)
    assert isinstance(getattr(raised.value, "source", raised.value), kind), raised.value


def test_a_wrong_key_is_refused_by_the_real_server(server, monkeypatch):
    monkeypatch.setattr(config, "QDRANT_API_KEY", "wrong-key-0123456789abcdef")
    refused(qdrant_endpoint.QdrantAuthFailed)


def test_a_certificate_of_an_authority_that_is_not_trusted_is_refused(server, monkeypatch):
    if not server.ca:
        pytest.skip("the certificate of this server is trusted by the system")
    monkeypatch.setattr(config, "QDRANT_CA_FILE", "")
    store.get_client.cache_clear()
    refused(qdrant_endpoint.QdrantTLSFailed)


def test_plain_http_gets_nowhere(server, monkeypatch):
    monkeypatch.setattr(config, "QDRANT_URL", server.url.replace("https://", "http://", 1))
    store.get_client.cache_clear()
    if server.kind == "this_computer":  # allowed by the policy, but this server speaks only https
        with pytest.raises(Exception):  # noqa: B017
            store.get_client().collection_exists(config.COLLECTION)
    else:
        with pytest.raises(qdrant_endpoint.QdrantNotAllowed, match="https"):
            store.get_client()


def test_without_a_key_or_a_listing_the_server_of_the_local_network_is_not_used(server, monkeypatch):
    if server.kind == "this_computer":
        pytest.skip("this computer needs neither")
    for name, value in (("QDRANT_API_KEY", ""), ("QDRANT_TRUSTED_ENDPOINTS", ())):
        with monkeypatch.context() as changed:
            changed.setattr(config, name, value)
            store.get_client.cache_clear()
            with pytest.raises(qdrant_endpoint.QdrantNotAllowed):
                store.get_client()
