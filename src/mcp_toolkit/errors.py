"""Structured JSON-RPC 2.0 errors."""

from __future__ import annotations

from typing import Any


class ErrorCode:
    PARSE_ERROR = -32700
    INVALID_REQUEST = -32600
    METHOD_NOT_FOUND = -32601
    INVALID_PARAMS = -32602
    INTERNAL_ERROR = -32603
    # Implementation-defined server errors live in -32099..-32000.
    RESOURCE_NOT_FOUND = -32002
    NOT_INITIALIZED = -32001
    # MCP's implementation-defined code for a cancelled request.
    REQUEST_CANCELLED = -32800


class JsonRpcError(Exception):
    """An error that maps directly onto a JSON-RPC error object."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_dict(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            error["data"] = self.data
        return error


class ClientError(Exception):
    """Raised by the client SDK when the server returns an error object."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.data = data


class ClientTimeoutError(TimeoutError):
    """Raised when a request exceeds its configured timeout."""
