"""M4.5: local-only mode. When the assistant is enabled, the application talks to a model server on this computer, or
to one on the local network that was listed on purpose, and to nothing else; and it uses no model that the server would
pass on elsewhere. Checked at every connection, not only at the start. (docs/local-ai-runtime.md)"""

import socket
import urllib.request

import pytest

from rag import config, health, llm, ollama_endpoint
from rag.ollama_endpoint import NotLocal, check, parse_trusted
from tests.fake_ollama import FakeOllama

LAN = "10.20.30.40"


def resolves_to(*addresses):
    asked = []

    def resolve(host, port, family=0, kind=0, *rest):
        asked.append(host)
        return [
            (socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in addresses
        ]

    resolve.asked = asked
    return resolve


def no_resolver(*args, **kwargs):
    raise AssertionError(f"a name was resolved: {args}")


# ---------- which endpoints count as local ----------


@pytest.mark.parametrize(
    "raw,address,port",
    [
        (None, "127.0.0.1", 11434),
        ("", "127.0.0.1", 11434),
        ("127.0.0.1", "127.0.0.1", 11434),
        ("127.0.0.1:9999", "127.0.0.1", 9999),
        ("http://127.0.0.1:11434/", "127.0.0.1", 11434),
        ("127.5.5.5:1", "127.5.5.5", 1),
        ("[::1]:11434", "::1", 11434),
        ("::1", "::1", 11434),
        ("http://[::1]", "::1", 11434),
        ("http://[::ffff:127.0.0.1]:11434", "127.0.0.1", 11434),
    ],
)
def test_a_loopback_address_is_local_and_no_name_is_resolved_for_it(raw, address, port):
    found = check(raw, (), resolver=no_resolver)
    assert (found.addresses, found.port, found.kind) == ((address,), port, "loopback")


@pytest.mark.parametrize("raw", ["localhost", "http://localhost:11434", "LOCALHOST", "localhost."])
def test_localhost_is_resolved_once_and_the_connection_is_pinned_to_what_it_resolved_to(raw):
    resolver = resolves_to("::1", "127.0.0.1")
    found = check(raw, (), resolver=resolver)
    assert found.addresses == ("127.0.0.1", "::1") and found.kind == "loopback"  # IPv4 first
    assert resolver.asked == ["localhost"]


@pytest.mark.parametrize(
    "addresses", [("93.184.216.34",), ("127.0.0.1", "93.184.216.34"), ("10.0.0.5",), ("::1", "2001:db8::1")]
)
def test_a_localhost_that_resolves_anywhere_else_is_refused(addresses):
    with pytest.raises(NotLocal, match="localhost"):
        check("localhost:11434", (), resolver=resolves_to(*addresses))


def test_a_localhost_that_does_not_resolve_is_refused():
    def broken(*args, **kwargs):
        raise socket.gaierror("nope")

    for resolver in (broken, resolves_to()):
        with pytest.raises(NotLocal):
            check("localhost", (), resolver=resolver)


@pytest.mark.parametrize(
    "raw",
    [
        "http://10.20.30.40:11434",  # the local network: only when listed
        "http://192.168.1.10:11434",
        "http://93.184.216.34:11434",
        "http://ollama.com",
        "https://ollama.com",
        "https://api.example.com:443",
        # names are never accepted, whatever they would resolve to (an alias, a rebinding name, a look-alike)
        "http://my-ollama-alias:11434",
        "http://127.0.0.1.evil.example:11434",
        "http://localhost.evil.example:11434",
        "http://host.docker.internal:11434",
        # other ways of writing an address are names to us
        "2130706433",
        "127.1",
        "0x7f.0.0.1",
        "0177.0.0.1",
        # addresses that are not a server of ours
        "0.0.0.0",
        "0.0.0.0:11434",
        "[::]:11434",
        "http://169.254.169.254",
        "http://[fe80::1]:11434",
        "http://[2001:db8::1]:11434",
        "http://[::ffff:93.184.216.34]:11434",
        # tricks in the text
        "http://127.0.0.1@ollama.com",
        "http://127.0.0.1:11434@ollama.com",
        "http://user:secret@127.0.0.1:11434",
        "http://127.0.0.1:11434\\@ollama.com",
        "http://127.0.0.1:11434/proxy",
        "http://127.0.0.1:11434?to=ollama.com",
        "http://127.0.0.1:11434#x",
        "https://10.20.30.40:11434",  # https does not make an unlisted server acceptable
        "https://93.184.216.34",
        "127.0.0.1 ollama.com",
        "127.0.0.1\n:11434",
        "http://%31%32%37.0.0.1",
        "ftp://127.0.0.1",
        "127.0.0.1:0",
        "127.0.0.1:99999",
        "127.0.0.1:abc",
        "http://",
        ":11434",
    ],
)
def test_everything_else_is_refused_without_looking_any_name_up(raw):
    with pytest.raises(NotLocal):
        check(raw, (), resolver=no_resolver)


def test_a_refusal_does_not_repeat_a_password_that_was_written_into_the_address():
    with pytest.raises(NotLocal) as refused:
        check("http://user:hunter2@127.0.0.1", (), resolver=no_resolver)
    assert "hunter2" not in str(refused.value)


# ---------- the organisation's own server on the local network ----------


def test_a_listed_address_and_port_on_the_local_network_is_accepted_exactly_and_only_over_https():
    trusted = (f"{LAN}:11434", "[fd12:3456::5]:8000", f"{LAN}:443")
    found = check(f"https://{LAN}:11434", trusted, resolver=no_resolver)
    assert (found.addresses, found.port, found.kind, found.scheme) == ((LAN,), 11434, "trusted", "https")
    assert check("https://[fd12:3456::5]:8000", trusted, resolver=no_resolver).kind == "trusted"
    assert check(f"https://{LAN}", trusted, resolver=no_resolver).port == 443  # https without a port means 443
    for other in (f"https://{LAN}:11435", "https://10.20.30.41:11434", "https://[fd12:3456::6]:8000"):
        with pytest.raises(NotLocal, match="RAG_OLLAMA_TRUSTED_ENDPOINTS"):
            check(other, trusted, resolver=no_resolver)
    for plain in (f"http://{LAN}:11434", f"{LAN}:11434", "http://[fd12:3456::5]:8000"):
        with pytest.raises(NotLocal, match="https"):
            check(plain, trusted, resolver=no_resolver)


@pytest.mark.parametrize(
    "entry",
    [
        "93.184.216.34:11434",  # a public address can never be trusted: that is a remote or cloud server
        "8.8.8.8:443",
        "ollama.corp.example:11434",  # a name: it can be pointed elsewhere
        "localhost:11434",
        "10.0.0.0/8:11434",
        "10.0.0.5",  # no port
        "*:11434",
        "10.0.0.*:11434",
        "0.0.0.0:11434",
        "169.254.169.254:80",
        "[2001:db8::1]:11434",
        "http://10.0.0.5:11434",
        "10.0.0.5:0",
        "10.0.0.5:70000",
        "",
    ],
)
def test_the_trusted_list_takes_only_exact_private_addresses_with_a_port(entry):
    with pytest.raises(ValueError, match="RAG_OLLAMA_TRUSTED_ENDPOINTS"):
        parse_trusted((entry,))


# ---------- enforced where the connections are made ----------


@pytest.fixture
def fake(monkeypatch):
    server = FakeOllama().start()
    monkeypatch.setenv("OLLAMA_HOST", server.url)
    monkeypatch.setattr(config, "OLLAMA_PROBE_INTERVAL_S", 0.1)
    monkeypatch.setattr(config, "OLLAMA_UNRESPONSIVE_S", 0.5)
    yield server
    server.stop()


@pytest.fixture
def local_only(monkeypatch):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)


