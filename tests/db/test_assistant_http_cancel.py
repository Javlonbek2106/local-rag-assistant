"""M4.5: what happens when the client of the assistant hangs up, on a real web server (uvicorn) with a raw socket, so
"the browser closed the tab" is exactly that. The cancellation must reach the step that is running (the model call, the
search, the query on the external database), nothing of a cancelled request may end in success, and work that does not
stop keeps its place until it has ended. The model, the search and the external driver are stand-ins that can be
held."""

import json
import socket
import threading
import time

import pytest

pytest.importorskip("cryptography")
pytest.importorskip("sqlglot")

import uvicorn  # noqa: E402

from rag import answer, assistant_wiring, config, llm  # noqa: E402
from rag.assistant.contracts import ModelFailure  # noqa: E402
from rag.connector.errors import DriverError  # noqa: E402
from tests.assistant_support import plan  # noqa: E402
from tests.connector_support import FakeDriver, KeyRing  # noqa: E402
from tests.db.test_assistant_database import proposal  # noqa: E402
from tests.db.test_connector_api import BASE, Env, clean, create  # noqa: E402, F401
from tests.db.test_connector_sqlgen_service import FakeModel as SqlModel  # noqa: E402
from tests.helpers import make_hit  # noqa: E402

# ruff: noqa: F811

pytestmark = pytest.mark.db
SEARCH = plan("tool", tool="documents.search", arguments={"query": "x"})
PROPOSE = plan("tool", tool="database.propose_query", arguments={})
HELD = object()  # an answer of the model that does not come until it is cancelled or released


class Model:
    """Behaves like the real adapter: a held call ends as soon as its cancellation fires."""

    def __init__(self):
        self.answers, self.calls = [plan("unsupported")], 0
        self.holding, self.cancelled, self.release = threading.Event(), threading.Event(), threading.Event()

    def __call__(self, messages, cancellation, response_format=None):
        self.calls += 1
        said = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if said is not HELD:
            return said
        stop = threading.Event()
        cancellation.on_cancel(stop.set)
        cancellation.on_cancel(self.cancelled.set)
        self.holding.set()
        while not (stop.wait(0.02) or self.release.is_set()):
            pass
        raise ModelFailure("model_error")


class HoldingDriver(FakeDriver):
    """A query on the external database that runs until the cancel request reaches it."""

    def __init__(self):
        super().__init__()
        self.hold, self.running, self.cancel_arrived = False, threading.Event(), threading.Event()

    def run(self, target, password, sql, limits, cancel=None):
        if not self.hold:
            return super().run(target, password, sql, limits, cancel)
        self.calls.append(("run", target, password, sql, limits))
        cancel.attach(self.cancel_arrived.set)
        self.running.set()
        try:
            if self.cancel_arrived.wait(10):
                raise DriverError("cancelled")
            raise DriverError("timeout")
        finally:
            cancel.detach()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setattr(config, "ASSISTANT_ENABLED", True)
    monkeypatch.setattr(config, "ASSISTANT_MAX_CONCURRENT", 1)  # one place: whether it is given back can be seen
    monkeypatch.setattr(config, "WARMUP", False)
    return monkeypatch


