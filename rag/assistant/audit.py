"""What the orchestrator records, through the application's security log (fixed words only: no message, no argument, no
SQL, no result, no credential). `events` is anything with SecurityLog's `emit`; the wiring hands it in."""


class Audit:
    def __init__(self, events, categories=None):
        self._events = events
        self._categories = categories  # the error categories the log knows; anything else is written as "other"

    def record(self, event, reason, context, tool=None, duration_ms=None, category=None):
        """True when the event is written. A caller about to execute something must stop when it is not."""
        if category is not None and self._categories is not None and category not in self._categories:
            category = "other"
        return self._events.emit(
            event,
            reason,
            principal_id=context.principal_id or None,
            event_ref=context.correlation_id,
            tool=tool,
            duration_ms=duration_ms,
            scope_ref=context.project.connection_id,
            category=category,
        )