@pytest.fixture
def connections(monkeypatch):
    """Every attempt to open a TCP connection, by (host, port); remote ones are not let through."""
    made, real = [], socket.create_connection

    def watched(address, *args, **kwargs):
        made.append((address[0], address[1]))
        if not address[0].startswith(("127.", "::1", "localhost")):
            raise AssertionError(f"a connection to {address} was attempted")
        return real(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", watched)
    return made


def calls():
    return {
        "chat": lambda: list(llm.chat_stream([{"role": "user", "content": "secret-question"}])),
        "embed": lambda: llm.embed(["secret-text"]),
    }


@pytest.mark.parametrize("what", ["chat", "embed"])
@pytest.mark.parametrize(
    "remote", ["http://93.184.216.34:11434", "http://ollama.com", f"http://{LAN}:11434", "https://ollama.com"]
)
def test_in_local_only_mode_nothing_is_even_connected_to_when_the_endpoint_is_not_local(
    monkeypatch, local_only, connections, what, remote
):
    monkeypatch.setenv("OLLAMA_HOST", remote)
    with pytest.raises(llm.LLMNotLocal):
        calls()[what]()
    assert connections == []


def test_the_readiness_check_and_the_warm_up_obey_the_same_rule(monkeypatch, local_only, connections):
    monkeypatch.setenv("OLLAMA_HOST", "http://93.184.216.34:11434")
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: pytest.fail("the health check went round the guard")
    )
    assert health.check_ollama() == "unreachable"
    llm.warm_up()  # logs and goes on, as before: and connects to nothing
    assert connections == []


