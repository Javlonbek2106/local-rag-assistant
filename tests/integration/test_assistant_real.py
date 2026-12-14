"""M4.5 end to end with nothing standing in for the database path: the real local model plans and writes the SQL, the
real service validates it, the user approves, and it runs read-only on a REAL external PostgreSQL in Docker. Needs
RAG_INTEGRATION=1, RAG_TEST_DATABASE_URL, Docker and Ollama with the configured model. (The document tool needs an
indexed Qdrant and is not exercised here.)"""

import time

import pytest

pytest.importorskip("cryptography")
pytest.importorskip("sqlglot")

from rag import assistant_wiring, config, db, llm, sqlmodel  # noqa: E402
from rag.assistant.contracts import Cancellation  # noqa: E402
from rag.auth.principals import Principals  # noqa: E402
from rag.connector.service import Service  # noqa: E402
from tests.auth_support import Events  # noqa: E402
from tests.connector_support import KeyRing  # noqa: E402
from tests.db.test_connector_service import admin  # noqa: E402
from tests.integration import external_servers as ext  # noqa: E402
from tests.integration.test_connector_databases import docker_ready, pg_payload  # noqa: E402, F401
from tests.integration.test_connector_snapshots_real import pg17  # noqa: E402, F401

# ruff: noqa: F811

pytestmark = [pytest.mark.integration, pytest.mark.db]


class Security:
    def __init__(self):
        self.events = Events()


class Person:
    def __init__(self, principal):
        self.id, self.kind = principal["id"], principal["kind"]


@pytest.fixture(autouse=True)
def clean(database):
    with admin() as conn:
        conn.execute("DELETE FROM connections")
    yield
    with admin() as conn:
        conn.execute("DELETE FROM connections")


@pytest.fixture(scope="module")
def ollama():
    try:
        assistant_wiring.local_model([{"role": "user", "content": "ok"}], Cancellation())
    except Exception:  # noqa: BLE001
        pytest.skip(f"Ollama with the model is not available at {llm.ollama_base()}")


def test_a_question_is_planned_proposed_approved_and_answered_from_a_real_database(pg17, ollama, monkeypatch):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)  # local-only mode, as in production
    security = Security()
    service = Service(KeyRing().vault, security.events, sql_completer=sqlmodel.complete)
    person = Person(Principals().local_owner())
    cid = service.create(person.id, pg_payload(pg17))["id"]
    service.discover(person.id, cid)
    service.put_selections(person.id, cid, [{"kind": "table", "schema": "sales", "object": "customer"}])
    orchestrator = assistant_wiring.build_orchestrator(
        security, service, db, assistant_wiring.local_model, assistant_wiring.synthesis_model
    )
    context_for = assistant_wiring.context_builder(service)
    before = pg17.checksum()

    asked = orchestrator.handle(
        "How many customers are there in the sales.customer table of the database?", context_for(person, "s1", cid)
    )
    assert asked["status"] == "approval_required", asked
    assert asked["approval"]["tool_id"] == "database.execute_query" and asked["data"] is None
    assert "sql_execution_started" not in [item["event"] for item in security.events.items]

    waiting = orchestrator.pending(asked["approval"]["id"], person.id, "s1")
    started = time.monotonic()
    done = orchestrator.resolve(waiting.id, True, context_for(person, "s1", cid))
    assert (done["status"], done["tool_status"]) == ("completed", "ok"), done
    assert done["data"]["rows"] == [[1]] and done["data"]["executed_sql"] == asked["approval"]["preview"]["sql"]
    assert "1" in done["answer"] and done["sources"][0]["ref"]["tables"] == ["sales.customer"]
    assert ext.SECRET_ROW not in str(done) and pg17.checksum() == before
    assert time.monotonic() - started < 300
