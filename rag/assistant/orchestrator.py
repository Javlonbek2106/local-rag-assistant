"""From a message to an answer: plan (one question to the local model), check the proposal, run at most ONE tool through
the executor, put its result into words, and say where it came from. A run that needs the user's "yes" stops with an
approval request and continues only through `resolve`.

The model decides nothing that matters here: which tools exist and may be used comes from the registry and the policy,
and what a tool reads is only ever given to the step that words the answer, which can call nothing."""

import dataclasses
import logging
import threading
import time
from typing import NamedTuple

from pydantic import ValidationError

from rag.assistant import planner
from rag.assistant.contracts import ModelFailure
from rag.assistant.errors import AssistantError
from rag.assistant.executor import Busy, Cancelled, TimedOut, run_bounded

log = logging.getLogger(__name__)
MAX_ANSWER_CHARS = 20000
CHAT_RULES = (
    "You are the assistant of a local application that works with the user's documents and databases. No tool was "
    "used for this message: you have NOT looked at any document or database, so state no fact about the user's data, "
    "numbers or business, and do not claim that anything was done. Answer briefly, in the language of the message."
)
# How a finished request is written in the security log.
OUTCOMES = {
    "completed": "completed",
    "clarification_required": "clarify",
    "approval_required": "needs_approval",
    "unsupported": "unsupported",
    "unavailable": "unavailable",
    "failed": "failed",
    "cancelled": "cancelled",
    "rejected": "rejected",
}


class Limits(NamedTuple):
    message_max_chars: int
    planner_timeout_s: float
    synthesis_timeout_s: float
    max_concurrent: int


def reply(context, status, **fields):
    """The one shape of every answer."""
    base = {
        "correlation_id": context.correlation_id,
        "status": status,
        "answer": None,
        "grounded": False,
        "synthesis": "none",  # "model", "deterministic" (made from the result alone) or "none"
        "sources": [],
        "tools_used": [],
        "tool_status": None,
        "truncated": False,
        "clarification": None,
        "approval": None,
        "data": None,
        "error": None,
        "duration_ms": 0,
    }
    base.update(fields)
    return base


def failed(context, code, status="failed", **fields):
    return reply(context, status, error={"code": code}, **fields)


def _sources(sources):
    return [{"kind": s.kind, "label": s.label, "ref": s.ref} for s in sources]


