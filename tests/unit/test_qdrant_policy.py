"""M4.5.1.2: one policy decides which Qdrant this application talks to, and every request it makes to Qdrant goes
through it. This computer (loopback) over http or https; the organisation's server on the local network only when its
exact private address and port are listed, only over verified https and only with an API key; nothing else, whether the
assistant is enabled or not. The TLS here is real (a private authority made for the run); only the TCP route to the
private test address is bent to this computer. (docs/local-ai-runtime.md)"""

import ast
import json
import logging
import socket
import ssl
import traceback

import pytest

pytest.importorskip("cryptography")

from qdrant_client import models  # noqa: E402

from rag import answer, backup, config, health, ingest, llm, qdrant_endpoint, store, target  # noqa: E402
from rag.qdrant_endpoint import QdrantAuthFailed, QdrantNotAllowed, QdrantTLSFailed  # noqa: E402
from tests.qdrant_proxy_support import VARIABLES, fake_qdrant, recording_proxy, set_proxy  # noqa: E402
from tests.tls_support import LAN, Authority, lan_routes_here  # noqa: E402

KEY = "qk-SENTINEL-51f0a9c2e7d84b36"
OTHER_KEY = "qk-wrong-0000000000000000000"
TEXT = "SENTINEL-passage-8a2e"
VECTOR = [0.8125, 0.4375, 0.1875, 0.0625]
COLLECTION = "documents_v2"


@pytest.fixture(scope="module")
def authority():
    return Authority()


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    for name, value in (
        ("ASSISTANT_ENABLED", False),  # the default: the policy does not depend on the assistant
        ("COLLECTION", COLLECTION),
        ("QDRANT_TRUSTED_ENDPOINTS", ()),
        ("QDRANT_API_KEY", ""),
        ("QDRANT_API_KEY_FILE", ""),
        ("QDRANT_CA_FILE", ""),
    ):
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(llm, "embed", lambda texts: [VECTOR for _ in texts])
    store.get_client.cache_clear()
    yield monkeypatch
    store.get_client.cache_clear()


@pytest.fixture
def servers(tmp_path):
    made = []

    def start(host="127.0.0.1", **options):
        folder = tmp_path / f"server{len(made)}"
        folder.mkdir()
        server = fake_qdrant(host, folder=folder, **options)
        made.append(server)
        return server

    yield start
    for server in made:
        server.stop()


@pytest.fixture
def lan(settings, authority, servers, tmp_path):
    """The organisation's Qdrant on the local network: listed, https with the private CA, API key.
    Yields (server, url, the TCP destinations the client asked for)."""
    ca = tmp_path / "ca.pem"
    ca.write_bytes(authority.pem())
    server = servers(tls=authority.server(), api_key=KEY)
    port = server.server_address[1]
    url = f"https://{LAN}:{port}"
    settings.setattr(config, "QDRANT_URL", url)
    settings.setattr(config, "QDRANT_TRUSTED_ENDPOINTS", (f"{LAN}:{port}",))
    settings.setattr(config, "QDRANT_API_KEY", KEY)
    settings.setattr(config, "QDRANT_CA_FILE", str(ca))
    with lan_routes_here(settings) as asked:
        yield server, url, asked


# ---------- every way the application talks to Qdrant ----------


def point():
    return models.PointStruct(id=1, vector=VECTOR, payload={"text": TEXT, "source": "doc-1"})


def operations(url, folder):
    """name -> a call of the application that talks to Qdrant at `url`."""
    folder.mkdir(exist_ok=True)
    (folder / "to-upload").write_bytes(b"SNAPSHOT" + TEXT.encode())

    def maintenance():
        return target.Target("postgresql://x@127.0.0.1:1/x", url, COLLECTION, folder).qdrant(timeout=5)

    return {
        "client": lambda: store.get_client().collection_exists(COLLECTION),
        "retrieval": lambda: answer.search("question", store.get_client(), 3, ["v1"]),
        "upload_points": lambda: ingest._upload(store.get_client(), [point()], lambda *_: None),
        "maintenance_client": lambda: maintenance().count(COLLECTION),
        "snapshot_create": lambda: maintenance().create_snapshot(COLLECTION, wait=True),
        "snapshot_download": lambda: backup._download_snapshot(url, COLLECTION, "s1", folder / "downloaded"),
        "snapshot_upload": lambda: backup._upload_snapshot(url, COLLECTION, folder / "to-upload"),
    }


