"""Local-only mode (roadmap M4.5, M4.5.1 and M4.5.1.5, docs/local-ai-runtime.md): which model server, and which model,
may be used.

It is always in force, whether the assistant is enabled or not, for every request of this application to Ollama (the
worker's embeddings, /api/ask, /readyz, the warm-up, the assistant; rag/llm.py asks before each connection, so a setting
changed while it runs is judged too). Accepted:

- a loopback address written as an address (127.0.0.0/8, ::1), over http or https;
- `localhost`, when everything it resolves to is loopback; the connection is then made to that ADDRESS, so a name that
  answers differently a moment later cannot move it;
- the organisation's own server on the local network: an exact private address and port listed on purpose in
  RAG_OLLAMA_TRUSTED_ENDPOINTS, ONLY over https with a certificate that verifies for that address, and ONLY with a
  bearer token. Only private ranges can be listed: a public address is never accepted. There is no setting that turns
  any of these checks off.

Every other host NAME is refused without being looked up: a name can be pointed anywhere. Cloud models are refused by
their name here, and rag/llm.py also asks the server what a model really is before any text is sent to it.

Where to CONNECT is RAG_OLLAMA_URL, or else OLLAMA_HOST. OLLAMA_HOST is also what the Ollama SERVER is told to LISTEN
on, so a "listen everywhere" value in it (0.0.0.0, [::], only a port) means "this computer" to the client."""

import os
import re
import socket
import ssl
from dataclasses import dataclass, field
from typing import NamedTuple
from urllib.parse import urlsplit

from rag import netpolicy

DEFAULT = "http://127.0.0.1:11434"
DEFAULT_PORT = 11434
CLOUD_SUFFIXES = (":cloud", "-cloud")
BIND_ONLY = re.compile(r"(?P<scheme>https?://)?(?P<host>0\.0\.0\.0|\[::\]|::)?(?P<port>:\d{1,5})?/?", re.IGNORECASE)
# RFC 6750 b64token, and long enough not to be guessed. Nothing else can get into the header.
BEARER = re.compile(r"(?=.{16,4096}\Z)[A-Za-z0-9._~+/-]+={0,2}")


class NotLocal(Exception):
    """The configured server cannot be used in local-only mode. The text never holds a user name, password or token."""


class Endpoint(NamedTuple):
    addresses: tuple  # the judged addresses: the only things connected to
    port: int
    kind: str  # "loopback" or "trusted"
    scheme: str  # "http" (this computer only) or "https"
    host: str  # what the certificate must be for: the address as judged, or "localhost"


@dataclass(frozen=True)
class Server:
    """A judged server and what is needed to talk to it."""

    endpoint: Endpoint
    context: ssl.SSLContext | None = None  # None: plain http
    token: str | None = field(default=None, repr=False)  # only ever set together with a context

    @property
    def url(self):
        host = f"[{self.endpoint.host}]" if ":" in self.endpoint.host else self.endpoint.host
        return f"{self.endpoint.scheme}://{host}:{self.endpoint.port}"


def cloud_name(model):
    return str(model).strip().lower().endswith(CLOUD_SUFFIXES)


def parse_trusted(entries):
    """{(address, port)} of RAG_OLLAMA_TRUSTED_ENDPOINTS (exact private addresses with a port), or ValueError."""
    example = "example 10.0.5.20:11434 or [fd00::5]:11434"
    return netpolicy.parse_trusted(entries, "RAG_OLLAMA_TRUSTED_ENDPOINTS", example)


def _split(raw):
    """(scheme, host, port) of a server address, or NotLocal when the text is not a plain one."""
    text = (raw or "").strip() or DEFAULT
    if netpolicy.has_odd_characters(text):
        raise NotLocal("the address has characters that a server address cannot have")
    if "://" not in text:
        bare = netpolicy.address(text)
        text = f"http://[{text}]" if bare is not None and ":" in text else f"http://{text}"
    try:
        parts = urlsplit(text)
        port = parts.port
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        raise NotLocal("the address or its port cannot be read") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise NotLocal("the model server is spoken to over http or https only")
    if "@" in parts.netloc:
        raise NotLocal("a user name or password in the address is not accepted")
    if parts.path not in ("", "/"):
        raise NotLocal("the address must not have a path")
    if port is None:
        if parts.netloc.endswith(":"):
            raise NotLocal("the port is missing")
        port = 443 if scheme == "https" else DEFAULT_PORT
    if not host or not 1 <= port <= 65535:
        raise NotLocal("the address needs a host and a port between 1 and 65535")
    return scheme, host, port


