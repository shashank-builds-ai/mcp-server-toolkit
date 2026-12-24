# MCP Server Toolkit

A Model Context Protocol (MCP) style **server + client toolkit built from
scratch in pure Python** — JSON-RPC 2.0 core, `initialize` capability
handshake, tools with JSON-Schema-validated inputs, resources, prompts,
stdio and HTTP transports, cooperative request cancellation, and a
client SDK with request timeouts.
Zero runtime dependencies; everything runs offline.

> **Honest scope:** this implements a deliberate, tested *subset* of the
> protocol — `initialize`, `ping`, `tools/list`, `tools/call`,
> `resources/list`, `resources/read`, `prompts/list`, `prompts/get`,
> plus `notifications/cancelled` —
> speaking protocol version `2024-11-05`. It does **not** claim full MCP
> spec compliance: sampling, roots, elicitation, resource subscriptions,
> list-changed notifications, and the streamable-HTTP session/SSE
> transport are out of scope. The HTTP transport here is a simple
> request/response `POST /mcp` endpoint. The point of the project is a
> readable, dependency-free implementation of the core mechanics that
> agent tooling is built on.

## Architecture

```
                ┌──────────────────────────────────────────────┐
  MCPClient ───►│ Transport                                    │
  (SDK, ids,    │  InProcess │ Stdio (subprocess) │ HTTP POST  │
   timeouts,    └──────────────────┬───────────────────────────┘
   typed errors)                   │ JSON-RPC 2.0 dicts
                ┌──────────────────▼───────────────────────────┐
                │ MCPServer                                    │
                │  initialize handshake + capabilities         │
                │  tools/list · tools/call (schema-validated)  │
                │  resources/list · resources/read             │
                │  prompts/list · prompts/get                  │
                │  structured errors (-32700 … -32001)         │
                └──────────────────┬───────────────────────────┘
                                   │ registered handlers
                ┌──────────────────▼───────────────────────────┐
                │ Your tools / resources / prompts             │
                │ (example: calculator, text_stats,            │
                │  sandboxed workspace_search)                 │
                └──────────────────────────────────────────────┘
```

Design choices worth noting:

- **Transport-agnostic core.** `MCPServer.handle_message(dict) -> dict`
  knows nothing about sockets or pipes, so the same server runs
  in-process (tests, embedding), over stdio (the classic MCP subprocess
  model), or over HTTP.
- **Validation before execution.** Tool arguments are checked against
  each tool's JSON Schema (a small built-in validator: types, required,
  `additionalProperties`, enums, ranges, patterns, nested objects/arrays,
  `allOf`/`anyOf`/`oneOf`/`not` combinators, `multipleOf`, `uniqueItems`,
  property-count and dependent-required constraints)
  and rejected with `-32602` plus per-field `validationErrors` — handlers
  never see malformed input.
- **Two kinds of failure, kept distinct.** Protocol problems (unknown
  method/tool, bad params, not initialized) are JSON-RPC errors. Tool
  *execution* failures return a normal result with `isError: true`, so a
  model or client can read the failure and react — matching MCP semantics.
- **Audit trail + metrics.** Every handled message (requests,
  notifications, batch elements, malformed input) appends a bounded
  audit event and updates per-method/per-tool counters with outcome
  splits (ok / protocol error / tool `isError` / cancelled) and
  durations. Events carry method, tool name, request id, outcome,
  error code, and duration -- never params, arguments, or results.
- **Sandboxed example tools.** `workspace_search` and `workspace://file/…`
  reads are confined to one directory; `../` traversal is rejected and
  covered by tests. The calculator parses an AST and whitelists
  operators — no `eval`.

## Quickstart

```bash
pip install -e ".[dev]"     # or just use PYTHONPATH=src, no deps needed
mcp-toolkit demo            # offline client <-> server demo
python -m pytest -q         # 95 tests
```

Serve the example server the way an MCP host would launch it:

```bash
mcp-toolkit serve-stdio --workspace examples/workspace
mcp-toolkit serve-http  --workspace examples/workspace --port 8765
# POST JSON-RPC to http://127.0.0.1:8765/mcp · GET /health
```

Build your own server:

```python
from mcp_toolkit import MCPServer, MCPClient, InProcessTransport

server = MCPServer(name="my-server", version="0.1.0")

@server.tool(
    "add",
    "Add two numbers",
    {
        "type": "object",
        "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
        "required": ["a", "b"],
        "additionalProperties": False,
    },
)
def add(args):
    return {"sum": args["a"] + args["b"]}

with MCPClient(InProcessTransport(server)) as client:  # initialize handshake
    print(client.list_tools())
    print(client.call_tool("add", {"a": 2, "b": 3}))
```

Swap `InProcessTransport` for `StdioClientTransport(["mcp-toolkit",
"serve-stdio", "--workspace", "."])` or
`HttpClientTransport("http://127.0.0.1:8765")` — the client code is
identical, including per-request `timeout=` enforcement.

## Request cancellation

