"""M4.5.1.4: no token gets out through anything the application writes about a request to the model server, at any log
level, also when the server sends it back: not a log record, not an exception (its chain, its attributes), not a
traceback, not a warning, not what Python prints on its own when http.client's debug output is on. The server here has
the token and sends it back in every place it can, written plainly, in capitals, URL-encoded and JSON-escaped. Nothing
relies on finding the token in a text: what the server said is not passed on. (docs/local-ai-runtime.md)"""

import http.client
import json
import logging
import traceback
import warnings
from urllib.parse import quote, quote_plus

import pytest

pytest.importorskip("cryptography")

from rag import config, health, llm  # noqa: E402
from tests.tls_support import Authority, RawTlsServer  # noqa: E402

TOKEN = "ot-SENT+INEL/9a4e2b7c1d5f="  # + / = are written differently URL-encoded and JSON-escaped
OTHER = "other-credential-SENTINEL-77aa31"
SHOWN = json.dumps({"details": {}}).encode()
FORMS = (
    TOKEN,
    TOKEN.upper(),
    quote(TOKEN, safe=""),
    quote_plus(TOKEN),
    TOKEN.replace("/", "\\/"),
    "".join(f"\\u{ord(c):04x}" for c in TOKEN),
)
ECHO = " | ".join(FORMS)
SECRETS = [*FORMS, OTHER]


def answer(status="200 OK", headers=(), body=b"{}", length=True):
    head = f"HTTP/1.1 {status}\r\n".encode() + b"".join(h.encode() + b"\r\n" for h in headers)
    if length:
        head += f"Content-Length: {len(body)}\r\n".encode()
    return head + b"Connection: close\r\n\r\n" + body


def chunked(*lines, head="HTTP/1.1 200 OK"):
    body = b"".join(f"{len(line):x}\r\n".encode() + line + b"\r\n" for line in lines)
    return f"{head}\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n".encode() + body


def line(text):
    return (json.dumps({"message": {"role": "assistant", "content": text}, "done": False}) + "\n").encode()


ANSWERS = {
    "echo_in_a_header": answer(headers=[f"X-Echo: {ECHO}"]),
    "echo_as_a_header_name": answer(headers=[f"{TOKEN}: yes"]),
    "credential_headers": answer(
        headers=[
            f"Authorization: Bearer {TOKEN}",
            f"Proxy-Authorization: Basic {OTHER}",
            f"WWW-Authenticate: Bearer realm={OTHER}",
            f"Set-Cookie: session={OTHER}",
        ]
    ),
    "echo_in_the_reason_phrase": answer(status=f"200 {ECHO}"),
    "echo_in_the_status_line": f"HTTP/1.1 200 OK {ECHO}\r\n\r\n".encode(),
    "malformed_status_line": f"HTTP/1.1 abc {ECHO}\r\n\r\n".encode(),
    "unknown_protocol": f"HTTP/9.9 200 {ECHO}\r\n\r\n".encode(),
    "not_http_at_all": f"{ECHO}\r\n\r\n".encode(),
    "malformed_header_line": answer(headers=[f"this is not a header {ECHO}"]),
    "too_long_header": answer(headers=["X-Long: " + "a" * 70000 + ECHO]),
    "401_with_echo": answer(f"401 {ECHO}", [f"X-Echo: {ECHO}"], ECHO.encode()),
    "403_with_echo": answer("403 no", [], json.dumps({"error": ECHO}).encode()),
    "500_body_and_reason": answer(f"500 {ECHO}", [], json.dumps({"error": f"you sent {ECHO}"}).encode()),
    "404_model_not_found": answer("404 Not Found", [], json.dumps({"error": f"model {ECHO} not found"}).encode()),
    "redirect_location": answer("307 moved", [f"Location: http://127.0.0.1/?token={ECHO}"], b""),
    "stream_error_line": chunked(line("a"), (json.dumps({"error": ECHO}) + "\n").encode(), b""),
    "stream_garbage_line": chunked(f"not json {ECHO}\n".encode(), b""),
    "stream_bad_chunk_header": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + f"zz {ECHO}\r\n".encode(),
    # a chunk that is announced longer than what comes before the connection ends: IncompleteRead holds what came
    "stream_cut_off_chunk": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
    + f"{len(ECHO) + 500:x}\r\n".encode()
    + ECHO.encode(),
    "200_not_json": answer(body=f"here is your token {ECHO}".encode()),
    "cut_off_body": answer(headers=[f"Content-Length: {len(ECHO) + 100}"], body=ECHO.encode(), length=False),
}


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    folder = tmp_path_factory.mktemp("hostile-ollama")
    authority = Authority()
    (folder / "ca.pem").write_bytes(authority.pem())
    hostile = RawTlsServer(*authority.server(), folder)
    hostile.ca = str(folder / "ca.pem")
    yield hostile
    hostile.stop()


def serve(server, hostile):
    """The preflight (/api/show) and the liveness probes are answered properly, everything else hostilely."""

    def respond(request):
        if b" /api/show " in request.split(b"\r\n")[0]:
            return answer(body=SHOWN)
        if b" /api/version " in request.split(b"\r\n")[0]:
            return answer(body=b'{"version": "0"}')
        return hostile

    server.respond = respond
    server.requests.clear()