def test_a_setting_changed_while_the_application_runs_is_judged_at_the_next_connection(
    fake, monkeypatch, local_only, connections
):
    assert "".join(llm.chat_stream([{"role": "user", "content": "q"}])) == "Lola-5G [1]"
    before = len(connections)
    monkeypatch.setenv("OLLAMA_HOST", "http://93.184.216.34:11434")
    with pytest.raises(llm.LLMNotLocal):
        list(llm.chat_stream([{"role": "user", "content": "q"}]))
    assert len(connections) == before


def test_a_name_that_changes_where_it_points_cannot_move_the_connection(fake, monkeypatch, local_only, connections):
    """`localhost` answers loopback at first and something else afterwards: what was judged is what is connected to
    (the connection is made to the address, not to the name), and the next connection is judged again."""
    monkeypatch.setattr(config, "OLLAMA_PROBE_INTERVAL_S", 5)  # no liveness probe while this test counts look-ups
    loopback, elsewhere = [("127.0.0.1", fake.port)], [("93.184.216.34", fake.port)]
    answers = [loopback, loopback, elsewhere]  # (a request is two connections: the model check, then the request)
    real = socket.getaddrinfo

    def rebinding(host, port, *args, **kwargs):
        if host != "localhost":
            return real(host, port, *args, **kwargs)
        current = answers.pop(0) if len(answers) > 1 else answers[0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", address) for address in current]

    monkeypatch.setattr(socket, "getaddrinfo", rebinding)
    monkeypatch.setattr(ollama_endpoint.socket, "getaddrinfo", rebinding)
    monkeypatch.setenv("OLLAMA_HOST", f"http://localhost:{fake.port}")
    assert llm.embed(["x"]) and {host for host, _port in connections} == {"127.0.0.1"}
    with pytest.raises(llm.LLMNotLocal):  # the name now points elsewhere: refused at the next judgement
        llm.embed(["x"])
    assert {host for host, _port in connections} == {"127.0.0.1"}


def test_a_proxy_setting_does_not_send_the_requests_through_a_proxy(fake, monkeypatch, local_only, connections):
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://93.184.216.34:3128")
    assert llm.embed(["x"]) == [[0.1, 0.2, 0.3]]
    assert health.check_ollama() in ("ok", "models_missing")
    assert {port for _host, port in connections} == {fake.port}


def test_a_redirect_is_an_error_and_is_not_followed(fake, local_only, connections):
    fake.redirect_to = "http://93.184.216.34:11434"
    for call in calls().values():
        with pytest.raises(llm.LLMError):
            call()
    assert {host for host, _port in connections} == {"127.0.0.1"}


# ---------- no cloud model, also not by another name ----------


@pytest.mark.parametrize("model", ["gpt-oss:120b-cloud", "qwen3:cloud", "SOMETHING:CLOUD"])
def test_a_cloud_model_name_is_refused_before_anything_is_sent(fake, local_only, model):
    with pytest.raises(llm.LLMNotLocal):
        list(llm.chat_stream([{"role": "user", "content": "secret-question"}], model=model))
    assert fake.requests == []


@pytest.mark.parametrize("described", [{"remote_host": "https://ollama.com:443"}, {"remote_model": "gpt-oss:120b"}])
@pytest.mark.parametrize("what", ["chat", "embed"])
def test_a_local_name_for_a_remote_model_is_found_out_before_any_text_is_sent(fake, local_only, described, what):
    fake.show = {"details": {}, **described}
    with pytest.raises(llm.LLMNotLocal):
        calls()[what]()
    assert [path for path, _body in fake.requests] == ["/api/show"]
    assert "secret" not in str(fake.requests)


def test_when_the_server_cannot_say_what_the_model_is_nothing_is_sent(fake, local_only):
    fake.show_status = 500
    with pytest.raises(llm.LLMError):
        calls()["chat"]()
    assert [path for path, _body in fake.requests] == ["/api/show"]


def test_every_request_with_a_text_is_preceded_by_the_check_of_its_model(fake, local_only, monkeypatch):
    llm.embed(["a"])
    list(llm.chat_stream([{"role": "user", "content": "q"}], model="other-model"))
    assert [(path, body["model"]) for path, body in fake.requests] == [
        ("/api/show", config.EMBED_MODEL),
        ("/api/embed", config.EMBED_MODEL),
        ("/api/show", "other-model"),
        ("/api/chat", "other-model"),
    ]


def test_without_the_assistant_the_model_is_checked_all_the_same(fake, monkeypatch):
    """M4.5.1.5: the policy is not a feature of the assistant (the whole matrix is in test_ollama_policy_global.py)."""
    assert config.ASSISTANT_ENABLED is False
    llm.embed(["a"])
    assert [path for path, _body in fake.requests] == ["/api/show", "/api/embed"]
