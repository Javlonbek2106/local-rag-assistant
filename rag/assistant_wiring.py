"""Where the orchestrator meets the rest of the application (the only place that knows both sides, with
rag/assistant_tools.py): the local model, the execution context of a request, the tools, the settings and the routes.

The model is the local Ollama of rag/llm.py and the one configured name. There is no other model to fall back to."""

import logging
import math
import time
import uuid

from rag import answer, config, llm, ollama_endpoint
from rag.assistant import api as assistant_api
from rag.assistant import planner
from rag.assistant.approvals import ApprovalStore
from rag.assistant.audit import Audit
from rag.assistant.contracts import LOCAL_PROJECT, Cancellation, ExecutionContext, ModelFailure, ProjectScope
from rag.assistant.executor import ToolExecutor
from rag.assistant.orchestrator import Limits, Orchestrator
from rag.assistant.policy import PolicyService, grants
from rag.assistant.registry import ToolRegistry
from rag.assistant_tools import DocumentSearchTool, database_tools
from rag.auth.events import CATEGORIES, REFUSAL_RECORD_EVERY_S, TOOL_IDS, refusal_recorder
from rag.connector.errors import ConnectorError
from rag.connector_wiring import run_cancellable

log = logging.getLogger(__name__)

# setting -> (the smallest, the largest) value it may have
BOUNDS = {
    "ASSISTANT_MESSAGE_MAX_CHARS": (1, 8000),
    "ASSISTANT_PLANNER_TIMEOUT_S": (1, 600),
    "ASSISTANT_SYNTHESIS_TIMEOUT_S": (1, 600),
    "ASSISTANT_TOOL_TIMEOUT_S": (1, 300),
    "ASSISTANT_REQUEST_TIMEOUT_S": (1, 900),
    "ASSISTANT_MAX_CONCURRENT": (1, 8),
    "ASSISTANT_APPROVAL_TTL_S": (10, 900),
    "ASSISTANT_NUM_PREDICT": (64, 4096),
}


def check_config():
    """A setting that is not acceptable stops the start, by its name: it is never quietly changed."""
    for name, (low, high) in BOUNDS.items():
        value = getattr(config, name)
        if not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"RAG_{name} must be between {low} and {high}, not {value}")
    unknown = sorted(set(config.ASSISTANT_DISABLED_TOOLS) - TOOL_IDS)
    if unknown:
        raise ValueError(f"RAG_ASSISTANT_DISABLED_TOOLS names no such tool: {', '.join(unknown)}")
    for name, variable in MODEL_SETTINGS.items():
        if not str(getattr(config, name)).strip():
            raise ValueError(f"{variable} names no model")
    if config.ASSISTANT_MODEL_LEGACY:
        log.warning("RAG_ASSISTANT_MODEL is the old name: it sets both assistant models unless "
                    "RAG_ASSISTANT_PLANNER_MODEL or RAG_ASSISTANT_SYNTHESIS_MODEL says otherwise; use those two")
    check_local_runtime()


# the models only the assistant uses: planning, wording, SQL generation (the others are llm.GLOBAL_MODELS)
MODEL_SETTINGS = {
    "ASSISTANT_PLANNER_MODEL": "RAG_ASSISTANT_PLANNER_MODEL",
    "ASSISTANT_SYNTHESIS_MODEL": "RAG_ASSISTANT_SYNTHESIS_MODEL",
    "SQL_MODEL": "RAG_SQL_MODEL",
}


def check_local_runtime():
    """Local-only: the models of the assistant and, as for everything else, the model server and the other models.
    (rag/llm.py judges them again at every request.)"""
    for name, variable in MODEL_SETTINGS.items():
        if ollama_endpoint.cloud_name(getattr(config, name)):
            raise ValueError(f"{variable} is a cloud model ({getattr(config, name)}); only local models are used")
    llm.require_allowed()


def refusal_reporter(events, clock=time.monotonic):
    """What rag/llm.py tells about a refused model server, written into the security log: a fixed word, never the
    address, the certificate or the credential."""
    return refusal_recorder(events, "model_endpoint_refused", REFUSAL_RECORD_EVERY_S, clock)


def local_model(messages, cancellation, response_format=None):
    """One answer of the PLANNER model (RAG_ASSISTANT_PLANNER_MODEL). Raises ModelFailure with a fixed code; Ollama's
    own text is dropped."""
    return _ask_model(config.ASSISTANT_PLANNER_MODEL, messages, cancellation, response_format)


def synthesis_model(messages, cancellation, response_format=None):
    """One answer of the WORDING model (RAG_ASSISTANT_SYNTHESIS_MODEL): a reply or a tool's result in words."""
    return _ask_model(config.ASSISTANT_SYNTHESIS_MODEL, messages, cancellation, response_format)


