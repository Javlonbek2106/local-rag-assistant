"""M4.5.1 against a REAL model server of the local network: another address than this computer's loopback, behind an
HTTPS reverse proxy that wants a bearer token (the setup of docs/local-ai-runtime.md). Needs RAG_INTEGRATION=1 and

    RAG_TEST_LAN_OLLAMA_URL    https://<private address>:<port> of the proxy
    RAG_TEST_LAN_OLLAMA_TOKEN  its token
    RAG_TEST_LAN_OLLAMA_CA     the private authority's PEM file (leave out for a certificate the system trusts)
    RAG_TEST_LAN_MODEL         a chat model of that server (default qwen2.5:3b)

It sends only the harmless texts written here. It also asks the proxy itself what it does without a token and with a
wrong one: a proxy that lets those in is misconfigured, whatever the client does."""

import http.client
import logging
import os
import ssl
import threading
import time
from urllib.parse import urlsplit

import pytest

from rag import config, llm, ollama_endpoint

URL = os.getenv("RAG_TEST_LAN_OLLAMA_URL", "")
TOKEN = os.getenv("RAG_TEST_LAN_OLLAMA_TOKEN", "")
CA = os.getenv("RAG_TEST_LAN_OLLAMA_CA", "")
MODEL = os.getenv("RAG_TEST_LAN_MODEL", "qwen2.5:3b")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not (URL and TOKEN), reason="no model server of the local network is configured for this run"),
]


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    parts = urlsplit(URL)
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)
    monkeypatch.setattr(config, "OLLAMA_URL", URL)
    monkeypatch.setattr(config, "OLLAMA_TRUSTED_ENDPOINTS", (f"{parts.hostname}:{parts.port or 443}",))
    monkeypatch.setattr(config, "OLLAMA_TOKEN", TOKEN)
    monkeypatch.setattr(config, "OLLAMA_TOKEN_FILE", "")
    monkeypatch.setattr(config, "OLLAMA_CA_FILE", CA)
    return monkeypatch


def ask(text, **options):
    return "".join(llm.chat_stream([{"role": "user", "content": text}], model=MODEL, **options))


def test_it_is_a_server_of_the_local_network_and_not_this_computer():
    server = llm.local_server()
    assert (server.endpoint.kind, server.endpoint.scheme) == ("trusted", "https")


def test_the_server_lists_its_models_embeds_and_answers_over_verified_https(caplog):
    caplog.set_level(logging.DEBUG)
    assert any(name == MODEL or name == f"{MODEL}:latest" for name in llm.installed_models(30))
    (vector,) = llm.embed(["twenty one days of leave"])
    assert len(vector) > 100
    assert ask("Reply with the single word: ready", num_predict=16).strip()
    assert TOKEN not in caplog.text


@pytest.mark.parametrize("header", [None, "Bearer wrong-token-0123456789abcdef", "Basic dXNlcjpwYXNz"])
def test_the_proxy_itself_lets_nobody_in_without_the_token(header):
    parts = urlsplit(URL)
    connection = http.client.HTTPSConnection(
        parts.hostname, parts.port or 443, timeout=20, context=ollama_endpoint.tls_context(CA)
    )
    try:
        for path in ("/api/tags", "/api/version"):
            connection.request("GET", path, headers={"Authorization": header} if header else {})
            response = connection.getresponse()
            response.read()
            assert response.status in (401, 403), path
    finally:
        connection.close()


def test_the_token_with_another_letter_case_is_not_the_token():
    if TOKEN.upper() == TOKEN:
        pytest.skip("this token has no lower case letters")
    parts = urlsplit(URL)
    connection = http.client.HTTPSConnection(
        parts.hostname, parts.port or 443, timeout=20, context=ollama_endpoint.tls_context(CA)
    )
    try:
        connection.request("GET", "/api/tags", headers={"Authorization": f"Bearer {TOKEN.upper()}"})
        assert connection.getresponse().status in (401, 403)
    finally:
        connection.close()


def test_a_wrong_token_is_refused(settings, caplog):
    settings.setattr(config, "OLLAMA_TOKEN", "wrong-token-0123456789abcdef")
    with pytest.raises(llm.LLMAuthFailed):
        ask("hello", num_predict=8)
    assert TOKEN not in caplog.text


def test_without_a_token_the_listing_or_plain_http_nothing_is_tried(settings):
    for name, value in (
        ("OLLAMA_TOKEN", ""),
        ("OLLAMA_TRUSTED_ENDPOINTS", ()),
        ("OLLAMA_URL", URL.replace("https://", "http://", 1)),
    ):
        with settings.context() as changed:
            changed.setattr(config, name, value)
            with pytest.raises(llm.LLMNotLocal):
                ask("hello")


def test_a_certificate_of_an_authority_that_is_not_trusted_is_refused(settings):
    if not CA:
        pytest.skip("the certificate of this server is trusted by the system")
    settings.setattr(config, "OLLAMA_CA_FILE", "")
    with pytest.raises(llm.LLMTLSFailed):
        ask("hello")
    with pytest.raises(ssl.SSLCertVerificationError):
        parts = urlsplit(URL)
        http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=20).request("GET", "/api/version")


def test_a_cancelled_answer_stops_at_once_and_the_server_is_free_again():
    scope, pieces, outcome = llm.Scope(), [], []

    def work():
        try:
            with llm.bind(scope):
                for piece in llm.chat_stream(
                    [{"role": "user", "content": "Count from 1 to 500, one number per line."}],
                    model=MODEL,
                    num_predict=1500,
                ):
                    pieces.append(piece)
        except llm.LLMError as error:
            outcome.append(type(error))

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    deadline = time.monotonic() + 180
    while len(pieces) < 5 and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(pieces) >= 5, outcome
    started = time.monotonic()
    scope.cancel()
    thread.join(15)
    assert outcome == [llm.LLMCancelled] and time.monotonic() - started < 10
    started = time.monotonic()
    assert ask("Reply with the single word: ready", num_predict=8).strip()
    assert time.monotonic() - started < 60  # the cancelled generation is not still occupying the model
