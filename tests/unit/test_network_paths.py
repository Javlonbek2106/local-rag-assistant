"""M4.5.1.4: the only places of this application that can talk to a network are the ones the endpoint policies cover or
that are outside them on purpose. A new import of a network library anywhere else fails here, so that nobody adds a
second way around the policies by accident (the `ollama` package, for one, is in requirements-core.txt and is not used:
it would reach any server). (docs/local-ai-runtime.md)"""

import ast
from pathlib import Path

from rag import config

# module -> the files that may import it (paths from the project root; a trailing / is a whole folder)
EXPECTED = {
    "http.client": {"rag/llm.py"},  # the model server, through the policy of rag/ollama_endpoint.py
    "httpx": {"rag/qdrant_endpoint.py"},  # Qdrant, through the policy of rag/qdrant_endpoint.py
    "urllib.request": {
        "scripts/restore_drill.py",  # this application's own API, in a drill with made-up data
    },
    "socket": {
        "rag/llm.py",
        "rag/ollama_endpoint.py",
        "rag/qdrant_endpoint.py",  # the three policies
        "rag/worker.py",  # the name of this computer, for the worker's id
        "rag/connector/network.py",  # the connector's own rules for the databases it connects to
        "rag/connector/drivers/",  # the external databases, by design (docs/connector.md)
    },
}
# never imported anywhere: each is a client that would go around the policies
FORBIDDEN = {
    "ollama",
    "requests",
    "aiohttp",
    "urllib3",
    "websockets",
    "websocket",
    "grpc",
    "openai",
    "anthropic",
    "httplib2",
    "pycurl",
    "huggingface_hub",
    "ftplib",
    "smtplib",
    "xmlrpc",
    "telnetlib",
    "paramiko",
}


def imports(tree):
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found |= {f"{node.module}.{alias.name}" for alias in node.names}
    return found


def sources():
    for folder in ("rag", "scripts", "eval"):
        for path in sorted((config.ROOT / folder).rglob("*.py")):
            yield path.relative_to(config.ROOT).as_posix(), imports(ast.parse(path.read_text(encoding="utf-8")))


def allowed(name, path):
    return any(path == where or (where.endswith("/") and path.startswith(where)) for where in EXPECTED[name])


def test_no_module_imports_a_client_that_would_go_around_the_policies():
    for path, found in sources():
        used = {name for name in found if name.split(".")[0] in FORBIDDEN}
        assert not used, f"{path} imports {sorted(used)}"


def test_the_network_libraries_are_imported_only_where_a_policy_or_a_decision_covers_them():
    for path, found in sources():
        for name in EXPECTED:
            if name in found:
                assert allowed(name, path), f"{path} imports {name}: add the policy that covers it, then this list"


def test_the_list_itself_has_no_stale_entries():
    seen = {name: set() for name in EXPECTED}
    for path, found in sources():
        for name in EXPECTED:
            if name in found:
                seen[name].add(path)
    for name, places in EXPECTED.items():
        for where in places:
            assert any(p == where or (where.endswith("/") and p.startswith(where)) for p in seen[name]), (name, where)


def test_the_ollama_package_is_not_imported_by_anything_of_this_project():
    for folder in ("rag", "scripts", "eval", "tests"):
        for path in sorted((config.ROOT / folder).rglob("*.py")):
            assert not any(n.split(".")[0] == "ollama" for n in imports(ast.parse(path.read_text(encoding="utf-8")))), (
                Path(path).name
            )
