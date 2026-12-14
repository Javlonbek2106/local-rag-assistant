"""M4.5.1: a model server of the local network is spoken to over verified HTTPS with a bearer token, and in no other
way; the token goes nowhere else; and the address the SERVER binds to is not where the client connects. The TLS here is
real (a private authority made for the run); only the TCP route to the private test address is bent to this computer.
(docs/local-ai-runtime.md)"""

import ast
import json
import logging
import os
import socket
import ssl
import subprocess
import threading
import time
import traceback

import pytest

pytest.importorskip("cryptography")

from rag import config, health, llm, ollama_endpoint  # noqa: E402
from rag.ollama_endpoint import NotLocal  # noqa: E402
from tests.fake_ollama import FakeOllama  # noqa: E402
from tests.tls_support import LAN, Authority, TlsGate, lan_routes_here  # noqa: E402

TOKEN = "tok-SENTINEL-9f3c1a7b55d24e06"
OTHER = "tok-wrong-0000000000000000000"
QUESTION = [{"role": "user", "content": "secret-question"}]


@pytest.fixture(scope="module")
def authority():
    return Authority()


@pytest.fixture
def fake():
    server = FakeOllama().start()
    yield server
    server.stop()


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)
    monkeypatch.setattr(config, "OLLAMA_PROBE_INTERVAL_S", 0.2)
    monkeypatch.setattr(config, "OLLAMA_UNRESPONSIVE_S", 1.0)
    monkeypatch.setattr(config, "OLLAMA_CONNECT_TIMEOUT_S", 3.0)
    for name in ("OLLAMA_HOST",):
        monkeypatch.delenv(name, raising=False)
    for name, value in (("OLLAMA_URL", ""), ("OLLAMA_TOKEN", ""), ("OLLAMA_TOKEN_FILE", ""), ("OLLAMA_CA_FILE", "")):
        monkeypatch.setattr(config, name, value)
    return monkeypatch


@pytest.fixture
def gate(authority, fake, tmp_path):
    """A factory of HTTPS reverse proxies with token auth in front of the fake Ollama."""
    made = []

    def start(certificate=None, token=TOKEN):
        certificate = certificate or authority.server()
        server = TlsGate(*certificate, tmp_path, fake.port, token).start()
        made.append(server)
        return server

    yield start
    for server in made:
        server.stop()


@pytest.fixture
def lan(settings, authority, gate, tmp_path):
    """Scenario B: the model server is another machine of the local network, listed, with a token and the private CA.
    Yields (gate, the TCP destinations the client asked for)."""
    ca = tmp_path / "ca.pem"
    ca.write_bytes(authority.pem())
    server = gate()
    settings.setattr(config, "OLLAMA_URL", f"https://{LAN}:{server.port}")
    settings.setattr(config, "OLLAMA_TRUSTED_ENDPOINTS", (f"{LAN}:{server.port}",))
    settings.setattr(config, "OLLAMA_TOKEN", TOKEN)
    settings.setattr(config, "OLLAMA_CA_FILE", str(ca))
    with lan_routes_here(settings) as asked:
        yield server, asked


def chat():
    return "".join(llm.chat_stream(QUESTION))


# ---------- the working path ----------


def test_a_listed_server_with_a_valid_certificate_and_token_works(lan, fake):
    server, asked = lan
    assert chat() == "Lola-5G [1]"
    assert llm.embed(["x"]) == [[0.1, 0.2, 0.3]]
    assert health.check_ollama() in ("ok", "models_missing")
    assert {destination for destination in asked if destination[0] != "127.0.0.1"} == {(LAN, server.port)}
    assert server.seen and all(sent == f"Bearer {TOKEN}" for _method, _path, sent in server.seen)
    assert {path for _method, path, _sent in server.seen} >= {"/api/show", "/api/chat", "/api/embed", "/api/tags"}


def test_the_token_is_not_part_of_anything_that_is_sent_to_the_model(lan, fake):
    chat()
    llm.embed(["text"])
    assert TOKEN not in json.dumps([body for _path, body in fake.requests])


def test_loopback_over_https_is_verified_too(settings, authority, gate, tmp_path, fake):
    ca = tmp_path / "ca.pem"
    ca.write_bytes(authority.pem())
    server = gate(token=None)
    settings.setattr(config, "OLLAMA_URL", f"https://127.0.0.1:{server.port}")
    settings.setattr(config, "OLLAMA_CA_FILE", str(ca))
    assert chat() == "Lola-5G [1]"
    settings.setattr(config, "OLLAMA_CA_FILE", "")  # the private authority is not trusted by itself
    with pytest.raises(llm.LLMTLSFailed):
        chat()


