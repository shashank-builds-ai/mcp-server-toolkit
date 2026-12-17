import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

from mcp_toolkit import (
    HttpClientTransport,
    InProcessTransport,
    MCPClient,
    MCPServer,
    StdioClientTransport,
    build_example_server,
    serve_http,
    serve_stdio,
)
from mcp_toolkit.errors import ClientTimeoutError

SRC = str(Path(__file__).resolve().parents[1] / "src")


def slow_server():
    server = MCPServer(name="slow")
    server.add_tool("sleep", "Sleep", {"type": "object", "properties": {
        "seconds": {"type": "number"}}},
        lambda args: time.sleep(args.get("seconds", 1)) or "done")
    return server


class InProcessTests(unittest.TestCase):
    def test_client_round_trip(self):
        with MCPClient(InProcessTransport(slow_server())) as client:
            self.assertEqual(client.server_info["name"], "slow")
            self.assertEqual(client.ping(), {})
            result = client.call_tool("sleep", {"seconds": 0})
            self.assertEqual(result["content"][0]["text"], "done")

    def test_timeout_enforced(self):
        client = MCPClient(InProcessTransport(slow_server()), default_timeout=0.1)
        client.initialize()
        with self.assertRaises(ClientTimeoutError):
            client.call_tool("sleep", {"seconds": 2})
        client.close()


class StdioTests(unittest.TestCase):
    def test_serve_stdio_handles_parse_error_and_notifications(self):
        server = MCPServer(name="stdio-test")
        stdin = io.StringIO(
            "not json\n"
            + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n"
        )
        stdout = io.StringIO()
        serve_stdio(server, stdin=stdin, stdout=stdout)
        lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(lines), 3)  # notification produced no line
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1]["result"]["serverInfo"]["name"], "stdio-test")
        self.assertEqual(lines[2]["result"], {})

    def test_stdio_subprocess_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "a.txt").write_text("hello from sandbox\n")
            old_pythonpath = os.environ.get("PYTHONPATH")
            os.environ["PYTHONPATH"] = SRC  # subprocess inherits our environment
            transport = StdioClientTransport(
                [sys.executable, "-m", "mcp_toolkit", "serve-stdio", "--workspace", tmp]
            )
            try:
                client = MCPClient(transport)
                client.initialize()
                result = client.call_tool("calculator", {"expression": "6*7"})
                self.assertIn('"result": 42', result["content"][0]["text"])
                client.close()
            finally:
                transport.close()
                if old_pythonpath is None:
                    os.environ.pop("PYTHONPATH", None)
                else:
                    os.environ["PYTHONPATH"] = old_pythonpath


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        Path(self.tmp.name, "a.txt").write_text("http sandbox\n")
        self.httpd = serve_http(build_example_server(self.tmp.name), port=0)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def test_health_endpoint(self):
        with urllib.request.urlopen(f"{self.base}/health", timeout=5) as response:
            payload = json.loads(response.read())
        self.assertEqual(payload["status"], "ok")

    def test_http_client_round_trip(self):
        with MCPClient(HttpClientTransport(self.base)) as client:
            names = [t["name"] for t in client.list_tools()]
            self.assertIn("calculator", names)
            result = client.call_tool("text_stats", {"text": "a b c"})
            self.assertIn('"words": 3', result["content"][0]["text"])

    def test_http_unknown_path_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"{self.base}/nope", timeout=5)
        self.assertEqual(ctx.exception.code, 404)


if __name__ == "__main__":
    unittest.main()
