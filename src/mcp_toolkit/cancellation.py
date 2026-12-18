"""Cooperative request cancellation (``notifications/cancelled``).

MCP lets a client abandon an in-flight request by sending a
``notifications/cancelled`` notification naming the request id (and
an optional human-readable reason). Cancellation here is cooperative,
as it must be in Python: threads cannot be killed safely, so the
server hands each in-flight request a :class:`CancellationToken` and
handlers poll it (or block on :meth:`CancellationToken.wait`) and
bail out via :meth:`CancellationToken.raise_if_cancelled`.

A handler receives the token in either of two ways, both optional and
backwards compatible with plain one-argument handlers:

- declare a second parameter: ``def slow(args, token): ...``
- ask the server: ``server.cancellation_token()`` (thread-local, so
  it resolves to the request currently executing on this thread).

Cancelling an unknown or already-finished request id is a no-op, per
the protocol: the response may simply have crossed in flight.
"""

from __future__ import annotations

import threading


class RequestCancelledError(Exception):
    """Raised by a handler (via its token) when its request is cancelled.

    The server maps this to a JSON-RPC error with code
    ``ErrorCode.REQUEST_CANCELLED`` (-32800) rather than an
    ``isError`` tool result: cancellation is a protocol event, not a
    tool execution failure.
    """

    def __init__(self, reason: str | None = None) -> None:
        super().__init__(reason or "request cancelled")
        self.reason = reason


class CancellationToken:
    """Thread-safe, one-shot cancellation signal for one request."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._reason: str | None = None

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str | None:
        """The reason supplied by the canceller, if any."""
        with self._lock:
            return self._reason

    def cancel(self, reason: str | None = None) -> bool:
        """Signal cancellation. Returns False if already cancelled.

        The first call wins: its reason is the one kept.
        """
        with self._lock:
            if self._event.is_set():
                return False
            self._reason = reason
            self._event.set()
            return True

    def raise_if_cancelled(self) -> None:
        """Raise :class:`RequestCancelledError` if cancelled."""
        if self._event.is_set():
            raise RequestCancelledError(self.reason)

    def wait(self, timeout: float | None = None) -> bool:
        """Block until cancelled or ``timeout`` seconds pass.

        Returns True if the token was cancelled. Long-running handlers
        can use this as their sleep: ``if token.wait(0.1): bail out``.
        """
        return self._event.wait(timeout)
