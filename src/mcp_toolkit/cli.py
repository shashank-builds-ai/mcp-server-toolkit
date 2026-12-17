"""CLI: offline demo, stdio server, HTTP server."""

from __future__ import annotations

import argparse
import json
import tempfile
import time
from pathlib import Path

from .client import MCPClient
from .example import build_example_server
from .transports import InProcessTransport, serve_http, serve_stdio

_SAMPLE_FILES = {
    "notes.md": "# Launch notes\nThe gateway fallback cut error rates.\n"
                "TODO: add drift alerts before launch.\n",
    "plan.txt": "Roadmap: agents, gateway, rag.\nDrift monitoring ships next.\n",
}


def _demo_workspace() -> Path:
    root = Path(tempfile.mkdtemp(prefix="mcp-demo-workspace-"))
    for name, content in _SAMPLE_FILES.items():
        (root / name).write_text(content, encoding="utf-8")
    return root


def run_demo(workspace: str | None = None) -> int:
    root = Path(workspace) if workspace else _demo_workspace()
    server = build_example_server(root)
    client = MCPClient(InProcessTransport(server))
    try:
        init = client.initialize()
        print(f"initialize -> {init['serverInfo']['name']} "
              f"protocol {init['protocolVersion']}")
        print(f"capabilities -> {json.dumps(init['capabilities'])}")

        tools = client.list_tools()
        print(f"tools/list -> {[t['name'] for t in tools]}")

        result = client.call_tool("calculator", {"expression": "(1250 * 0.08) + 42"})
        print(f"tools/call calculator -> {result['content'][0]['text']}")

        result = client.call_tool(
            "text_stats", {"text": "Agents call tools. Tools return results. Agents reason."}
        )
        print(f"tools/call text_stats -> {result['content'][0]['text']}")

        result = client.call_tool("workspace_search", {"query": "drift"})
        print(f"tools/call workspace_search 'drift' -> {result['content'][0]['text']}")

        resources = client.list_resources()
        print(f"resources/list -> {[r['uri'] for r in resources]}")
        contents = client.read_resource("workspace://index")
        print(f"resources/read workspace://index ->\n{contents[0]['text']}")

        prompts = client.list_prompts()
        print(f"prompts/list -> {[p['name'] for p in prompts]}")
        prompt = client.get_prompt(
            "summarize", {"document": "Long document text...", "style": "bullet points"}
        )
        print(f"prompts/get summarize -> {prompt['messages'][0]['content']['text']}")

        bad = client.call_tool("calculator", {"expression": "1 / 0"})
        print(f"tools/call calculator 1/0 -> isError={bad['isError']}: "
              f"{bad['content'][0]['text']}")
    finally:
        client.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mcp-toolkit")
    sub = parser.add_subparsers(dest="command", required=True)

    demo = sub.add_parser("demo", help="run the offline client/server demo")
    demo.add_argument("--workspace", default=None, help="sandbox directory (default: temp sample)")

    stdio = sub.add_parser("serve-stdio", help="serve the example server over stdio")
    stdio.add_argument("--workspace", required=True)

    http = sub.add_parser("serve-http", help="serve the example server over HTTP")
    http.add_argument("--workspace", required=True)
    http.add_argument("--host", default="127.0.0.1")
    http.add_argument("--port", type=int, default=8765)

    args = parser.parse_args(argv)
    if args.command == "demo":
        return run_demo(args.workspace)
    if args.command == "serve-stdio":
        serve_stdio(build_example_server(args.workspace))
        return 0
    if args.command == "serve-http":
        httpd = serve_http(build_example_server(args.workspace), args.host, args.port)
        print(f"listening on http://{args.host}:{args.port}/mcp (Ctrl-C to stop)")
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            httpd.shutdown()
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
