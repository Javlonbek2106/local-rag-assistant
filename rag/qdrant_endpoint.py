"""Which Qdrant this application may talk to (roadmap M4.5.1.2, docs/local-ai-runtime.md), and the only way it does.

The requests carry the text of every passage, so the policy is always in force, whether the assistant is enabled or not,
and no setting turns it off. Accepted:

- this computer: a loopback address written as an address (127.0.0.0/8, ::1), or `localhost` when everything it
  resolves to is loopback; over http or https;
- the organisation's server on the local network: an exact private address and port listed on purpose in
  RAG_QDRANT_TRUSTED_ENDPOINTS, ONLY over https with a certificate that verifies for that address, and ONLY with an
  API key.

Refused: every public address (one cannot even be listed), every other private address, every other host name (it is
not looked up: a name can be pointed anywhere), and 0.0.0.0 / :: (what a server binds to, not a place to connect to).

Every request goes through PolicyTransport: it judges the settings as they are at that moment, connects to the judged
address and nothing else, never through a proxy, sends the key only over verified https, follows no redirect and ends
at a refused key. client() and http_client() are the only ways this application talks to Qdrant.

Nothing the server sends can carry the key out (M4.5.1.3): only a few headers with plain values and no reason phrase are
passed on, the words of an error answer are withheld when a key was sent, an answer that repeats the key is refused, a
failure of the connection keeps its kind but not its words or its chain (they quote the server), and the transport
library's own log records are cut down (rag/logredaction.py). Every refusal is recorded in the security log by one fixed
reason (audit_to)."""

import json
import logging
import os
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from typing import NamedTuple
from urllib.parse import quote, quote_plus, urlsplit

import httpx
from qdrant_client import QdrantClient

from rag import config, logredaction, netpolicy
from rag.auth import events as security_log

log = logging.getLogger(__name__)
AUDIT_EVENT = "qdrant_endpoint_refused"
DEFAULT_PORT = 6333
API_KEY = re.compile(r"[\x21-\x7e]{16,4096}")  # printable ASCII without spaces: nothing else can get into the header


class QdrantRefused(ValueError):
    """The policy did not let a request happen, or ended it. The text never holds a key, a password, a path of a secret
    file or anything the server said."""


class QdrantNotAllowed(QdrantRefused):
    """The address, the settings or a redirect are not allowed."""


class QdrantTLSFailed(QdrantRefused):
    """TLS failed, usually the certificate: nothing was sent, the key neither."""


class QdrantAuthFailed(QdrantRefused):
    """The server, or the proxy in front of it, refused the API key."""


class QdrantResponseRejected(QdrantRefused):
    """The server's answer repeats the API key: it is not used, so that nothing can write it out."""


_record = None


def audit_to(security=None, clock=time.monotonic):
    """Where refusals are recorded: `security` (the connector's security log, whose readiness then sees a write that
    failed), or None: this process's own, whose directory is made at the first refusal. Every process that talks to
    Qdrant (web server, worker, command line) records them with nothing to set up. A record is the event, one fixed
    reason and the time: never an address, a key, a text or anything the server said."""
    global _record
    own = security if security is not None else security_log.SecurityLog()
    _record = security_log.refusal_recorder(own, AUDIT_EVENT, clock=clock)


def _report(reason):
    """Recording never changes or undoes a refusal."""
    try:
        _record(reason)
    except Exception as failed:  # noqa: BLE001
        log.warning("a refusal of Qdrant could not be recorded (%s)", type(failed).__name__)


def _refused(reason, error):
    _report(reason)
    return error


audit_to()


class Endpoint(NamedTuple):
    addresses: tuple  # the judged addresses: the only things connected to
    port: int
    kind: str  # "loopback" or "trusted"
    scheme: str  # "http" (this computer only) or "https"
    host: str  # what the address names, and what a certificate must be for: the address, or "localhost"
    path: str  # a prefix (a reverse proxy may serve Qdrant under one), without a final slash


@dataclass(frozen=True)
class Server:
    """A judged server and what is needed to talk to it."""

    endpoint: Endpoint
    context: ssl.SSLContext | None = None  # None: plain http
    api_key: str | None = field(default=None, repr=False)  # only ever set together with a context

    @property
    def url(self):
        host = f"[{self.endpoint.host}]" if ":" in self.endpoint.host else self.endpoint.host
        return f"{self.endpoint.scheme}://{host}:{self.endpoint.port}{self.endpoint.path}"


def parse_trusted(entries):
    example = "example 10.0.5.30:6333 or [fd00::6]:6333"
    return netpolicy.parse_trusted(entries, "RAG_QDRANT_TRUSTED_ENDPOINTS", example, QdrantNotAllowed)


