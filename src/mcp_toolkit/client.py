"""Client SDK over any transport with request/notify/close."""

from __future__ import annotations

import itertools
from typing import Any

from .errors import ClientError, ClientTimeoutError
from .server import PROTOCOL_VERSION


class MCPClient:
    def __init__(
        self,
        transport: Any,
        client_name: str = "mcp-toolkit-client",
        client_version: str = "0.1.0",
        default_timeout: float = 30.0,
    ) -> None:
        self.transport = transport
        self.client_name = client_name
        self.client_version = client_version
        self.default_timeout = default_timeout
        self._ids = itertools.count(1)
        self._last_request_id: int | None = None
        self.server_info: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}

    @property
    def last_request_id(self) -> int | None:
        """Id of the most recent request sent (for use with cancel())."""
        return self._last_request_id

    def cancel(self, request_id: int, reason: str | None = None) -> None:
        """Ask the server to abandon an in-flight request.

        Sends ``notifications/cancelled``. Because requests here are
        synchronous, call this from another thread while the request
        runs, or rely on the automatic cancellation sent when a
        request times out. Cancelling a finished/unknown id is a
        harmless no-op on the server.
        """
        params: dict[str, Any] = {"requestId": request_id}
        if reason is not None:
            params["reason"] = reason
        self.transport.notify(
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": params}
        )

    def _request(self, method: str, params: dict[str, Any] | None = None,
                 timeout: float | None = None) -> Any:
        request_id = next(self._ids)
        self._last_request_id = request_id
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params or {},
        }
        try:
            response = self.transport.request(
                payload, timeout=self.default_timeout if timeout is None else timeout
            )
        except ClientTimeoutError:
            # Tell the server to stop work we are no longer waiting
            # for; best-effort, never mask the timeout itself.
            try:
                self.cancel(request_id, reason="client request timed out")
            except Exception:
                pass
            raise
        if not isinstance(response, dict):
            raise ClientError(-32603, f"malformed response: {response!r}")
        if "error" in response:
            error = response["error"] or {}
            raise ClientError(error.get("code", -32603), error.get("message", "unknown error"),
                              error.get("data"))
        return response.get("result")

    def initialize(self, timeout: float | None = None) -> dict[str, Any]:
        result = self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": self.client_name, "version": self.client_version},
            },
            timeout=timeout,
        )
        self.server_info = result.get("serverInfo", {})
        self.capabilities = result.get("capabilities", {})
        self.transport.notify({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return result

    def ping(self, timeout: float | None = None) -> dict[str, Any]:
        return self._request("ping", timeout=timeout)

    def list_tools(self) -> list[dict[str, Any]]:
        return self._request("tools/list")["tools"]

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None,
                  timeout: float | None = None) -> dict[str, Any]:
        return self._request(
            "tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout
        )

    def list_resources(self) -> list[dict[str, Any]]:
        return self._request("resources/list")["resources"]

    def read_resource(self, uri: str) -> list[dict[str, Any]]:
        return self._request("resources/read", {"uri": uri})["contents"]

    def list_prompts(self) -> list[dict[str, Any]]:
        return self._request("prompts/list")["prompts"]

    def get_prompt(self, name: str, arguments: dict[str, str] | None = None) -> dict[str, Any]:
        return self._request("prompts/get", {"name": name, "arguments": arguments or {}})

    def close(self) -> None:
        close = getattr(self.transport, "close", None)
        if callable(close):
            close()

    def __enter__(self) -> "MCPClient":
        self.initialize()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
