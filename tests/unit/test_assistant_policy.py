"""M4.5: authorization is decided by the server, never by the model; approvals bind exactly what the user saw; execution
is bounded, recorded before it starts, and its output is checked."""

import threading
import time

import pytest

from rag.assistant.approvals import ApprovalStore
from rag.assistant.audit import Audit
from rag.assistant.contracts import (
    Classification,
    Permission,
    ProjectScope,
    Resource,
    Source,
    ToolFailure,
    ToolResult,
)
from rag.assistant.executor import ToolExecutor
from rag.assistant.policy import PolicyService, grants
from rag.assistant.registry import ToolRegistry
from tests.assistant_support import ALL_PERMISSIONS, CONNECTION, EchoTool, Text, context
from tests.auth_support import Events


def build(*tools, events=None, concurrent=2, **policy):
    registry = ToolRegistry(tools or [EchoTool()])
    service = PolicyService(registry, **policy)
    events = events or Events()
    return service, ToolExecutor(service, Audit(events), concurrent), events


def run(executor, ctx=None, tool="test.echo", arguments=None, approval=None):
    return executor.execute(tool, {"query": "hi"} if arguments is None else arguments, ctx or context(), approval)


# ---------- the decision ----------


def test_an_allowed_read_only_tool_runs():
    tool = EchoTool()
    _policy, executor, events = build(tool)
    outcome = run(executor)
    assert (outcome.status, outcome.code, outcome.result.output.text) == ("ok", None, "hi")
    assert events.names() == [("assistant_tool_started", "ok"), ("assistant_tool_finished", "ok")]


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"permissions": frozenset()}, "permission_denied"),
        ({"permissions": frozenset({Permission.DATABASE_SCHEMA})}, "permission_denied"),
        ({"principal_id": ""}, "unauthenticated"),
        ({"session_ref": ""}, "unauthenticated"),
        ({"project": ProjectScope("someone-elses-project", documents=True)}, "out_of_scope"),
        ({"project": ProjectScope("local", documents=False, connection_id=CONNECTION)}, "out_of_scope"),
        ({"deadline": 0.0}, "deadline_exceeded"),
    ],
)
def test_without_every_condition_nothing_runs(changes, code):
    tool = EchoTool()
    _policy, executor, events = build(tool)
    outcome = run(executor, context(**changes))
    assert (outcome.status, outcome.code) == ("denied", code) and tool.calls == []
    assert events.names() == [("assistant_denied", "denied")] and events.items[0]["category"] == code


def test_an_unknown_and_a_disabled_tool_are_refused():
    off, config_off = EchoTool("test.off", enabled=False), EchoTool("test.config_off")
    _policy, executor, _events = build(off, config_off, disabled=frozenset({"test.config_off"}))
    assert run(executor, tool="test.nope").code == "unknown_tool"
    assert run(executor, tool="test.off").code == "tool_disabled"
    assert run(executor, tool="test.config_off").code == "tool_disabled"
    assert off.calls == [] and config_off.calls == []


def test_a_cancelled_request_runs_nothing():
    tool = EchoTool()
    _policy, executor, _events = build(tool)
    ctx = context()
    ctx.cancellation.cancel()
    assert run(executor, ctx).code == "cancelled" and tool.calls == []


def test_when_the_policy_itself_fails_the_answer_is_no():
    tool = EchoTool()
    _policy, executor, _events = build(tool)

    class Broken(frozenset):
        def __le__(self, other):
            raise RuntimeError("boom")

        __ge__ = __le__

    outcome = run(executor, context(permissions=Broken(ALL_PERMISSIONS)))
    assert (outcome.status, outcome.code) == ("denied", "policy_error") and tool.calls == []


