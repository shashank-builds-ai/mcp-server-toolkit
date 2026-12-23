"""MCP-style server + client toolkit, built from scratch in Python."""

from .cancellation import CancellationToken, RequestCancelledError
from .client import MCPClient
from .errors import ClientError, ClientTimeoutError, ErrorCode, JsonRpcError
from .example import build_example_server
from .metrics import AuditEvent, ServerMetrics
from .server import PROTOCOL_VERSION, MCPServer
from .transports import (
    HttpClientTransport,
    InProcessTransport,
    StdioClientTransport,
    serve_http,
    serve_stdio,
)

__version__ = "0.1.0"

__all__ = [
    "PROTOCOL_VERSION",
    "AuditEvent",
    "CancellationToken",
    "ClientError",
    "ClientTimeoutError",
    "ErrorCode",
    "HttpClientTransport",
    "InProcessTransport",
    "JsonRpcError",
    "MCPClient",
    "MCPServer",
    "RequestCancelledError",
    "ServerMetrics",
    "StdioClientTransport",
    "build_example_server",
    "serve_http",
    "serve_stdio",
]
