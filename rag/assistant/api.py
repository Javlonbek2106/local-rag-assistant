"""The two routes of the orchestrator, under /api/v1/assistant: a message, and the user's answer to an approval
request. There is no route that runs a tool by name.

The router knows nothing of authentication, projects or connections: `principal(request)` returns the signed-in
principal (or raises), `context_for(principal, session_ref, connection_id, ...)` builds the execution context from what
the SERVER knows, and `runner(request, work, cancel)` runs the blocking work and stops it when the client goes away."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from rag.assistant.contracts import Cancellation
from rag.assistant.errors import AssistantError

PREFIX = "/api/v1/assistant"
NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
UUID_TEXT = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class MessageBody(_Body):
    message: str = Field(min_length=1, max_length=8000)  # (the configured limit is checked by the orchestrator)
    # WHICH connection the user is working with; the server checks that it is theirs before it is put in scope
    connection_id: str | None = Field(default=None, max_length=36)
    conversation_id: str | None = Field(default=None, pattern=UUID_TEXT)  # a reference; nothing is stored


class ApprovalBody(_Body):
    decision: Literal["approve", "reject"]


def error_response(_request, error):
    return JSONResponse({"error": {"code": error.code}}, status_code=error.status, headers=NO_STORE)


def build_router(orchestrator, principal, context_for, runner):
    def no_store(response: Response):
        response.headers.update(NO_STORE)

    def caller(request: Request):
        # resolved before the body is looked at: without a session the answer is 401 whatever was sent
        who = principal(request)
        return who, request.state.session.ref

    Caller = Annotated[tuple, Depends(caller)]
    router = APIRouter(prefix=PREFIX, dependencies=[Depends(no_store)])

    async def run(request, work):
        cancel = Cancellation()
        outcome = await runner(request, lambda: work(cancel), cancel)
        return Response(status_code=499) if outcome is None else outcome

    @router.post("/messages")
    async def message(body: MessageBody, request: Request, who: Caller):
        person, session_ref = who

        def work(cancel):
            context = context_for(
                person, session_ref, body.connection_id, conversation_id=body.conversation_id, cancellation=cancel
            )
            return orchestrator.handle(body.message, context)

        return await run(request, work)

    @router.post("/approvals/{approval_id}")
    async def approval(approval_id: str, body: ApprovalBody, request: Request, who: Caller):
        person, session_ref = who

        def work(cancel):
            waiting = orchestrator.pending(approval_id, person.id, session_ref)
            # the scope is the one the approval was asked in, and is checked again now
            connection_id = waiting.project.connection_id if waiting else None
            context = context_for(person, session_ref, connection_id, cancellation=cancel)
            return orchestrator.resolve(approval_id, body.decision == "approve", context)

        return await run(request, work)

    return router


def install(app, orchestrator, principal, context_for, runner):
    app.add_exception_handler(AssistantError, error_response)
    previous = app.exception_handlers.get(RequestValidationError)

    async def invalid_request(request, error):
        """On these paths a malformed body is answered by field NAME only: nothing that was sent is repeated."""
        if not request.url.path.startswith(PREFIX):
            return await previous(request, error)
        fields = sorted({str(item["loc"][1]) for item in error.errors() if len(item.get("loc", ())) > 1})
        return JSONResponse({"error": {"code": "invalid_request", "fields": fields}}, status_code=422, headers=NO_STORE)

    app.add_exception_handler(RequestValidationError, invalid_request)
    app.include_router(build_router(orchestrator, principal, context_for, runner))
