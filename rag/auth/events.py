"""Security events (decision D-14): what the authentication layer did, in a protected file of its own.

- Only the events listed in EVENTS can be written, each with one of its fixed reasons, and nothing else: no free text,
  so no secret, password, token, pairing code, key, SQL or raw exception can get into the file by accident.
- The file is outside the project, in a directory that must be private to this user (rag.auth.secretfiles). It is a
  writer of its own, not a logging handler: the ordinary logging of the application (console, INFO) never sees these
  events and they never see it.
- It is rotated by size and keeps a fixed number of old files (retention by count; a time limit is not decided yet).
- Writing can fail (disk full, directory no longer private). `emit` then returns False and the log reports itself as
  unhealthy until a write succeeds again, so a caller decides what a lost event means and nothing is lost silently.
- Several processes write the same file (the web server, the worker, a command line): checking the size, rotating and
  appending are done under a lock they share (a lock file in the same private directory). Without it two rotations
  run into each other and records are lost (measured: 12 to 15 % with six processes and a tiny limit).
"""
import contextlib
import json
import logging
import math
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from rag import config
from rag.auth import secretfiles

if os.name == "nt":
    import msvcrt
else:
    import fcntl

CHECK_NAMES = frozenset({"principal_ok", "db_role_unprivileged", "db_runtime_permissions", "db_password_not_default",
                         "secrets_dir_private", "key_location_ok", "security_log_writable"})
EVENTS = {
    "connection_created": {"ok"},
    "connection_updated": {"ok", "credential"},
    "connection_deleted": {"ok"},
    "connection_enabled": {"ok"},
    "connection_disabled": {"ok"},
    "connection_tested": {"ok", "failed"},
    "schema_discovered": {"ok", "failed"},
    "schema_selection_changed": {"ok"},
    "schema_changes_acknowledged": {"ok"},
    "sql_validated": {"ok", "rejected"},
    "sql_execution_started": {"ok"},
    "sql_executed": {"ok", "truncated", "timeout", "cancelled", "account_can_write", "permission_denied",
                    "query_error", "failed"},
    # the orchestrator (M4.5); event_ref is the request id; what exactly happened is the `category`
    "assistant_started": {"ok"},
    "assistant_intent": {"answer", "tool", "clarify", "unsupported", "failed"},
    "assistant_selected": {"ok", "rejected"},
    "assistant_denied": {"denied"},
    "assistant_approval": {"requested", "approved", "rejected", "invalid"},
    "assistant_tool_started": {"ok"},
    "assistant_tool_finished": {"ok", "failed", "timeout", "cancelled", "invalid_output"},
    "assistant_completed": {"completed", "clarify", "needs_approval", "unsupported", "unavailable", "failed",
                            "cancelled", "rejected"},
    # local-only mode refused the model server (M4.5.1): the address, the certificate or the credential
    "model_endpoint_refused": {"not_local", "tls_failed", "auth_failed", "connection_failed", "redirect_rejected"},
    # the Qdrant policy refused or ended a request (M4.5.1.3): written by every process that talks to Qdrant
    "qdrant_endpoint_refused": {"not_local", "tls_failed", "auth_failed", "connection_failed", "redirect_rejected",
                                "response_rejected"},
    "key_created": {"ok"},
    "key_rewrapped": {"ok"},
    "db_setup": {"ok", "failed"},
    "legacy_role_closed": {"ok"},
    "secrets_created": {"ok"},
    "credential_rotated": {"app", "migrator", "bootstrap"},
    "credential_rotation_failed": {"app", "migrator", "bootstrap"},
    "pairing_requested": {"ok", "rate_limited", "unavailable"},
    "pairing_exchange_ok": {"ok"},
    "pairing_exchange_rejected": {"invalid", "rate_limited", "unavailable"},
    "session_created": {"ok"},
    "session_rotated": {"ok"},
    "session_revoked": {"logout", "revoke_all", "idle", "absolute", "evicted"},
    "step_up_ok": {"ok"},
    "step_up_rejected": {"invalid", "rate_limited"},
    "session_rejected": {"missing", "malformed", "idle", "absolute", "denied"},
    "readiness_security_changed": {"ok", "check_failed"},
    "startup_security_check": {"ok", "check_failed"},
}
FILE_NAME = "events.log"
LOCK_NAME = "events.lock"
LOCK_WAIT_S = 10  # a writer that cannot get the lock in this time fails like any other failed write
# The tools and the error categories an event may name: fixed words, like the reasons. A new production tool is added
# here too (tests/unit/test_assistant_boundaries.py holds the two lists together).
TOOL_IDS = frozenset({"documents.search", "database.schema", "database.propose_query", "database.execute_query"})
CATEGORIES = frozenset(
    """unknown_tool tool_disabled tool_unavailable unauthenticated permission_denied out_of_scope
    classification_not_allowed approval_required approval_invalid deadline_exceeded cancelled policy_error
    invalid_arguments invalid_output tool_timeout tool_failed busy security_log_unavailable planning_failed
    model_unavailable model_timeout model_error model_not_local model_tls_failed model_auth_failed search_unavailable
    not_found connection_disabled context_stale
    context_empty context_unusable context_changed sql_rejected account_can_write execution_timeout execution_cancelled
    query_failed execution_failed generation_unavailable generation_failed generation_cancelled generation_unsupported
    prompt_too_large llm_unavailable llm_timeout llm_error malformed_model_output empty_model_output
    model_output_truncated model_output_too_large invalid_question needs_credentials key_unavailable
    sql_validator_unavailable other""".split()
)
MAX_DURATION_MS = 24 * 3600 * 1000


