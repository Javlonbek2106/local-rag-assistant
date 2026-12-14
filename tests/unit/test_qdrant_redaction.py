"""M4.5.1.3: no credential gets out through anything the application writes about a Qdrant request, also at DEBUG and
also when the server sends it back: not a log record of any library, not an exception, its chain or its attributes, not
a traceback, not a warning. The server here has the API key and sends it back in every place it can. DEBUG stays DEBUG:
the transport's records are still written, with what happened but not with what was sent. (docs/local-ai-runtime.md)"""

import logging
import sys
import traceback
import warnings
from urllib.parse import quote, quote_plus

import pytest

pytest.importorskip("cryptography")

from qdrant_client import models  # noqa: E402

from rag import backup, config, health, ingest, logredaction, qdrant_endpoint, store, target  # noqa: E402
from tests.qdrant_proxy_support import fake_qdrant  # noqa: E402
from tests.tls_support import Authority, RawTlsServer  # noqa: E402

KEY = "qk-REDACT-SENTINEL-9a4e2b7c1d5f"
OTHER = "other-credential-SENTINEL-77aa31"  # a credential of the server's own, in headers that carry credentials
SECRETS = (KEY, OTHER)
COLLECTION = "documents_v2"
OK_BODY = b'{"result":{"exists":false},"status":"ok","time":0}'


def answer(status="200 OK", headers=(), body=OK_BODY, length=True):
    head = f"HTTP/1.1 {status}\r\n".encode() + b"".join(h.encode() + b"\r\n" for h in headers)
    if length:
        head += f"Content-Length: {len(body)}\r\n".encode()
    return head + b"Connection: close\r\n\r\n" + body


def chunked(chunk_header):
    return b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n" + chunk_header + b"\r\n"


ESCAPED = "".join(f"\\u{ord(c):04x}" for c in KEY).encode()
ANSWERS = {
    "echo_in_a_header": answer(headers=[f"X-Echo: {KEY}"]),
    "echo_as_a_header_name": answer(headers=[f"{KEY}: yes"]),
    "credential_headers": answer(
        headers=[
            f"api-key: {KEY}",
            f"X-Api-Key: {KEY}",
            f"Authorization: Bearer {OTHER}",
            f"Proxy-Authorization: Basic {OTHER}",
            f"WWW-Authenticate: Bearer realm={OTHER}",
            f"Set-Cookie: session={OTHER}",
        ]
    ),
    "echo_in_the_reason_phrase": answer(status=f"200 {KEY}"),
    "echo_in_content_type": answer(headers=[f"Content-Type: {KEY}"]),
    "echo_in_content_encoding": answer(headers=[f"Content-Encoding: {KEY}"]),
    "echo_in_content_length": answer(headers=[f"Content-Length: {KEY}"], length=False),
    "echo_in_transfer_encoding": answer(headers=[f"Transfer-Encoding: {KEY}"]),
    "401_with_echo": answer(f"401 {KEY}", [f"X-Echo: {KEY}", f"WWW-Authenticate: {OTHER}"], KEY.encode()),
    "403_with_echo": answer("403 no", [], f'{{"status":{{"error":"{KEY}"}}}}'.encode()),
    "500_body_and_reason": answer(f"500 {KEY}", [], f'{{"status":{{"error":"you sent {KEY}"}}}}'.encode()),
    "400_body_upper_case": answer("400 bad", [], f'{{"status":{{"error":"{KEY.upper()}"}}}}'.encode()),
    "409_not_json": answer("409 conflict", [], f"you sent {KEY}".encode()),
    "429_retry_after": answer("429 slow down", [f"Retry-After: {KEY}"]),
    "redirect_location": answer("307 moved", [f"Location: http://127.0.0.1/?key={KEY}"], b""),
    "malformed_header_line": answer(headers=[f"this is not a header {KEY}"]),
    "malformed_status_line": f"HTTP/1.1 abc {KEY}\r\n\r\n".encode(),
    "not_http_at_all": f"{KEY}\r\n\r\n".encode(),
    "illegal_chunk_header": chunked(f"zz {KEY}".encode()),
    "200_of_the_wrong_shape": answer(body=f'{{"result":{{"exists":"{KEY}"}},"status":"ok","time":0}}'.encode()),
    "200_in_upper_case": answer(body=f'{{"result":{{"exists":"{KEY.upper()}"}},"status":"ok","time":0}}'.encode()),
    "200_with_escaped_echo": answer(body=b'{"result":{"exists":"' + ESCAPED + b'"},"status":"ok","time":0}'),
    "200_not_json": answer(body=f"here is your key {KEY}".encode()),
    "cut_off_body": answer(headers=[f"Content-Length: {len(KEY) + 100}"], body=KEY.encode(), length=False),
}


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    folder = tmp_path_factory.mktemp("hostile")
    authority = Authority()
    (folder / "ca.pem").write_bytes(authority.pem())
    hostile = RawTlsServer(*authority.server(), folder)
    hostile.ca = str(folder / "ca.pem")
    yield hostile
    hostile.stop()


