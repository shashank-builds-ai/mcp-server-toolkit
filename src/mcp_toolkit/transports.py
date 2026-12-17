"""Transports: in-process (tests/embedding), stdio (subprocess), HTTP.

All transports move JSON-RPC message dicts; framing is newline-delimited
JSON for stdio and one JSON body per POST for HTTP. HTTP here is a simple
request/response endpoint (``POST /mcp`` plus ``GET /health``) — it is not
the full streamable-HTTP transport with sessions/SSE from the MCP spec.
"""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, TextIO

from .errors import ClientTimeoutError, ErrorCode
from .server import MCPServer


class InProcessTransport:
    """Calls the server directly; timeouts enforced via a worker thread."""

    def __init__(self, server: MCPServer) -> None:
        self.server = server
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp-inprocess")

    def request(self, payload: dict[str, Any], timeout: float | None = None) -> Any:
        future = self._executor.submit(self.server.handle_message, payload)
        try:
            return future.result(timeout=timeout)
        except FutureTimeout as exc:
            raise ClientTimeoutError(f"request timed out after {timeout}s") from exc

    def notify(self, payload: dict[str, Any]) -> None:
        self.server.handle_message(payload)

    def close(self) -> None:
        self._executor.shutdown(wait=False)


def serve_stdio(server: MCPServer, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
    """Serve newline-delimited JSON-RPC on stdin/stdout until EOF."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            response: Any = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": ErrorCode.PARSE_ERROR, "message": f"parse error: {exc}"},
            }
        else:
            response = server.handle_message(message)
        if response is not None:
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()


class StdioClientTransport:
    """Launches a server subprocess and speaks newline-delimited JSON-RPC."""

    def __init__(self, command: list[str]) -> None:
        self._process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    def _pump(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _send(self, payload: dict[str, Any]) -> None:
        if self._process.poll() is not None:
            raise ConnectionError(f"server process exited with code {self._process.returncode}")
        assert self._process.stdin is not None
        self._process.stdin.write(json.dumps(payload) + "\n")
        self._process.stdin.flush()

    def request(self, payload: dict[str, Any], timeout: float | None = None) -> Any:
        self._send(payload)
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty as exc:
            raise ClientTimeoutError(f"request timed out after {timeout}s") from exc
        if line is None:
            raise ConnectionError("server closed stdout")
        return json.loads(line)

    def notify(self, payload: dict[str, Any]) -> None:
        self._send(payload)

    def close(self) -> None:
        if self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait(timeout=5)
        for stream in (self._process.stdin, self._process.stdout):
            if stream is not None and not stream.closed:
                stream.close()


def make_http_handler(server: MCPServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # keep quiet
            pass

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send_json(200, {"status": "ok", "server": server.name})
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path != "/mcp":
                self._send_json(404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                message = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                self._send_json(
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": ErrorCode.PARSE_ERROR, "message": f"parse error: {exc}"},
                    },
                )
                return
            response = server.handle_message(message)
            if response is None:  # notification
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send_json(200, response)

    return Handler


def serve_http(server: MCPServer, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    """Start the HTTP transport in a background thread; returns the server."""
    httpd = ThreadingHTTPServer((host, port), make_http_handler(server))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="mcp-http")
    thread.start()
    return httpd


class HttpClientTransport:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def _post(self, payload: dict[str, Any], timeout: float | None) -> Any:
        request = urllib.request.Request(
            f"{self.base_url}/mcp",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()
                if response.status == 202 or not body:
                    return None
                return json.loads(body.decode("utf-8"))
        except TimeoutError as exc:
            raise ClientTimeoutError(f"request timed out after {timeout}s") from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise ClientTimeoutError(f"request timed out after {timeout}s") from exc
            raise ConnectionError(str(exc)) from exc

    def request(self, payload: dict[str, Any], timeout: float | None = None) -> Any:
        return self._post(payload, timeout)

    def notify(self, payload: dict[str, Any]) -> None:
        self._post(payload, timeout=10)

    def close(self) -> None:
        pass