A client can abandon an in-flight request with the protocol's
`notifications/cancelled` notification. Cancellation is cooperative
(Python threads can't be killed safely): the server tracks in-flight
request ids and hands each handler a `CancellationToken` — declare a
second handler parameter to receive it, or call
`server.cancellation_token()` from inside a handler. One-argument
handlers keep working unchanged.

```python
@server.tool("slow_search", "Search slowly", {...})
def slow_search(args, token):
    for chunk in chunks:
        token.raise_if_cancelled()   # raises RequestCancelledError
        process(chunk)
    return "done"
```

A cancelled request gets a JSON-RPC error with code `-32800`
(`ErrorCode.REQUEST_CANCELLED`), not an `isError` tool result —
cancellation is a protocol event, not a tool failure. It also wins
over a non-cooperative handler's result if it landed mid-flight.
Cancelling an unknown or already-finished id is a harmless no-op.
On the client, `client.cancel(request_id, reason=...)` sends the
notification (call it from another thread while a request runs;
`client.last_request_id` names the latest request), and a request
that times out automatically sends a cancellation for its own id so
the server stops work nobody is waiting for.

## Audit trail and metrics

`server.metrics()` returns a JSON-able snapshot and
`server.audit_log()` the retained events, oldest first:

```python
server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                       "params": {"name": "add", "arguments": {"a": 1, "b": 2}}})
server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                       "params": {"name": "nope", "arguments": {}}})

metrics = server.metrics()
print(metrics["totalRequests"], metrics["outcomes"])   # 3 {'ok': 2, 'error': 1}
print(metrics["byTool"]["add"]["count"])               # 1
print(metrics["byTool"]["nope"]["errors"])             # 1
print(server.audit_log(limit=1))
# [{'sequence': 3, 'method': 'tools/call', 'tool': 'nope', 'requestId': 3,
#   'notification': False, 'outcome': 'error', 'errorCode': -32602,
#   'durationMs': ...}]
```

Outcomes keep the protocol's two failure kinds distinct: `error` is a
JSON-RPC protocol error, `tool_error` is a normal result with
`isError: true`, and `cancelled` is `-32800`. Retention is bounded by
`MCPServer(..., max_audit_events=1000)` (oldest events drop,
`auditEventsDropped` counts them; `0` keeps counters only), aggregate
counters are never dropped, `server.reset_metrics()` clears both
(sequence numbers keep rising, so a gap marks the reset), and the
duration clock is injectable (`clock=`) for deterministic tests.
Arguments and results are deliberately never recorded, so the trail
cannot become a second place secrets leak from.

## Demo transcript (real run)

`mcp-toolkit demo` — client and example server in one process, sample
workspace files created in a temp directory (labelled sample data):

```
initialize -> example-workspace-server protocol 2024-11-05
capabilities -> {"tools": {"listChanged": false}, "resources": {"subscribe": false, "listChanged": false}, "prompts": {"listChanged": false}}
tools/list -> ['calculator', 'text_stats', 'workspace_search']
tools/call calculator -> {
  "expression": "(1250 * 0.08) + 42",
  "result": 142
}
tools/call workspace_search 'drift' -> {
  "matches": [
    {"file": "notes.md", "line": 3, "text": "TODO: add drift alerts before launch."},
    {"file": "plan.txt", "line": 2, "text": "Drift monitoring ships next."}
  ],
  "query": "drift",
  "truncated": false
}
resources/list -> ['workspace://index']
prompts/list -> ['summarize', 'code_review']
tools/call calculator 1/0 -> isError=True: ZeroDivisionError: float division by zero
```

## What's tested (95 tests)

- Handshake ordering (tools before `initialize` → `-32001`), capability
  shape, notifications producing no response, batch requests, malformed
  requests and parse errors.
- Tool listing/calling, unknown tools, schema validation failures with
  structured details, execution errors as `isError` results.
- Validator combinators (`allOf`/`anyOf`/`oneOf`/`not`, including nested
  in properties), `multipleOf`, `uniqueItems` with JSON equality
  (`true` != `1`), property-count/dependent-required/property-name
  constraints, and NaN/infinity rejection.
- Resources and prompts, including missing-argument errors.
- Cancellation: token semantics, a cooperative tool cancelled from
  another thread via `notifications/cancelled`, cancellation winning
  over a non-cooperative handler, unknown/finished-id no-ops, client
  `cancel()` and timeout-triggered auto-cancellation.
- All three transports for real: in-process with timeout enforcement,
  stdio against an actual subprocess, HTTP against a live localhost
  server (round-trip, `/health`, 404s).
- Example-tool safety: calculator rejects code injection and huge
  exponents; workspace reads reject path traversal outside the sandbox.
- Audit/metrics: outcome splits (ok/tool-error/protocol-error/
  cancelled), per-method and per-tool counters, malformed and batch
  messages audited, bounded retention with drop counting, injected-clock
  durations, reset semantics, and arguments never appearing in the trail.

## Limitations

- Protocol subset only (see the scope note above) — not a drop-in
  replacement for the official SDKs, and not verified against third-party
  MCP hosts.
- The JSON Schema validator covers the common subset, not the full spec
  (no `$ref`, formats, etc.).
- HTTP transport is plain request/response: no sessions, SSE streaming,
  auth, or TLS. Bind it to localhost or put a real proxy in front.
- Stdio client reads one response line per request (no interleaved
  server-initiated requests/notifications).
- In-process timeouts abandon the worker thread; a hung handler keeps
  running in the background (Python threads can't be killed safely).
  Cancellation is cooperative for the same reason — handlers must poll
  their token — and over stdio it can only be read between requests,
  since that transport serves one message at a time; it is fully
  effective in-process and over the threaded HTTP transport.

## License

MIT © 2026 Shashank Narayandas. Built from scratch; sample workspace
content is fictional demo data.