# ---------- the credential ----------


def test_without_a_credential_nothing_is_connected_to(lan, settings):
    server, asked = lan
    settings.setattr(config, "OLLAMA_TOKEN", "")
    with pytest.raises(llm.LLMNotLocal, match="RAG_OLLAMA_TOKEN"):
        chat()
    assert asked == [] and server.seen == []


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize("what", ["chat", "embed"])
def test_a_wrong_token_is_refused_at_once_without_a_retry_and_without_the_text(lan, settings, status, what):
    server, _asked = lan
    server.refusal = status
    settings.setattr(config, "OLLAMA_TOKEN", OTHER)
    with pytest.raises(llm.LLMAuthFailed) as refused:
        chat() if what == "chat" else llm.embed(["secret-text"])
    assert [path for _method, path, _sent in server.seen] == ["/api/show"]  # one try; the text never left
    shown = str(refused.value) + "".join(traceback.format_exception(refused.value))
    assert str(status) in shown and OTHER not in shown and TOKEN not in shown


@pytest.mark.parametrize(
    "token",
    [
        "short",
        "with a space in it 0123456789",
        "line\nbreak-0123456789abcdef",
        "tab\t0123456789abcdef",
        'quote"0123456789abcdef',
        "x" * 5000,
        "ünïcode-0123456789abcdef",
    ],
)
def test_a_token_that_cannot_be_a_bearer_token_is_refused_without_being_shown(lan, settings, token):
    server, asked = lan
    settings.setattr(config, "OLLAMA_TOKEN", token)
    with pytest.raises(llm.LLMNotLocal) as refused:
        chat()
    assert asked == [] and token not in "".join(traceback.format_exception(refused.value))


def private_file(folder, text):
    from rag.auth import secretfiles

    directory = folder / "secrets"
    secretfiles.write_secret("ollama.token", text, directory)
    return directory / "ollama.token"


def test_the_token_can_come_from_a_private_file_and_a_new_one_is_used_at_the_next_connection(lan, settings, tmp_path):
    server, _asked = lan
    path = private_file(tmp_path, TOKEN + "\n")
    settings.setattr(config, "OLLAMA_TOKEN", "")
    settings.setattr(config, "OLLAMA_TOKEN_FILE", str(path))
    assert chat() == "Lola-5G [1]"
    private_file(tmp_path, OTHER)  # rotated
    with pytest.raises(llm.LLMAuthFailed):
        chat()


def test_two_credentials_a_missing_file_or_a_file_others_can_read_are_refused(lan, settings, tmp_path):
    server, asked = lan
    path = private_file(tmp_path, TOKEN)
    settings.setattr(config, "OLLAMA_TOKEN_FILE", str(path))  # and the variable is set too
    with pytest.raises(llm.LLMNotLocal, match="only one"):
        chat()
    settings.setattr(config, "OLLAMA_TOKEN", "")
    settings.setattr(config, "OLLAMA_TOKEN_FILE", str(tmp_path / "secrets" / "nothing"))
    with pytest.raises(llm.LLMNotLocal, match="missing"):
        chat()
    loose = tmp_path / "loose.token"
    loose.write_text(TOKEN, encoding="utf-8")
    if os.name == "nt":  # give "Everyone" the right to read it
        subprocess.run(["icacls", str(loose), "/grant", "*S-1-1-0:R"], check=True, capture_output=True)
    else:
        loose.chmod(0o644)
    settings.setattr(config, "OLLAMA_TOKEN_FILE", str(loose))
    with pytest.raises(llm.LLMNotLocal, match="RAG_OLLAMA_TOKEN_FILE"):
        chat()
    assert asked == [] and TOKEN not in str(server.seen)


def test_a_token_is_never_sent_over_an_unencrypted_connection(settings, fake):
    settings.setattr(config, "OLLAMA_URL", fake.url)  # plain loopback
    settings.setattr(config, "OLLAMA_TOKEN", TOKEN)
    chat()
    llm.embed(["x"])
    health.check_ollama()
    assert fake.authorization and set(fake.authorization) == {None}


# ---------- the token appears nowhere ----------