def _ask_model(model, messages, cancellation, response_format):
    scope = llm.Scope()
    cancellation.on_cancel(scope.cancel)  # closes the connection, which makes Ollama stop generating
    try:
        with llm.bind(scope):
            return "".join(
                llm.chat_stream(
                    messages,
                    model=model,
                    num_predict=config.ASSISTANT_NUM_PREDICT,
                    response_format=response_format,  # a JSON schema the answer is held to, or None
                )
            )
    except llm.LLMNotLocal:
        raise ModelFailure("model_not_local") from None
    except llm.LLMTLSFailed:
        raise ModelFailure("model_tls_failed") from None
    except llm.LLMAuthFailed:
        raise ModelFailure("model_auth_failed") from None
    except llm.LLMTimeout:
        raise ModelFailure("model_timeout") from None
    except llm.LLMUnavailable:
        raise ModelFailure("model_unavailable") from None
    except llm.LLMError:
        raise ModelFailure("model_error") from None


def warm_up_tools(policy):
    """The tools a request of the local owner with a connection sees: the biggest planner prompt there is."""
    project = ProjectScope(LOCAL_PROJECT, documents=True, connection_id=str(uuid.uuid4()))
    return policy.visible(
        ExecutionContext(
            project=project,
            principal_id=str(uuid.uuid4()),
            principal_kind="local-owner",
            session_ref="warm-up",
            permissions=grants("local-owner", project),
            correlation_id=str(uuid.uuid4()),
            deadline=time.monotonic() + config.ASSISTANT_PLANNER_TIMEOUT_S,
        )
    )


def warm_up_planner(policy):
    """Let the assistant model read the planner's rules and tools once, so the first request does not wait for it (the
    model keeps what it has read of an unchanged start of a prompt). It asks what a request asks, through the same
    local-only path, and reads nothing of the answer: no tool, no audit, no user. A failure is only logged."""
    visible = warm_up_tools(policy)
    try:
        local_model(planner.messages(visible, "salom"), Cancellation(), response_format=planner.output_schema(visible))
        log.info("warm-up: the planner prompt is loaded in %s", config.ASSISTANT_PLANNER_MODEL)
    except ModelFailure as failure:
        log.warning("assistant warm-up failed: %s", failure.code)


def build_registry(connector_service, repo):
    timeout = config.ASSISTANT_TOOL_TIMEOUT_S
    documents = DocumentSearchTool(lambda query: answer.retrieve(query, repo=repo), timeout)
    return ToolRegistry([documents, *database_tools(connector_service, timeout)])


def context_builder(connector_service):
    """The execution context of a request, from what the server knows. A connection comes into scope only after the
    connector has confirmed that it exists, is this principal's and is enabled; rights follow from that scope."""

    def build(principal, session_ref, connection_id, conversation_id=None, cancellation=None):
        checked = None
        if connection_id is not None:
            found = connector_service.get(principal.id, connection_id)  # 404 for anything that is not theirs
            if not found["is_enabled"]:
                raise ConnectorError("connection_disabled", 409)
            checked = str(found["id"])
        project = ProjectScope(LOCAL_PROJECT, documents=True, connection_id=checked)
        return ExecutionContext(
            project=project,
            principal_id=principal.id,
            principal_kind=principal.kind,
            session_ref=session_ref,
            permissions=grants(principal.kind, project),
            correlation_id=str(uuid.uuid4()),
            deadline=time.monotonic() + config.ASSISTANT_REQUEST_TIMEOUT_S,
            conversation_id=conversation_id,
            cancellation=cancellation or Cancellation(),
        )

    return build


def build_orchestrator(security, connector_service, repo, model, synthesis=None):
    check_config()
    policy = PolicyService(build_registry(connector_service, repo), disabled=frozenset(config.ASSISTANT_DISABLED_TOOLS))
    audit = Audit(security.events, CATEGORIES)
    limits = Limits(
        config.ASSISTANT_MESSAGE_MAX_CHARS,
        config.ASSISTANT_PLANNER_TIMEOUT_S,
        config.ASSISTANT_SYNTHESIS_TIMEOUT_S,
        config.ASSISTANT_MAX_CONCURRENT,
    )
    return Orchestrator(
        policy,
        ToolExecutor(policy, audit, config.ASSISTANT_MAX_CONCURRENT),
        ApprovalStore(config.ASSISTANT_APPROVAL_TTL_S),
        model,
        audit,
        limits,
        synthesis_model=synthesis,
    )


def install(app, security, connector_service, repo):
    """Add /api/v1/assistant to `app`. It needs the connector's authentication: there is no assistant without it."""
    llm.report_refusals(refusal_reporter(security.events))  # before the settings are checked: a refused start too
    orchestrator = build_orchestrator(security, connector_service, repo, local_model, synthesis_model)
    app.state.assistant_warm_up = lambda: warm_up_planner(orchestrator.policy)  # run by the start's warm-up thread
    assistant_api.install(
        app, orchestrator, security.current_principal, context_builder(connector_service), run_cancellable
    )
