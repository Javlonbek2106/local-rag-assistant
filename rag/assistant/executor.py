"""Running one tool: authorize, record, run within its bounds, check what comes out.

Python cannot kill a thread. Work that takes too long is therefore (1) told to stop through its cancellation, which the
tools pass on to what can really be stopped (the query on the external database, the model call), (2) given up: its
result is never used, and (3) still counted: it keeps its slot until its thread ends, so work that does not stop cannot
pile up beyond the limit."""

import dataclasses
import json
import logging
import threading
import time
from typing import NamedTuple

from pydantic import ValidationError

from rag.assistant.contracts import SOURCE_KINDS, ProposedAction, Source, ToolFailure, ToolResult

log = logging.getLogger(__name__)
POLL_S = 0.05


class Busy(Exception):
    pass


class TimedOut(Exception):
    pass


class Cancelled(Exception):
    pass


def run_bounded(work, timeout_s, cancellation, slots=None):
    """`work(step)` in a thread of its own, where `step` is the cancellation of this step. Returns what it returns and
    raises what it raises; TimedOut after `timeout_s`, Cancelled when the request is cancelled, Busy without a slot."""
    if cancellation.cancelled:
        raise Cancelled
    if slots is not None and not slots.acquire(blocking=False):
        raise Busy
    step = cancellation.child()
    done = threading.Event()
    box = {}

    def target():
        try:
            box["value"] = work(step)
        except BaseException as error:  # noqa: BLE001 - everything goes to the caller
            box["error"] = error
        finally:
            if slots is not None:
                slots.release()
            done.set()

    try:
        threading.Thread(target=target, daemon=True, name="assistant-step").start()
    except BaseException:
        if slots is not None:
            slots.release()
        raise
    end = time.monotonic() + timeout_s
    while not done.wait(max(0.0, min(POLL_S, end - time.monotonic()))):
        if cancellation.cancelled:
            step.cancel()
            raise Cancelled
        if time.monotonic() >= end:
            step.cancel()
            raise TimedOut
    if cancellation.cancelled:  # the work may have ended BECAUSE it was told to stop: its result is not used
        raise Cancelled
    if "error" in box:
        raise box["error"]
    return box["value"]


class Outcome(NamedTuple):
    status: str  # "ok", "denied" (nothing ran) or "failed"
    code: str | None = None
    result: ToolResult | None = None
    duration_ms: int = 0


def checked_result(tool, result):
    """The result, only if it is what the definition says it will be; otherwise None."""
    definition = tool.definition
    if not isinstance(result, ToolResult) or not isinstance(result.output, definition.output_model):
        return None
    try:
        data = result.output.model_dump(warnings="error")
        definition.output_model.model_validate(data, strict=True)
        if len(json.dumps(data, ensure_ascii=False, default=str)) > definition.max_output_chars:
            return None
    except (ValidationError, ValueError, TypeError):
        return None
    if not isinstance(result.sources, tuple) or not all(
        isinstance(s, Source) and s.kind in SOURCE_KINDS for s in result.sources
    ):
        return None
    follow = result.next_action
    if follow is not None and not (isinstance(follow, ProposedAction) and follow.tool_id in definition.may_request):
        return None
    if result.clarification is not None and not isinstance(result.clarification, str):
        return None
    return result


class ToolExecutor:
    def __init__(self, policy, audit, max_concurrent):
        self._policy, self._audit = policy, audit
        self._slots = threading.BoundedSemaphore(max(1, max_concurrent))

    def execute(self, tool_id, arguments, context, approval=None):
        tool = self._policy.registry.get(tool_id)
        known = tool.definition.id if tool else None
        values = None
        if tool is not None:
            try:
                values = tool.definition.input_model.model_validate(arguments, strict=True)
            except ValidationError:
                return Outcome("denied", "invalid_arguments")
        decision = self._policy.decide(tool_id, context, arguments, approval)
        if decision.allowed and tool.definition.requires_approval and not approval.consume():
            decision = decision._replace(allowed=False, code="approval_invalid")
        if not decision.allowed:
            if decision.code != "approval_required":
                self._audit.record("assistant_denied", "denied", context, tool=known, category=decision.code)
            return Outcome("denied", decision.code)
        definition = tool.definition
        binding = approval.binding if definition.requires_approval else None
        started = time.monotonic()

        def work(step):
            # no record, no execution: written by the thread that is about to run, once it has its slot
            if not self._audit.record("assistant_tool_started", "ok", context, tool=known):
                raise ToolFailure("security_log_unavailable")
            return tool.run(values, dataclasses.replace(context, cancellation=step), binding)

        try:
            result = run_bounded(
                work, min(definition.timeout_s, context.remaining()), context.cancellation, self._slots
            )
        except Busy:
            return Outcome("failed", "busy")
        except TimedOut:
            return self._finished("timeout", "tool_timeout", context, known, started)
        except Cancelled:
            return self._finished("cancelled", "cancelled", context, known, started)
        except ToolFailure as failure:
            if failure.code == "security_log_unavailable":
                return Outcome("failed", failure.code)
            return self._finished("failed", failure.code, context, known, started)
        except Exception as failure:  # noqa: BLE001 - nothing of the error's own text goes on or into a log
            log.warning(
                "tool failed unexpectedly: request=%s tool=%s type=%s",
                context.correlation_id,
                known,
                type(failure).__name__,
            )
            return self._finished("failed", "tool_failed", context, known, started)
        good = checked_result(tool, result)
        if good is None:
            return self._finished("invalid_output", "invalid_output", context, known, started)
        return self._finished("ok", None, context, known, started, good)

    def _finished(self, reason, code, context, tool_id, started, result=None):
        duration = int((time.monotonic() - started) * 1000)
        self._audit.record(
            "assistant_tool_finished", reason, context, tool=tool_id, duration_ms=duration, category=code
        )
        return Outcome("ok" if code is None else "failed", code, result, duration)