@pytest.fixture
def served(settings, database):
    """A factory: the application with the assistant, on a real port."""
    running = []

    def start():
        model, driver = Model(), HoldingDriver()
        port = free_port()
        settings.setattr(config, "PORT", port)
        settings.setattr(assistant_wiring, "local_model", model)
        settings.setattr(assistant_wiring, "synthesis_model", model)
        env = Env(KeyRing(), driver, settings)
        env.model, env.driver, env.port = model, driver, port
        env.sign_in()
        server = uvicorn.Server(uvicorn.Config(env.app, host="127.0.0.1", port=port, log_level="error", lifespan="off"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        running.append((server, thread, env))
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        return env

    yield start
    for server, thread, env in running:
        env.model.release.set()
        server.should_exit = True
        thread.join(10)


def send(env, path, body):
    """The request on a bare socket; the test decides when to hang up."""
    sock = socket.create_connection(("127.0.0.1", env.port))
    data = json.dumps(body).encode()
    head = (
        f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{env.port}\r\nContent-Type: application/json\r\n"
        f"Authorization: Bearer {env.token}\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n"
    ).encode()
    sock.sendall(head + data)
    return sock


def answer_of(sock, seconds=15):
    sock.settimeout(seconds)
    received = b""
    while True:
        piece = sock.recv(65536)
        if not piece:
            break
        received += piece
    sock.close()
    return json.loads(received.split(b"\r\n\r\n", 1)[1])


def ask(env, message="savol", **more):
    return answer_of(send(env, "/api/v1/assistant/messages", {"message": message, **more}))


def hang_up(env, message="savol", when=None, **more):
    sock = send(env, "/api/v1/assistant/messages", {"message": message, **more})
    assert when.wait(5), "the step never started"
    time.sleep(0.2)
    sock.close()
    return time.monotonic()


def wait_for(condition, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def completions(env):
    return [(i["reason"], i.get("category")) for i in env.events.items if i["event"] == "assistant_completed"]


def tool_ends(env):
    return [i["reason"] for i in env.events.items if i["event"] == "assistant_tool_finished"]


def test_control_a_client_that_stays_gets_its_answer(served):
    env = served()
    assert ask(env)["status"] == "unsupported" and completions(env) == [("unsupported", None)]


def test_hanging_up_while_the_model_plans_stops_the_model_and_runs_nothing(served):
    env = served()
    env.model.answers = [HELD]
    closed = hang_up(env, when=env.model.holding)
    assert env.model.cancelled.wait(3), "the cancellation never reached the model call"
    assert time.monotonic() - closed < 2
    assert wait_for(lambda: completions(env) == [("cancelled", None)])
    assert tool_ends(env) == []


def test_hanging_up_while_the_answer_is_worded_does_not_end_in_success(served, monkeypatch):
    env = served()
    monkeypatch.setattr(answer, "retrieve", lambda q, repo=None: [make_hit(0.8, "a.txt", "Lola-5G", [2])])
    env.model.answers = [SEARCH, HELD]
    hang_up(env, when=env.model.holding)  # the search has succeeded; the answer is being written
    assert env.model.cancelled.wait(3)
    assert wait_for(lambda: completions(env) == [("cancelled", None)])
    assert tool_ends(env) == ["ok"]  # the search itself did end well, and the REQUEST did not


def test_a_search_that_cannot_be_stopped_keeps_its_place_until_it_ends_and_its_result_is_never_used(
    served, monkeypatch
):
    """Like the vector search: it does not react to a cancellation."""
    searching, release, told = threading.Event(), threading.Event(), threading.Event()

    def retrieve(query, repo=None):
        scope = llm.current_scope()  # what the embedding call of the real search registers with
        searching.set()
        release.wait(20)
        if scope.cancelled:
            told.set()
        return [make_hit(0.8, "a.txt", "Lola-5G", [2])]

    monkeypatch.setattr(answer, "retrieve", retrieve)
    env = served()
    env.model.answers = [SEARCH]
    hang_up(env, when=searching)
    assert wait_for(lambda: completions(env) == [("cancelled", None)], 3)  # not waiting for the search to end
    assert tool_ends(env) == ["cancelled"]

    second = ask(env)  # the abandoned search is still running: it still holds the one place for a tool
    assert (second["status"], second["error"]) == ("failed", {"code": "busy"})
    assert not release.is_set()

    release.set()
    assert told.wait(3), "the cancellation never reached the search"
    env.model.answers = [SEARCH, "javob [1]"]
    assert wait_for(lambda: ask(env)["status"] == "completed", 5)
    assert tool_ends(env)[0] == "cancelled" and tool_ends(env).count("cancelled") == 1


def propose_on_a_connection(env):
    sql_model = SqlModel()
    sql_model.text = proposal()
    env.service._sql_completer = sql_model
    cid = create(env)["id"]
    assert env.call("POST", f"{BASE}/{cid}/schema/discover").status_code == 200
    body = {"items": [{"kind": "table", "schema": "sales", "object": "customer"}], "base_revision": 0}
    assert env.call("PUT", f"{BASE}/{cid}/schema/selections", json=body).status_code == 200
    env.model.answers = [PROPOSE]
    asked = ask(env, "mijozlar", connection_id=cid)
    assert asked["status"] == "approval_required", asked
    return cid, asked["approval"]["id"]


def test_hanging_up_during_an_approved_query_cancels_it_on_the_external_database(served):
    env = served()
    cid, approval = propose_on_a_connection(env)
    env.driver.hold = True
    before = len(env.events.items)
    sock = send(env, f"/api/v1/assistant/approvals/{approval}", {"decision": "approve"})
    assert env.driver.running.wait(5)
    time.sleep(0.2)
    closed = time.monotonic()
    sock.close()
    assert env.driver.cancel_arrived.wait(3), "the cancellation never reached the query"
    assert time.monotonic() - closed < 2
    assert wait_for(lambda: len(completions(env)) == 2)
    assert completions(env)[-1] == ("cancelled", None)
    new = [(i["event"], i["reason"]) for i in env.events.items[before:]]
    assert ("assistant_tool_finished", "cancelled") in new and ("assistant_tool_finished", "ok") not in new
    assert wait_for(lambda: ("sql_executed", "cancelled") in [(i["event"], i["reason"]) for i in env.events.items])
    again = env.call("POST", f"/api/v1/assistant/approvals/{approval}", json={"decision": "approve"})
    assert again.status_code == 404  # the approval was used: nothing can run it a second time

    env.driver.hold = False  # the connection and the places are free again
    done = env.call("POST", f"{BASE}/{cid}/sql/execute", json={"sql": "SELECT id FROM sales.customer"})
    assert done.status_code == 200


def test_a_timeout_is_answered_to_a_waiting_client_as_a_timeout_not_as_a_cancellation(served, settings, monkeypatch):
    settings.setattr(config, "ASSISTANT_TOOL_TIMEOUT_S", 1.0)
    release = threading.Event()
    monkeypatch.setattr(answer, "retrieve", lambda q, repo=None: release.wait(10) and [])
    env = served()
    env.model.answers = [SEARCH]
    try:
        reply = ask(env)
    finally:
        release.set()
    assert (reply["status"], reply["error"], reply["tool_status"]) == ("failed", {"code": "tool_timeout"}, "failed")
    assert tool_ends(env) == ["timeout"] and completions(env) == [("failed", "tool_timeout")]