def refusal(call):
    """The refusal of the policy behind whatever `call` raised (qdrant-client wraps what its transport raises)."""
    with pytest.raises(Exception) as raised:  # noqa: B017
        call()
    return getattr(raised.value, "source", raised.value), raised.value


# ---------- which addresses ----------


def no_resolver(*args, **kwargs):
    pytest.fail(f"a name was looked up: {args}")


def resolves_to(*addresses):
    def resolver(host, port, *args, **kwargs):
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, 1, 6, "", (a, port)) for a in addresses]

    return resolver


@pytest.mark.parametrize(
    "url,address,port,scheme",
    [
        ("http://127.0.0.1:6333", "127.0.0.1", 6333, "http"),
        ("127.0.0.1:6333", "127.0.0.1", 6333, "http"),
        ("http://127.0.0.1", "127.0.0.1", 6333, "http"),
        ("https://127.5.6.7", "127.5.6.7", 6333, "https"),
        ("http://[::1]:7000", "::1", 7000, "http"),
        ("http://[::ffff:127.0.0.1]:6333", "127.0.0.1", 6333, "http"),
        ("http://127.0.0.1:6333/qdrant", "127.0.0.1", 6333, "http"),
    ],
)
def test_this_computer_is_accepted_without_any_listing(url, address, port, scheme):
    found = qdrant_endpoint.check(url, (), resolver=no_resolver)
    assert (found.addresses, found.port, found.scheme, found.kind) == ((address,), port, scheme, "loopback")


@pytest.mark.parametrize("url", ["http://localhost:6333", "localhost:6333", "http://LocalHost.:6333"])
def test_localhost_is_accepted_when_everything_it_resolves_to_is_loopback_and_is_pinned(url):
    found = qdrant_endpoint.check(url, (), resolver=resolves_to("::1", "127.0.0.1"))
    assert (found.addresses, found.kind, found.host) == (("127.0.0.1", "::1"), "loopback", "localhost")


@pytest.mark.parametrize("answers", [("10.0.0.5",), ("127.0.0.1", "93.184.216.34"), ("0.0.0.0",), ()])
def test_localhost_that_resolves_anywhere_else_is_refused(answers):
    with pytest.raises(QdrantNotAllowed, match="localhost"):
        qdrant_endpoint.check("http://localhost:6333", (), resolver=resolves_to(*answers))


@pytest.mark.parametrize(
    "url",
    ["http://0.0.0.0:6333", "0.0.0.0:6333", "http://[::]:6333", "https://0.0.0.0", "http://[::ffff:0.0.0.0]:6333"],
)
def test_a_bind_address_is_not_a_destination(url):
    with pytest.raises(QdrantNotAllowed, match="bind address.*127.0.0.1"):
        qdrant_endpoint.check(url, (), resolver=no_resolver)


@pytest.mark.parametrize(
    "url",
    [
        "http://93.184.216.34:6333",
        "https://93.184.216.34",
        "https://8.8.8.8:6333",
        "https://[2001:4860:4860::8888]:6333",
        "https://169.254.169.254:80",
        "https://100.64.0.5:6333",
        "https://10.20.30.41:6333",  # private, not listed
        f"https://{LAN}:6334",  # listed address, other port
        "https://qdrant:6333",
        "http://qdrant.corp.example:6333",
        "https://abc.eu-central.aws.cloud.qdrant.io:6333",
        "https://host.docker.internal:6333",
        "http://127.0.0.1.evil.example:6333",
        "http://localhost.evil.example:6333",
        "http://127.1:6333",  # other spellings of an address are not accepted
        "http://2130706433",
        "http://0x7f.0.0.1",
    ],
)
def test_everything_else_is_refused_and_no_name_is_looked_up(url):
    with pytest.raises(QdrantNotAllowed):
        qdrant_endpoint.check(url, (f"{LAN}:6333",), resolver=no_resolver)


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "ftp://127.0.0.1",
        "grpc://127.0.0.1:6334",
        "http://",
        "http://127.0.0.1:0",
        "http://127.0.0.1:70000",
        "http://127.0.0.1:",
        "http://user:secret-password@127.0.0.1:6333",
        "http://127.0.0.1@93.184.216.34:6333",
        "http://127.0.0.1:6333?x=1",
        "http://127.0.0.1:6333#x",
        "http://127.0.0.1:6333/a b",
        "http://127.0.0.1\\@evil.example",
        "http://127.0.0.1%2e:6333",
        "http://[nonsense",
    ],
)
def test_an_address_that_is_not_a_plain_one_is_refused_without_showing_a_password(url):
    with pytest.raises(QdrantNotAllowed) as refused:
        qdrant_endpoint.check(url, (), resolver=no_resolver)
    assert "secret-password" not in str(refused.value)