def check(raw, trusted_entries, resolver=None):
    """The Endpoint that `raw` (where the client is to connect) may be connected as, or NotLocal."""
    trusted = parse_trusted(trusted_entries)
    scheme, host, port = _split(raw)
    address = netpolicy.address(host)
    if address is not None:
        if address.is_unspecified:
            raise NotLocal(
                f"{address} is a bind address (what a server listens on), not a place to connect to: write 127.0.0.1 "
                "or the server's own address"
            )
        if address.is_loopback:
            return Endpoint((str(address),), port, "loopback", scheme, str(address))
        if (str(address), port) in trusted:
            if scheme != "https":
                raise NotLocal(f"{address} port {port} is another computer: it is spoken to over https only")
            return Endpoint((str(address),), port, "trusted", scheme, str(address))
        raise NotLocal(f"{address} port {port} is not this computer and is not listed in RAG_OLLAMA_TRUSTED_ENDPOINTS")
    if host != "localhost":
        raise NotLocal(
            "a host name is not accepted (only localhost, a loopback address, or a listed address of the local "
            "network): a name can be pointed anywhere"
        )
    try:
        answers = (resolver or socket.getaddrinfo)(host, port, 0, socket.SOCK_STREAM)
    except OSError:
        raise NotLocal("localhost cannot be resolved") from None
    addresses = [netpolicy.address(sockaddr[0]) for *_ignored, sockaddr in answers]
    if not addresses or not all(a is not None and a.is_loopback for a in addresses):
        raise NotLocal("localhost does not resolve to this computer only")
    ordered = sorted({str(a) for a in addresses}, key=lambda a: (":" in a, a))  # IPv4 first
    return Endpoint(tuple(ordered), port, "loopback", scheme, host)


def _from_bind_address(raw):
    """OLLAMA_HOST as a place to connect to: "every address of this machine" (0.0.0.0, [::]) and "only a port" are what
    a server listens on; for the client they mean this computer. Anything else is returned as it is, to be judged."""
    match = BIND_ONLY.fullmatch((raw or "").strip())
    if not match or not (match["host"] or match["port"]):
        return raw
    host = "[::1]" if match["host"] in ("[::]", "::") else "127.0.0.1"
    return f"{match['scheme'] or ''}{host}{match['port'] or ''}"


def current(trusted_entries, url=""):
    """check() of where to connect right now: `url` (RAG_OLLAMA_URL) when it is set, else what OLLAMA_HOST says."""
    if url:
        return check(url, trusted_entries)
    return check(_from_bind_address(os.environ.get("OLLAMA_HOST")), trusted_entries)


def tls_context(ca_file=""):
    """The one kind of TLS context used for the model server (netpolicy.tls_context)."""
    return netpolicy.tls_context(ca_file, "RAG_OLLAMA_CA_FILE", NotLocal)


def credential(value="", file=""):
    """The bearer token from RAG_OLLAMA_TOKEN or from the private file RAG_OLLAMA_TOKEN_FILE, or None when neither is
    set. NotLocal never quotes it."""
    token, source = netpolicy.secret(value, file, "RAG_OLLAMA_TOKEN", NotLocal)
    if token is not None and not BEARER.fullmatch(token):
        raise NotLocal(f"{source} is not a usable bearer token: 16 to 4096 of A-Z a-z 0-9 . _ ~ + / - (= at the end)")
    return token


def connection(trusted_entries, url="", token="", token_file="", ca_file=""):
    """The Server to talk to right now, or NotLocal: the judged endpoint, how it is verified and the credential. A token
    is never prepared for an unencrypted connection, and a server of the local network is not used without one."""
    endpoint = current(trusted_entries, url)
    if endpoint.scheme == "http":  # (check() has already refused http for anything but this computer)
        return Server(endpoint)
    context = tls_context(ca_file)
    secret = credential(token, token_file)
    if endpoint.kind == "trusted" and secret is None:
        raise NotLocal("a server of the local network needs a credential: set RAG_OLLAMA_TOKEN or its _FILE form")
    return Server(endpoint, context, secret)
