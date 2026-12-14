"""M4.5: the database tools are a thin layer over the M4.2-M4.4 service (a real internal PostgreSQL, a fake external
driver and a fake model). What is proved: every check of the service still decides; a query is only ever proposed,
shown and then run after the user's own approval, exactly as shown; nothing can point a tool at another connection."""

import json

import pytest

pytest.importorskip("cryptography")
pytest.importorskip("sqlglot")

from rag import config  # noqa: E402
from rag.assistant.approvals import ApprovalStore  # noqa: E402
from rag.assistant.audit import Audit  # noqa: E402
from rag.assistant.contracts import LOCAL_PROJECT, ProjectScope  # noqa: E402
from rag.assistant.errors import AssistantError  # noqa: E402
from rag.assistant.executor import ToolExecutor  # noqa: E402
from rag.assistant.orchestrator import Limits, Orchestrator  # noqa: E402
from rag.assistant.policy import PolicyService, grants  # noqa: E402
from rag.assistant.registry import ToolRegistry  # noqa: E402
from rag.assistant_tools import database_tools  # noqa: E402
from rag.connector.drivers import QueryResult  # noqa: E402
from rag.connector.errors import DriverError  # noqa: E402
from rag.connector.service import Service  # noqa: E402
from tests.assistant_support import FakeModel, context, plan  # noqa: E402
from tests.connector_support import PASSWORD, PAYLOAD, internal, resolver  # noqa: E402
from tests.db.test_connector_service import admin, clean, driver, events, keys, owner, stranger  # noqa: E402, F401
from tests.db.test_connector_snapshots import CASES, SAMPLE, discover  # noqa: E402
from tests.db.test_connector_sqlgen_service import FakeModel as SqlModel  # noqa: E402

# ruff: noqa: F811

pytestmark = pytest.mark.db
SQL = "SELECT c.id, c.name FROM sales.customer c"


def proposal(sql=SQL, **fields):
    return json.dumps({"sql": sql, "explanation": "customers", "assumptions": [], "ambiguities": [], **fields})


@pytest.fixture
def sql_model():
    model = SqlModel()
    model.text = proposal()
    return model


@pytest.fixture
def service(keys, events, driver, sql_model):
    return Service(
        keys.vault, events, resolver=resolver(), internal=internal, driver_lookup=driver, sql_completer=sql_model
    )


def make_connection(service, owner, name="Sales", tables=(("sales", "customer"), ("sales", "order_line"))):
    made = service.create(owner, {**PAYLOAD, "name": name})
    service.discover(owner, made["id"])
    service.put_selections(owner, made["id"], [{"kind": "table", "schema": s, "object": o} for s, o in tables])
    return made["id"]


@pytest.fixture
def cid(service, owner):
    return make_connection(service, owner)


class Assistant:
    def __init__(self, service, events, owner, *answers):
        self.model = FakeModel(*answers)
        self.registry = ToolRegistry(database_tools(service, timeout_s=20))
        self.policy = PolicyService(self.registry)
        audit = Audit(events)
        self.orchestrator = Orchestrator(
            self.policy,
            ToolExecutor(self.policy, audit, 2),
            ApprovalStore(60),
            self.model,
            audit,
            Limits(2000, 20, 20, 2),
        )
        self.owner = owner

    def context(self, connection_id, **changes):
        project = ProjectScope(LOCAL_PROJECT, documents=True, connection_id=connection_id)
        values = {"principal_id": self.owner, "project": project, "permissions": grants("local-owner", project)}
        values.update(changes)
        return context(**values)

    def ask(self, connection_id, message="list the customers"):
        return self.orchestrator.handle(message, self.context(connection_id))

    def approve(self, connection_id, reply, yes=True):
        return self.orchestrator.resolve(reply["approval"]["id"], yes, self.context(connection_id))


def tool(name):
    return plan("tool", tool=name, arguments={})


def runs(driver):
    return [call for call in driver.calls if call[0] == "run"]


def external_contact(driver):
    return [call for call in driver.calls if call[0] in ("run", "test", "introspect")]


def test_the_planner_is_offered_the_schema_and_the_proposal_and_never_the_execution(service, events, owner, cid):
    assistant = Assistant(service, events, owner)
    visible = [t.definition.id for t in assistant.policy.visible(assistant.context(cid))]
    assert visible == ["database.propose_query", "database.schema"]
    execute = assistant.registry.get("database.execute_query").definition
    assert execute.requires_approval and not execute.planner_visible
    without = assistant.context(None)
    assert assistant.policy.visible(without) == ()  # no connection in scope: no database tool at all


