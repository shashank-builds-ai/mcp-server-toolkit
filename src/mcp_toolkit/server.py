"""Model Context Protocol style server core, implemented from scratch.

Implements a deliberate subset of the protocol over JSON-RPC 2.0:
``initialize`` handshake, ``ping``, ``tools/list``, ``tools/call``,
``resources/list``, ``resources/read``, ``prompts/list``,
``prompts/get`` and ``notifications/cancelled`` (cooperative request
cancellation; see :mod:`mcp_toolkit.cancellation`). Sampling, roots,
elicitation, subscriptions and list-changed notifications are out
of scope (see README limitations).
"""

from __future__ import annotations

import inspect
import json
import threading
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

from .cancellation import CancellationToken, RequestCancelledError
from .errors import ErrorCode, JsonRpcError
from .validation import validate

PROTOCOL_VERSION = "2024-11-05"

# Handlers may optionally declare one extra trailing parameter to
# receive the request's CancellationToken; one-argument handlers keep
# working unchanged.
ToolHandler = Callable[..., Any]
ResourceHandler = Callable[..., str]
PromptHandler = Callable[..., list[dict[str, Any]]]


@dataclass
class Tool:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: ToolHandler

    def definition(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


@dataclass
class Resource:
    uri: str
    name: str
    description: str
    handler: ResourceHandler
    mime_type: str = "text/plain"

    def definition(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "name": self.name,
            "description": self.description,
            "mimeType": self.mime_type,
        }


@dataclass
class Prompt:
    name: str
    description: str
    handler: PromptHandler
    arguments: list[dict[str, Any]] = field(default_factory=list)

    def definition(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "arguments": self.arguments,
        }


def _text_content(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, indent=2, sort_keys=True, default=str)
    return [{"type": "text", "text": text}]


class MCPServer:
    """Registry + JSON-RPC dispatcher. Transport-agnostic by design."""

    def __init__(self, name: str = "mcp-server-toolkit", version: str = "0.1.0") -> None:
        self.name = name
        self.version = version
        self._tools: dict[str, Tool] = {}
        self._resources: dict[str, Resource] = {}
        self._prompts: dict[str, Prompt] = {}
        self._resource_reader: Callable[[str], dict[str, Any]] | None = None
        # In-flight request id -> tokens (a list: ids should be unique
        # per client, but duplicates cancel together rather than leak).
        self._inflight: dict[Any, list[CancellationToken]] = {}
        self._inflight_lock = threading.Lock()
        self._local = threading.local()
        self.initialized = False
        self.client_info: dict[str, Any] = {}

    # -- registration -----------------------------------------------------
    def add_tool(
        self,
        name: str,
        description: str,
        input_schema: dict[str, Any],
        handler: ToolHandler,
    ) -> Tool:
        if name in self._tools:
            raise ValueError(f"tool already registered: {name}")
        tool = Tool(name, description, input_schema, handler)
        self._tools[name] = tool
        return tool

    def tool(self, name: str, description: str, input_schema: dict[str, Any]):
        """Decorator form of :meth:`add_tool`."""

        def decorator(func: ToolHandler) -> ToolHandler:
            self.add_tool(name, description, input_schema, func)
            return func

        return decorator

    def add_resource(
        self,
        uri: str,
        name: str,
        description: str,
        handler: ResourceHandler,
        mime_type: str = "text/plain",
    ) -> Resource:
        if uri in self._resources:
            raise ValueError(f"resource already registered: {uri}")
        resource = Resource(uri, name, description, handler, mime_type)
        self._resources[uri] = resource
        return resource

    def set_resource_reader(self, reader: Callable[[str], dict[str, Any]]) -> None:
        """Fallback reader for dynamic URIs (e.g. ``workspace://file/...``).

        Must return a content dict with ``uri``/``mimeType``/``text`` or
        raise :class:`JsonRpcError`.
        """
        self._resource_reader = reader

    def add_prompt(
        self,
        name: str,
        description: str,
        handler: PromptHandler,
        arguments: list[dict[str, Any]] | None = None,
    ) -> Prompt:
        if name in self._prompts:
            raise ValueError(f"prompt already registered: {name}")
        prompt = Prompt(name, description, handler, arguments or [])
        self._prompts[name] = prompt
        return prompt

    # -- cancellation -------------------------------------------------------
    def cancel_request(self, request_id: Any, reason: str | None = None) -> bool:
        """Cancel an in-flight request by id.

        Returns True if a live request was signalled. Unknown or
        already-finished ids are a no-op returning False, matching
        the protocol rule that a cancellation may cross a response
        in flight. This is what the ``notifications/cancelled``
        handler calls; embedding code may call it directly.
        """
        with self._inflight_lock:
            tokens = list(self._inflight.get(request_id, ()))
        signalled = [token.cancel(reason) for token in tokens]
        return any(signalled)

    def cancellation_token(self) -> CancellationToken | None:
        """Token for the request executing on this thread, if any."""
        return getattr(self._local, "token", None)

    @staticmethod
    def _call_handler(handler: Callable[..., Any], args: tuple, token: CancellationToken) -> Any:
        """Call ``handler(*args)``, appending ``token`` if it accepts it."""
        try:
            params = list(inspect.signature(handler).parameters.values())
        except (TypeError, ValueError):  # some callables have no signature
            return handler(*args)
        positional = [
            p for p in params
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
        accepts_token = len(positional) > len(args) or any(
            p.kind is p.VAR_POSITIONAL for p in params
        )
        return handler(*args, token) if accepts_token else handler(*args)

    # -- JSON-RPC entry point ---------------------------------------------
    def handle_message(self, message: Any) -> Any:
        """Handle one request/notification, or a batch (list) of them.

        Returns a response dict, a list of response dicts for batches, or
        ``None`` when the message was a notification.
        """
        if isinstance(message, list):
            if not message:
                return self._error(None, ErrorCode.INVALID_REQUEST, "empty batch")
            responses = [r for r in (self.handle_message(m) for m in message) if r is not None]
            return responses or None
        return self._handle_single(message)

    def _handle_single(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict):
            return self._error(None, ErrorCode.INVALID_REQUEST, "request must be an object")
        request_id = message.get("id")
        is_notification = "id" not in message
        token = CancellationToken()
        registered = (
            not is_notification
            and isinstance(request_id, (str, int))
            and not isinstance(request_id, bool)
        )
        if registered:
            with self._inflight_lock:
                self._inflight.setdefault(request_id, []).append(token)
        previous_token = getattr(self._local, "token", None)
        self._local.token = token
        try:
            if message.get("jsonrpc") != "2.0":
                raise JsonRpcError(ErrorCode.INVALID_REQUEST, "jsonrpc must be '2.0'")
            method = message.get("method")
            if not isinstance(method, str) or not method:
                raise JsonRpcError(ErrorCode.INVALID_REQUEST, "method must be a non-empty string")
            params = message.get("params") or {}
            if not isinstance(params, dict):
                raise JsonRpcError(ErrorCode.INVALID_PARAMS, "params must be an object")
            result = self._dispatch(method, params)
            # Cancellation that landed while a non-cooperative handler
            # ran still wins over its result: the client has already
            # abandoned this request.
            token.raise_if_cancelled()
        except RequestCancelledError as exc:
            if is_notification:
                return None
            return self._error(
                request_id, ErrorCode.REQUEST_CANCELLED,
                str(exc), {"reason": exc.reason} if exc.reason else None,
            )
        except JsonRpcError as exc:
            if is_notification:
                return None
            return self._error(request_id, exc.code, exc.message, exc.data)
        except Exception:  # pragma: no cover - defensive guard
            traceback.print_exc()
            if is_notification:
                return None
            return self._error(request_id, ErrorCode.INTERNAL_ERROR, "internal error")
        finally:
            self._local.token = previous_token
            if registered:
                with self._inflight_lock:
                    tokens = self._inflight.get(request_id, [])
                    if token in tokens:
                        tokens.remove(token)
                    if not tokens:
                        self._inflight.pop(request_id, None)
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _error(request_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return {"jsonrpc": "2.0", "id": request_id, "error": error}

    # -- method dispatch ----------------------------------------------------
    def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return self._initialize(params)
        if method == "notifications/initialized":
            return {}
        if method == "notifications/cancelled":
            return self._cancelled(params)
        if method == "ping":
            return {}
        if not self.initialized:
            raise JsonRpcError(
                ErrorCode.NOT_INITIALIZED,
                "server not initialized: send 'initialize' first",
            )
        handlers = {
            "tools/list": self._tools_list,
            "tools/call": self._tools_call,
            "resources/list": self._resources_list,
            "resources/read": self._resources_read,
            "prompts/list": self._prompts_list,
            "prompts/get": self._prompts_get,
        }
        handler = handlers.get(method)
        if handler is None:
            raise JsonRpcError(ErrorCode.METHOD_NOT_FOUND, f"unknown method: {method}")
        return handler(params)

    def _cancelled(self, params: dict[str, Any]) -> dict[str, Any]:
        if "requestId" not in params:
            raise JsonRpcError(
                ErrorCode.INVALID_PARAMS,
                "notifications/cancelled requires params.requestId",
            )
        reason = params.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise JsonRpcError(
                ErrorCode.INVALID_PARAMS, "cancellation reason must be a string"
            )
        self.cancel_request(params["requestId"], reason)
        return {}

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        self.client_info = params.get("clientInfo") or {}
        self.initialized = True
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
                "prompts": {"listChanged": False},
            },
            "serverInfo": {"name": self.name, "version": self.version},
        }

    def _tools_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"tools": [tool.definition() for tool in self._tools.values()]}

    def _tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        tool = self._tools.get(name) if isinstance(name, str) else None
        if tool is None:
            raise JsonRpcError(ErrorCode.INVALID_PARAMS, f"unknown tool: {name!r}")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise JsonRpcError(ErrorCode.INVALID_PARAMS, "arguments must be an object")
        errors = validate(tool.input_schema, arguments)
        if errors:
            raise JsonRpcError(
                ErrorCode.INVALID_PARAMS,
                f"invalid arguments for tool '{name}'",
                data={"validationErrors": errors},
            )
        token = self.cancellation_token() or CancellationToken()
        try:
            value = self._call_handler(tool.handler, (arguments,), token)
        except RequestCancelledError:
            raise  # protocol event, not a tool execution failure
        except Exception as exc:
            # Tool execution failures are results with isError, not protocol
            # errors, so the model/client can see and react to them.
            return {"content": _text_content(f"{type(exc).__name__}: {exc}"), "isError": True}
        return {"content": _text_content(value), "isError": False}

    def _resources_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"resources": [r.definition() for r in self._resources.values()]}

    def _resources_read(self, params: dict[str, Any]) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            raise JsonRpcError(ErrorCode.INVALID_PARAMS, "uri must be a non-empty string")
        resource = self._resources.get(uri)
        if resource is not None:
            token = self.cancellation_token() or CancellationToken()
            text = self._call_handler(resource.handler, (), token)
            return {
                "contents": [
                    {"uri": uri, "mimeType": resource.mime_type, "text": text}
                ]
            }
        if self._resource_reader is not None:
            return {"contents": [self._resource_reader(uri)]}
        raise JsonRpcError(
            ErrorCode.RESOURCE_NOT_FOUND, f"resource not found: {uri}", data={"uri": uri}
        )

    def _prompts_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"prompts": [p.definition() for p in self._prompts.values()]}

    def _prompts_get(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        prompt = self._prompts.get(name) if isinstance(name, str) else None
        if prompt is None:
            raise JsonRpcError(ErrorCode.INVALID_PARAMS, f"unknown prompt: {name!r}")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise JsonRpcError(ErrorCode.INVALID_PARAMS, "arguments must be an object")
        missing = [
            arg["name"]
            for arg in prompt.arguments
            if arg.get("required") and arg["name"] not in arguments
        ]
        if missing:
            raise JsonRpcError(
                ErrorCode.INVALID_PARAMS,
                f"missing required prompt arguments: {', '.join(missing)}",
                data={"missing": missing},
            )
        token = self.cancellation_token() or CancellationToken()
        messages = self._call_handler(prompt.handler, (arguments,), token)
        return {"description": prompt.description, "messages": messages}