def _split(raw):
    """(scheme, host, port, path) of RAG_QDRANT_URL, or QdrantNotAllowed when the text is not a plain address."""
    text = str(raw or "").strip()
    if not text:
        raise QdrantNotAllowed("the address is empty")
    if netpolicy.has_odd_characters(text):
        raise QdrantNotAllowed("the address has characters that a server address cannot have")
    if "://" not in text:
        text = f"http://{text}"
    try:
        parts = urlsplit(text)
        port = parts.port
        host = (parts.hostname or "").rstrip(".")  # (lower case already)
    except ValueError:
        raise QdrantNotAllowed("the address or its port cannot be read") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise QdrantNotAllowed("Qdrant is spoken to over http or https only")
    if "@" in parts.netloc:
        raise QdrantNotAllowed("a user name or password in the address is not accepted: use RAG_QDRANT_API_KEY")
    if port is None:
        if parts.netloc.endswith(":"):
            raise QdrantNotAllowed("the port is missing")
        port = DEFAULT_PORT
    if not host or not 1 <= port <= 65535:
        raise QdrantNotAllowed("the address needs a host and a port between 1 and 65535")
    return scheme, host, port, parts.path.rstrip("/")


def check(url, trusted_entries, resolver=None):
    """The Endpoint that `url` may be connected as, or QdrantNotAllowed."""
    trusted = parse_trusted(trusted_entries)
    scheme, host, port, path = _split(url)
    address = netpolicy.address(host)
    if address is not None:
        if address.is_unspecified:
            raise QdrantNotAllowed(
                f"{address} is a bind address (what a server listens on), not a place to connect to: write 127.0.0.1 "
                "or the server's own address"
            )
        if address.is_loopback:
            return Endpoint((str(address),), port, "loopback", scheme, str(address), path)
        if (str(address), port) in trusted:
            if scheme != "https":
                raise QdrantNotAllowed(f"{address} port {port} is another computer: it is spoken to over https only")
            return Endpoint((str(address),), port, "trusted", scheme, str(address), path)
        raise QdrantNotAllowed(
            f"{address} port {port} is not this computer and is not listed in RAG_QDRANT_TRUSTED_ENDPOINTS"
        )
    if host != "localhost":
        raise QdrantNotAllowed(
            "a host name is not accepted (only localhost, a loopback address, or a listed address of the local "
            "network): a name can be pointed anywhere"
        )
    try:
        answers = (resolver or socket.getaddrinfo)(host, port, 0, socket.SOCK_STREAM)
    except OSError:
        raise QdrantNotAllowed("localhost cannot be resolved") from None
    addresses = [netpolicy.address(sockaddr[0]) for *_ignored, sockaddr in answers]
    if not addresses or not all(a is not None and a.is_loopback for a in addresses):
        raise QdrantNotAllowed("localhost does not resolve to this computer only")
    ordered = sorted({str(a) for a in addresses}, key=lambda a: (":" in a, a))  # IPv4 first
    return Endpoint(tuple(ordered), port, "loopback", scheme, host, path)


def connection(trusted_entries, url, api_key="", api_key_file="", ca_file=""):
    """The Server `url` means right now, or QdrantNotAllowed: the judged endpoint, how it is verified and the key. A key
    is never prepared for an unencrypted connection, and a server of the local network is not used without one."""
    endpoint = check(url, trusted_entries)
    if endpoint.scheme == "http":  # (check() has already refused http for anything but this computer)
        return Server(endpoint)
    context = netpolicy.tls_context(ca_file, "RAG_QDRANT_CA_FILE", QdrantNotAllowed)
    key, source = netpolicy.secret(api_key, api_key_file, "RAG_QDRANT_API_KEY", QdrantNotAllowed)
    if key is not None and not API_KEY.fullmatch(key):
        raise QdrantNotAllowed(f"{source} is not a usable API key: 16 to 4096 printable ASCII characters, no spaces")
    if endpoint.kind == "trusted" and key is None:
        raise QdrantNotAllowed("a server of the local network needs a credential: set RAG_QDRANT_API_KEY or its _FILE")
    return Server(endpoint, context, key)


def server_for(url):
    """connection() with the settings as they are at this moment; a refusal is recorded."""
    try:
        return connection(
            config.QDRANT_TRUSTED_ENDPOINTS,
            url,
            api_key=config.QDRANT_API_KEY,
            api_key_file=config.QDRANT_API_KEY_FILE,
            ca_file=config.QDRANT_CA_FILE,
        )
    except QdrantRefused:
        _report("not_local")
        raise