@pytest.fixture(autouse=True)
def settings(server, monkeypatch):
    for name, value in (
        ("QDRANT_URL", f"https://127.0.0.1:{server.port}"),
        ("QDRANT_TRUSTED_ENDPOINTS", ()),
        ("QDRANT_API_KEY", KEY),
        ("QDRANT_API_KEY_FILE", ""),
        ("QDRANT_CA_FILE", server.ca),
        ("COLLECTION", COLLECTION),
    ):
        monkeypatch.setattr(config, name, value)
    server.requests.clear()
    store.get_client.cache_clear()
    yield monkeypatch
    store.get_client.cache_clear()


def operations(folder):
    url = config.QDRANT_URL
    (folder / "to-upload").write_bytes(b"SNAPSHOT")
    point = models.PointStruct(id=1, vector=[0.1, 0.2], payload={"text": "passage"})
    where = target.Target("postgresql://x@127.0.0.1:1/x", url, COLLECTION, folder)
    return {
        "client": lambda: store.get_client().collection_exists(COLLECTION),
        "upload_points": lambda: ingest._upload(store.get_client(), [point], lambda *_: None),
        "maintenance": lambda: where.qdrant(timeout=5).count(COLLECTION),
        "download": lambda: backup._download_snapshot(url, COLLECTION, "s1", folder / "downloaded"),
        "upload": lambda: backup._upload_snapshot(url, COLLECTION, folder / "to-upload"),
        "version": lambda: backup._qdrant_version(url),
        "readiness": lambda: health.check_qdrant(),  # logs what it caught, with the traceback
        "ensure_collection": lambda: store.ensure_collection(store.get_client(), lambda: 2),
    }


def reachable(error):
    """Everything one can read from an exception: itself, its causes and contexts, and what qdrant-client attaches."""
    seen, waiting = set(), [error]
    while waiting:
        one = waiting.pop()
        if one is None or id(one) in seen:
            continue
        seen.add(id(one))
        yield f"{type(one).__name__} {one!s} {one!r} {one.args!r}"
        for name in ("content", "reason_phrase", "retry_after_s"):
            yield str(getattr(one, name, ""))
        headers = getattr(one, "headers", None)
        if headers is not None:
            yield str(headers.multi_items())
        waiting += [one.__cause__, one.__context__, getattr(one, "source", None)]
    yield "".join(traceback.format_exception(error))


def run_everything(folder, caplog, capsys):
    """Run every operation at DEBUG; return all that was written or could be read afterwards."""
    caplog.set_level(logging.DEBUG)
    found = []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for name, call in operations(folder).items():
            try:
                call()
            except Exception as error:  # noqa: BLE001
                found += list(reachable(error))
                logging.getLogger("rag.test").exception("what a caller would log about %s", name)
    found += [str(w.message) for w in caught]
    out = capsys.readouterr()
    return "\n".join([*found, caplog.text, out.out, out.err, *(r.getMessage() for r in caplog.records)])


@pytest.mark.parametrize("case", ANSWERS)
def test_nothing_the_server_sends_back_gets_into_a_log_an_exception_or_a_warning(
    server, tmp_path, caplog, capsys, case
):
    server.response = ANSWERS[case]
    written = run_everything(tmp_path, caplog, capsys).lower()
    assert server.requests, "the server was reached, with the key"
    assert any(b"api-key: " + KEY.encode() in request for request in server.requests)
    for secret in SECRETS:
        assert secret.lower() not in written, case


def test_the_transport_still_logs_at_debug_what_happened_but_not_what_was_sent(server, tmp_path, caplog, capsys):
    server.response = ANSWERS["echo_in_a_header"]
    run_everything(tmp_path, caplog, capsys)
    records = [r for r in caplog.records if r.name.startswith("httpcore.") and r.levelno == logging.DEBUG]
    messages = {r.getMessage() for r in records}
    assert any(m.startswith("receive_response_headers.complete") for m in messages)
    assert any(m.startswith("send_request_headers.started") for m in messages)
    assert all(r.args in (None, ()) and "x-echo" not in r.getMessage().lower() for r in records)


def test_a_failure_keeps_its_kind_but_not_its_words_or_its_chain(server, tmp_path, caplog, capsys):
    server.response = ANSWERS["malformed_header_line"]
    caplog.set_level(logging.DEBUG)
    with pytest.raises(Exception) as raised:  # noqa: B017
        store.get_client().collection_exists(COLLECTION)
    import httpx

    source = raised.value.source
    assert isinstance(source, httpx.RemoteProtocolError) and "withheld" in str(source)
    assert source.__cause__ is None and source.__context__ is None
    assert any("exception=RemoteProtocolError" in r.getMessage() for r in caplog.records)


