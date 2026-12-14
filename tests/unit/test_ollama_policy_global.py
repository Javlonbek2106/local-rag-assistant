"""M4.5.1.5: the policy of the model server (rag/ollama_endpoint.py) does not depend on the assistant. Whatever goes to
Ollama - a document's text from the worker, a question, a readiness check, a model being warmed up - goes through the
same judgement, whether the assistant is enabled or not. Every case here runs both ways.

The test that matters most: with the assistant DISABLED, text cannot be sent to a model server the policy does not
allow. That is shown by what a listener standing at that server saw: no connection, no byte.
(docs/local-ai-runtime.md)"""

import json
import socket
import threading

import pytest

pytest.importorskip("cryptography")

from fastapi.testclient import TestClient  # noqa: E402

from rag import answer, config, health, llm  # noqa: E402
from rag.api import create_app  # noqa: E402
from tests.fake_ollama import FakeOllama  # noqa: E402
from tests.helpers import make_hit  # noqa: E402
from tests.qdrant_proxy_support import VARIABLES, recording_proxy, set_proxy  # noqa: E402
from tests.tls_support import LAN, Authority, TlsGate  # noqa: E402

SECRET = "DOCUMENT-TEXT-SENTINEL-77c1d0"
TOKEN = "tok-GLOBAL-9f3c1a7b55d24e06"
PUBLIC = "93.184.216.34"
ORIGIN = f"http://127.0.0.1:{config.PORT}"