def test_the_listed_address_of_the_local_network_is_accepted_only_over_https():
    found = qdrant_endpoint.check(f"https://{LAN}:6333", (f"{LAN}:6333",), resolver=no_resolver)
    assert (found.addresses, found.port, found.kind) == ((LAN,), 6333, "trusted")
    assert qdrant_endpoint.check("https://[fd00::5]:6333", ("[fd00::5]:6333",), no_resolver).kind == "trusted"
    for plain in (f"http://{LAN}:6333", f"{LAN}:6333"):
        with pytest.raises(QdrantNotAllowed, match="https"):
            qdrant_endpoint.check(plain, (f"{LAN}:6333",), resolver=no_resolver)


@pytest.mark.parametrize(
    "entry", ["93.184.216.34:6333", "10.0.0.0/8:6333", "10.0.0.5", "qdrant:6333", "*", "127.0.0.1:6333", "[::]:6333"]
)
def test_the_list_takes_only_exact_private_addresses_with_a_port_never_a_public_one(entry):
    with pytest.raises(ValueError, match="RAG_QDRANT_TRUSTED_ENDPOINTS"):
        qdrant_endpoint.check("http://127.0.0.1:6333", (entry,), resolver=no_resolver)


REFUSED = {
    "public": "http://93.184.216.34:6333",
    "public_https": "https://93.184.216.34:6333",
    "unlisted_private": "https://10.20.30.41:6333",
    "name": "http://qdrant.corp.example:6333",
    "cloud": "https://abc.cloud.qdrant.io:6333",
    "bind": "http://0.0.0.0:6333",
    "listed_but_http": f"http://{LAN}:6333",
}


@pytest.mark.parametrize("assistant", [False, True])
@pytest.mark.parametrize("kind", REFUSED)
def test_a_refused_address_is_never_resolved_or_connected_to_by_any_path(
    settings, tmp_path, monkeypatch, kind, assistant
):
    url = REFUSED[kind]
    settings.setattr(config, "ASSISTANT_ENABLED", assistant)
    settings.setattr(config, "QDRANT_URL", url)
    settings.setattr(config, "QDRANT_TRUSTED_ENDPOINTS", (f"{LAN}:6333",))
    settings.setattr(config, "QDRANT_API_KEY", KEY)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail(f"connected: {a}"))
    monkeypatch.setattr(socket, "getaddrinfo", no_resolver)
    for name, call in operations(url, tmp_path / "work").items():
        why, _ = refusal(call)
        assert isinstance(why, QdrantNotAllowed), (name, why)
    assert backup._qdrant_version(url) is None
    assert health.check_qdrant() == "unreachable"


@pytest.mark.parametrize("url", ["http://93.184.216.34:6333", "http://0.0.0.0:6333", f"http://{LAN}:6333"])
def test_a_restore_into_a_qdrant_it_may_not_use_stops_before_it_changes_anything(settings, tmp_path, monkeypatch, url):
    """The order is: the backup is checked, Qdrant is asked, and only then PostgreSQL and the files are touched."""
    touched = []

    class Postgres:
        def restore(self, *args):
            touched.append("postgres")

    monkeypatch.setattr(backup, "verify", lambda *a, **k: [])
    monkeypatch.setattr(backup, "read_manifest", lambda folder: {"qdrant": {}, "postgres": {}, "storage": {}})
    monkeypatch.setattr(backup, "_qdrant_version", lambda url: touched.append("version") or None)
    where = target.Target("postgresql://x@127.0.0.1:1/x", url, COLLECTION, tmp_path / "new-storage")
    with pytest.raises(QdrantNotAllowed):
        backup.restore(tmp_path, where, Postgres(), run_reconcile=False)
    assert touched == [] and not (tmp_path / "new-storage").exists()