def test_an_action_is_not_permitted_in_this_milestone_even_with_approval():
    tool = EchoTool(classification=Classification.ACTION, requires_approval=True)
    policy, executor, _events = build(tool)
    ctx = context()
    store = ApprovalStore(60)
    pending = store.request("test.echo", {"query": "hi"}, ctx, {}, {}, "q")
    approved = store.approve(pending.id, ctx.principal_id, ctx.session_ref)
    assert run(executor, ctx, approval=approved).code == "classification_not_allowed" and tool.calls == []
    assert policy.visible(ctx) == ()


def test_the_rights_come_from_the_kind_of_principal_and_the_scope_never_from_a_request():
    local = ProjectScope("local", documents=True)
    assert grants("local-owner", local) == frozenset({Permission.DOCUMENTS_READ})
    with_connection = ProjectScope("local", documents=True, connection_id=CONNECTION)
    assert grants("local-owner", with_connection) == ALL_PERMISSIONS
    assert grants("guest", with_connection) == frozenset() and grants("administrator", local) == frozenset()


def test_only_the_tools_this_request_may_use_are_visible_and_never_the_hidden_ones():
    docs = EchoTool("test.docs")
    base = EchoTool("test.base", resource=Resource.CONNECTION, permissions=frozenset({Permission.DATABASE_SCHEMA}))
    hidden = EchoTool("test.hidden", planner_visible=False, requires_approval=True)
    off = EchoTool("test.off", enabled=False)
    policy, _executor, _events = build(docs, base, hidden, off)
    local = context(permissions=grants("local-owner", ProjectScope("local", documents=True)))
    assert [t.definition.id for t in policy.visible(local)] == ["test.docs"]
    both = context(project=ProjectScope("local", documents=True, connection_id=CONNECTION))
    assert [t.definition.id for t in policy.visible(both)] == ["test.base", "test.docs"]
    assert policy.visible(context(permissions=frozenset())) == ()


# ---------- approval ----------


def needs_approval(**changes):
    return EchoTool(requires_approval=True, **changes)


def test_a_tool_that_needs_approval_does_not_run_without_it():
    tool = needs_approval()
    _policy, executor, _events = build(tool)
    assert run(executor).code == "approval_required" and tool.calls == []


def test_an_approval_runs_exactly_what_was_shown_once_with_the_servers_binding():
    tool = needs_approval()
    _policy, executor, _events = build(tool)
    ctx, store = context(), ApprovalStore(60)
    pending = store.request("test.echo", {"query": "hi"}, ctx, {"expected": 7}, {"shown": "hi"}, "q")
    assert run(executor, ctx, approval=pending).code == "approval_invalid"  # requested is not approved
    approved = store.approve(pending.id, ctx.principal_id, ctx.session_ref)
    outcome = run(executor, ctx, approval=approved)
    assert outcome.status == "ok" and tool.calls[0][2] == {"expected": 7}
    assert run(executor, ctx, approval=approved).code == "approval_invalid"  # once only
    assert store.approve(pending.id, ctx.principal_id, ctx.session_ref) is None
    assert len(tool.calls) == 1


@pytest.mark.parametrize(
    "arguments,changes",
    [
        ({"query": "something else"}, {}),
        ({"query": "hi"}, {"principal_id": "another-person"}),
        ({"query": "hi"}, {"session_ref": "another-session"}),
        ({"query": "hi"}, {"project": ProjectScope("local", documents=True, connection_id=CONNECTION)}),
    ],
)
def test_an_approval_is_not_valid_for_other_arguments_a_person_a_session_or_a_scope(arguments, changes):
    tool = needs_approval()
    _policy, executor, _events = build(tool)
    ctx, store = context(), ApprovalStore(60)
    pending = store.request("test.echo", {"query": "hi"}, ctx, {}, {}, "q")
    approved = store.approve(pending.id, ctx.principal_id, ctx.session_ref)
    other = context(**{"correlation_id": ctx.correlation_id, **changes})
    assert run(executor, other, arguments=arguments, approval=approved).code == "approval_invalid"
    assert tool.calls == []


