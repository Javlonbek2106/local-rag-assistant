"""The local Ollama server: embeddings and the streamed answer.

Plain HTTP (http.client), not the `ollama` package, for three things the package cannot do:

- Cancellation. A question whose client has gone away must stop the generation at once (Ollama keeps generating for
  nobody otherwise, and everything behind it waits). A `Scope` collects the sockets of the calls made while it is bound
  to a thread; `Scope.cancel()` from another thread shuts them down, which wakes the blocked reader immediately, and
  Ollama stops generating as soon as it sees the connection close.
- Timeouts that tell "slow" from "dead". Ollama only starts its response with the first token, which can take over
  30 s (loading the model, reading the prompt), so a plain read timeout would kill good requests. While waiting, a
  cheap /api/version request asks whether Ollama is alive at all (it answers within milliseconds even while busy);
  no sign of life for OLLAMA_UNRESPONSIVE_S is an error, a live but slow answer may take up to the long limits.
- Limits on the output and on how long a model stays loaded (num_predict, keep_alive).

Errors are LLMUnavailable (not running, or not answering), LLMTimeout (alive but too slow), LLMCancelled (the caller
went away) and LLMError (anything else Ollama reports); the API turns them into 503 / 504 / nothing / 503.

Every connection is judged first (rag/ollama_endpoint.py), goes to the judged ADDRESS and, over https, verifies the
certificate and carries the bearer token. That holds for everything sent to Ollama - the worker's embeddings, the
questions, the readiness check, the warm-up - and has nothing to do with whether the assistant is enabled. Refusals are
LLMNotLocal, LLMTLSFailed and LLMAuthFailed; none of them is retried, and there is no other server, protocol or model to
go to instead.
"""
import http.client
import json
import logging
import os
import re
import select
import socket
import ssl
import threading
import time
from contextlib import contextmanager

from rag import config, ollama_endpoint
from rag.auth import events as security_log

log = logging.getLogger(__name__)
HEADERS = {"Content-Type": "application/json"}
CANCEL_CHECK_S = 0.1  # how often a wait over TLS looks for a cancellation
SENDS_TEXT = frozenset({"/api/chat", "/api/embed", "/api/generate"})  # the requests that carry a model and a text


class LLMError(Exception):
    """Ollama refused or failed the request (for example the model is not installed)."""


class LLMUnavailable(LLMError):
    """Ollama is not running, or does not answer."""


class LLMTimeout(LLMError):
    """Ollama is alive but did not produce the answer in time."""


class LLMCancelled(LLMError):
    """The caller went away; the work was stopped on purpose."""


class LLMNotLocal(LLMError):
    """Local-only mode (rag/ollama_endpoint.py) refused the model server or the model: no text was sent to it."""


class LLMTLSFailed(LLMError):
    """TLS with the model server failed, usually its certificate: nothing was sent to it, the token neither."""


class LLMAuthFailed(LLMError):
    """The model server, or the proxy in front of it, refused the credential."""


_reporter = None


def report_refusals(reporter=None, clock=time.monotonic):
    """`reporter(reason)` is told of every refusal of local-only mode, by a fixed word (the reasons of
    EVENTS["model_endpoint_refused"] in rag/auth/events.py). None: they are written into this process's own security
    log, at most once a minute per reason, its directory made at the first one. So every process that talks to the
    model server (web server, worker, command line) records them with nothing to set up; the web server with the
    connector hands over the connector's own log."""
    global _reporter
    _reporter = reporter or security_log.refusal_recorder(
        security_log.SecurityLog(), "model_endpoint_refused", clock=clock
    )


report_refusals()


def _refused(reason, error):
    """`error`, after it was reported; reporting never changes or delays the refusal."""
    reporter = _reporter
    if reporter:
        try:
            reporter(reason)
        except Exception as failed:  # noqa: BLE001 - its words can hold a path or an address: only the kind is said
            log.warning("a refusal of the model server could not be recorded (%s)", type(failed).__name__)
    return error


def ollama_base():
    host = os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434"
    host = host.rstrip("/")
    if "://" not in host:
        host = f"http://{host}"
    if not re.search(r":\d+$", host):
        host += ":11434"
    return host


# ---------- cancellation ----------