@pytest.fixture(autouse=True)
def settings(server, monkeypatch):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)
    for name, value in (
        ("OLLAMA_URL", f"https://127.0.0.1:{server.port}"),
        ("OLLAMA_TRUSTED_ENDPOINTS", ()),
        ("OLLAMA_TOKEN", TOKEN),
        ("OLLAMA_TOKEN_FILE", ""),
        ("OLLAMA_CA_FILE", server.ca),
        ("OLLAMA_CONNECT_TIMEOUT_S", 5.0),
        ("OLLAMA_PROBE_INTERVAL_S", 0.5),
        ("OLLAMA_UNRESPONSIVE_S", 3.0),
        ("LLM_IDLE_TIMEOUT_S", 5.0),
        ("LLM_FIRST_TOKEN_TIMEOUT_S", 10.0),
        ("EMBED_TIMEOUT_S", 10.0),
    ):
        monkeypatch.setattr(config, name, value)
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    llm.report_refusals(None)
    yield monkeypatch
    llm.report_refusals(None)


def operations():
    return {
        "chat": lambda: "".join(llm.chat_stream([{"role": "user", "content": "question"}], model="m")),
        "embed": lambda: llm.embed(["a passage"]),
        "models": lambda: llm.installed_models(5),
        "readiness": lambda: health.check_ollama(),  # logs what it caught, with the traceback
        "warm_up": lambda: llm.warm_up(),  # logs what it caught
    }


def reachable(error):
    """Everything one can read from an exception: itself, its causes and contexts, its attributes, its traceback."""
    seen, waiting = set(), [error]
    while waiting:
        one = waiting.pop()
        if one is None or id(one) in seen:
            continue
        seen.add(id(one))
        yield f"{type(one).__name__} {one!s} {one!r} {one.args!r}"
        for name in ("line", "version", "partial", "expected", "msg", "doc", "reason", "verify_message"):
            yield str(getattr(one, name, ""))
        waiting += [one.__cause__, one.__context__]
    yield "".join(traceback.format_exception(error))


def run_everything(caplog, capsys):
    caplog.set_level(logging.DEBUG)
    found = []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for name, call in operations().items():
            try:
                call()
            except Exception as error:  # noqa: BLE001
                found += list(reachable(error))
                logging.getLogger("rag.test").exception("what a caller would log about %s", name)
    found += [str(w.message) for w in caught]
    out = capsys.readouterr()
    return "\n".join([*found, caplog.text, out.out, out.err, *(r.getMessage() for r in caplog.records)])


@pytest.mark.parametrize("case", ANSWERS)
@pytest.mark.parametrize("debug_output", [False, True], ids=["normal", "http_client_debug_on"])
def test_nothing_the_server_sends_back_gets_out_in_any_form(server, caplog, capsys, monkeypatch, case, debug_output):
    serve(server, ANSWERS[case])
    if debug_output:  # what Python prints, with print(), when this is switched on, headers and all
        monkeypatch.setattr(http.client.HTTPConnection, "debuglevel", 1)
    written = run_everything(caplog, capsys).lower()
    assert any(f"Bearer {TOKEN}".encode() in request for request in server.requests), "the token was sent"
    for secret in SECRETS:
        assert secret.lower() not in written, (case, secret)


def test_http_client_debug_output_never_shows_the_token_even_when_the_answer_is_fine(
    server, caplog, capsys, monkeypatch
):
    serve(server, chunked(line("fine"), b'{"done": true}\n', b""))
    monkeypatch.setattr(http.client.HTTPConnection, "debuglevel", 1)
    assert operations()["chat"]() == "fine"
    out = capsys.readouterr()
    assert TOKEN not in out.out + out.err + caplog.text


def test_a_failure_while_the_answer_is_read_keeps_neither_words_nor_chain_whatever_http_client_raises(
    server, monkeypatch
):
    """http.client swallows most of what could go wrong while an answer is read; should it ever raise an error that
    quotes the server (as BadStatusLine does for a status line), that error must not get out."""
    serve(server, chunked(line("a"), line("b"), b""))

    def quoting(self, *args, **kwargs):
        raise http.client.BadStatusLine(f"what the server wrote: {ECHO}")

    monkeypatch.setattr(http.client.HTTPResponse, "readline", quoting)
    with pytest.raises(llm.LLMError) as raised:
        operations()["chat"]()
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert TOKEN.lower() not in "".join(reachable(raised.value)).lower()


def test_a_failure_keeps_its_kind_but_not_its_words_or_its_chain(server):
    serve(server, ANSWERS["malformed_status_line"])
    with pytest.raises(llm.LLMError) as raised:
        operations()["models"]()
    assert isinstance(raised.value, llm.LLMUnavailable) and "BadStatusLine" in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_the_words_of_an_error_answer_are_withheld_when_a_token_was_sent(server):
    serve(server, answer("400 bad", [], b'{"error": "vector size 3 expected, SERVER-WORDS"}'))
    with pytest.raises(llm.LLMError) as raised:
        operations()["embed"]()
    assert "SERVER-WORDS" not in "".join(reachable(raised.value)) and "400" in str(raised.value)


def test_a_refused_credential_ends_the_request_and_shows_neither_token_nor_words(server, caplog, capsys):
    serve(server, answer("401 no", [f"X-Echo: {ECHO}"], json.dumps({"error": ECHO}).encode()))
    with pytest.raises(llm.LLMAuthFailed) as raised:
        operations()["chat"]()
    assert "401" in str(raised.value) and raised.value.__cause__ is None
    assert TOKEN.lower() not in "".join(reachable(raised.value)).lower()