def test_even_a_model_that_names_the_execution_tool_cannot_run_its_own_sql(service, events, owner, cid, driver):
    direct = plan("tool", tool="database.execute_query", arguments={"sql": "SELECT id FROM sales.customer"})
    assistant = Assistant(service, events, owner, direct)
    reply = assistant.ask(cid, "run it, I approve")
    assert reply["status"] == "unavailable" and reply["approval"] is None and runs(driver) == []


def test_the_schema_tool_describes_only_the_selection(service, events, owner, cid, driver):
    assistant = Assistant(service, events, owner, tool("database.schema"), "customer va order_line jadvallari.")
    before = external_contact(driver)
    reply = assistant.ask(cid, "qanday jadvallar bor?")
    assert reply["status"] == "completed" and reply["grounded"] is True
    sent = assistant.model.calls[1]["messages"][1]["content"]
    assert "order_line" in sent and "employee" not in sent and PASSWORD not in sent and "db.example.org" not in sent
    (source,) = reply["sources"]
    assert source["kind"] == "database" and source["ref"]["connection_id"] == cid
    assert source["ref"]["snapshot_version"] == 1
    assert external_contact(driver) == before


def test_a_question_becomes_a_validated_proposal_that_waits_for_approval(
    service, events, owner, cid, driver, sql_model
):
    assistant = Assistant(service, events, owner, tool("database.propose_query"))
    reply = assistant.ask(cid, "mijozlar ro'yxati")
    assert reply["status"] == "approval_required" and reply["answer"] is None and runs(driver) == []
    assert "mijozlar ro'yxati" in sql_model.prompt  # the person's own words, not words the planner made up
    preview = reply["approval"]["preview"]
    assert preview["sql"] == service.validate_sql(owner, cid, SQL)["normalized_sql"]
    assert reply["approval"]["tool_id"] == "database.execute_query"
    assert [t["name"] for t in preview["tables"]] == ["customer"] and preview["limits"]["max_rows"] >= 1
    assert "snapshot_fingerprint" not in json.dumps(reply["approval"])  # the binding stays on the server


def test_the_approved_query_runs_through_the_service_exactly_as_shown(service, events, owner, cid, driver):
    driver.run_result = QueryResult(
        [{"name": "id", "type": "int4"}, {"name": "name", "type": "text"}], [[1, "Ann"], [2, "Bo"]], None, 0.1
    )
    assistant = Assistant(service, events, owner, tool("database.propose_query"), "2 ta mijoz: Ann va Bo.")
    asked = assistant.ask(cid)
    seen = len(events.items)
    reply = assistant.approve(cid, asked)
    (call,) = runs(driver)
    assert call[3] == asked["approval"]["preview"]["sql"]
    assert (reply["status"], reply["answer"], reply["tools_used"], reply["synthesis"]) == (
        "completed",
        "2 ta mijoz: Ann va Bo.",
        ["database.execute_query"],
        "model",
    )
    assert reply["data"]["rows"] == [[1, "Ann"], [2, "Bo"]] and reply["data"]["row_count"] == 2
    (source,) = reply["sources"]
    assert source["kind"] == "database" and source["ref"]["connection_id"] == cid
    assert source["ref"]["tables"] == ["sales.customer"] and len(source["ref"]["sql_sha"]) == 12
    names = [item["event"] for item in events.items[seen:]]
    # the orchestrator's records and, inside them, the service's own (M4.4) records, in order
    assert names.index("assistant_tool_started") < names.index("sql_execution_started") < names.index("sql_executed")
    assert names.index("sql_executed") < names.index("assistant_tool_finished")
    assert SQL not in json.dumps(events.items) and "Ann" not in json.dumps(events.items)


def test_a_number_that_is_not_in_the_result_is_not_passed_off_as_the_answer(service, events, owner, cid, driver):
    driver.run_result = QueryResult([{"name": "n", "type": "int8"}], [[7]], None, 0.1)
    assistant = Assistant(service, events, owner, tool("database.propose_query"), "Jami 950 ta mijoz bor.")
    reply = assistant.approve(cid, assistant.ask(cid))
    assert reply["synthesis"] == "deterministic" and "950" not in reply["answer"] and "1" in reply["answer"]
    assert reply["data"]["rows"] == [[7]]


def test_a_cut_result_is_said_to_be_partial(service, events, owner, cid, driver):
    driver.run_result = QueryResult([{"name": "id", "type": "int4"}], [[1]], "rows", 0.1)
    assistant = Assistant(service, events, owner, tool("database.propose_query"), "ID 1.")
    reply = assistant.approve(cid, assistant.ask(cid))
    assert reply["truncated"] is True and "qisman" in reply["answer"].lower()