@pytest.mark.parametrize("failure", ["wrong_token", "server_error", "redirect", "bad_certificate"])
def test_no_failure_carries_the_token_into_an_error_a_traceback_or_a_log(
    lan, settings, authority, tmp_path, caplog, failure
):
    """The proxy of this test is a careless one: it repeats the credential it was sent in its error bodies."""
    server, _asked = lan
    caplog.set_level(logging.DEBUG)
    if failure == "wrong_token":
        server.token = OTHER
    elif failure == "server_error":
        server.error_status = 500
    elif failure == "redirect":
        server.redirect_to = f"http://93.184.216.34/?token={TOKEN}"
    else:
        other = Authority("somebody else")
        wrong = tmp_path / "other-ca.pem"
        wrong.write_bytes(other.pem())
        settings.setattr(config, "OLLAMA_CA_FILE", str(wrong))
    for call in (chat, lambda: llm.embed(["x"])):
        with pytest.raises(llm.LLMError) as failed:
            call()
        assert TOKEN not in str(failed.value) + "".join(traceback.format_exception(failed.value))
    assert health.check_ollama() == "unreachable"
    llm.warm_up()
    assert TOKEN not in caplog.text


def test_an_error_inside_a_streamed_answer_is_not_passed_on_from_a_server_given_a_token(lan, fake):
    fake.error_after = 1  # the server's error arrives in the middle of the answer, with words of its own
    with pytest.raises(llm.LLMError) as failed:
        chat()
    assert "llama runner" not in str(failed.value)


def test_a_token_withdrawn_while_an_answer_is_waited_for_ends_the_wait(lan, settings, fake):
    server, _asked = lan
    settings.setattr(config, "LLM_FIRST_TOKEN_TIMEOUT_S", 20)
    fake.first_delay = 30
    threading.Timer(0.8, lambda: setattr(server, "token", OTHER)).start()  # the probes are refused from now on
    started = time.monotonic()
    with pytest.raises(llm.LLMAuthFailed):
        chat()
    assert time.monotonic() - started < 6


# ---------- the certificate ----------


def bad_certificates(authority):
    return {
        "expired": authority.server(first_day=-10, last_day=-1),
        "not_yet_valid": authority.server(first_day=1, last_day=5),
        "self_signed": authority.server(self_signed=True),
        "untrusted_authority": Authority("somebody else").server(),
        "another_address": authority.server(addresses=("10.20.30.99",)),
        "name_only": authority.server(addresses=(), names=("ollama.corp.example",)),
    }


@pytest.mark.parametrize(
    "kind", ["expired", "not_yet_valid", "self_signed", "untrusted_authority", "another_address", "name_only"]
)
def test_a_certificate_that_does_not_verify_stops_the_connection_before_the_token_is_sent(
    lan, settings, authority, gate, kind
):
    _server, _asked = lan
    bad = gate(bad_certificates(authority)[kind])
    settings.setattr(config, "OLLAMA_URL", f"https://{LAN}:{bad.port}")
    settings.setattr(config, "OLLAMA_TRUSTED_ENDPOINTS", (f"{LAN}:{bad.port}",))
    for call in (chat, lambda: llm.embed(["x"])):
        with pytest.raises(llm.LLMTLSFailed, match="TLS"):
            call()
    assert bad.seen == []  # no request reached the server: neither the token nor a text


def test_without_the_configured_authority_a_private_certificate_is_not_trusted(lan, settings):
    server, _asked = lan
    settings.setattr(config, "OLLAMA_CA_FILE", "")
    with pytest.raises(llm.LLMTLSFailed):
        chat()
    assert server.seen == []


@pytest.mark.parametrize("content", [None, "not a certificate", ""])
def test_an_authority_file_that_cannot_be_used_is_refused_and_never_replaced_by_another(
    lan, settings, tmp_path, content
):
    _server, asked = lan
    path = tmp_path / "broken-ca.pem"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    settings.setattr(config, "OLLAMA_CA_FILE", str(path))
    with pytest.raises(llm.LLMNotLocal, match="RAG_OLLAMA_CA_FILE"):
        chat()
    assert asked == []


def test_the_client_context_verifies_the_certificate_and_the_address_with_tls_1_2_or_newer(monkeypatch, tmp_path):
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "keys.log"))  # session keys are not written out for anyone
    context = ollama_endpoint.tls_context("")
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname is True
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2 and context.keylog_filename is None


def test_with_the_organisations_authority_no_other_authority_is_trusted(authority, tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_bytes(authority.pem())
    (only,) = ollama_endpoint.tls_context(str(ca)).get_ca_certs()
    assert only["subject"] == ((("commonName", "rag test private CA"),),)


def test_nothing_in_the_application_can_turn_certificate_checking_off():
    forbidden = {"CERT_NONE", "CERT_OPTIONAL", "_create_unverified_context", "_create_default_https_context"}
    for path in (config.ROOT / "rag").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        names |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        assert not names & forbidden, path.name
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg in ("verify", "check_hostname"):
                assert not (isinstance(node.value, ast.Constant) and node.value.value is False), path.name
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Attribute) and t.attr == "check_hostname" for t in node.targets
            ):
                raise AssertionError(f"{path.name} changes check_hostname")