def _lock(descriptor):
    if os.name == "nt":
        os.lseek(descriptor, 0, 0)
        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)  # (the byte need not exist)
    else:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(descriptor):
    if os.name == "nt":
        os.lseek(descriptor, 0, 0)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(descriptor, fcntl.LOCK_UN)


@contextlib.contextmanager
def _file_lock(directory):
    """Exclusive between processes (and between the handles of one) while the block runs."""
    descriptor = os.open(Path(directory) / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                _lock(descriptor)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.005)
        try:
            yield
        finally:
            _unlock(descriptor)
    finally:
        os.close(descriptor)


# the same refusal is recorded at most this often by one process: readiness checks meet it again and again
REFUSAL_RECORD_EVERY_S = 60


def refusal_recorder(security, event, every_s=REFUSAL_RECORD_EVERY_S, clock=time.monotonic):
    """A function that writes `event` with a fixed reason into the log `security`, at most once per `every_s` for each
    reason. A record that could not be written is tried again at the next refusal, and that is said once per `every_s`
    in the ordinary log: the refusal it is about has happened either way. A log's own private directory is made at its
    first record."""
    written, said, lock = {}, {}, threading.Lock()

    def record(reason):
        with lock:
            now = clock()
            if now - written.get(reason, -math.inf) < every_s:
                return
            directory = getattr(security, "directory", None)
            if directory is not None:
                try:
                    secretfiles.ensure_private_dir(directory)
                except (OSError, secretfiles.SecretError):
                    pass  # emit() looks at the directory itself: it fails and the log says it is unhealthy
            if security.emit(event, reason):
                written[reason] = now
            elif now - said.get(reason, -math.inf) >= every_s:
                said[reason] = now
                logging.getLogger(__name__).warning("%s (%s) could not be written to the security log", event, reason)

    return record


def _uuid_or_none(value):
    return None if value is None else str(uuid.UUID(str(value)))


class SecurityLog:
    def __init__(self, directory=None, clock=time.time):
        self._directory = directory
        self._clock = clock
        self._lock = threading.Lock()
        self.healthy = True

    @property
    def directory(self):
        return Path(self._directory or config.SECURITY_LOG_DIR)

    def _record(self, event, reason, principal_id, event_ref, failed, tool, duration_ms, scope_ref, category):
        if tool is not None and tool not in TOOL_IDS:
            raise ValueError("not an allowed tool id")
        if category is not None and category not in CATEGORIES:
            raise ValueError("not an allowed category")
        if duration_ms is not None and (type(duration_ms) is not int or not 0 <= duration_ms <= MAX_DURATION_MS):
            raise ValueError("not an allowed duration")
        if event not in EVENTS or reason not in EVENTS[event]:
            raise ValueError(f"not an allowed security event: {event}/{reason}")
        failed = sorted(failed)
        if not CHECK_NAMES.issuperset(failed):
            raise ValueError("not an allowed check name")
        record = {"ts": datetime.fromtimestamp(self._clock(), timezone.utc).isoformat(timespec="milliseconds"),
                  "event": event, "reason": reason, "principal_id": _uuid_or_none(principal_id),
                  "event_ref": _uuid_or_none(event_ref)}
        if failed:
            record["failed"] = failed
        extra = {"tool": tool, "duration_ms": duration_ms, "scope_ref": _uuid_or_none(scope_ref), "category": category}
        record.update({key: value for key, value in extra.items() if value is not None})
        return json.dumps(record, separators=(",", ":")) + "\n"

    def _rotate(self, path):
        backups = config.SECURITY_LOG_BACKUPS
        oldest = path.with_name(f"{FILE_NAME}.{backups}")
        oldest.unlink(missing_ok=True)
        for number in range(backups - 1, 0, -1):
            older = path.with_name(f"{FILE_NAME}.{number}")
            if older.exists():
                os.replace(older, path.with_name(f"{FILE_NAME}.{number + 1}"))
        os.replace(path, path.with_name(f"{FILE_NAME}.1"))

    def emit(
        self,
        event,
        reason,
        principal_id=None,
        event_ref=None,
        failed=(),
        tool=None,
        duration_ms=None,
        scope_ref=None,
        category=None,
    ):
        """Write one event. True when it is on disk, False when it could not be written (the log is then unhealthy).
        A wrong event, reason or id is a programming error and raises ValueError before anything is written."""
        line = self._record(
            event, reason, principal_id, event_ref, failed, tool, duration_ms, scope_ref, category
        )
        with self._lock:
            try:
                secretfiles.verify_private(self.directory)
                path = self.directory / FILE_NAME
                with _file_lock(self.directory):
                    if path.exists() and path.stat().st_size + len(line) > config.SECURITY_LOG_MAX_BYTES:
                        self._rotate(path)
                    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                    with os.fdopen(descriptor, "a", encoding="utf-8", newline="\n") as out:
                        out.write(line)
            except (OSError, secretfiles.SecretError):
                self.healthy = False
                return False
            self.healthy = True
            return True

    def check(self):
        """Can events be written right now: the directory is private, the file (if any) is writable, and the last write
        worked."""
        try:
            secretfiles.verify_private(self.directory)
            path = self.directory / FILE_NAME
            writable = os.access(self.directory, os.W_OK) and (not path.exists() or os.access(path, os.W_OK))
        except (OSError, secretfiles.SecretError):
            return False
        return bool(writable and self.healthy)