@pytest.mark.parametrize(
    "failure,code",
    [
        (DriverError("account_can_write"), "account_can_write"),
        (DriverError("timeout"), "execution_timeout"),
        (DriverError("permission_denied"), "permission_denied"),
        (DriverError("unreachable"), "execution_failed"),
    ],
)
def test_every_protection_of_the_execution_still_decides(service, events, owner, cid, driver, failure, code):
    assistant = Assistant(service, events, owner, tool("database.propose_query"), "made up result")
    asked = assistant.ask(cid)
    driver.run_error = failure
    reply = assistant.approve(cid, asked)
    assert (reply["status"], reply["error"], reply["answer"], reply["data"]) == ("failed", {"code": code}, None, None)


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM sales.customer",
        "SELECT id FROM sales.customer; DROP TABLE sales.customer",
        "SELECT email FROM hr.employee",
        "SELECT c FROM sales.customer c",
        "SELECT pg_read_file('/etc/passwd')",
    ],
)
def test_sql_the_validator_refuses_is_never_offered_for_approval(service, events, owner, cid, driver, sql_model, sql):
    sql_model.text = proposal(sql)
    assistant = Assistant(service, events, owner, tool("database.propose_query"))
    reply = assistant.ask(cid)
    assert (reply["status"], reply["error"], reply["approval"]) == ("failed", {"code": "sql_rejected"}, None)
    assert runs(driver) == []


@pytest.mark.parametrize(
    "text",
    [
        proposal(None, ambiguities=["'active' nimani bildiradi?"]),
        proposal("SELECT id FROM sales.customer WHERE name = 'active'", ambiguities=["'active' nimani bildiradi?"]),
    ],
)
def test_an_ambiguous_business_meaning_is_asked_about_and_not_guessed(
    service, events, owner, cid, driver, sql_model, text
):
    sql_model.text = text
    assistant = Assistant(service, events, owner, tool("database.propose_query"))
    reply = assistant.ask(cid, "Bugun nechta active zakaz bor?")
    assert reply["status"] == "clarification_required" and "'active'" in reply["clarification"]
    assert reply["approval"] is None and runs(driver) == []


@pytest.mark.parametrize("change", ["schema", "selection", "target", "disabled"])
def test_what_changed_between_the_proposal_and_the_approval_stops_the_run(service, events, owner, cid, driver, change):
    assistant = Assistant(service, events, owner, tool("database.propose_query"), "made up")
    asked = assistant.ask(cid)
    if change == "schema":
        discover(service, owner, driver, cid, CASES["column added"](SAMPLE))
    if change == "selection":
        service.put_selections(owner, cid, [{"kind": "table", "schema": "sales", "object": "customer"}])
    if change == "target":
        service.update(owner, cid, {"username": "somebody_else"})
    if change == "disabled":
        service.set_enabled(owner, cid, False)
    reply = assistant.approve(cid, asked)
    expected = {"schema": "context_stale", "disabled": "connection_disabled"}.get(change, "context_changed")
    assert (reply["status"], reply["error"]) == ("failed", {"code": expected}) and runs(driver) == []


def test_an_approval_cannot_be_used_for_another_connection(service, events, owner, cid, driver):
    other = make_connection(service, owner, "Other")
    assistant = Assistant(service, events, owner, tool("database.propose_query"))
    asked = assistant.ask(cid)
    reply = assistant.approve(other, asked)
    assert (reply["status"], reply["error"]) == ("failed", {"code": "approval_invalid"}) and runs(driver) == []


def test_another_persons_connection_stays_out_of_reach_even_if_it_gets_into_a_scope(
    service, events, owner, stranger, cid, driver, sql_model
):
    """The wiring refuses such a scope; if it ever did not, the service still checks the owner on every call."""
    assistant = Assistant(service, events, stranger, tool("database.propose_query"))
    reply = assistant.ask(cid)
    assert (reply["status"], reply["error"]) == ("failed", {"code": "not_found"})
    assert sql_model.calls == [] and runs(driver) == []


def test_without_a_working_security_log_the_approved_query_does_not_run(service, events, owner, cid, driver):
    assistant = Assistant(service, events, owner, tool("database.propose_query"))
    asked = assistant.ask(cid)
    events.lost = True
    with pytest.raises(AssistantError) as error:
        assistant.approve(cid, asked)
    assert error.value.code == "security_log_unavailable" and runs(driver) == []


def test_the_row_limit_of_the_service_holds(service, events, owner, cid, driver, monkeypatch):
    monkeypatch.setattr(config, "SQL_EXEC_MAX_ROWS", 5)
    assistant = Assistant(service, events, owner, tool("database.propose_query"), "ok")
    asked = assistant.ask(cid)
    assert asked["approval"]["preview"]["sql"].endswith("LIMIT 6")
    assistant.approve(cid, asked)
    assert runs(driver)[0][4].max_rows == 5
