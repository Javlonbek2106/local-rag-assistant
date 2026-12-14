"""M4.5.1.1 with a REAL Qdrant (a throw-away container, published on loopback only) while every proxy setting points at
a recording proxy: indexing, search, the readiness check, a snapshot, its download and its restore all work, and the
proxy receives nothing. Needs RAG_INTEGRATION=1 and Docker."""

import pytest
from qdrant_client import QdrantClient, models

from rag import answer, backup, config, health, ingest, llm, store, target
from tests import stack as stack_tools
from tests.qdrant_proxy_support import VARIABLES, recording_proxy, set_proxy, set_system_proxy

pytestmark = pytest.mark.integration

TEXT = "SENTINEL-passage-4c19: every employee has twenty one days of leave"
VECTOR = [0.8125, 0.4375, 0.1875, 0.0625]


@pytest.fixture(scope="module")
def qdrant():
    if not stack_tools.docker_available():
        pytest.skip("needs Docker")
    running = stack_tools.Stack("proxy").start()  # before any proxy is set: its own readiness probe uses urllib
    yield running.qdrant_url
    running.stop()


@pytest.fixture
def proxy():
    server = recording_proxy()
    yield server
    server.stop()


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", False)
    monkeypatch.setattr(llm, "embed", lambda texts: [VECTOR for _ in texts])  # the models are not what is tested
    store.get_client.cache_clear()
    yield
    store.get_client.cache_clear()


@pytest.mark.parametrize("setting", ["every_variable", "system_proxy"])
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_the_application_works_with_a_real_local_qdrant_and_the_proxy_sees_nothing(
    qdrant, proxy, monkeypatch, tmp_path, host, setting
):
    url = qdrant.replace("127.0.0.1", host)
    address = f"http://127.0.0.1:{proxy.server_address[1]}"
    if setting == "system_proxy":
        set_system_proxy(monkeypatch, address)
    else:
        set_proxy(monkeypatch, VARIABLES, address)
    collection = f"proxy_{host.replace('.', '_')}_{setting}"
    monkeypatch.setattr(config, "QDRANT_URL", url)
    monkeypatch.setattr(config, "COLLECTION", collection)
    client = store.get_client()
    store.ensure_collection(client, lambda: len(VECTOR))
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

    where = target.Target("postgresql://x@127.0.0.1:1/x", url, collection, tmp_path)
    maintenance = where.qdrant(timeout=60)
    snapshot = maintenance.create_snapshot(collection, wait=True)
    size, _digest = backup._download_snapshot(url, collection, snapshot.name, tmp_path / "snapshot")
    assert size > 0 and backup._qdrant_version(url)
    maintenance.delete_snapshot(collection, snapshot.name, wait=True)
    maintenance.delete_collection(collection)
    backup._upload_snapshot(url, collection, tmp_path / "snapshot")  # restore
    assert maintenance.count(collection, exact=True).count == 1
    store.delete_version(client, "v1")
    store.delete_source(client, "doc-1")
    assert maintenance.count(collection, exact=True).count == 0
    maintenance.delete_collection(collection)
    assert proxy.seen == []


def test_control_an_ordinary_client_with_the_same_settings_does_not_get_past_the_proxy(qdrant, proxy, monkeypatch):
    set_proxy(monkeypatch, VARIABLES, f"http://127.0.0.1:{proxy.server_address[1]}")
    with pytest.raises(Exception):  # noqa: B017 - the recording proxy answers 502
        QdrantClient(url=qdrant, check_compatibility=False).collection_exists("anything")
    assert [method for method, _path, _ in proxy.seen] == ["GET"]