def test_the_words_of_an_error_answer_are_withheld_when_a_key_was_sent(server, tmp_path):
    server.response = answer("400 bad", [], b'{"status":{"error":"vector size 3 expected, SERVER-WORDS"}}')
    with pytest.raises(Exception) as raised:  # noqa: B017
        store.get_client().collection_exists(COLLECTION)
    assert raised.value.status_code == 400 and "SERVER-WORDS" not in "".join(reachable(raised.value))
    assert b"withheld" in raised.value.content


def test_without_a_key_the_words_of_an_error_answer_are_kept(monkeypatch, tmp_path):
    plain = fake_qdrant(folder=tmp_path)
    plain.error_status = 400
    try:
        monkeypatch.setattr(config, "QDRANT_URL", f"http://127.0.0.1:{plain.server_address[1]}")
        monkeypatch.setattr(config, "QDRANT_API_KEY", "")
        store.get_client.cache_clear()
        with pytest.raises(Exception) as raised:  # noqa: B017
            store.get_client().collection_exists(COLLECTION)
    finally:
        plain.stop()
    assert b"bad key: None" in raised.value.content  # what the fake says: nothing was sent that could be repeated


def test_a_wait_time_the_server_asks_for_is_still_heard(server):
    server.response = answer("429 slow down", ["Retry-After: 7"], b'{"status":{"error":"busy"}}')
    with pytest.raises(Exception) as raised:  # noqa: B017
        store.get_client().collection_exists(COLLECTION)
    assert int(raised.value.retry_after_s) == 7


SPECIAL = "qk-SPECIAL+KEY/9a4e2b7c1d5f=&x"  # written differently when URL-encoded or JSON-escaped


@pytest.mark.parametrize(
    "form",
    [
        SPECIAL,
        SPECIAL.upper(),
        quote(SPECIAL, safe=""),
        quote_plus(SPECIAL),
        quote(SPECIAL, safe="").lower(),
        SPECIAL.replace("/", "\\/"),
    ],
    ids=["plain", "upper", "url", "url_plus", "url_lower", "json_solidus"],
)
def test_an_answer_that_repeats_the_key_in_any_of_its_written_forms_is_refused(server, settings, tmp_path, form):
    settings.setattr(config, "QDRANT_API_KEY", SPECIAL)
    server.response = answer(body=f'{{"result":{{"exists":"{form}"}},"status":"ok","time":0}}'.encode())
    with pytest.raises(Exception) as raised:  # noqa: B017
        store.get_client().collection_exists(COLLECTION)
    assert "repeats the API key" in "".join(reachable(raised.value))
    assert form.lower() not in "".join(reachable(raised.value)).lower()


def test_a_compressed_answer_is_still_read(server):
    import gzip

    body = gzip.compress(b'{"result":{"exists":true},"status":"ok","time":0}')
    server.response = answer(headers=["Content-Type: application/json", "Content-Encoding: gzip"], body=body)
    assert store.get_client().collection_exists(COLLECTION) is True


def test_a_compressed_answer_that_repeats_the_key_is_refused(server, tmp_path, caplog, capsys):
    import gzip

    body = gzip.compress(f'{{"result":{{"exists":"{KEY}"}},"status":"ok","time":0}}'.encode())
    server.response = answer(headers=["Content-Encoding: gzip"], body=body)
    written = run_everything(tmp_path, caplog, capsys)
    assert KEY not in written and "repeats the API key" in written


def test_a_tls_failure_names_neither_the_key_nor_the_certificate_files(server, settings, tmp_path, caplog, capsys):
    other = tmp_path / "SECRET-CA-FILE-NAME.pem"
    other.write_bytes(Authority("somebody else").pem())
    settings.setattr(config, "QDRANT_CA_FILE", str(other))
    server.response = ANSWERS["echo_in_a_header"]
    written = run_everything(tmp_path, caplog, capsys)
    assert "TLS with Qdrant failed" in written and server.requests == []
    for hidden in (KEY, "SECRET-CA-FILE-NAME", "BEGIN CERTIFICATE", "PRIVATE KEY"):
        assert hidden not in written


def test_a_trace_callback_a_caller_adds_never_sees_the_headers(server):
    server.response = ANSWERS["echo_in_a_header"]
    seen = []
    with qdrant_endpoint.http_client(config.QDRANT_URL, timeout=5) as client:
        client.get(config.QDRANT_URL + "/", extensions={"trace": lambda name, info: seen.append((name, info))})
    assert seen == []


