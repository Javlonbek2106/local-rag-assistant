"""The types every part of the orchestrator shares. A new capability is a `Tool`: a validated `ToolDefinition`, a typed
input and output, `run`, and (when its result is to be put into words) `compose` and `finalize`."""

import threading
import time
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict


class Permission:
    DOCUMENTS_READ = "documents.read"
    DATABASE_SCHEMA = "database.read_schema"
    DATABASE_PROPOSE = "database.propose_sql"
    DATABASE_EXECUTE = "database.execute_read"


PERMISSIONS = frozenset(
    {Permission.DOCUMENTS_READ, Permission.DATABASE_SCHEMA, Permission.DATABASE_PROPOSE, Permission.DATABASE_EXECUTE}
)


class Classification:
    READ_ONLY = "read_only"
    ACTION = "action"  # changes something: never without approval, and not permitted at all in M4.5


class Resource:
    """What a tool works on; it is only offered when the request's project scope grants it."""

    DOCUMENTS = "documents"
    CONNECTION = "connection"


SOURCE_KINDS = frozenset({"document", "database", "api", "codebase", "business_context"})

# The one project until project registration exists (M4.6). It is chosen by the server, never by a request.
LOCAL_PROJECT = "local"


@dataclass(frozen=True)
class ProjectScope:
    """What the request may work on, established by the server: the document library and at most ONE external database
    connection whose ownership has already been checked."""

    project_id: str
    documents: bool = False
    connection_id: str | None = None

    def resources(self):
        found = {Resource.DOCUMENTS} if self.documents else set()
        if self.connection_id:
            found.add(Resource.CONNECTION)
        return frozenset(found)


class Cancellation:
    """ "Stop": set once, from any thread. Whoever does cancellable work registers how it is stopped."""

    def __init__(self):
        self._lock = threading.Lock()
        self._actions = []
        self.cancelled = False

    def on_cancel(self, action):
        with self._lock:
            if not self.cancelled:
                self._actions.append(action)
                return
        self._fire(action)

    def cancel(self):
        with self._lock:
            if self.cancelled:
                return
            self.cancelled = True
            actions, self._actions = self._actions, []
        for action in actions:
            self._fire(action)

    def child(self):
        """A cancellation of one step: cancelled with the request, but cancelling it leaves the request alone."""
        child = Cancellation()
        self.on_cancel(child.cancel)
        return child

    @staticmethod
    def _fire(action):
        try:
            action()
        except Exception:  # noqa: BLE001 - the work may already be over; the others must still be stopped
            pass


@dataclass(frozen=True)
class ExecutionContext:
    """Who asks, for what, with which rights, until when. Built by the server (rag/assistant_wiring.py) from the
    session; nothing in it comes from the model, and nothing a request says about rights or projects is in it."""

    project: ProjectScope
    principal_id: str
    principal_kind: str
    session_ref: str
    permissions: frozenset
    correlation_id: str
    deadline: float  # time.monotonic() when the whole request must be over
    request_text: str = ""
    conversation_id: str | None = None  # a reference only: no conversation is stored (M4.5)
    cancellation: Cancellation = field(default_factory=Cancellation)

    def remaining(self):
        return self.deadline - time.monotonic()


class ToolInput(BaseModel):
    """The arguments of a tool: no unknown field, no type coercion."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ToolOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


@dataclass(frozen=True)
class ToolDefinition:
    id: str
    name: str
    description: str  # shown to the planner: written here, in the code, never taken from data
    input_model: type
    output_model: type
    permissions: frozenset
    resource: str
    classification: str
    timeout_s: float
    max_output_chars: int
    requires_approval: bool
    planner_visible: bool = True  # False: the model cannot choose it; it is only reached as a declared follow-up
    enabled: bool = True
    may_request: frozenset = frozenset()  # tool ids this tool may ask the user to approve next
    audit: str = "required"  # every execution is recorded; there is no other policy


@dataclass(frozen=True)
class Source:
    kind: str
    label: str
    ref: dict


@dataclass(frozen=True)
class ProposedAction:
    """What a tool asks the user to approve next. `binding` is what the server remembers for the run (never the
    model's, never the client's); `preview` is what the user is shown."""

    tool_id: str
    arguments: dict
    preview: dict
    binding: dict


@dataclass(frozen=True)
class ToolResult:
    output: BaseModel
    sources: tuple = ()
    truncated: bool = False
    clarification: str | None = None  # the question that has to be answered before anything more can be done
    next_action: ProposedAction | None = None


@dataclass(frozen=True)
class Composition:
    """How a result is put into words: `messages` for the model (None: no model is needed) and `fallback`, a text made
    from the result alone (None: without the model there is no answer)."""

    messages: list | None = None
    fallback: str | None = None


class ToolFailure(Exception):
    """A tool could not do its work. `code` is a fixed word: no text of a library or a server goes on."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Tool:
    definition = None
    returns_data = False  # True: the response carries the typed output itself (for example the rows of a query)

    def run(self, arguments, context, binding=None):
        """`arguments` is an instance of definition.input_model. Returns a ToolResult."""
        raise NotImplementedError

    def compose(self, question, result):
        return Composition()

    def finalize(self, text, result):
        """(answer, sources, grounded) from what the model wrote about `result`."""
        return text, result.sources, bool(result.sources)


class ModelFailure(Exception):
    """The local model did not give an answer. `code` is a fixed word: model_unavailable, model_timeout, model_error,
    model_not_local, model_tls_failed or model_auth_failed."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code