def test_the_application_does_not_start_with_a_qdrant_it_may_not_use(settings):
    from rag.api import create_app

    for url in ("http://93.184.216.34:6333", "http://0.0.0.0:6333", f"http://{LAN}:6333"):
        settings.setattr(config, "QDRANT_URL", url)
        with pytest.raises(ValueError, match="RAG_QDRANT_URL"):
            create_app(object())
    settings.setattr(config, "QDRANT_URL", f"https://{LAN}:6333")
    settings.setattr(config, "QDRANT_TRUSTED_ENDPOINTS", (f"{LAN}:6333",))
    with pytest.raises(ValueError, match="RAG_QDRANT_API_KEY"):  # listed, but without a credential
        create_app(object())
    settings.setattr(config, "QDRANT_URL", "http://127.0.0.1:6333")
    create_app(object())


# ---------- the working path of the local network ----------


def run_all(url, folder):
    results = {}
    for name, call in operations(url, folder).items():
        results[name] = call()
    results["version"] = backup._qdrant_version(url)
    results["readiness"] = health.check_qdrant()
    return results


@pytest.mark.parametrize("assistant", [False, True])
def test_every_path_works_with_the_listed_server_over_verified_https_with_the_key(lan, settings, tmp_path, assistant):
    server, url, asked = lan
    settings.setattr(config, "ASSISTANT_ENABLED", assistant)
    results = run_all(url, tmp_path / "work")
    assert results["version"] == "1.20.0" and results["readiness"] == "collection_missing"
    assert (tmp_path / "work" / "downloaded").read_bytes() == b"SNAPSHOT"
    assert server.keys and set(server.keys) == {KEY}  # every single request carried it
    assert set(asked) - {("127.0.0.1", server.server_address[1])} == {(LAN, server.server_address[1])}
    sent = b"".join(body for _method, _path, body in server.seen)
    assert TEXT.encode() in sent  # the passage (indexing) and the snapshot did travel, to the listed server only


def test_the_snapshot_upload_keeps_the_path_prefix_of_the_address(lan, tmp_path):
    server, url, _asked = lan
    config_url = url + "/qdrant"
    backup._upload_snapshot(config_url, COLLECTION, _file(tmp_path))
    assert server.requests() == [("POST", f"/qdrant/collections/{COLLECTION}/snapshots/upload")]


def _file(folder):
    path = folder / "snapshot-file"
    path.write_bytes(b"SNAPSHOT")
    return path


@pytest.mark.parametrize("setting", [*VARIABLES, "all"])
def test_a_proxy_setting_never_takes_the_local_network_traffic(lan, settings, tmp_path, monkeypatch, setting):
    server, url, asked = lan
    proxy = recording_proxy()
    try:
        names = VARIABLES if setting == "all" else (setting,)
        set_proxy(monkeypatch, names, f"http://127.0.0.1:{proxy.server_address[1]}")
        monkeypatch.setenv("NO_PROXY", "example.com")
        run_all(url, tmp_path / "work")
    finally:
        proxy.stop()
    assert proxy.seen == [] and server.seen


# ---------- the certificate ----------


def bad_certificates(authority):
    return {
        "expired": authority.server(first_day=-10, last_day=-1),
        "not_yet_valid": authority.server(first_day=1, last_day=5),
        "self_signed": authority.server(self_signed=True),
        "untrusted_authority": Authority("somebody else").server(),
        "another_address": authority.server(addresses=("10.20.30.99",)),
        "name_only": authority.server(addresses=(), names=("qdrant.corp.example",)),
    }


@pytest.mark.parametrize(
    "kind", ["expired", "not_yet_valid", "self_signed", "untrusted_authority", "another_address", "name_only"]
)
def test_a_certificate_that_does_not_verify_stops_every_path_before_anything_is_sent(
    lan, settings, authority, servers, tmp_path, kind
):
    bad = servers(tls=bad_certificates(authority)[kind], api_key=KEY)
    port = bad.server_address[1]
    url = f"https://{LAN}:{port}"
    settings.setattr(config, "QDRANT_URL", url)
    settings.setattr(config, "QDRANT_TRUSTED_ENDPOINTS", (f"{LAN}:{port}",))
    for name, call in operations(url, tmp_path / "work").items():
        why, _ = refusal(call)
        assert isinstance(why, QdrantTLSFailed), (name, why)
    assert backup._qdrant_version(url) is None and health.check_qdrant() == "unreachable"
    assert bad.seen == []  # neither the key nor a passage reached the server


def test_without_the_configured_authority_the_private_certificate_is_not_trusted(lan, settings):
    server, _url, _asked = lan
    settings.setattr(config, "QDRANT_CA_FILE", "")
    why, _ = refusal(lambda: store.get_client().collection_exists(COLLECTION))
    assert isinstance(why, QdrantTLSFailed) and server.seen == []


