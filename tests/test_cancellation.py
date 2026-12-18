import threading
import unittest

from mcp_toolkit import (
    CancellationToken,
    InProcessTransport,
    MCPClient,
    MCPServer,
    RequestCancelledError,
)
from mcp_toolkit.errors import ClientTimeoutError, ErrorCode

SCHEMA = {"type": "object", "properties": {}}


def req(method, params=None, id=1):
    return {"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}


def initialized(server):
    server.handle_message(req("initialize", {"protocolVersion": "2024-11-05",
                                             "capabilities": {}, "clientInfo": {"name": "t"}}))
    return server


class TokenTests(unittest.TestCase):
    def test_token_cancel_reason_and_idempotence(self):
        token = CancellationToken()
        self.assertFalse(token.cancelled)
        self.assertTrue(token.cancel("user pressed stop"))
        self.assertFalse(token.cancel("second reason loses"))
        self.assertTrue(token.cancelled)
        self.assertEqual(token.reason, "user pressed stop")
        with self.assertRaises(RequestCancelledError) as ctx:
            token.raise_if_cancelled()
        self.assertEqual(ctx.exception.reason, "user pressed stop")

    def test_token_wait_times_out_then_wakes_on_cancel(self):
        token = CancellationToken()
        self.assertFalse(token.wait(0.01))
        threading.Timer(0.01, token.cancel).start()
        self.assertTrue(token.wait(5))


class ServerCancellationTests(unittest.TestCase):
    def test_cooperative_tool_cancelled_from_another_thread(self):
        started = threading.Event()
        server = MCPServer(name="t")

        def slow(args, token):
            started.set()
            if token.wait(10):  # sleep until cancelled
                token.raise_if_cancelled()
            return "finished"

        server.add_tool("slow", "Slow", SCHEMA, slow)
        initialized(server)
        responses = []
        worker = threading.Thread(
            target=lambda: responses.append(server.handle_message(
                req("tools/call", {"name": "slow", "arguments": {}}, id=42))))
        worker.start()
        self.assertTrue(started.wait(5))
        # The protocol path: a notifications/cancelled message.
        self.assertIsNone(server.handle_message({
            "jsonrpc": "2.0", "method": "notifications/cancelled",
            "params": {"requestId": 42, "reason": "no longer needed"}}))
        worker.join(5)
        self.assertFalse(worker.is_alive())
        error = responses[0]["error"]
        self.assertEqual(error["code"], ErrorCode.REQUEST_CANCELLED)
        self.assertEqual(error["data"], {"reason": "no longer needed"})

    def test_cancel_unknown_or_finished_id_is_noop(self):
        server = initialized(MCPServer(name="t"))
        server.add_tool("echo", "Echo", SCHEMA, lambda args: "hi")
        self.assertFalse(server.cancel_request(999))
        response = server.handle_message(
            req("tools/call", {"name": "echo", "arguments": {}}, id=7))
        self.assertFalse(response["result"]["isError"])
        self.assertFalse(server.cancel_request(7))  # already finished

    def test_cancellation_wins_over_non_cooperative_handler(self):
        server = MCPServer(name="t")

        def stubborn(args):
            server.cancel_request(5, "abandoned")  # arrives mid-flight
            return "done anyway"

        server.add_tool("stubborn", "Stubborn", SCHEMA, stubborn)
        initialized(server)
        response = server.handle_message(
            req("tools/call", {"name": "stubborn", "arguments": {}}, id=5))
        self.assertEqual(response["error"]["code"], ErrorCode.REQUEST_CANCELLED)
        self.assertNotIn("result", response)

    def test_thread_local_token_matches_handler_argument(self):
        server = MCPServer(name="t")
        seen = {}

        def probe(args, token):
            seen["same"] = server.cancellation_token() is token
            return "ok"

        server.add_tool("probe", "Probe", SCHEMA, probe)
        initialized(server)
        server.handle_message(req("tools/call", {"name": "probe", "arguments": {}}))
        self.assertTrue(seen["same"])
        self.assertIsNone(server.cancellation_token())  # cleared afterwards

    def test_one_argument_handlers_unchanged_and_resource_token(self):
        server = MCPServer(name="t")
        server.add_tool("echo", "Echo", SCHEMA, lambda args: "hi")
        server.add_resource("test://x", "X", "x",
                            lambda token: f"cancelled={token.cancelled}")
        initialized(server)
        tool = server.handle_message(req("tools/call", {"name": "echo", "arguments": {}}))
        self.assertEqual(tool["result"]["content"][0]["text"], "hi")
        resource = server.handle_message(req("resources/read", {"uri": "test://x"}))
        self.assertEqual(resource["result"]["contents"][0]["text"], "cancelled=False")

    def test_cancelled_notification_requires_request_id(self):
        server = initialized(MCPServer(name="t"))
        # As a notification the error is swallowed (no response)...
        self.assertIsNone(server.handle_message({
            "jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}))
        # ...but sent as a request it surfaces as invalid params.
        response = server.handle_message(req("notifications/cancelled", {}))
        self.assertEqual(response["error"]["code"], ErrorCode.INVALID_PARAMS)


class FakeTransport:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.notifications = []

    def request(self, payload, timeout=None):
        return self.behaviour(payload)

    def notify(self, payload):
        self.notifications.append(payload)

    def close(self):
        pass


class ClientCancellationTests(unittest.TestCase):
    def test_client_cancel_sends_notification(self):
        transport = FakeTransport(lambda payload: {"jsonrpc": "2.0", "id": payload["id"],
                                                   "result": {}})
        client = MCPClient(transport)
        client.ping()
        self.assertEqual(client.last_request_id, 1)
        client.cancel(1, reason="changed my mind")
        self.assertEqual(transport.notifications, [{
            "jsonrpc": "2.0", "method": "notifications/cancelled",
            "params": {"requestId": 1, "reason": "changed my mind"}}])

    def test_client_timeout_automatically_cancels(self):
        def hang(payload):
            raise ClientTimeoutError("request timed out after 0.1s")

        transport = FakeTransport(hang)
        client = MCPClient(transport)
        with self.assertRaises(ClientTimeoutError):
            client.ping(timeout=0.1)
        self.assertEqual(len(transport.notifications), 1)
        note = transport.notifications[0]
        self.assertEqual(note["method"], "notifications/cancelled")
        self.assertEqual(note["params"]["requestId"], client.last_request_id)

    def test_cancel_via_client_thread_stops_in_process_tool(self):
        started = threading.Event()
        server = MCPServer(name="t")

        def slow(args, token):
            started.set()
            token.wait(10)
            token.raise_if_cancelled()
            return "finished"

        server.add_tool("slow", "Slow", SCHEMA, slow)
        client = MCPClient(InProcessTransport(server), default_timeout=10)
        client.initialize()
        errors = []

        def call():
            try:
                client.call_tool("slow", {})
            except Exception as exc:  # ClientError with cancelled code
                errors.append(exc)

        worker = threading.Thread(target=call)
        worker.start()
        self.assertTrue(started.wait(5))
        client.cancel(client.last_request_id, reason="stop")
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors[0].code, ErrorCode.REQUEST_CANCELLED)
        client.close()


if __name__ == "__main__":
    unittest.main()
