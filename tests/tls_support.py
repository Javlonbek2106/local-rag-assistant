"""A certificate authority and server certificates made for one test run (nothing is stored in the repository), and a
TLS server that behaves like a reverse proxy in front of Ollama: it wants a bearer token and hands the request to a
fake Ollama. Python 3.13 and later check certificates strictly, so the authority carries every extension it should."""

import contextlib
import datetime
import http.client
import ipaddress
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LAN = "10.20.30.40"  # a private address the tests "have": TCP for it is sent to this computer, TLS still checks it


class Authority:
    def __init__(self, name="rag test private CA"):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

        self._x509, self._hashes, self._serialization, self._ec = x509, hashes, serialization, ec
        self._server_auth, self._name_oid = ExtendedKeyUsageOID.SERVER_AUTH, NameOID
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        self.certificate = (
            self._builder(self.name, self.name, self.key.public_key(), -1, 30)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(self.key.public_key()), critical=False)
            .sign(self.key, hashes.SHA256())
        )

    def _builder(self, subject, issuer, public_key, first_day, last_day):
        now = datetime.datetime.now(datetime.timezone.utc)
        return (
            self._x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(public_key)
            .serial_number(self._x509.random_serial_number())
            .not_valid_before(now + datetime.timedelta(days=first_day))
            .not_valid_after(now + datetime.timedelta(days=last_day))
        )

    def pem(self, certificate=None):
        return (certificate or self.certificate).public_bytes(self._serialization.Encoding.PEM)

    def server(self, addresses=(LAN, "127.0.0.1"), names=(), first_day=-1, last_day=7, self_signed=False):
        """(certificate PEM, key PEM) of a server certificate for these addresses and names."""
        x509 = self._x509
        key = self._ec.generate_private_key(self._ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(self._name_oid.COMMON_NAME, "model server")])
        alternative = [x509.IPAddress(ipaddress.ip_address(a)) for a in addresses]
        alternative += [x509.DNSName(n) for n in names]
        issuer, signer = (subject, key) if self_signed else (self.name, self.key)
        certificate = (
            self._builder(subject, issuer, key.public_key(), first_day, last_day)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName(alternative), critical=False)
            .add_extension(x509.ExtendedKeyUsage([self._server_auth]), critical=False)
            .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), critical=False)
            .sign(signer, self._hashes.SHA256())
        )
        private = key.private_bytes(
            self._serialization.Encoding.PEM,
            self._serialization.PrivateFormat.PKCS8,
            self._serialization.NoEncryption(),
        )
        return self.pem(certificate), private


class _Proxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _answer(self, status, headers=(), body=b""):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _handle(self):
        gate = self.server.gate
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        sent = self.headers.get("Authorization")
        gate.seen.append((self.command, self.path, sent))
        if gate.token is not None and sent != f"Bearer {gate.token}":
            # (a careless proxy repeats what it was given: the client must not pass that on)
            return self._answer(gate.refusal, body=f'{{"error": "bad credential: {sent}"}}'.encode())
        if gate.redirect_to:
            return self._answer(307, [("Location", gate.redirect_to + self.path)])
        if gate.error_status:
            return self._answer(gate.error_status, body=f'{{"error": "you sent {sent}"}}'.encode())
        upstream = http.client.HTTPConnection("127.0.0.1", gate.upstream_port, timeout=30)
        try:
            upstream.request(self.command, self.path, body, {"Content-Type": "application/json"})
            response = upstream.getresponse()
            self.send_response(response.status)
            self.send_header("Content-Type", response.headers.get("Content-Type", "application/json"))
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                piece = response.read1(65536)
                if not piece:
                    break
                self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
        finally:
            upstream.close()  # a client that went away closes the upstream request too
            self.close_connection = True

    do_GET = do_POST = _handle


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # a client that refuses the certificate or hangs up is an expected event here


class TlsGate:
    """HTTPS with a bearer token in front of the fake Ollama on `upstream_port`."""

    def __init__(self, certificate, key, folder, upstream_port, token):
        self.token, self.upstream_port = token, upstream_port
        self.seen, self.redirect_to, self.error_status, self.refusal = [], None, None, 401
        certificate_file, key_file = folder / "server.pem", folder / "server.key"
        certificate_file.write_bytes(certificate)
        key_file.write_bytes(key)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate_file, key_file)
        self.server = _Server(("127.0.0.1", 0), _Proxy)
        self.server.gate = self
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True, do_handshake_on_connect=False)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.02), daemon=True)

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class RawTlsServer:
    """Answers every request over TLS with exactly the bytes in `response`, whatever they are."""

    def __init__(self, certificate, key, folder):
        certificate_file, key_file = folder / "raw.pem", folder / "raw.key"
        certificate_file.write_bytes(certificate)
        key_file.write_bytes(key)
        self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._context.load_cert_chain(certificate_file, key_file)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self.response, self.requests = b"", []
        self.respond = None  # or a function of the request's bytes: the answer's bytes
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                raw, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._answer, args=(raw,), daemon=True).start()

    def _answer(self, raw):
        try:
            with self._context.wrap_socket(raw, server_side=True) as tls:
                tls.settimeout(10)
                received = tls.recv(65536)
                while b"\r\n\r\n" not in received:
                    received += tls.recv(65536)
                self.requests.append(received)
                tls.sendall(self.respond(received) if self.respond else self.response)
                tls.settimeout(0.2)
                while tls.recv(65536):  # let the client finish what it was sending
                    pass
        except OSError:
            pass

    def stop(self):
        self._listener.close()


@contextlib.contextmanager
def lan_routes_here(monkeypatch, address=LAN):
    """TCP connections to the private `address` are sent to this computer; what the client asked for is recorded. The
    TLS handshake that follows still checks the certificate against `address`, exactly as on a real network."""
    asked, real = [], socket.create_connection

    def routed(target, *args, **kwargs):
        asked.append((target[0], target[1]))
        if target[0] == address:
            target = ("127.0.0.1", target[1])
        elif not target[0].startswith(("127.", "::1")):
            raise AssertionError(f"a connection to {target} was attempted")
        return real(target, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", routed)
    yield asked