class Scope:
    """What one request (a question) is doing with Ollama, so that another thread can stop it.

    Bind it to the thread that does the work (`with bind(scope):`); every call that thread makes registers its socket
    here. `cancel()` may be called from any thread, any number of times. `truncated` is set when the last answer
    stopped at the num_predict limit instead of finishing.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._sockets = []
        self.cancelled = False
        self.truncated = False

    def attach(self, sock):
        with self._lock:
            if self.cancelled:
                raise LLMCancelled("so'rov bekor qilindi")
            self._sockets.append(sock)

    def detach(self, sock):
        with self._lock:
            if sock in self._sockets:
                self._sockets.remove(sock)

    def cancel(self):
        with self._lock:
            self.cancelled = True
            sockets = list(self._sockets)
        log.info("cancelling a request: %d open connection(s) to Ollama", len(sockets))
        for sock in sockets:
            _shut(sock)


def _shut(sock):
    """Wake whoever is blocked reading `sock`; its owner closes it. (For a TLS socket too the plain shutdown is used:
    SSLSocket.shutdown also drops the TLS state under the reader, which would then read raw bytes.)"""
    try:
        if isinstance(sock, ssl.SSLSocket):
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        else:
            sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


_bound = threading.local()


@contextmanager
def bind(scope):
    """Make `scope` the one calls made by this thread register with."""
    previous = getattr(_bound, "scope", None)
    _bound.scope = scope
    try:
        yield scope
    finally:
        _bound.scope = previous


def _scope():
    return getattr(_bound, "scope", None)


def current_scope():
    """The scope bound to this thread, or None (for callers that must read `truncated` after a call)."""
    return _scope()


# ---------- one HTTP call ----------

def local_server():
    """The server local-only mode may talk to right now (ollama_endpoint.Server), judged from the settings as they are
    at this moment; ollama_endpoint.NotLocal or ValueError when there is none."""
    return ollama_endpoint.connection(
        config.OLLAMA_TRUSTED_ENDPOINTS,
        url=config.OLLAMA_URL,
        token=config.OLLAMA_TOKEN,
        token_file=config.OLLAMA_TOKEN_FILE,
        ca_file=config.OLLAMA_CA_FILE,
    )


GLOBAL_MODELS = {"EMBED_MODEL": "RAG_EMBED_MODEL", "LLM_MODEL": "RAG_LLM"}  # what the worker and /api/ask send text to


def require_allowed():
    """Refuse to start with a model server or a model the policy does not allow (the worker and the web server call it
    first). Nothing is connected to. ValueError, in words that say what to change."""
    for name, variable in GLOBAL_MODELS.items():
        if ollama_endpoint.cloud_name(getattr(config, name)):
            raise ValueError(f"{variable} is a cloud model ({getattr(config, name)}); only local models are used")
    try:
        local_server()  # address, protocol, certificate authority and credential
    except ollama_endpoint.NotLocal as refused:
        setting = "RAG_OLLAMA_URL" if config.OLLAMA_URL else "OLLAMA_HOST"
        raise _refused("not_local", ValueError(
            f"{setting} is not allowed: {refused}. Ollama is used on this computer (127.0.0.1) or on a server of the "
            "local network that is listed in RAG_OLLAMA_TRUSTED_ENDPOINTS and spoken to over verified HTTPS with "
            "RAG_OLLAMA_TOKEN; this holds whether the assistant is enabled or not (docs/local-ai-runtime.md)"
        )) from None
    except ValueError as refused:  # a setting that cannot be used (a token that is not one, a file that cannot be read)
        raise _refused("not_local", refused) from None


def _server():
    """The server of the next connection: its addresses are judged ADDRESSES, judged anew for every connection."""
    try:
        return local_server()
    except (ollama_endpoint.NotLocal, ValueError) as refused:
        message = f"Faqat mahalliy rejim: model serveri ruxsat etilmagan ({refused})"
        raise _refused("not_local", LLMNotLocal(message)) from None


class _PlainConnection(http.client.HTTPConnection):
    """http.client with its debug output off, whatever is set on the class: switched on, Python prints every request
    header (the token) and every response header with print(), at no log level."""

    debuglevel = 0


class _TLSConnection(_PlainConnection):
    """HTTPS to a judged ADDRESS: the TCP connection goes there and nowhere else, and the certificate must be valid for
    `name`, the address or "localhost" as it was configured. Nothing is sent before it has verified."""

    default_port = 443

    def __init__(self, address, port, name, context, timeout):
        super().__init__(address, port, timeout=timeout)
        self._name, self._context = name, context

    def connect(self):
        super().connect()
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self._name)


def _connect(timeout):
    server = _server()
    endpoint = server.endpoint
    failure = None
    for address in endpoint.addresses:  # (http.client uses no proxy and follows no redirect)
        if server.context is None:
            conn = _PlainConnection(address, endpoint.port, timeout=timeout)
        else:
            conn = _TLSConnection(address, endpoint.port, endpoint.host, server.context, timeout)
        try:
            conn.connect()
            break
        except ssl.SSLError as error:  # not "try another way": a server that does not verify is not spoken to
            conn.close()
            why = getattr(error, "verify_message", None) or error.reason or type(error).__name__
            message = f"Ollama serveri bilan TLS tekshiruvi o'tmadi ({server.url}): {why}"
            raise _refused("tls_failed", LLMTLSFailed(message)) from None
        except OSError as error:
            failure = error
    else:
        down = LLMUnavailable(f"Ollama bilan aloqa yo'q ({server.url}). Ollama ishlayaptimi?")
        raise _refused("connection_failed", down) from failure
    conn.token = server.token  # None unless this is a verified TLS connection
    conn.channel = conn.sock  # kept: http.client forgets the socket when the answer says "Connection: close"
    scope = _scope()
    if scope:
        try:
            scope.attach(conn.sock)
        except LLMCancelled:
            conn.close()
            raise
    return conn


def _send(conn, method, path, body=None):
    headers = dict(HEADERS) if body is not None else {}
    if conn.token:
        headers["Authorization"] = f"Bearer {conn.token}"
    conn.request(method, path, body, headers)


def _close(conn):
    scope = _scope()
    if scope:
        scope.detach(conn.channel)
    conn.close()


def _alive():
    """Does Ollama answer a trivial request right now? (It does, within milliseconds, even while generating.)"""
    try:
        conn = _connect(min(config.OLLAMA_PROBE_INTERVAL_S, config.OLLAMA_CONNECT_TIMEOUT_S))
    except LLMUnavailable:
        return False
    try:
        _send(conn, "GET", "/api/version")
        response = conn.getresponse()
        if response.status in (401, 403):
            _check_status(conn, response)  # a refused credential ends the request; it is not "no sign of life"
        return response.status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        _close(conn)


def _await_start(conn, limit_s):
    """Wait until Ollama starts answering `conn`'s request. Raises LLMUnavailable when there is no sign of life for
    OLLAMA_UNRESPONSIVE_S, LLMTimeout after `limit_s` of a live but slow Ollama, LLMCancelled if the scope is
    cancelled."""
    scope = _scope()
    started = last_alive = time.monotonic()
    while True:
        now = time.monotonic()
        if now - started >= limit_s:
            raise LLMTimeout(f"Ollama {limit_s:g} soniyada javob bermadi (model juda sekin ishlayapti)")
        try:
            wait = min(config.OLLAMA_PROBE_INTERVAL_S, limit_s - (now - started))
            ready, _, _ = select.select([conn.sock], [], [], wait)
        except (OSError, ValueError):
            ready = [conn.sock]  # the socket was shut down under us: reading it will say why
        if scope and scope.cancelled:
            raise LLMCancelled("so'rov bekor qilindi")
        if ready:
            return
        if _alive():
            last_alive = time.monotonic()
        elif time.monotonic() - last_alive >= config.OLLAMA_UNRESPONSIVE_S:
            raise LLMUnavailable(f"Ollama {config.OLLAMA_UNRESPONSIVE_S:g} soniyadan beri hech qanday javob bermayapti")


def _start(path, payload, limit_s):
    """Send a POST and wait for the response to start. Returns (connection, response); the caller closes it."""
    if path in SENDS_TEXT:
        _require_local_model(payload.get("model"))
    conn = _connect(config.OLLAMA_CONNECT_TIMEOUT_S)
    try:
        _send(conn, "POST", path, json.dumps(payload))
        if isinstance(conn, _TLSConnection):
            response = _response_over_tls(conn, limit_s)
            conn.channel.settimeout(config.LLM_IDLE_TIMEOUT_S)
        else:
            _await_start(conn, limit_s)
            conn.channel.settimeout(config.LLM_IDLE_TIMEOUT_S)
            response = conn.getresponse()
        _check_status(conn, response)
        return conn, response
    except BaseException as error:
        _close(conn)
        if isinstance(error, (OSError, http.client.HTTPException)) and not isinstance(error, LLMError):
            failed = _transport_error(error)
        else:
            raise
    raise failed  # outside the except block: what http.client raised is neither the cause nor the context


def _response_over_tls(conn, limit_s):
    """conn.getresponse() with the waiting rules of _await_start. Over TLS the socket cannot be watched with select():
    TLS 1.3 sends records of its own (session tickets) first, so it is readable long before the answer starts. So a
    helper thread reads the start of the answer while this one watches the clock, Ollama and cancellation. When this one
    gives up it returns at once and shuts the connection down, which tells the server to stop. On Windows that does not
    wake the helper: it ends when the server closes the connection, at the latest at the socket timeout."""
    scope = _scope()
    done, outcome = threading.Event(), []

    def read():
        try:
            outcome.append((conn.getresponse(), None))
        except BaseException as error:  # noqa: BLE001 - raised again by the waiting thread
            outcome.append((None, error))
        finally:
            done.set()

    conn.channel.settimeout(limit_s + config.OLLAMA_PROBE_INTERVAL_S)  # a backstop for a helper left behind
    threading.Thread(target=read, name="ollama-wait", daemon=True).start()
    started = last_alive = probed = time.monotonic()
    try:
        while True:
            answered = done.wait(CANCEL_CHECK_S)
            if scope and scope.cancelled:
                raise LLMCancelled("so'rov bekor qilindi")
            if answered:
                break
            now = time.monotonic()
            if now - started >= limit_s:
                raise LLMTimeout(f"Ollama {limit_s:g} soniyada javob bermadi (model juda sekin ishlayapti)")
            if now - probed >= config.OLLAMA_PROBE_INTERVAL_S:
                if _alive():
                    last_alive = time.monotonic()
                elif time.monotonic() - last_alive >= config.OLLAMA_UNRESPONSIVE_S:
                    raise LLMUnavailable(
                        f"Ollama {config.OLLAMA_UNRESPONSIVE_S:g} soniyadan beri hech qanday javob bermayapti"
                    )
                probed = time.monotonic()
    except BaseException:
        _shut(conn.channel)
        raise
    response, error = outcome[0]
    if error:
        raise error
    return response


def _require_local_model(model):
    """Before any text is sent: this model is run by this server itself. A local Ollama can pass a model on to a remote
    service, also under a local looking name, and says so when it is asked about the model (the name alone does not)."""
    if ollama_endpoint.cloud_name(model):
        raise _refused("not_local", LLMNotLocal(f"Faqat mahalliy rejim: {model} bulut modeli"))
    described = _call("/api/show", {"model": model}, config.OLLAMA_UNRESPONSIVE_S)
    if not isinstance(described, dict) or described.get("remote_host") or described.get("remote_model"):
        raise _refused("not_local", LLMNotLocal(f"Faqat mahalliy rejim: {model} modeli boshqa serverga yuboriladi"))


def installed_models(timeout):
    """The names of the models the server has (GET /api/tags), over the same guarded connection as everything else."""
    conn = _connect(timeout)
    try:
        _send(conn, "GET", "/api/tags")
        response = conn.getresponse()
        _check_status(conn, response)
        return [model["name"] for model in json.loads(response.read()).get("models", [])]
    except (OSError, http.client.HTTPException) as error:
        failed = _transport_error(error)
    except ValueError:
        failed = _unreadable()
    finally:
        _close(conn)
    raise failed


def _unreadable():
    """What a malformed answer comes to: its words (a JSONDecodeError holds the whole text) are not passed on."""
    return LLMError("Ollama javobi tushunarsiz (JSON emas): tafsilotlar yashirin")


def _transport_error(error):
    scope = _scope()
    if scope and scope.cancelled:
        return LLMCancelled("so'rov bekor qilindi")
    if isinstance(error, TimeoutError):
        return LLMTimeout("Ollama javobni yuborishni to'xtatdi")
    return LLMUnavailable(f"Ollama ulanishni uzdi ({type(error).__name__})")


def _check_status(conn, response):
    """Anything but 200 is a failure. A redirect is one too: it is never followed."""
    if response.status == 200:
        return
    if response.status in (401, 403):
        message = f"Ollama serveri kirishni rad etdi (HTTP {response.status}). RAG_OLLAMA_TOKEN ni tekshiring."
        raise _refused("auth_failed", LLMAuthFailed(message))
    if 300 <= response.status < 400:
        message = f"Ollama xatosi (HTTP {response.status}): redirect hech qachon bajarilmaydi"
        raise _refused("redirect_rejected", LLMError(message))
    if conn.token:  # what stands in front of a server given a credential may repeat it: none of its words are passed on
        raise LLMError(f"Ollama xatosi (HTTP {response.status})")
    raise LLMError(_error_text(response))


def _error_text(response):
    try:
        body = json.loads(response.read() or b"{}")
        message = body.get("error") if isinstance(body, dict) else None
    except (ValueError, OSError, http.client.HTTPException):
        message = None
    return f"Ollama xatosi (HTTP {response.status}): {message or response.reason}"


def _call(path, payload, limit_s):
    """A request with one JSON answer."""
    conn, response = _start(path, payload, limit_s)
    try:
        conn.channel.settimeout(limit_s)
        return json.loads(response.read())
    except (OSError, http.client.HTTPException) as error:
        failed = _transport_error(error)
    except ValueError:
        failed = _unreadable()
    finally:
        _close(conn)
    raise failed


# ---------- what the rest of the program uses ----------

def embed(texts):
    vectors = []
    for i in range(0, len(texts), config.EMBED_BATCH):
        answer = _call("/api/embed", {"model": config.EMBED_MODEL, "input": texts[i : i + config.EMBED_BATCH],
                                      "keep_alive": config.OLLAMA_KEEP_ALIVE}, config.EMBED_TIMEOUT_S)
        vectors += answer["embeddings"]
    return vectors


def chat_stream(messages, *, model=None, num_ctx=None, num_predict=None, response_format=None):
    """Yield the answer text piece by piece.

    Ends when the model finishes or reaches the output limit (then the bound scope's `truncated` is set). Closing the
    generator, or cancelling the bound scope, closes the connection, which makes Ollama stop generating.

    The keyword arguments are for callers that are not the question answerer (the SQL generator of M4.3 uses another
    model, window and output limit, and asks for JSON): left out, the answer settings apply exactly as before.
    """
    payload = {"model": model or config.LLM_MODEL, "messages": messages, "stream": True,
               "keep_alive": config.OLLAMA_KEEP_ALIVE,
               "options": {"temperature": 0, "num_ctx": num_ctx or config.LLM_NUM_CTX,
                           "num_predict": num_predict or config.LLM_NUM_PREDICT}}
    if response_format:
        payload["format"] = response_format
    scope = _scope()
    started = time.monotonic()
    # Ollama starts its response with the first token, so this is also the first-token wait
    conn, response = _start("/api/chat", payload, config.LLM_FIRST_TOKEN_TIMEOUT_S)
    try:
        while True:
            try:
                line = response.readline()
                failed = None
            except (OSError, http.client.HTTPException) as error:
                failed = _transport_error(error)
            if failed:
                raise failed
            if not line:  # the connection ended without "done"
                raise (LLMCancelled("so'rov bekor qilindi") if scope and scope.cancelled
                       else LLMUnavailable("Ollama javobni to'liq yubormasdan ulanishni uzdi"))
            try:
                data = json.loads(line)
            except ValueError:
                data = None
            if not isinstance(data, dict):
                raise _unreadable()
            if data.get("error"):
                raise LLMError("Ollama xatosi" if conn.token else f"Ollama xatosi: {data['error']}")
            piece = (data.get("message") or {}).get("content")
            if piece:
                yield piece
            if data.get("done"):
                if scope:
                    scope.truncated = data.get("done_reason") == "length"
                return
            if time.monotonic() - started > config.LLM_TOTAL_TIMEOUT_S:
                raise LLMTimeout(f"Javob {config.LLM_TOTAL_TIMEOUT_S:g} soniyada tugamadi")
    finally:
        _close(conn)


def warm_up():
    """Load both models and keep them loaded, so the first question does not wait for it. A failure only means the first
    question is slower (or reports Ollama's problem itself), so it is logged and not raised. With the assistant enabled,
    its two models (planner and wording) are loaded too, each with the window its chat requests use. Every request is
    judged by the same local-only rule as any other."""
    steps = [
        ("/api/embed", {"model": config.EMBED_MODEL, "input": "isitish", "keep_alive": config.OLLAMA_KEEP_ALIVE}),
        ("/api/generate", {"model": config.LLM_MODEL, "keep_alive": config.OLLAMA_KEEP_ALIVE, "stream": False}),
    ]
    if config.ASSISTANT_ENABLED:  # each of its models apart, so that one that will not load does not stop the other
        for model in dict.fromkeys([config.ASSISTANT_PLANNER_MODEL, config.ASSISTANT_SYNTHESIS_MODEL]):
            steps.append(("/api/generate", {"model": model, "keep_alive": config.OLLAMA_KEEP_ALIVE, "stream": False,
                                            "options": {"num_ctx": config.LLM_NUM_CTX}}))
    for path, payload in steps:
        try:
            _call(path, payload, config.LLM_FIRST_TOKEN_TIMEOUT_S)
            log.info("warm-up: %s loaded", payload["model"])
        except LLMError as error:
            log.warning("warm-up of %s failed: %s", payload["model"], error)
