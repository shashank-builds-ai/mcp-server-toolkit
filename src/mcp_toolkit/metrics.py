"""Server audit trail and request metrics (observability).

Every message the server handles -- requests, notifications, batch
elements, malformed input -- appends one :class:`AuditEvent` and
updates aggregate counters: totals by outcome, per-method and
per-tool counts, error/tool-error/cancelled splits, and mean/max
handler duration. ``MCPServer.metrics()`` returns a JSON-able
snapshot; ``MCPServer.audit_log()`` returns the retained events.

Deliberately *not* recorded: params, tool arguments, and results.
An audit trail that copies payloads becomes a second place secrets
can leak from, so events carry only method, tool name, request id,
outcome, error code, and duration.

Retention is bounded (``max_audit_events``, default 1000): once full,
the oldest events drop and ``audit_events_dropped`` counts them, so
a long-lived server cannot grow without limit. Aggregate counters
are never dropped. ``max_audit_events=0`` disables event retention
while keeping the counters.
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass
from typing import Any

# Outcome vocabulary for audit events / metrics.
OUTCOME_OK = "ok"
OUTCOME_ERROR = "error"  # JSON-RPC protocol error
OUTCOME_TOOL_ERROR = "tool_error"  # result with isError: true
OUTCOME_CANCELLED = "cancelled"  # -32800 request cancelled


@dataclass(frozen=True)
class AuditEvent:
    """One handled message. Contains no params, arguments, or results."""

    sequence: int
    method: str | None
    tool: str | None
    request_id: str | int | None
    notification: bool
    outcome: str
    error_code: int | None
    duration_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "method": self.method,
            "tool": self.tool,
            "requestId": self.request_id,
            "notification": self.notification,
            "outcome": self.outcome,
            "errorCode": self.error_code,
            "durationMs": self.duration_ms,
        }


class _Bucket:
    """Mutable per-method / per-tool aggregate."""

    __slots__ = ("count", "errors", "tool_errors", "cancelled", "total_ms", "max_ms")

    def __init__(self) -> None:
        self.count = 0
        self.errors = 0
        self.tool_errors = 0
        self.cancelled = 0
        self.total_ms = 0.0
        self.max_ms = 0.0

    def add(self, outcome: str, duration_ms: float) -> None:
        self.count += 1
        if outcome == OUTCOME_ERROR:
            self.errors += 1
        elif outcome == OUTCOME_TOOL_ERROR:
            self.tool_errors += 1
        elif outcome == OUTCOME_CANCELLED:
            self.cancelled += 1
        self.total_ms += duration_ms
        self.max_ms = max(self.max_ms, duration_ms)

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "errors": self.errors,
            "toolErrors": self.tool_errors,
            "cancelled": self.cancelled,
            "meanMs": self.total_ms / self.count if self.count else 0.0,
            "maxMs": self.max_ms,
        }


class ServerMetrics:
    """Thread-safe audit-event ring buffer plus aggregate counters."""

    def __init__(self, max_audit_events: int = 1000) -> None:
        if isinstance(max_audit_events, bool) or not isinstance(max_audit_events, int):
            raise ValueError("max_audit_events must be an int")
        if max_audit_events < 0:
            raise ValueError("max_audit_events must be >= 0")
        self.max_audit_events = max_audit_events
        self._lock = threading.Lock()
        self._events: deque[AuditEvent] = deque()
        self._sequence = 0
        self._dropped = 0
        self._total = 0
        self._notifications = 0
        self._outcomes: dict[str, int] = {}
        self._by_method: dict[str, _Bucket] = {}
        self._by_tool: dict[str, _Bucket] = {}

    def record(
        self,
        *,
        method: str | None,
        tool: str | None,
        request_id: str | int | None,
        notification: bool,
        outcome: str,
        error_code: int | None,
        duration_ms: float,
    ) -> AuditEvent:
        with self._lock:
            self._sequence += 1
            event = AuditEvent(
                sequence=self._sequence,
                method=method,
                tool=tool,
                request_id=request_id,
                notification=notification,
                outcome=outcome,
                error_code=error_code,
                duration_ms=duration_ms,
            )
            self._total += 1
            if notification:
                self._notifications += 1
            self._outcomes[outcome] = self._outcomes.get(outcome, 0) + 1
            if method is not None:
                self._by_method.setdefault(method, _Bucket()).add(outcome, duration_ms)
            if tool is not None:
                self._by_tool.setdefault(tool, _Bucket()).add(outcome, duration_ms)
            if self.max_audit_events == 0:
                self._dropped += 1
            else:
                if len(self._events) >= self.max_audit_events:
                    self._events.popleft()
                    self._dropped += 1
                self._events.append(event)
            return event

    def snapshot(self) -> dict[str, Any]:
        """JSON-able aggregate metrics (a copy; safe to mutate)."""
        with self._lock:
            return {
                "totalRequests": self._total,
                "notifications": self._notifications,
                "outcomes": dict(self._outcomes),
                "byMethod": {
                    name: bucket.to_dict()
                    for name, bucket in sorted(self._by_method.items())
                },
                "byTool": {
                    name: bucket.to_dict()
                    for name, bucket in sorted(self._by_tool.items())
                },
                "auditEventsRetained": len(self._events),
                "auditEventsDropped": self._dropped,
            }

    def audit_log(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Retained events, oldest first; ``limit`` keeps the most recent."""
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
                raise ValueError("limit must be a positive int")
        with self._lock:
            events = list(self._events)
        if limit is not None:
            events = events[-limit:]
        return [event.to_dict() for event in events]

    def reset(self) -> None:
        """Clear counters and retained events.

        The sequence counter keeps increasing across resets, so a gap
        in sequence numbers shows where a reset happened.
        """
        with self._lock:
            self._events.clear()
            self._dropped = 0
            self._total = 0
            self._notifications = 0
            self._outcomes.clear()
            self._by_method.clear()
            self._by_tool.clear()