@pytest.mark.parametrize("content", [None, "not a certificate", ""])
def test_an_authority_file_that_cannot_be_used_is_refused_and_never_replaced_by_another(
    lan, settings, tmp_path, content
):
    server, _url, asked = lan
    path = tmp_path / "broken-ca-file-name.pem"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    settings.setattr(config, "QDRANT_CA_FILE", str(path))
    why, _ = refusal(lambda: store.get_client().collection_exists(COLLECTION))
    assert isinstance(why, QdrantNotAllowed) and "RAG_QDRANT_CA_FILE" in str(why)
    assert "broken-ca-file-name" not in str(why) and asked == [] and server.seen == []


def test_a_replaced_authority_file_is_used_from_the_next_request_on(lan, settings, authority, tmp_path):
    server, _url, _asked = lan
    client = store.get_client()
    assert client.collection_exists(COLLECTION) is False
    ca = tmp_path / "ca.pem"
    ca.write_bytes(Authority("somebody else").pem())
    import os

    os.utime(ca, ns=(10**18, 10**18))
    why, _ = refusal(lambda: client.collection_exists(COLLECTION))
    assert isinstance(why, QdrantTLSFailed)


# ---------- the credential ----------


def test_without_a_key_the_local_network_server_is_not_connected_to(lan, settings, tmp_path):
    server, url, asked = lan
    settings.setattr(config, "QDRANT_API_KEY", "")
    for name, call in operations(url, tmp_path / "work").items():
        why, _ = refusal(call)
        assert isinstance(why, QdrantNotAllowed) and "RAG_QDRANT_API_KEY" in str(why), name
    assert asked == [] and server.seen == []


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize(
    "operation",
    ["client", "upload_points", "maintenance_client", "snapshot_download", "snapshot_upload", "retrieval"],
)
def test_a_refused_key_ends_the_request_at_once_after_exactly_one_try(lan, settings, tmp_path, status, operation):
    server, url, _asked = lan
    server.refusal = status
    settings.setattr(config, "QDRANT_API_KEY", OTHER_KEY)
    why, raised = refusal(operations(url, tmp_path / "work")[operation])
    assert isinstance(why, QdrantAuthFailed) and str(status) in str(why)
    assert len(server.seen) == 1  # not retried: a passage is not sent again to a server that refused the key
    shown = str(raised) + "".join(traceback.format_exception(raised))
    assert OTHER_KEY not in shown and KEY not in shown


@pytest.mark.parametrize(
    "key",
    [
        "short",
        "with a space 0123456789abcdef",
        "line\nbreak-0123456789abcdef",
        "tab\t0123456789abcdef",
        "x" * 5000,
        "ünïcode-0123456789abcdef",
    ],
)
def test_a_value_that_cannot_be_a_key_is_refused_without_being_shown(lan, settings, key):
    server, _url, asked = lan
    settings.setattr(config, "QDRANT_API_KEY", key)
    why, raised = refusal(lambda: store.get_client().collection_exists(COLLECTION))
    assert isinstance(why, QdrantNotAllowed) and asked == []
    assert key not in "".join(traceback.format_exception(raised))


def private_file(folder, text):
    from rag.auth import secretfiles

    directory = folder / "secrets"
    secretfiles.write_secret("qdrant.key", text, directory)
    return directory / "qdrant.key"


def test_the_key_can_come_from_a_private_file_and_a_new_one_is_used_at_the_next_request(lan, settings, tmp_path):
    server, _url, _asked = lan
    path = private_file(tmp_path, KEY + "\n")
    settings.setattr(config, "QDRANT_API_KEY", "")
    settings.setattr(config, "QDRANT_API_KEY_FILE", str(path))
    client = store.get_client()
    assert client.collection_exists(COLLECTION) is False
    private_file(tmp_path, OTHER_KEY)  # rotated: the server still wants the old one
    why, _ = refusal(lambda: client.collection_exists(COLLECTION))
    assert isinstance(why, QdrantAuthFailed) and server.keys[-1] == OTHER_KEY