@pytest.fixture(autouse=True, params=[False, True], ids=["assistant-off", "assistant-on"])
def assistant(request, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", request.param)
    monkeypatch.setattr(config, "SECURITY_LOG_DIR", tmp_path / "state" / "security")
    monkeypatch.setattr(config, "OLLAMA_PROBE_INTERVAL_S", 0.2)
    monkeypatch.setattr(config, "OLLAMA_UNRESPONSIVE_S", 1.0)
    monkeypatch.setattr(config, "OLLAMA_CONNECT_TIMEOUT_S", 3.0)
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    for name, value in (
        ("OLLAMA_URL", ""),
        ("OLLAMA_TOKEN", ""),
        ("OLLAMA_TOKEN_FILE", ""),
        ("OLLAMA_CA_FILE", ""),
        ("OLLAMA_TRUSTED_ENDPOINTS", ()),
    ):
        monkeypatch.setattr(config, name, value)
    llm.report_refusals(None)
    yield request.param
    llm.report_refusals(None)


class Spy:
    """What stands where a disallowed model server would stand: it counts the connections and the bytes it was sent."""

    def __init__(self):
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(16)
        self.port = self.listener.getsockname()[1]
        self.connections, self.received = 0, bytearray()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                peer, _ = self.listener.accept()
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

    def stop(self):
        self.listener.close()


@pytest.fixture
def spy():
    server = Spy()
    yield server
    server.stop()


@pytest.fixture
def egress(monkeypatch, spy):
    """Every TCP connection the code makes, by (host, port) and every name it looks up. A connection to anything but
    this computer is carried to the spy, so that a policy that lets it through shows up as a connection the spy saw."""
    made, looked_up = [], []
    real_connect, real_lookup = socket.create_connection, socket.getaddrinfo

    def connect(address, *args, **kwargs):
        made.append((address[0], address[1]))
        if not str(address[0]).startswith(("127.", "::1")):
            address = ("127.0.0.1", spy.port)
        return real_connect(address, *args, **kwargs)

    def lookup(host, *args, **kwargs):
        looked_up.append(host)
        return real_lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    return SimpleEgress(made, looked_up)


class SimpleEgress:
    def __init__(self, made, looked_up):
        self.made, self.looked_up = made, looked_up

    def outside(self):
        return [target for target in self.made if not str(target[0]).startswith(("127.", "::1"))]


def nothing_reached(egress, spy):
    names = [name for name in egress.looked_up if not str(name).startswith(("127.", "::1"))]
    assert egress.outside() == [] and names == []
    assert spy.connections == 0 and bytes(spy.received) == b""


# ---------- what is sent to Ollama, as the application does it ----------


def worker_embedding():
    llm.embed([SECRET])
    return True


def question_answered():
    return "".join(llm.chat_stream([{"role": "user", "content": SECRET}]))


def models_listed():
    return llm.installed_models(2)


def readiness():
    return health.check_ollama() != "unreachable"


def warming():
    llm.warm_up()  # it logs a failure and raises none: that nothing was reached is all that can be shown of it
    return False


OPERATIONS = {
    "worker embedding": worker_embedding,
    "question and answer": question_answered,
    "model list": models_listed,
    "readiness": readiness,
    "model warming": warming,
}


def is_refused(operation):
    """The operation was refused: it raised the refusal, or it said so quietly (readiness, warming)."""
    try:
        outcome = operation()
    except llm.LLMNotLocal:
        return True
    return outcome is False


# ---------- the endpoints the policy does not allow ----------


def url(address, scheme="https"):
    return lambda settings, spy: settings.setattr(config, "OLLAMA_URL", f"{scheme}://{address}")


def host_variable(value):
    return lambda settings, spy: settings.setenv("OLLAMA_HOST", value(spy) if callable(value) else value)


def listed_without_a_token(settings, spy):
    settings.setattr(config, "OLLAMA_URL", f"https://{LAN}:{spy.port}")
    settings.setattr(config, "OLLAMA_TRUSTED_ENDPOINTS", (f"{LAN}:{spy.port}",))


def listed_over_plain_http(settings, spy):
    settings.setattr(config, "OLLAMA_URL", f"http://{LAN}:{spy.port}")
    settings.setattr(config, "OLLAMA_TRUSTED_ENDPOINTS", (f"{LAN}:{spy.port}",))
    settings.setattr(config, "OLLAMA_TOKEN", TOKEN)


DISALLOWED = {
    "a public address": lambda settings, spy: settings.setattr(config, "OLLAMA_URL", f"https://{PUBLIC}:11434"),
    "a public address in OLLAMA_HOST": host_variable(f"http://{PUBLIC}:11434"),
    "a private address that is not listed": lambda settings, spy: settings.setattr(
        config, "OLLAMA_URL", f"https://{LAN}:{spy.port}"
    ),
    "a private address in OLLAMA_HOST (an old deployment)": host_variable(lambda spy: f"http://{LAN}:{spy.port}"),
    "a private address of the list over plain http": listed_over_plain_http,
    "a listed address without a token": listed_without_a_token,
    "a host name": lambda settings, spy: settings.setattr(config, "OLLAMA_URL", "https://ollama.corp.example:11434"),
    "a host name in OLLAMA_HOST (an old deployment)": host_variable("http://ollama.corp.example:11434"),
    "the wildcard address as a destination": lambda settings, spy: settings.setattr(
        config, "OLLAMA_URL", "http://0.0.0.0:11434"
    ),
}


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("case", DISALLOWED)
def test_text_does_not_reach_a_server_the_policy_does_not_allow(case, operation, monkeypatch, egress, spy):
    DISALLOWED[case](monkeypatch, spy)
    assert is_refused(OPERATIONS[operation])
    nothing_reached(egress, spy)


@pytest.mark.parametrize("case", DISALLOWED)
def test_the_application_does_not_start_with_a_server_the_policy_does_not_allow(case, monkeypatch, egress, spy):
    DISALLOWED[case](monkeypatch, spy)
    with pytest.raises(ValueError, match=r"OLLAMA_HOST|RAG_OLLAMA_URL"):
        llm.require_allowed()
    nothing_reached(egress, spy)


@pytest.mark.parametrize("setting,variable", [("EMBED_MODEL", "RAG_EMBED_MODEL"), ("LLM_MODEL", "RAG_LLM")])
def test_the_application_does_not_start_with_a_cloud_model(setting, variable, monkeypatch):
    monkeypatch.setattr(config, setting, "gpt-oss:120b-cloud")
    with pytest.raises(ValueError, match=variable):
        llm.require_allowed()


def test_the_message_says_what_to_change_and_never_calls_it_an_assistant_setting(monkeypatch, spy):
    DISALLOWED["a private address in OLLAMA_HOST (an old deployment)"](monkeypatch, spy)
    with pytest.raises(ValueError) as refused:
        llm.require_allowed()
    message = str(refused.value)
    for word in ("OLLAMA_HOST", "RAG_OLLAMA_TRUSTED_ENDPOINTS", "docs/local-ai-runtime.md"):
        assert word in message
    assert "while the assistant is enabled" not in message


# ---------- the servers it allows ----------


@pytest.fixture
def fake(monkeypatch):
    server = FakeOllama().start()
    yield server
    server.stop()


@pytest.fixture
def lan(monkeypatch, fake, egress, tmp_path):
    """The organisation's own server: listed, over verified HTTPS, with a token. Its TCP address is routed here."""
    authority = Authority()
    (tmp_path / "ca.pem").write_bytes(authority.pem())
    gate = TlsGate(*authority.server(), tmp_path, fake.port, TOKEN).start()
    monkeypatch.setattr(config, "OLLAMA_URL", f"https://{LAN}:{gate.port}")
    monkeypatch.setattr(config, "OLLAMA_TRUSTED_ENDPOINTS", (f"{LAN}:{gate.port}",))
    monkeypatch.setattr(config, "OLLAMA_TOKEN", TOKEN)
    monkeypatch.setattr(config, "OLLAMA_CA_FILE", str(tmp_path / "ca.pem"))
    real = socket.create_connection

    def routed(address, *args, **kwargs):
        egress.made.append((address[0], address[1]))
        if address[0] == LAN:
            address = ("127.0.0.1", address[1])
        elif not str(address[0]).startswith(("127.", "::1")):
            raise AssertionError(f"a connection to {address} was attempted")
        return real(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", routed)
    yield gate
    gate.stop()


def test_loopback_is_allowed_whatever_the_state_of_the_assistant(monkeypatch, fake):
    monkeypatch.setenv("OLLAMA_HOST", fake.url)
    llm.require_allowed()
    assert llm.embed([SECRET]) == [[0.1, 0.2, 0.3]]
    assert question_answered() == "Lola-5G [1]"
    assert health.check_ollama() in ("ok", "models_missing")
    llm.warm_up()
    assert {path for path, _body in fake.requests} >= {
        "/api/show", "/api/embed", "/api/chat", "/api/tags", "/api/generate"
    }


def test_the_same_check_of_the_model_comes_before_every_text_whatever_the_state_of_the_assistant(monkeypatch, fake):
    """Without it, a local name that the server passes on to a cloud service would be spoken to."""
    monkeypatch.setenv("OLLAMA_HOST", fake.url)
    llm.embed([SECRET])
    assert [path for path, _body in fake.requests] == ["/api/show", "/api/embed"]


def test_a_listed_server_over_verified_https_with_a_token_is_allowed_whatever_the_state_of_the_assistant(lan, fake):
    llm.require_allowed()
    assert llm.embed([SECRET]) == [[0.1, 0.2, 0.3]]
    assert question_answered() == "Lola-5G [1]"
    assert health.check_ollama() in ("ok", "models_missing")
    assert lan.seen and all(sent == f"Bearer {TOKEN}" for _method, _path, sent in lan.seen)


def test_a_server_that_redirects_is_not_followed(monkeypatch, fake, egress, spy):
    monkeypatch.setenv("OLLAMA_HOST", fake.url)
    fake.redirect_to = f"http://{PUBLIC}:11434"
    with pytest.raises(llm.LLMError, match="redirect"):
        llm.embed([SECRET])
    nothing_reached(egress, spy)
    assert [path for path, _body in fake.requests] == ["/api/show"]  # the text itself was not even sent here


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_credential_is_an_error_of_its_own_and_not_an_outage(status, monkeypatch, fake):
    monkeypatch.setenv("OLLAMA_HOST", fake.url)
    fake.embed_status = status
    with pytest.raises(llm.LLMAuthFailed):
        llm.embed([SECRET])
    fake.embed_status = 200
    fake.show_status = status
    with pytest.raises(llm.LLMAuthFailed):
        llm.embed([SECRET])


def test_a_cloud_model_is_refused_before_anything_is_sent(monkeypatch, fake):
    monkeypatch.setenv("OLLAMA_HOST", fake.url)
    monkeypatch.setattr(config, "EMBED_MODEL", "some-model:cloud")
    with pytest.raises(llm.LLMNotLocal):
        llm.embed([SECRET])
    with pytest.raises(llm.LLMNotLocal):
        next(llm.chat_stream([{"role": "user", "content": SECRET}], model="big-model-cloud"))
    assert fake.requests == []


def test_a_model_that_the_server_passes_on_is_refused_before_the_text_is_sent(monkeypatch, fake):
    monkeypatch.setenv("OLLAMA_HOST", fake.url)
    fake.show = {"remote_host": "https://ollama.com:443", "remote_model": "x"}
    with pytest.raises(llm.LLMNotLocal):
        llm.embed([SECRET])
    with pytest.raises(llm.LLMNotLocal):
        question_answered()
    assert [path for path, _body in fake.requests] == ["/api/show", "/api/show"]
    assert SECRET not in json.dumps([body for path, body in fake.requests if path != "/api/show"])


@pytest.mark.parametrize("operation", OPERATIONS)
def test_a_proxy_in_the_environment_is_not_used(operation, monkeypatch, fake):
    proxy = recording_proxy()
    try:
        set_proxy(monkeypatch, VARIABLES, f"http://127.0.0.1:{proxy.server_address[1]}")
        monkeypatch.setenv("OLLAMA_HOST", fake.url)
        OPERATIONS[operation]()
        assert proxy.requests() == [] and fake.requests
    finally:
        proxy.stop()


def test_a_proxy_in_the_environment_does_not_carry_text_to_a_server_that_is_not_allowed(monkeypatch, egress, spy):
    proxy = recording_proxy()
    try:
        set_proxy(monkeypatch, VARIABLES, f"http://127.0.0.1:{proxy.server_address[1]}")
        monkeypatch.setenv("OLLAMA_HOST", f"http://{LAN}:11434")
        assert all(is_refused(operation) for operation in OPERATIONS.values())
        assert proxy.requests() == []
        nothing_reached(egress, spy)
    finally:
        proxy.stop()


def test_there_is_no_setting_that_turns_the_judgement_off(monkeypatch, egress, spy):
    for name in dir(config):
        assert not (name.startswith("OLLAMA") and ("INSECURE" in name or "VERIFY" in name or "ALLOW_ANY" in name))
    monkeypatch.setenv("OLLAMA_HOST", f"http://{PUBLIC}:11434")
    monkeypatch.setenv("OLLAMA_INSECURE", "1")
    monkeypatch.setenv("RAG_OLLAMA_VERIFY", "0")
    assert is_refused(worker_embedding)
    nothing_reached(egress, spy)


# ---------- the HTTP interface ----------


@pytest.fixture
def web(repo, qdrant, storage_dir, monkeypatch):
    """The application, started with an allowed model server; then the settings are changed under it, which the
    application must notice at the next request."""
    monkeypatch.setattr(config, "WARMUP", False)
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", False)  # (it needs the connector to start; each test sets its own)
    with TestClient(create_app(repo), base_url=ORIGIN) as client:
        yield client


def test_ask_does_not_reach_a_server_the_policy_does_not_allow(web, monkeypatch, assistant, egress, spy):
    def retrieve(question, repo=None):  # what the real one does first: the question is turned into numbers
        llm.embed([question])
        return [make_hit()]

    monkeypatch.setattr(answer, "retrieve", retrieve)
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", assistant)
    monkeypatch.setenv("OLLAMA_HOST", f"http://{LAN}:{spy.port}")
    response = web.post("/api/ask", json={"question": SECRET})
    assert response.status_code == 503 and SECRET not in response.text
    nothing_reached(egress, spy)


def test_ask_answers_with_an_allowed_server(web, monkeypatch, assistant, fake):
    monkeypatch.setattr(answer, "retrieve", lambda question, repo=None: [make_hit(text="fakt")])
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", assistant)
    monkeypatch.setenv("OLLAMA_HOST", fake.url)
    response = web.post("/api/ask", json={"question": "savol"})
    assert response.status_code == 200 and "Lola" in response.text


def test_readiness_does_not_reach_a_server_the_policy_does_not_allow(web, monkeypatch, assistant, egress, spy):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", assistant)
    monkeypatch.setenv("OLLAMA_HOST", f"http://{LAN}:{spy.port}")
    response = web.get("/readyz")
    assert response.json()["checks"]["ollama"] == "unreachable"
    nothing_reached(egress, spy)


def test_the_application_does_not_start_with_a_server_the_policy_does_not_allow_either(
    repo, qdrant, storage_dir, monkeypatch, egress, spy
):
    monkeypatch.setenv("OLLAMA_HOST", f"http://{LAN}:{spy.port}")
    with pytest.raises(ValueError, match="OLLAMA_HOST"):
        create_app(repo)
    nothing_reached(egress, spy)