# ---------- nowhere else ----------


@pytest.mark.parametrize(
    "url,trusted",
    [
        ("https://93.184.216.34:443", ()),  # public
        ("https://10.20.30.41:443", (f"{LAN}:443",)),  # private, not listed
        (f"http://{LAN}:443", (f"{LAN}:443",)),  # listed, but unencrypted
        ("https://ollama.corp.example:443", (f"{LAN}:443",)),  # a name, whatever it resolves to
        ("https://ollama.com", ()),
    ],
)
def test_other_destinations_are_not_connected_to_even_with_a_credential(settings, monkeypatch, url, trusted):
    settings.setattr(config, "OLLAMA_URL", url)
    settings.setattr(config, "OLLAMA_TRUSTED_ENDPOINTS", trusted)
    settings.setattr(config, "OLLAMA_TOKEN", TOKEN)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail(f"connected: {a}"))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail(f"resolved: {a}"))
    for call in (chat, lambda: llm.embed(["x"])):
        with pytest.raises(llm.LLMNotLocal):
            call()
    assert health.check_ollama() == "unreachable"


@pytest.mark.parametrize("target", ["https://93.184.216.34", "http://127.0.0.1:{port}", "https://ollama.com"])
def test_a_redirect_from_the_trusted_server_is_not_followed(lan, fake, target):
    server, asked = lan
    server.redirect_to = target.format(port=fake.port)
    for call in (chat, lambda: llm.embed(["x"])):
        with pytest.raises(llm.LLMError):
            call()
    assert fake.requests == [] and {d for d in asked if d[0] != "127.0.0.1"} == {(LAN, server.port)}


def test_when_the_server_cannot_be_used_there_is_no_other_one_to_go_to(lan, settings, fake):
    """No fallback: not to this computer, not to plain http, not to a cloud."""
    server, asked = lan
    server.stop()
    settings.setenv("OLLAMA_HOST", fake.url)  # a working local one exists, and is not what was configured
    asked.clear()
    for call in (chat, lambda: llm.embed(["x"])):
        with pytest.raises(llm.LLMUnavailable):
            call()
    assert set(asked) == {(LAN, server.port)} and fake.requests == []


# ---------- waiting over TLS ----------


def test_over_tls_a_slow_first_word_is_waited_for_as_long_as_over_plain_http(lan, settings, fake):
    """TLS 1.3 makes the socket readable before any part of the answer exists; the wait must not mistake that for the
    start of the answer and then give up after the short idle time."""
    settings.setattr(config, "LLM_IDLE_TIMEOUT_S", 0.5)
    settings.setattr(config, "LLM_FIRST_TOKEN_TIMEOUT_S", 20)
    fake.first_delay = 2.0
    assert chat() == "Lola-5G [1]"


def test_over_tls_a_server_that_is_alive_but_too_slow_times_out(lan, settings, fake):
    settings.setattr(config, "LLM_FIRST_TOKEN_TIMEOUT_S", 1.0)
    fake.first_delay = 30
    started = time.monotonic()
    with pytest.raises(llm.LLMTimeout):
        chat()
    assert time.monotonic() - started < 6


def test_over_tls_a_server_that_shows_no_sign_of_life_is_given_up(lan, settings, fake):
    settings.setattr(config, "LLM_FIRST_TOKEN_TIMEOUT_S", 30)
    fake.first_delay = 30
    threading.Timer(0.5, lambda: setattr(fake, "hang_everything", True)).start()  # the probes stop being answered
    started = time.monotonic()
    with pytest.raises(llm.LLMUnavailable):
        chat()
    assert time.monotonic() - started < 15


@pytest.mark.parametrize("moment", ["waiting", "streaming"])
def test_over_tls_a_cancellation_stops_the_request_at_once(lan, settings, fake, moment):
    settings.setattr(config, "LLM_FIRST_TOKEN_TIMEOUT_S", 30)
    settings.setattr(config, "LLM_IDLE_TIMEOUT_S", 30)
    settings.setattr(config, "OLLAMA_PROBE_INTERVAL_S", 20)  # the next probe must not be what notices
    if moment == "waiting":
        fake.first_delay = 30
    else:
        fake.endless, fake.token_delay = True, 0.05
    scope, outcome = llm.Scope(), []

    def work():
        try:
            with llm.bind(scope):
                chat()
        except llm.LLMError as error:
            outcome.append(type(error))

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    assert fake.chat_started.wait(5)
    time.sleep(0.5)
    started = time.monotonic()
    scope.cancel()
    thread.join(10)
    assert outcome == [llm.LLMCancelled] and time.monotonic() - started < 3