def test_two_keys_a_missing_file_or_a_file_others_can_read_are_refused(lan, settings, tmp_path):
    import os
    import subprocess

    server, _url, asked = lan
    settings.setattr(config, "QDRANT_API_KEY_FILE", str(private_file(tmp_path, KEY)))  # and the variable is set too
    why, _ = refusal(lambda: store.get_client().collection_exists(COLLECTION))
    assert "only one" in str(why)
    settings.setattr(config, "QDRANT_API_KEY", "")
    settings.setattr(config, "QDRANT_API_KEY_FILE", str(tmp_path / "secrets" / "nothing"))
    why, _ = refusal(lambda: store.get_client().collection_exists(COLLECTION))
    assert "missing" in str(why)
    loose = tmp_path / "loose.key"
    loose.write_text(KEY, encoding="utf-8")
    if os.name == "nt":  # give "Everyone" the right to read it
        subprocess.run(["icacls", str(loose), "/grant", "*S-1-1-0:R"], check=True, capture_output=True)
    else:
        loose.chmod(0o644)
    settings.setattr(config, "QDRANT_API_KEY_FILE", str(loose))
    why, _ = refusal(lambda: store.get_client().collection_exists(COLLECTION))
    assert "RAG_QDRANT_API_KEY_FILE" in str(why) and asked == [] and server.seen == []


def test_the_key_is_never_sent_over_plain_http(settings, servers, tmp_path):
    server = servers()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    settings.setattr(config, "QDRANT_URL", url)
    settings.setattr(config, "QDRANT_API_KEY", KEY)
    run_all(url, tmp_path / "work")
    assert server.keys and set(server.keys) == {None}


def test_a_key_a_caller_puts_into_a_request_is_dropped_only_the_configured_one_is_sent(lan, servers):
    server, url, _asked = lan
    plain = servers()
    mine = {"api-key": "a-callers-own-key-0123456789", "authorization": "Bearer a-callers-own-token-012345"}
    with qdrant_endpoint.http_client(f"http://127.0.0.1:{plain.server_address[1]}", timeout=5) as client:
        client.get(f"http://127.0.0.1:{plain.server_address[1]}/", headers=mine)
    with qdrant_endpoint.http_client(url, timeout=5) as client:
        client.get(url + "/", headers=mine)
    assert plain.keys == [None] and server.keys == [KEY]