def require_allowed():
    """The web server does not start with a RAG_QDRANT_URL it may not use. Nothing is connected to."""
    try:
        server_for(config.QDRANT_URL)
    except QdrantRefused as refused:
        raise QdrantNotAllowed(f"RAG_QDRANT_URL cannot be used: {refused}") from None


def _ca_stamp():
    """What tells a replaced authority file from the one a connection pool was made with."""
    if not config.QDRANT_CA_FILE:
        return None
    found = os.stat(config.QDRANT_CA_FILE)
    return config.QDRANT_CA_FILE, found.st_mtime_ns, found.st_size


def _tls_reason(error):
    """Why TLS failed, when that is what stands behind a failed connection; else None."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, ssl.SSLError):
            return getattr(error, "verify_message", None) or error.reason or type(error).__name__
        error = error.__cause__ or error.__context__
    return None


# the only headers of an answer that are passed on, each with the only values it may have
CONTENT_TYPES = {"application/json", "application/octet-stream", "text/plain"}
HEADER_VALUES = {
    "content-encoding": re.compile(r"gzip|deflate|identity|br|zstd"),
    "content-length": re.compile(r"[0-9]{1,15}"),
    "retry-after": re.compile(r"[0-9]{1,6}"),
}
DOWNLOAD = re.compile(r"/collections/[^/]+/snapshots/[^/]+")  # a snapshot: binary, written to a file as it comes
WITHHELD_ERROR = (
    b'{"status": {"error": "Qdrant refused the request; its words are withheld because the API key was sent"}}'
)
# failures that mean the server could not be talked to (a slow answer is not one)
UNREACHABLE = (httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError)


def _safe_headers(headers):
    kept = {}
    for name, pattern in HEADER_VALUES.items():
        value = headers.get(name, "").strip().lower()
        if pattern.fullmatch(value):
            kept[name] = value
    media = headers.get("content-type", "").split(";")[0].strip().lower()
    if media in CONTENT_TYPES:
        kept["content-type"] = media
    return kept


def _withheld(kind):
    """A failure of the same kind without its words and with no cause: they can quote what the server sent (h11 quotes
    raw lines in its errors), a repeated key too. It is recorded when the server could not be talked to."""
    if issubclass(kind, UNREACHABLE):
        _report("connection_failed")
    error = kind if issubclass(kind, httpx.TransportError) else httpx.TransportError
    return error(
        f"Qdrant request failed ({kind.__name__}): the details are withheld, they can repeat what the server sent"
    )


class _QuietStream(httpx.SyncByteStream):
    """A body that is passed on as it comes; a failure while it is read is withheld like any other."""

    def __init__(self, stream):
        self._stream = stream

    def __iter__(self):
        failed = None
        try:
            yield from self._stream
        except Exception as error:  # noqa: BLE001
            failed = type(error)
        if failed:  # raised outside the except block: no cause, no context
            raise _withheld(failed)

    def close(self):
        self._stream.close()


def _read(response):
    """The whole decoded body."""
    try:
        return response.read()
    except Exception as error:  # noqa: BLE001
        failed = type(error)
    finally:
        response.close()
    raise _withheld(failed)


def _repeats(key, body):
    """Whether the answer holds the key, in any letter case, also URL-encoded or written with JSON escapes. (A server
    that has the key and wants it out can still disguise it, say in base64; it can do worse than that with it.)"""
    wanted = key.lower()
    low = body.lower()
    if any(form.encode() in low for form in (wanted, quote(key, safe="").lower(), quote_plus(key).lower())):
        return True
    if b"\\" not in body:
        return False
    try:
        waiting = [json.loads(body)]
    except (ValueError, RecursionError):
        return False
    while waiting:
        value = waiting.pop()
        if isinstance(value, str):
            if wanted in value.lower():
                return True
        elif isinstance(value, dict):
            waiting += [*value.keys(), *value.values()]
        elif isinstance(value, list):
            waiting += value
    return False


class PolicyTransport(httpx.BaseTransport):
    """Every HTTP request to the Qdrant at one address. It is judged anew each time, goes to the judged address without
    any proxy and carries the key only over verified https. A redirect or a refused key ends it."""

    def __init__(self, url):
        self.server_url = server_for(url).url  # a refused address fails here, before anything is connected to
        self._url = url
        self._lock = threading.Lock()
        self._pool = self._pool_key = None
        self._answered = None  # the judged address that connected last: tried first next time

    def _pool_for(self, server):
        key = (server.endpoint.scheme, server.endpoint.kind, _ca_stamp() if server.context else None)
        with self._lock:
            if key != self._pool_key:
                if self._pool is not None:
                    self._pool.close()
                options = {}
                if server.endpoint.kind == "loopback":  # as qdrant-client does for this computer: no kept connections
                    options["limits"] = httpx.Limits(max_connections=None, max_keepalive_connections=0)
                # trust_env=False and a transport of its own: no proxy variable, no proxy of the operating system
                self._pool = httpx.HTTPTransport(verify=server.context or True, trust_env=False, **options)
                self._pool_key = key
            return self._pool

    def handle_request(self, request):
        server = server_for(self._url)
        endpoint, asked = server.endpoint, request.url
        found = netpolicy.address(asked.host)
        host = str(found) if found is not None else asked.host.rstrip(".").lower()
        if (asked.scheme, host, asked.port or (443 if asked.scheme == "https" else 80)) != (
            endpoint.scheme,
            endpoint.host,
            endpoint.port,
        ):
            other = QdrantNotAllowed("a request for another address than the one the client was made for")
            raise _refused("not_local", other)
        if not logredaction.ensure():
            raise QdrantNotAllowed("the transport's log records cannot be cut down: nothing is sent")
        request.extensions = {k: v for k, v in request.extensions.items() if k != "trace"}  # it sees raw headers
        for header in ("api-key", "authorization"):
            request.headers.pop(header, None)  # the key comes from the settings only
        if server.api_key:
            request.headers["api-key"] = server.api_key
        download = request.method == "GET" and DOWNLOAD.search(request.url.path) is not None
        return self._checked(server, self._send(server, request), download)

    def _send(self, server, request):
        failed = untrusted = None
        # (only judged addresses, the one that answered first: a refused attempt takes two seconds on Windows)
        for address in sorted(server.endpoint.addresses, key=lambda a: a != self._answered):
            if request.url.host != address:  # connect to the judged ADDRESS; the certificate is still for the name
                if server.context is not None:
                    request.extensions = {**request.extensions, "sni_hostname": server.endpoint.host}
                request.url = request.url.copy_with(host=address)  # (the Host header was made already)
            try:
                response = self._pool_for(server).handle_request(request)
                self._answered = address
                return response
            except Exception as error:  # noqa: BLE001 - raised again below without its words
                failed = type(error)
                if isinstance(error, httpx.ConnectError):
                    untrusted = _tls_reason(error)
                    if not untrusted:
                        continue  # the next judged address
                break
        # raised outside the except block: what the library raised is neither the cause nor the context
        if untrusted:  # not "try another way": a server that does not verify is not spoken to
            raise _refused("tls_failed", QdrantTLSFailed(f"TLS with Qdrant failed ({server.url}): {untrusted}"))
        raise _withheld(failed)

    def _checked(self, server, response, download):
        status = response.status_code
        if 300 <= status < 400:
            response.close()
            message = f"Qdrant answered with a redirect (HTTP {status}): a redirect is never followed"
            raise _refused("redirect_rejected", QdrantNotAllowed(message))
        if status in (401, 403):
            response.close()
            message = f"Qdrant refused the API key (HTTP {status}): check RAG_QDRANT_API_KEY"
            raise _refused("auth_failed", QdrantAuthFailed(message))
        headers = _safe_headers(response.headers)
        kept = {k: v for k, v in response.extensions.items() if k == "http_version"}  # not the reason phrase
        if server.api_key and status >= 400:  # an error text may repeat what the server was sent
            response.close()
            headers = {k: v for k, v in headers.items() if k == "retry-after"}
            headers["content-type"] = "application/json"
            return httpx.Response(status, headers=headers, content=WITHHELD_ERROR, extensions=kept)
        if server.api_key and not download:
            body = _read(response)
            if _repeats(server.api_key, body):
                rejected = QdrantResponseRejected("Qdrant's answer repeats the API key: it is not used")
                raise _refused("response_rejected", rejected)
            headers = {k: v for k, v in headers.items() if k == "content-type"}  # the body is decoded now
            return httpx.Response(status, headers=headers, content=body, extensions=kept)
        return httpx.Response(status, headers=headers, stream=_QuietStream(response.stream), extensions=kept)

    def close(self):
        with self._lock:
            if self._pool is not None:
                self._pool.close()
            self._pool = self._pool_key = None


def client(url, **options):
    """A QdrantClient for `url`. All of its requests, its uploads too, go through PolicyTransport. Its version check is
    switched off for every address: it makes a request of its own that would not go through it. REST only."""
    transport = PolicyTransport(url)
    return QdrantClient(
        url=transport.server_url, transport=transport, trust_env=False, check_compatibility=False, **options
    )


def base_url(url):
    """`url` as judged, for building the address of a request made with http_client()."""
    return server_for(url).url


def http_client(url, timeout):
    """A plain HTTP client for what qdrant-client does not do (snapshots, the version), through the same policy."""
    return httpx.Client(transport=PolicyTransport(url), trust_env=False, follow_redirects=False, timeout=timeout)
