"""Put this folder on PYTHONPATH of a subprocess and set NETWATCH_LOG: the process then writes one JSON line for every
name it looks up and every TCP connection it opens that is not to this computer (what, to where, and which code asked).
It blocks nothing. It is the real observation of M4.5.1.7: what a process does on the network, not its settings.
(PostgreSQL connections of libpq are not Python sockets and are not seen; they are to a database, not a model host.)"""

import ipaddress
import json
import os
import socket
import threading
import traceback

_path = os.environ.get("NETWATCH_LOG")
_lock = threading.Lock()
_names = {}  # address -> the name it was looked up by (so that a connection says whom it was for)


def _loopback(host):
    if host in (None, "", "localhost"):
        return True
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False


def _note(kind, host, port=None):
    if _loopback(host):
        return
    frames = [f for f in traceback.extract_stack()[:-2] if "site-packages" in f.filename or "RAG" in f.filename]
    stack = " <- ".join(f"{os.path.basename(f.filename)}:{f.name}" for f in frames[-4:])
    entry = {"kind": kind, "host": str(host), "port": port, "pid": os.getpid(), "by": stack}
    if kind == "connect":
        entry["name"] = _names.get(str(host), str(host))
    with _lock, open(_path, "a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")


if _path:
    _getaddrinfo, _connect, _connect_ex = socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex
    _gethostbyname, _gethostbyname_ex = socket.gethostbyname, socket.gethostbyname_ex

    def getaddrinfo(host, *args, **kwargs):
        try:
            ipaddress.ip_address(str(host).split("%")[0])
        except ValueError:
            _note("dns", host)
        found = _getaddrinfo(host, *args, **kwargs)
        for item in found:
            _names[item[4][0]] = str(host)
        return found

    def connect(self, address):
        if isinstance(address, tuple) and len(address) >= 2:
            _note("connect", address[0], address[1])
        return _connect(self, address)

    def connect_ex(self, address):
        if isinstance(address, tuple) and len(address) >= 2:
            _note("connect", address[0], address[1])
        return _connect_ex(self, address)

    def gethostbyname(host):
        _note("dns", host)
        return _gethostbyname(host)

    def gethostbyname_ex(host):
        _note("dns", host)
        return _gethostbyname_ex(host)

    socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex = getaddrinfo, connect, connect_ex
    socket.gethostbyname, socket.gethostbyname_ex = gethostbyname, gethostbyname_ex