def test_loopback_over_https_is_verified_and_sends_the_key_only_there(settings, authority, servers, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_bytes(authority.pem())
    server = servers(tls=authority.server(), api_key=KEY)
    url = f"https://127.0.0.1:{server.server_address[1]}"
    settings.setattr(config, "QDRANT_URL", url)
    settings.setattr(config, "QDRANT_CA_FILE", str(ca))
    settings.setattr(config, "QDRANT_API_KEY", KEY)
    assert run_all(url, tmp_path / "work")["version"] == "1.20.0" and set(server.keys) == {KEY}
    settings.setattr(config, "QDRANT_CA_FILE", "")  # the private authority is not trusted by itself
    why, _ = refusal(lambda: store.get_client().collection_exists(COLLECTION))
    assert isinstance(why, QdrantTLSFailed)


@pytest.mark.parametrize("failure", ["wrong_key", "server_error", "redirect", "bad_certificate"])
def test_no_failure_carries_the_key_into_an_error_a_traceback_or_a_log(lan, settings, tmp_path, caplog, failure):
    server, url, _asked = lan
    caplog.set_level(logging.DEBUG)
    if failure == "wrong_key":
        server.api_key = OTHER_KEY
    elif failure == "server_error":
        server.error_status = 500
    elif failure == "redirect":
        server.redirect_to = f"http://93.184.216.34/?key={KEY}"
    else:
        wrong = tmp_path / "other-ca.pem"
        wrong.write_bytes(Authority("somebody else").pem())
        settings.setattr(config, "QDRANT_CA_FILE", str(wrong))
    shown = []
    for call in operations(url, tmp_path / "work").values():
        _why, raised = refusal(call)
        shown.append(str(raised) + "".join(traceback.format_exception(raised)))
    assert health.check_qdrant() == "unreachable"
    # httpcore's own DEBUG trace writes every response header as it came: a server that already has the key can put it
    # into one and so into a DEBUG log (docs/local-ai-runtime.md). Every other record must be free of it.
    logged = "".join(r.getMessage() + (r.exc_text or "") for r in caplog.records if not r.name.startswith("httpcore"))
    assert logged and KEY not in "".join(shown) and KEY not in logged


# ---------- nowhere else ----------


@pytest.mark.parametrize("target_url", ["http://93.184.216.34:6333", "http://127.0.0.1:{port}", "https://10.20.30.41"])
def test_a_redirect_is_never_followed_by_any_path(lan, servers, tmp_path, target_url):
    server, url, asked = lan
    elsewhere = servers()
    server.redirect_to = target_url.format(port=elsewhere.server_address[1])
    for name, call in operations(url, tmp_path / "work").items():
        why, _ = refusal(call)
        assert isinstance(why, QdrantNotAllowed) and "redirect" in str(why), (name, why)
    assert backup._qdrant_version(url) is None
    assert elsewhere.seen == []
    assert set(asked) - {("127.0.0.1", server.server_address[1])} == {(LAN, server.server_address[1])}


def test_a_failed_tls_is_not_retried_over_plain_http(settings, servers, authority, tmp_path):
    """An https address of the local network behind which only plain http answers: nothing is sent in clear."""
    plain = servers()
    port = plain.server_address[1]
    ca = tmp_path / "ca.pem"
    ca.write_bytes(authority.pem())
    settings.setattr(config, "QDRANT_URL", f"https://{LAN}:{port}")
    settings.setattr(config, "QDRANT_TRUSTED_ENDPOINTS", (f"{LAN}:{port}",))
    settings.setattr(config, "QDRANT_API_KEY", KEY)
    settings.setattr(config, "QDRANT_CA_FILE", str(ca))
    with lan_routes_here(settings):
        why, _ = refusal(lambda: store.get_client().collection_exists(COLLECTION))
    assert isinstance(why, QdrantTLSFailed) and plain.seen == []


def test_when_the_server_is_not_there_no_other_address_or_protocol_is_tried(lan):
    server, url, asked = lan
    server.stop()
    asked.clear()
    refusal(lambda: store.get_client().collection_exists(COLLECTION))
    assert set(asked) == {(LAN, server.server_address[1])}


def test_a_client_cannot_be_used_for_another_address_than_the_one_it_was_made_for(lan, servers, tmp_path):
    server, url, _asked = lan
    other = servers()
    with qdrant_endpoint.http_client(url, timeout=5) as client:
        for elsewhere in (
            f"http://127.0.0.1:{other.server_address[1]}/",
            "http://93.184.216.34/",
            f"https://{LAN}:1/",
            url.replace("https://", "http://") + "/",
        ):
            with pytest.raises(QdrantNotAllowed, match="another address"):
                client.get(elsewhere)
    assert other.seen == [] and server.seen == []


def test_taking_the_server_off_the_list_stops_a_client_that_already_exists(lan, settings):
    server, _url, _asked = lan
    client = store.get_client()
    assert client.collection_exists(COLLECTION) is False
    count = len(server.seen)
    settings.setattr(config, "QDRANT_TRUSTED_ENDPOINTS", ())
    why, _ = refusal(lambda: client.collection_exists(COLLECTION))
    assert isinstance(why, QdrantNotAllowed) and len(server.seen) == count


def test_localhost_is_judged_again_at_every_request_and_connected_to_by_its_address(settings, servers, monkeypatch):
    """DNS rebinding: a name that starts answering with another machine is refused, and the connection goes to the
    address that was judged, never to the name."""
    server = servers()
    port = server.server_address[1]
    settings.setattr(config, "QDRANT_URL", f"http://localhost:{port}")
    answers, connected, real_lookup, real_connect = ["127.0.0.1"], [], socket.getaddrinfo, socket.create_connection

    def lookup(host, *args, **kwargs):
        if host == "localhost":
            return resolves_to(*answers)(host, args[0] if args else 0)
        return real_lookup(host, *args, **kwargs)

    def connect(address, *args, **kwargs):
        connected.append(address[0])
        return real_connect(address, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", connect)
    client = store.get_client()
    assert client.collection_exists(COLLECTION) is False
    assert connected and set(connected) == {"127.0.0.1"}
    answers[:] = ["93.184.216.34"]
    connected.clear()
    why, _ = refusal(lambda: client.collection_exists(COLLECTION))
    assert isinstance(why, QdrantNotAllowed) and connected == []


def test_the_address_of_localhost_that_answered_is_tried_first_next_time(settings, servers, monkeypatch):
    """On Windows a refused attempt takes two seconds, and no connection is kept to this computer: without this, a
    Qdrant that listens on only one of localhost's addresses would cost that at every single request."""
    try:
        server = servers("::1")
    except OSError:
        pytest.skip("this computer cannot listen on ::1")
    settings.setattr(config, "QDRANT_URL", f"http://localhost:{server.server_address[1]}")
    attempts, real_lookup, real_connect = [], socket.getaddrinfo, socket.create_connection

    def lookup(host, *args, **kwargs):
        if host == "localhost":
            return resolves_to("127.0.0.1", "::1")(host, args[0] if args else 0)
        return real_lookup(host, *args, **kwargs)

    def connect(address, *args, **kwargs):
        attempts.append(address[0])
        return real_connect(address, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", connect)
    client = store.get_client()
    assert client.collection_exists(COLLECTION) is False
    assert attempts == ["127.0.0.1", "::1"]
    attempts.clear()
    for _ in range(3):
        assert client.collection_exists(COLLECTION) is False
    assert attempts == ["::1", "::1", "::1"]


def test_localhost_over_https_wants_a_certificate_for_localhost(settings, authority, servers, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_bytes(authority.pem())
    settings.setattr(config, "QDRANT_CA_FILE", str(ca))
    for certificate, works in (
        (authority.server(addresses=(), names=("localhost",)), True),
        (authority.server(addresses=("127.0.0.1",)), False),
    ):
        server = servers(tls=certificate)
        settings.setattr(config, "QDRANT_URL", f"https://localhost:{server.server_address[1]}")
        store.get_client.cache_clear()
        if works:
            assert store.get_client().collection_exists(COLLECTION) is False
        else:
            why, _ = refusal(lambda: store.get_client().collection_exists(COLLECTION))
            assert isinstance(why, QdrantTLSFailed)


def test_the_tls_context_always_checks_the_certificate_with_tls_1_2_or_newer(monkeypatch, tmp_path):
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "keys.log"))
    context = qdrant_endpoint.connection((f"{LAN}:6333",), f"https://{LAN}:6333", api_key=KEY).context
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2 and context.keylog_filename is None
    assert KEY not in repr(qdrant_endpoint.connection((f"{LAN}:6333",), f"https://{LAN}:6333", api_key=KEY))


# ---------- no way around ----------


def production_sources():
    for folder in ("rag", "scripts", "eval"):
        for path in sorted((config.ROOT / folder).rglob("*.py")):
            yield path, ast.parse(path.read_text(encoding="utf-8"))


def calls(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            yield name, node


def test_only_the_policy_module_makes_a_qdrant_client():
    makers = {p.name for p, tree in production_sources() for name, _ in calls(tree) if name.endswith("QdrantClient")}
    assert makers == {"qdrant_endpoint.py"}


def test_nothing_asks_for_grpc_which_would_not_go_through_the_policy():
    for path, tree in production_sources():
        for _name, node in calls(tree):
            assert not {k.arg for k in node.keywords} & {"prefer_grpc", "grpc_port"}, path.name


def test_the_modules_that_work_with_qdrant_have_no_http_client_of_their_own():
    forbidden = {"urllib.request", "http.client", "httpx", "requests", "aiohttp"}
    for name in (
        "store.py",
        "target.py",
        "backup.py",
        "ingest.py",
        "reconcile.py",
        "versioning.py",
        "answer.py",
        "worker.py",
    ):
        tree = ast.parse((config.ROOT / "rag" / name).read_text(encoding="utf-8"))
        imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        imported |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        imported |= {f"{n.module}.{a.name}" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        assert not imported & forbidden, (name, imported & forbidden)


def test_the_two_policies_do_not_depend_on_each_other():
    for module, other in (("qdrant_endpoint.py", "ollama"), ("ollama_endpoint.py", "qdrant"), ("netpolicy.py", "")):
        tree = ast.parse((config.ROOT / "rag" / module).read_text(encoding="utf-8"))
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import | ast.ImportFrom) for a in n.names}
        names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        if other:
            assert not any(other in str(name) for name in names), module
        else:
            assert not any(word in str(name) for name in names for word in ("ollama", "qdrant", "config"))
        text = (config.ROOT / "rag" / module).read_text(encoding="utf-8")
        if module == "qdrant_endpoint.py":
            assert "OLLAMA" not in text


def test_the_records_of_a_working_run_hold_neither_the_key_nor_the_text(lan, tmp_path, caplog):
    server, url, _asked = lan
    caplog.set_level(logging.DEBUG)
    run_all(url, tmp_path / "work")
    assert caplog.records and KEY not in caplog.text and TEXT not in caplog.text
    assert KEY not in json.dumps([path for _method, path, _body in server.seen])
