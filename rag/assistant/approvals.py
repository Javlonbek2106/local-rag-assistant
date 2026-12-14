"""What waits for the user's "yes". Kept in memory only (a restart forgets it: the safe direction), bounded in number
and in time. An approval covers exactly one run of one tool, with the arguments that were shown, by the same person, in
the same session and the same scope. Only the user's own request can give it: nothing the model or a tool writes can."""

import copy
import hashlib
import json
import threading
import time
import uuid


def digest(arguments):
    text = json.dumps(arguments, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Pending:
    def __init__(self, tool_id, arguments, context, binding, preview, question, expires_at, clock):
        self.id = uuid.uuid4().hex
        self.tool_id = tool_id
        self.arguments = copy.deepcopy(arguments)
        self.binding = copy.deepcopy(binding)
        self.preview = copy.deepcopy(preview)
        self.question = question  # for putting the result into words; held in memory only, like all of this
        self.principal_id, self.session_ref = context.principal_id, context.session_ref
        self.project = context.project
        self.correlation_id = context.correlation_id
        self.expires_at = expires_at
        self._clock = clock
        self._digest = digest(arguments)
        self._lock = threading.Lock()
        self.approved = False
        self._used = False

    def expires_in(self):
        return max(0, int(self.expires_at - self._clock()))

    def covers(self, tool_id, arguments, context):
        return (
            self.approved
            and not self._used
            and self._clock() < self.expires_at
            and tool_id == self.tool_id
            and digest(arguments) == self._digest
            and context.principal_id == self.principal_id
            and context.session_ref == self.session_ref
            and context.project == self.project
        )

    def consume(self):
        """True the first time only: the one run this approval stands for starts now."""
        with self._lock:
            if self._used:
                return False
            self._used = True
            return True


class ApprovalStore:
    def __init__(self, ttl_s, max_pending=20, clock=time.monotonic):
        self._ttl, self._max, self._clock = ttl_s, max_pending, clock
        self._lock = threading.Lock()
        self._pending = {}  # in the order they were made

    def request(self, tool_id, arguments, context, binding, preview, question):
        pending = Pending(
            tool_id, arguments, context, binding, preview, question, self._clock() + self._ttl, self._clock
        )
        with self._lock:
            self._drop_expired()
            while len(self._pending) >= self._max:
                del self._pending[next(iter(self._pending))]
            self._pending[pending.id] = pending
        return pending

    def _drop_expired(self):
        now = self._clock()
        for key in [key for key, item in self._pending.items() if item.expires_at <= now]:
            del self._pending[key]

    def _find(self, approval_id, principal_id, session_ref):
        self._drop_expired()
        found = self._pending.get(approval_id) if isinstance(approval_id, str) else None
        if found is None or found.principal_id != principal_id or found.session_ref != session_ref:
            return None
        return found

    def find(self, approval_id, principal_id, session_ref):
        with self._lock:
            return self._find(approval_id, principal_id, session_ref)

    def approve(self, approval_id, principal_id, session_ref):
        """The pending approval, now approved and no longer pending; None when there is none for this caller."""
        with self._lock:
            found = self._find(approval_id, principal_id, session_ref)
            if found:
                del self._pending[found.id]
                found.approved = True
            return found

    def discard(self, approval_id):
        """Drop a request nobody will be asked about (its own request was cancelled before the answer left)."""
        with self._lock:
            self._pending.pop(approval_id, None)

    def reject(self, approval_id, principal_id, session_ref):
        with self._lock:
            found = self._find(approval_id, principal_id, session_ref)
            if found:
                del self._pending[found.id]
            return found