def test_an_approval_is_only_found_by_its_own_person_and_session_and_not_after_it_expired():
    now = [100.0]
    store = ApprovalStore(60, clock=lambda: now[0])
    ctx = context()
    pending = store.request("test.echo", {"query": "hi"}, ctx, {}, {}, "q")
    assert store.approve(pending.id, "another-person", ctx.session_ref) is None
    assert store.approve(pending.id, ctx.principal_id, "another-session") is None
    assert store.approve("no-such-id", ctx.principal_id, ctx.session_ref) is None
    assert store.find(pending.id, ctx.principal_id, ctx.session_ref) is pending  # the failed tries did not use it up
    now[0] += 61
    assert store.approve(pending.id, ctx.principal_id, ctx.session_ref) is None


def test_a_rejected_approval_is_gone_and_the_number_of_pending_ones_is_bounded():
    store = ApprovalStore(60, max_pending=3)
    ctx = context()
    made = [store.request("test.echo", {"query": str(n)}, ctx, {}, {}, "q") for n in range(5)]
    assert store.find(made[0].id, ctx.principal_id, ctx.session_ref) is None
    assert store.find(made[4].id, ctx.principal_id, ctx.session_ref) is made[4]
    assert store.reject(made[4].id, ctx.principal_id, ctx.session_ref) is made[4]
    assert store.approve(made[4].id, ctx.principal_id, ctx.session_ref) is None
    assert len({p.id for p in made}) == 5 and all(len(p.id) >= 32 for p in made)


def test_what_was_approved_cannot_be_changed_afterwards():
    store, ctx = ApprovalStore(60), context()
    arguments, binding = {"query": "hi"}, {"expected": {"revision": 1}}
    pending = store.request("test.echo", arguments, ctx, binding, {}, "q")
    arguments["query"] = "changed"
    binding["expected"]["revision"] = 2
    assert pending.arguments == {"query": "hi"} and pending.binding == {"expected": {"revision": 1}}


# ---------- bounded execution ----------


@pytest.mark.parametrize("arguments", [{}, {"query": 5}, {"query": "x" * 500}, {"query": "hi", "project_id": "p"}, []])
def test_arguments_that_do_not_fit_the_schema_run_nothing(arguments):
    tool = EchoTool()
    _policy, executor, _events = build(tool)
    assert run(executor, arguments=arguments).code == "invalid_arguments" and tool.calls == []


def test_without_a_record_of_the_start_nothing_is_executed():
    tool = EchoTool()
    events = Events()
    events.lost = True
    _policy, executor, _ = build(tool, events=events)
    outcome = run(executor)
    assert (outcome.status, outcome.code) == ("failed", "security_log_unavailable") and tool.calls == []
    events.lost = False
    assert run(executor).status == "ok"  # nothing stayed taken


def test_the_record_of_the_start_is_there_when_the_tool_is_called():
    events, seen = Events(), []

    def behaviour(arguments, ctx):
        seen.append(events.names()[-1])
        return ToolResult(Text(text="x"))

    _policy, executor, _ = build(EchoTool(behaviour=behaviour), events=events)
    run(executor)
    assert seen == [("assistant_tool_started", "ok")]


def test_a_tool_that_takes_too_long_is_given_up_told_to_stop_and_keeps_its_slot_until_it_ends():
    release, stopped = threading.Event(), threading.Event()

    def slow(arguments, ctx):
        ctx.cancellation.on_cancel(stopped.set)
        release.wait(10)
        return ToolResult(Text(text="late"))

    tool = EchoTool(behaviour=slow, timeout_s=0.3)
    _policy, executor, events = build(tool, concurrent=1)
    ctx = context()
    started = time.monotonic()
    outcome = run(executor, ctx)
    assert (outcome.status, outcome.code, outcome.result) == ("failed", "tool_timeout", None)
    assert time.monotonic() - started < 3 and stopped.wait(1)
    assert not ctx.cancellation.cancelled  # the step was stopped, not the request
    assert run(executor).code == "busy"  # the thread is still there
    release.set()
    deadline = time.monotonic() + 5
    outcome = run(executor)
    while outcome.code == "busy" and time.monotonic() < deadline:
        outcome = run(executor)
    assert outcome.status == "ok"  # the slot came back when the thread ended
    assert events.names().count(("assistant_tool_finished", "timeout")) == 1


