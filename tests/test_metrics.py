"""Audit trail + request metrics: outcomes, bounds, privacy, reset."""

import pytest

from mcp_toolkit import ErrorCode, MCPServer

ADD_SCHEMA = {
    "type": "object",
    "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
    "required": ["a", "b"],
    "additionalProperties": False,
}


def make_server(**kwargs):
    server = MCPServer(name="metrics-test", **kwargs)

    @server.tool("add", "Add two numbers", ADD_SCHEMA)
    def add(args):
        return {"sum": args["a"] + args["b"]}

    @server.tool("boom", "Always fails", {"type": "object", "properties": {}})
    def boom(args):
        raise RuntimeError("kaboom")

    return server


def call(server, request_id, method, params=None):
    return server.handle_message(
        {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
    )


def initialized_server(**kwargs):
    server = make_server(**kwargs)
    call(server, 1, "initialize")
    server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return server


def test_metrics_split_ok_tool_error_and_protocol_error():
    server = initialized_server()
    call(server, 2, "tools/call", {"name": "add", "arguments": {"a": 1, "b": 2}})
    call(server, 3, "tools/call", {"name": "boom", "arguments": {}})
    call(server, 4, "tools/call", {"name": "nope", "arguments": {}})  # unknown tool
    call(server, 5, "tools/list")

    metrics = server.metrics()
    assert metrics["totalRequests"] == 6  # initialize + notification + 4
    assert metrics["notifications"] == 1
    assert metrics["outcomes"] == {"ok": 4, "tool_error": 1, "error": 1}
    tools_call = metrics["byMethod"]["tools/call"]
    assert tools_call["count"] == 3
    assert tools_call["toolErrors"] == 1
    assert tools_call["errors"] == 1
    assert metrics["byTool"]["add"]["count"] == 1
    assert metrics["byTool"]["add"]["errors"] == 0
    assert metrics["byTool"]["boom"]["toolErrors"] == 1
    assert metrics["byTool"]["nope"]["errors"] == 1
    assert metrics["auditEventsRetained"] == 6
    assert metrics["auditEventsDropped"] == 0


def test_audit_events_carry_identity_but_never_arguments():
    server = initialized_server()
    secret = "hunter2-do-not-log"
    call(
        server, "req-9", "tools/call",
        {"name": "add", "arguments": {"a": 1, "b": 2, "note": secret}},
    )  # schema rejects the extra field; still audited
    events = server.audit_log()
    last = events[-1]
    assert last["method"] == "tools/call"
    assert last["tool"] == "add"
    assert last["requestId"] == "req-9"
    assert last["notification"] is False
    assert last["outcome"] == "error"
    assert last["errorCode"] == ErrorCode.INVALID_PARAMS
    assert last["durationMs"] >= 0
    assert [e["sequence"] for e in events] == list(range(1, len(events) + 1))
    # The whole trail + metrics must not contain the argument value.
    assert secret not in repr(events)
    assert secret not in repr(server.metrics())


def test_malformed_and_uninitialized_messages_are_audited():
    server = make_server()
    call(server, 1, "tools/list")  # before initialize -> -32001
    server.handle_message("not an object")
    server.handle_message({"jsonrpc": "1.0", "id": 2, "method": "ping"})
    server.handle_message([])  # empty batch

    metrics = server.metrics()
    assert metrics["totalRequests"] == 4
    assert metrics["outcomes"] == {"error": 4}
    codes = [e["errorCode"] for e in server.audit_log()]
    assert codes == [
        ErrorCode.NOT_INITIALIZED,
        ErrorCode.INVALID_REQUEST,
        ErrorCode.INVALID_REQUEST,
        ErrorCode.INVALID_REQUEST,
    ]
    # Malformed messages have no method bucket.
    assert list(metrics["byMethod"]) == ["ping", "tools/list"]


def test_batch_elements_are_audited_individually():
    server = initialized_server()
    before = server.metrics()["totalRequests"]
    responses = server.handle_message([
        {"jsonrpc": "2.0", "id": 10, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/cancelled",
         "params": {"requestId": 999}},
        {"jsonrpc": "2.0", "id": 11, "method": "tools/list"},
    ])
    assert len(responses) == 2  # notification produces no response
    metrics = server.metrics()
    assert metrics["totalRequests"] == before + 3
    assert metrics["notifications"] == 2  # initialized + cancelled
    methods = [e["method"] for e in server.audit_log(limit=3)]
    assert methods == ["ping", "notifications/cancelled", "tools/list"]


def test_audit_retention_is_bounded_and_drops_are_counted():
    server = initialized_server(max_audit_events=3)
    for i in range(5):
        call(server, 100 + i, "ping")
    metrics = server.metrics()
    # initialize + notification + 5 pings = 7 handled, 3 retained.
    assert metrics["totalRequests"] == 7
    assert metrics["auditEventsRetained"] == 3
    assert metrics["auditEventsDropped"] == 4
    retained = server.audit_log()
    assert [e["sequence"] for e in retained] == [5, 6, 7]
    # Aggregate counters are not dropped with the events.
    assert metrics["byMethod"]["ping"]["count"] == 5


def test_zero_retention_keeps_counters_only():
    server = initialized_server(max_audit_events=0)
    call(server, 2, "ping")
    metrics = server.metrics()
    assert metrics["totalRequests"] == 3
    assert metrics["auditEventsRetained"] == 0
    assert metrics["auditEventsDropped"] == 3
    assert server.audit_log() == []
    with pytest.raises(ValueError, match="max_audit_events"):
        make_server(max_audit_events=-1)


def test_durations_use_injected_clock():
    ticks = iter([i * 0.005 for i in range(1000)])  # 5ms per clock read
    server = initialized_server(clock=lambda: next(ticks))
    call(server, 2, "ping")
    call(server, 3, "ping")
    ping = server.metrics()["byMethod"]["ping"]
    assert ping["count"] == 2
    assert ping["meanMs"] == pytest.approx(5.0)
    assert ping["maxMs"] == pytest.approx(5.0)
    assert server.audit_log(limit=1)[0]["durationMs"] == pytest.approx(5.0)


def test_reset_clears_counters_but_sequence_keeps_rising():
    server = initialized_server()
    call(server, 2, "ping")
    last_sequence = server.audit_log()[-1]["sequence"]
    server.reset_metrics()
    metrics = server.metrics()
    assert metrics["totalRequests"] == 0
    assert metrics["outcomes"] == {}
    assert metrics["byMethod"] == {}
    assert server.audit_log() == []

    call(server, 3, "ping")
    event = server.audit_log()[0]
    assert event["sequence"] == last_sequence + 1  # gap shows the reset
    assert server.metrics()["totalRequests"] == 1


def test_audit_log_limit_validation():
    server = initialized_server()
    assert len(server.audit_log(limit=1)) == 1
    assert len(server.audit_log(limit=100)) == 2
    for bad in (0, -1, 1.5, "2", True):
        with pytest.raises(ValueError, match="positive int"):
            server.audit_log(limit=bad)


def test_cancelled_request_is_audited_as_cancelled():
    server = initialized_server()

    @server.tool("self_cancel", "Cancels itself", {"type": "object", "properties": {}})
    def self_cancel(args, token):
        token.cancel("test")
        token.raise_if_cancelled()
        return "unreachable"  # pragma: no cover

    response = call(server, 7, "tools/call", {"name": "self_cancel", "arguments": {}})
    assert response["error"]["code"] == ErrorCode.REQUEST_CANCELLED
    event = server.audit_log(limit=1)[0]
    assert event["outcome"] == "cancelled"
    assert event["errorCode"] == ErrorCode.REQUEST_CANCELLED
    assert server.metrics()["byTool"]["self_cancel"]["cancelled"] == 1