@pytest.mark.parametrize("case", ANSWERS)
@pytest.mark.parametrize("path", ["/", "/collections/c/snapshots/s1"])  # an ordinary request and a snapshot download
def test_what_a_caller_can_read_of_an_answer_besides_its_body_holds_no_credential(server, case, path):
    server.response = ANSWERS[case]
    with qdrant_endpoint.http_client(config.QDRANT_URL, timeout=5) as client:
        try:
            with client.stream("GET", config.QDRANT_URL + path) as response:
                shown = f"{response.headers.multi_items()} {response.reason_phrase} {response.extensions}"
        except Exception as error:  # noqa: BLE001
            shown = "".join(reachable(error))
    for secret in SECRETS:
        assert secret.lower() not in shown.lower(), case


# ---------- the log guard itself ----------


@pytest.fixture
def record_factory():
    """Puts the process's record factory back after a test that replaces it."""
    before = logging.getLogRecordFactory()
    yield
    logging.setLogRecordFactory(before)


def test_control_without_the_guard_debug_would_write_what_the_server_sent(
    server, tmp_path, caplog, capsys, monkeypatch, record_factory
):
    """The tests above can see a leak: with the guard taken away the same run shows it."""
    monkeypatch.setattr(logredaction, "ensure", lambda: True)
    logging.setLogRecordFactory(logging.LogRecord)
    server.response = ANSWERS["echo_in_a_header"]
    assert KEY in run_everything(tmp_path, caplog, capsys)


def test_a_factory_put_in_its_place_by_something_else_is_guarded_again_before_the_next_request(
    server, tmp_path, caplog, capsys, record_factory
):
    logging.setLogRecordFactory(logging.LogRecord)  # as a library that does not keep the previous one would
    server.response = ANSWERS["echo_in_a_header"]
    assert KEY not in run_everything(tmp_path, caplog, capsys)


def test_a_factory_that_was_there_before_keeps_working(record_factory):
    def theirs(*args, **kwargs):
        record = logging.LogRecord(*args, **kwargs)
        record.their_mark = "kept"
        return record

    logging.setLogRecordFactory(theirs)
    assert logredaction.ensure() is True
    record = logging.getLogger("httpcore.http11").makeRecord(
        "httpcore.http11", logging.DEBUG, "f", 1, f"x.complete return_value={KEY!r}", (), None
    )
    assert record.their_mark == "kept" and KEY not in record.getMessage()


@pytest.mark.parametrize("name", ["httpcore", "httpcore.http11", "httpcore.connection", "httpcore.a_new_one.deeper"])
@pytest.mark.parametrize(
    "message,args",
    [
        (f"receive_response_headers.complete return_value=(200, {KEY!r})", ()),
        ("receive_response_headers.complete %s %r", (KEY, KEY)),
        (f"{KEY}", ()),
        (f"x.failed exception={KEY}", ()),
        (ValueError(KEY), ()),
    ],
)
def test_every_record_of_the_transport_library_is_cut_down_whatever_its_form(name, message, args):
    try:
        raise ValueError(KEY)
    except ValueError:
        info = sys.exc_info()
    record = logging.getLogger(name).makeRecord(name, logging.DEBUG, "f", 1, message, args, info, sinfo=KEY)
    shown = logging.Formatter("%(message)s %(exc_text)s %(stack_info)s").format(record)
    assert KEY not in shown and record.exc_info is None and "withheld" in shown


def test_other_records_are_left_alone():
    record = logging.getLogger("rag.something").makeRecord(
        "rag.something", logging.DEBUG, "f", 1, "value %s", ("kept",), None
    )
    assert record.getMessage() == "value kept"
    also = logging.getLogger("httpcorexyz").makeRecord("httpcorexyz", 10, "f", 1, "kept too", (), None)
    assert also.getMessage() == "kept too"


def test_a_guard_that_fails_withholds_the_record_and_never_falls_back_to_the_original(monkeypatch):
    def broken(message):
        raise RuntimeError("bug")

    monkeypatch.setattr(logredaction, "_event", broken)
    record = logging.getLogger("httpcore.http11").makeRecord(
        "httpcore.http11", logging.DEBUG, "f", 1, f"x.complete return_value={KEY!r}", (), None
    )
    assert KEY not in record.getMessage() and "withheld" in record.getMessage()


def test_when_the_guard_cannot_be_put_in_place_nothing_is_sent(server, monkeypatch, record_factory):
    logging.setLogRecordFactory(logging.LogRecord)
    monkeypatch.setattr(logging, "setLogRecordFactory", lambda factory: None)
    server.response = ANSWERS["echo_in_a_header"]
    with pytest.raises(Exception) as raised:  # noqa: B017
        store.get_client().collection_exists(COLLECTION)
    source = getattr(raised.value, "source", raised.value)
    assert isinstance(source, qdrant_endpoint.QdrantNotAllowed) and "log" in str(source)
    assert server.requests == []