# ---------- the address the server binds to is not where the client connects ----------


@pytest.mark.parametrize(
    "bind,expected",
    [
        ("0.0.0.0", ("127.0.0.1", 11434)),
        ("0.0.0.0:8001", ("127.0.0.1", 8001)),
        ("http://0.0.0.0:8001", ("127.0.0.1", 8001)),
        ("[::]", ("::1", 11434)),
        ("::", ("::1", 11434)),
        (":8002", ("127.0.0.1", 8002)),
    ],
)
def test_a_bind_address_in_ollama_host_means_this_computer_to_the_client(settings, bind, expected):
    settings.setenv("OLLAMA_HOST", bind)
    found = ollama_endpoint.current(())
    assert ((found.addresses[0], found.port), found.kind, found.scheme) == (expected, "loopback", "http")


def test_with_the_server_bound_to_all_interfaces_the_assistant_works_on_one_machine(settings, fake):
    """Scenario A with OLLAMA_HOST=0.0.0.0, as people set it for the SERVER."""
    settings.setenv("OLLAMA_HOST", f"0.0.0.0:{fake.port}")
    ollama_endpoint.current(())
    assert chat() == "Lola-5G [1]"


@pytest.mark.parametrize("url", ["http://0.0.0.0:11434", "0.0.0.0", "http://[::]:11434", "https://0.0.0.0"])
def test_a_bind_address_written_as_the_client_destination_is_an_error(settings, url):
    settings.setattr(config, "OLLAMA_URL", url)
    with pytest.raises(NotLocal, match="bind"):
        llm.local_server()


def test_the_client_setting_decides_whatever_the_servers_setting_says(lan, settings):
    """Scenario B on a machine whose own Ollama has OLLAMA_HOST=0.0.0.0 in the environment."""
    server, asked = lan
    settings.setenv("OLLAMA_HOST", "0.0.0.0:11434")
    assert chat() == "Lola-5G [1]" and {d for d in asked if d[0] != "127.0.0.1"} == {(LAN, server.port)}


def test_a_private_address_in_ollama_host_is_not_made_local(settings):
    settings.setenv("OLLAMA_HOST", f"{LAN}:11434")
    with pytest.raises(NotLocal):
        ollama_endpoint.current(())


def test_without_the_assistant_the_settings_apply_all_the_same(settings, fake):
    """M4.5.1.5: the client address of the policy is RAG_OLLAMA_URL whether the assistant is enabled or not."""
    settings.setattr(config, "ASSISTANT_ENABLED", False)
    settings.setenv("OLLAMA_HOST", fake.url)
    settings.setattr(config, "OLLAMA_URL", "https://93.184.216.34")
    settings.setattr(config, "OLLAMA_TOKEN", TOKEN)
    settings.setattr(config, "OLLAMA_CA_FILE", "no-such-file")
    with pytest.raises(llm.LLMNotLocal):
        chat()
    assert fake.requests == []


# ---------- the record of a refusal ----------


@pytest.fixture
def reported():
    seen = []
    llm.report_refusals(seen.append)
    yield seen
    llm.report_refusals(None)


def test_every_kind_of_refusal_is_reported_by_a_fixed_word(lan, settings, reported, authority, tmp_path):
    server, _asked = lan
    server.token = OTHER
    with pytest.raises(llm.LLMAuthFailed):
        chat()
    settings.setattr(config, "OLLAMA_CA_FILE", "")
    with pytest.raises(llm.LLMTLSFailed):
        chat()
    settings.setattr(config, "OLLAMA_URL", "https://93.184.216.34")
    with pytest.raises(llm.LLMNotLocal):
        chat()
    assert reported == ["auth_failed", "tls_failed", "not_local"]


def test_a_reporter_that_fails_does_not_change_the_refusal(settings):
    llm.report_refusals(lambda reason: 1 / 0)
    try:
        settings.setattr(config, "OLLAMA_URL", "https://93.184.216.34")
        with pytest.raises(llm.LLMNotLocal):
            chat()
    finally:
        llm.report_refusals(None)