def test_the_time_left_for_the_request_bounds_the_tool():
    tool = EchoTool(behaviour=lambda a, c: time.sleep(2), timeout_s=30)
    _policy, executor, _events = build(tool)
    started = time.monotonic()
    assert run(executor, context(deadline=time.monotonic() + 0.3)).code == "tool_timeout"
    assert time.monotonic() - started < 1.5


def test_cancelling_the_request_stops_the_wait_and_reaches_the_tool():
    stopped = threading.Event()

    def slow(arguments, ctx):
        ctx.cancellation.on_cancel(stopped.set)
        stopped.wait(10)
        return ToolResult(Text(text="late"))

    _policy, executor, events = build(EchoTool(behaviour=slow))
    ctx = context()
    threading.Timer(0.2, ctx.cancellation.cancel).start()
    assert run(executor, ctx).code == "cancelled" and stopped.wait(1)
    assert events.names()[-1] == ("assistant_tool_finished", "cancelled")


def test_only_as_many_tools_run_at_once_as_allowed():
    gate = threading.Event()

    def wait(arguments, ctx):
        gate.wait(10)
        return ToolResult(Text(text="ok"))

    _policy, executor, _events = build(EchoTool(behaviour=wait), concurrent=1)
    first = threading.Thread(target=run, args=(executor,))
    first.start()
    time.sleep(0.2)
    assert run(executor).code == "busy"
    gate.set()
    first.join(5)
    assert run(executor).status == "ok"


@pytest.mark.parametrize(
    "failure,code",
    [(ToolFailure("context_stale"), "context_stale"), (RuntimeError("password=hunter2"), "tool_failed")],
)
def test_a_failure_becomes_a_fixed_code_without_the_text_of_the_error(failure, code, caplog):
    def fail(arguments, ctx):
        raise failure

    _policy, executor, events = build(EchoTool(behaviour=fail))
    outcome = run(executor)
    assert (outcome.status, outcome.code, outcome.result) == ("failed", code, None)
    assert "hunter2" not in caplog.text and "hunter2" not in str(events.items)
    assert events.items[-1]["category"] == code


@pytest.mark.parametrize(
    "result",
    [
        None,
        "text",
        {"text": "x"},
        ToolResult(output={"text": "x"}),
        ToolResult(Text.model_construct(text=5)),
        ToolResult(Text(text="x" * 5000)),
        ToolResult(Text(text="x"), (Source("rumour", "x", {}),)),
        ToolResult(Text(text="x"), ("not a source",)),
    ],
)
def test_output_that_does_not_match_the_contract_is_not_passed_on(result):
    _policy, executor, events = build(EchoTool(behaviour=lambda a, c: result))
    outcome = run(executor)
    assert (outcome.status, outcome.code, outcome.result) == ("failed", "invalid_output", None)
    assert events.names()[-1] == ("assistant_tool_finished", "invalid_output")


def test_two_runs_that_pass_the_check_at_the_same_time_still_get_only_one_execution():
    """`covers` can be true for both before either has started: `consume` alone decides which one runs."""
    store, ctx = ApprovalStore(60), context()
    pending = store.request("test.echo", {"query": "hi"}, ctx, {}, {}, "q")
    approved = store.approve(pending.id, ctx.principal_id, ctx.session_ref)
    assert approved.covers("test.echo", {"query": "hi"}, ctx) and approved.covers("test.echo", {"query": "hi"}, ctx)
    assert [approved.consume(), approved.consume()] == [True, False]
