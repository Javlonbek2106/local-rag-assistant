"""What the two endpoint policies share, the model server's (rag/ollama_endpoint.py) and Qdrant's
(rag/qdrant_endpoint.py): what a private address is, how a list of trusted servers is read, the one kind of TLS context
and where a secret comes from. Which server may be used is decided by each policy, not here, and each caller names its
own settings in the messages."""

import ipaddress
import re
import ssl
from pathlib import Path

from rag.auth import secretfiles

PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(text) for text in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)
TRUSTED_ENTRY = re.compile(
    r"\[(?P<v6>[0-9a-fA-F:]+)\]:(?P<port6>\d{1,5})|(?P<v4>(?:\d{1,3}\.){3}\d{1,3}):(?P<port4>\d{1,5})"
)


def address(text):
    """The text as an address (an IPv4-mapped IPv6 address as the IPv4 address inside it), or None."""
    try:
        found = ipaddress.ip_address(text)
    except ValueError:
        return None
    return getattr(found, "ipv4_mapped", None) or found


def has_odd_characters(text):
    """Characters a server address cannot have, and that parsers read in different ways."""
    return any(c.isspace() or ord(c) < 32 for c in text) or any(c in text for c in "\\%?#")


def parse_trusted(entries, setting, example, error=ValueError):
    """{(address, port)} of a list of trusted servers. `error` for anything but an exact private address with a port: no
    name, no range, no wildcard, no public address."""
    found = set()
    for entry in entries:
        match = TRUSTED_ENTRY.fullmatch(str(entry).strip())
        host = address(match["v6"] or match["v4"]) if match else None
        port = int(match["port6"] or match["port4"]) if match else 0
        if host is None or not 1 <= port <= 65535 or not any(host in network for network in PRIVATE_NETWORKS):
            raise error(f"{setting}: {entry!r} is not an exact private network address with a port (for {example})")
        found.add((str(host), port))
    return frozenset(found)


def tls_context(ca_file, setting, error):
    """A TLS client context that always checks the chain, the dates and the address of the certificate, TLS 1.2 or
    newer. With `ca_file` (an organisation's private authority) only that authority is trusted, else the system's.
    (Not ssl.create_default_context: that would write the session keys wherever SSLKEYLOGFILE points.)"""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # CERT_REQUIRED and check_hostname are its defaults
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if not ca_file:
        context.load_default_certs(ssl.Purpose.SERVER_AUTH)
        return context
    try:
        context.load_verify_locations(cafile=ca_file)
    except (OSError, ValueError) as failed:  # (ssl.SSLError is an OSError)
        raise error(f"{setting} cannot be used ({type(failed).__name__})") from None
    return context


def secret(value, file, setting, error):
    """(secret or None, the name of the setting it came from): from `setting` itself or from the private file that
    `setting`_FILE names, never both. It is read anew each time, so a replaced one is used at once. No message quotes
    it or the path."""
    if value and file:
        raise error(f"set only one of {setting} and {setting}_FILE")
    if not file:
        return value or None, setting
    path = Path(file)
    try:
        return secretfiles.read_secret(path.name, path.parent), f"{setting}_FILE"
    except secretfiles.SecretError as failed:
        raise error(
            f"{setting}_FILE cannot be used ({failed.code}): it must be a file outside the project that only this "
            "user can read, in a directory only this user can read"
        ) from None