class Orchestrator:
    def __init__(self, policy, executor, approvals, model, audit, limits, synthesis_model=None):
        """`model(messages, cancellation, response_format=None) -> str` is the local model that PLANS; it raises
        ModelFailure. `synthesis_model` (the same signature) words an answer: a conversation reply or a tool's result;
        left out, `model` does both. There is no other model, and neither takes the other's place."""
        self.policy, self._executor, self._approvals = policy, executor, approvals
        self._model, self._audit, self._limits = model, audit, limits
        self._synthesis = synthesis_model or model
        self._slots = threading.BoundedSemaphore(max(1, limits.max_concurrent))
        # a model call keeps its place until its THREAD ends, also when the request has stopped waiting for it
        self._model_slots = threading.BoundedSemaphore(max(1, limits.max_concurrent))

    # ----- the two entry points -----

    def handle(self, message, context):
        message = self._message(message)
        context = dataclasses.replace(context, request_text=message)
        started = time.monotonic()
        self._claim()
        try:
            if not self._audit.record("assistant_started", "ok", context):
                raise AssistantError("security_log_unavailable", 503)
            return self._completed(self._handle(message, context), context, started)
        finally:
            self._slots.release()

    def pending(self, approval_id, principal_id, session_ref):
        """The approval this caller is waiting on, or None. (The API reads its scope to build the context.)"""
        return self._approvals.find(approval_id, principal_id, session_ref)

    def resolve(self, approval_id, approve, context):
        """The user's answer to an approval request. Only this, from the user's own request, can approve."""
        started = time.monotonic()
        self._claim()  # first: being busy must not use the approval up
        try:
            take = self._approvals.approve if approve else self._approvals.reject
            waiting = take(approval_id, context.principal_id, context.session_ref)
            if waiting is None:
                self._audit.record("assistant_approval", "invalid", context)
                raise AssistantError("approval_not_found", 404)
            context = dataclasses.replace(context, correlation_id=waiting.correlation_id, request_text=waiting.question)
            word = "approved" if approve else "rejected"
            written = self._audit.record("assistant_approval", word, context, tool=waiting.tool_id)
            if not approve:
                return self._completed(reply(context, "rejected"), context, started)
            if not written:
                raise AssistantError("security_log_unavailable", 503)
            outcome = self._executor.execute(waiting.tool_id, waiting.arguments, context, waiting)
            tool = self.policy.registry.get(waiting.tool_id)
            return self._completed(self._after(tool, outcome, context), context, started)
        finally:
            self._slots.release()

    # ----- the pipeline -----

    def _message(self, message):
        if (
            not isinstance(message, str)
            or not message.strip()
            or len(message) > self._limits.message_max_chars
            or "\x00" in message
        ):
            raise AssistantError("invalid_message", 400)
        return message.strip()

    def _claim(self):
        if not self._slots.acquire(blocking=False):
            raise AssistantError("busy", 429)

    def _discarded(self, answer, context):
        """What is left of an answer whose request was cancelled: nothing of it counts as done, and nothing waits."""
        if answer["approval"]:
            self._approvals.discard(answer["approval"]["id"])
        used = answer["tools_used"]
        return reply(context, "cancelled", tools_used=used, tool_status="cancelled" if used else None)

    def _completed(self, answer, context, started):
        # the one place every answer passes: whichever way it was made, a cancelled request does not end in success
        if context.cancellation.cancelled and answer["status"] != "rejected":
            answer = self._discarded(answer, context)
        answer["duration_ms"] = int((time.monotonic() - started) * 1000)
        code = (answer["error"] or {}).get("code")
        self._audit.record(
            "assistant_completed",
            OUTCOMES[answer["status"]],
            context,
            duration_ms=answer["duration_ms"],
            category=code,
        )
        log.info(
            "assistant: request=%s status=%s code=%s ms=%d",
            context.correlation_id,
            answer["status"],
            code,
            answer["duration_ms"],
        )
        return answer

    def _ask(self, messages, context, timeout_s, response_format=None, wording=False):
        """One bounded, cancellable call of a local model (the wording one when `wording`, else the planner). Raises
        ModelFailure or Cancelled."""
        model = self._synthesis if wording else self._model
        timeout = min(timeout_s, context.remaining())
        if timeout <= 0:
            raise ModelFailure("model_timeout")
        try:
            return run_bounded(
                lambda step: model(messages, step, response_format=response_format),
                timeout,
                context.cancellation,
                self._model_slots,
            )
        except TimedOut:
            raise ModelFailure("model_timeout") from None
        except Busy:  # calls that were given up are still running
            raise ModelFailure("busy") from None
        except (ModelFailure, Cancelled):
            raise
        except Exception as failure:  # noqa: BLE001 - nothing of the client's own text goes on
            log.warning(
                "assistant: the model call failed unexpectedly: request=%s type=%s",
                context.correlation_id,
                type(failure).__name__,
            )
            raise ModelFailure("model_error") from None

    def _handle(self, message, context):
        visible = self.policy.visible(context)
        try:
            proposal = planner.parse(
                self._ask(
                    planner.messages(visible, message),
                    context,
                    self._limits.planner_timeout_s,
                    planner.output_schema(visible),
                )
            )
        except Cancelled:
            return reply(context, "cancelled")
        except (ModelFailure, planner.PlanError) as failure:
            code = failure.code if isinstance(failure, ModelFailure) else "planning_failed"
            self._audit.record("assistant_intent", "failed", context, category=code)
            return failed(context, code)
        self._audit.record("assistant_intent", proposal.decision, context)
        if proposal.decision == "clarify":
            return reply(context, "clarification_required", clarification=proposal.question.strip())
        if proposal.decision == "unsupported":
            return reply(context, "unsupported")
        if proposal.decision == "answer":
            return self._chat(message, context)
        return self._tool(proposal, visible, context)

    def _chat(self, message, context):
        messages = [{"role": "system", "content": CHAT_RULES}, {"role": "user", "content": message}]
        try:
            text = self._ask(messages, context, self._limits.synthesis_timeout_s, wording=True).strip()
        except Cancelled:
            return reply(context, "cancelled")
        except ModelFailure as failure:
            return failed(context, failure.code)
        if not text:
            return failed(context, "model_error")
        return reply(context, "completed", answer=text[:MAX_ANSWER_CHARS], synthesis="model")

    def _rejected_selection(self, context, code, tool_id=None, status="failed"):
        self._audit.record("assistant_selected", "rejected", context, tool=tool_id, category=code)
        return failed(context, code, status=status)

    def _tool(self, proposal, visible, context):
        tool = self.policy.registry.get(proposal.tool)
        if tool is None:
            return self._rejected_selection(context, "unknown_tool")
        tool_id = tool.definition.id
        if tool not in visible:
            decision = self.policy.decide(tool_id, context)
            self._audit.record(
                "assistant_denied", "denied", context, tool=tool_id, category=decision.code or "tool_unavailable"
            )
            return failed(context, "tool_unavailable", status="unavailable")
        arguments = proposal.arguments
        try:
            # exactly what the contract declares: a missing object or one extra property refuses the call
            tool.definition.input_model.model_validate(arguments, strict=True)
        except ValidationError:
            return self._rejected_selection(context, "invalid_arguments", tool_id)
        self._audit.record("assistant_selected", "ok", context, tool=tool_id)
        if tool.definition.requires_approval:
            return self._request_approval(tool, arguments, context, {}, {"arguments": arguments})
        return self._after(tool, self._executor.execute(tool_id, arguments, context), context)

    def _request_approval(self, tool, arguments, context, binding, preview, **fields):
        """Ask the user; but never for something the policy would refuse even with their "yes"."""
        tool_id = tool.definition.id
        decision = self.policy.decide(tool_id, context, arguments)
        if decision.code != "approval_required":
            code = decision.code or "policy_error"
            self._audit.record("assistant_denied", "denied", context, tool=tool_id, category=code)
            return failed(context, code, **fields)
        waiting = self._approvals.request(tool_id, arguments, context, binding, preview, context.request_text)
        self._audit.record("assistant_approval", "requested", context, tool=tool_id)
        return reply(
            context,
            "approval_required",
            approval={
                "id": waiting.id,
                "tool_id": tool_id,
                "tool_name": tool.definition.name,
                "preview": waiting.preview,
                "expires_in_s": waiting.expires_in(),
            },
            **fields,
        )

    def _after(self, tool, outcome, context):
        used = [tool.definition.id]
        if outcome.status != "ok":
            if outcome.code == "cancelled":
                return reply(context, "cancelled", tools_used=used, tool_status=outcome.status)
            if outcome.status == "denied":
                return failed(context, outcome.code)
            return failed(context, outcome.code, tools_used=used, tool_status="failed")
        result = outcome.result
        done = {"tools_used": used, "tool_status": "ok", "truncated": result.truncated}
        if result.clarification:
            return reply(context, "clarification_required", clarification=result.clarification, **done)
        follow = result.next_action
        if follow is not None:
            next_tool = self.policy.registry.get(follow.tool_id)
            try:
                next_tool.definition.input_model.model_validate(follow.arguments, strict=True)
            except ValidationError:
                return failed(context, "invalid_output", **done)
            return self._request_approval(
                next_tool,
                follow.arguments,
                context,
                follow.binding,
                follow.preview,
                sources=_sources(result.sources),
                **done,
            )
        return self._word(tool, result, context, done)

    def _word(self, tool, result, context, done):
        data = result.output.model_dump(mode="json") if tool.returns_data else None
        try:
            composition = tool.compose(context.request_text, result)
        except Exception as failure:  # noqa: BLE001
            log.warning(
                "assistant: composing failed: request=%s type=%s", context.correlation_id, type(failure).__name__
            )
            return failed(context, "tool_failed", data=data, **done)
        code = None
        if composition.messages is not None:
            try:
                text = self._ask(composition.messages, context, self._limits.synthesis_timeout_s, wording=True).strip()
                if text:
                    answer, sources, grounded = tool.finalize(text[:MAX_ANSWER_CHARS], result)
                    return reply(
                        context,
                        "completed",
                        answer=answer,
                        grounded=grounded,
                        synthesis="model" if answer == text[:MAX_ANSWER_CHARS] else "deterministic",
                        sources=_sources(sources),
                        data=data,
                        **done,
                    )
                code = "model_error"
            except Cancelled:
                return reply(context, "cancelled", **done)
            except ModelFailure as failure:
                code = failure.code
        if composition.fallback is None:
            return failed(context, code or "tool_failed", data=data, **done)
        return reply(
            context,
            "completed",
            answer=composition.fallback,
            grounded=bool(result.sources),
            synthesis="deterministic",
            sources=_sources(result.sources),
            data=data,
            error={"code": code} if code else None,
            **done,
        )
