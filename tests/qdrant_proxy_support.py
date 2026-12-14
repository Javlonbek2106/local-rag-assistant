"""A recording HTTP proxy and the proxy settings the tests of the Qdrant loopback rule use. Nothing here talks to any
machine but this one."""

import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VARIABLES = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
NOT_PROXY_VARIABLES = ("NO_PROXY", "no_proxy", "REQUEST_METHOD")


class _Proxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _any(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        head = f"{self.command} {self.path}\n{self.headers}".encode()
        self.server.seen.append((self.command, self.path, head + body))
        self.send_response(502)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_CONNECT = _any


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, handler, host="127.0.0.1"):
        if ":" in host:
            import socket

            self.address_family = socket.AF_INET6
        super().__init__((host, 0), handler)
        self.seen = []  # (method, path, everything that arrived)
        self.thread = threading.Thread(target=lambda: self.serve_forever(poll_interval=0.02), daemon=True)

    def handle_error(self, request, client_address):
        pass

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.shutdown()
        self.server_close()

    def requests(self):
        return [(method, path.split("?")[0]) for method, path, _ in self.seen]


def recording_proxy():
    return Server(_Proxy).start()


def set_proxy(monkeypatch, names, url):
    """Exactly these proxy variables, pointing at `url`; every other proxy setting of this computer is taken away,
    the one of the Windows registry too (urllib and httpx read it when no variable is set)."""
    import urllib.request

    import httpx._utils

    for name in (*VARIABLES, *NOT_PROXY_VARIABLES):
        monkeypatch.delenv(name, raising=False)
    for name in names:
        monkeypatch.setenv(name, url)
    for module in (urllib.request, httpx._utils):
        monkeypatch.setattr(module, "getproxies", urllib.request.getproxies_environment)
    monkeypatch.setattr(urllib.request, "_opener", None)  # urlopen keeps the proxies of its first use otherwise


def set_system_proxy(monkeypatch, url):
    """A proxy of the operating system (Windows Internet settings, macOS), with no variable at all."""
    import urllib.request

    import httpx._utils

    set_proxy(monkeypatch, (), url)
    for module in (urllib.request, httpx._utils):
        monkeypatch.setattr(module, "getproxies", lambda: {"http": url, "https": url})


# ---------- a Qdrant that answers what the application asks ----------

DONE = {"operation_id": 1, "status": "completed"}
ANSWERS = (  # (method, end of the path) -> result
    (("GET", "/exists"), {"exists": False}),
    (("PUT", "/index"), DONE),
    (("PUT", "/points"), DONE),
    (("POST", "/points/delete"), DONE),
    (("POST", "/points/payload"), DONE),
    (("POST", "/points/query"), {"points": []}),
    (("POST", "/points/count"), {"count": 0}),
    (("POST", "/points/scroll"), {"points": [], "next_page_offset": None}),
    (("POST", "/facet"), {"hits": []}),
    (("POST", "/snapshots/upload"), True),
    (("POST", "/snapshots"), {"name": "s1", "creation_time": None, "size": 8}),
)


class _Qdrant(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _send(self, data, kind="application/json", status=200, headers=()):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _any(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.command, self.path, body))
        sent = self.headers.get("api-key")
        self.server.keys.append(sent)
        path = self.path.split("?")[0]
        # (a careless server repeats the key it was given: the client must not pass that on)
        echo = json.dumps({"status": {"error": f"bad key: {sent}"}}).encode()
        if self.server.api_key is not None and sent != self.server.api_key:
            return self._send(echo, status=self.server.refusal)
        if self.server.redirect_to:
            return self._send(b"", status=307, headers=[("Location", self.server.redirect_to + self.path)])
        if self.server.error_status:
            return self._send(echo, status=self.server.error_status)
        if path == "/":
            return self._send(json.dumps({"title": "qdrant", "version": "1.20.0"}).encode())
        if self.command == "GET" and "/snapshots/" in path:
            return self._send(b"SNAPSHOT", "application/octet-stream")
        result = True
        for (method, ending), found in ANSWERS:
            if self.command == method and path.endswith(ending):
                result = found
                break
        return self._send(json.dumps({"result": result, "status": "ok", "time": 0.0}).encode())

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _any


def fake_qdrant(host="127.0.0.1", tls=None, folder=None, api_key=None):
    """`tls` is (certificate PEM, key PEM): the server then speaks https. With `api_key` every request needs it."""
    server = Server(_Qdrant, host)
    server.keys, server.api_key, server.refusal = [], api_key, 401
    server.redirect_to, server.error_status = None, None
    if tls:
        certificate, key = folder / "qdrant.pem", folder / "qdrant.key"
        certificate.write_bytes(tls[0])
        key.write_bytes(tls[1])
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    return server.start()
