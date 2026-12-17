"""Example server with genuinely useful, sandboxed tools.

Tools: ``calculator`` (safe AST arithmetic, no eval), ``text_stats`` and
``workspace_search`` (read-only search confined to a sandbox directory —
path traversal outside it is rejected). Resources expose a workspace
index and individual files under ``workspace://`` URIs. Prompts provide
summarize / code-review templates.
"""

from __future__ import annotations

import ast
import operator
import re
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from .errors import ErrorCode, JsonRpcError
from .server import MCPServer

_TEXT_SUFFIXES = {".txt", ".md", ".py", ".json", ".csv", ".log", ".rst"}
_MAX_FILE_BYTES = 512_000

_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}


def _eval_node(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return float(node.value)
    if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
        left, right = _eval_node(node.left), _eval_node(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 64:
            raise ValueError("exponent too large (max 64)")
        return _OPERATORS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _OPERATORS:
        return _OPERATORS[type(node.op)](_eval_node(node.operand))
    raise ValueError(f"unsupported expression element: {type(node).__name__}")


def calculate(expression: str) -> dict[str, Any]:
    tree = ast.parse(expression, mode="eval")
    result = _eval_node(tree)
    if result == int(result) and abs(result) < 1e15:
        result = int(result)  # type: ignore[assignment]
    return {"expression": expression, "result": result}


def text_stats(text: str) -> dict[str, Any]:
    words = re.findall(r"[A-Za-z0-9']+", text.lower())
    sentences = [s for s in re.split(r"[.!?]+", text) if s.strip()]
    top = Counter(words).most_common(5)
    return {
        "characters": len(text),
        "words": len(words),
        "uniqueWords": len(set(words)),
        "sentences": len(sentences),
        "readingTimeMinutes": round(len(words) / 200, 2),
        "topWords": [{"word": w, "count": c} for w, c in top],
    }


class Workspace:
    """Read-only view of a sandbox directory; nothing escapes it."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise ValueError(f"workspace directory does not exist: {root}")

    def _resolve_inside(self, relative: str) -> Path:
        candidate = (self.root / relative).resolve()
        if candidate != self.root and self.root not in candidate.parents:
            raise JsonRpcError(
                ErrorCode.INVALID_PARAMS,
                f"path escapes the workspace sandbox: {relative!r}",
            )
        return candidate

    def files(self) -> list[Path]:
        return sorted(
            p for p in self.root.rglob("*")
            if p.is_file() and p.suffix.lower() in _TEXT_SUFFIXES
            and p.stat().st_size <= _MAX_FILE_BYTES
        )

    def index_text(self) -> str:
        lines = [f"Workspace: {self.root.name}"]
        for path in self.files():
            lines.append(f"- {path.relative_to(self.root)} ({path.stat().st_size} bytes)")
        return "\n".join(lines)

    def read(self, relative: str) -> dict[str, Any]:
        path = self._resolve_inside(relative)
        if not path.is_file():
            raise JsonRpcError(
                ErrorCode.RESOURCE_NOT_FOUND,
                f"workspace file not found: {relative}",
                data={"uri": f"workspace://file/{relative}"},
            )
        return {
            "uri": f"workspace://file/{relative}",
            "mimeType": "text/plain",
            "text": path.read_text(encoding="utf-8", errors="replace"),
        }

    def search(self, query: str, max_results: int = 20) -> dict[str, Any]:
        needle = query.lower()
        matches: list[dict[str, Any]] = []
        for path in self.files():
            relative = str(path.relative_to(self.root))
            for number, line in enumerate(
                path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1
            ):
                if needle in line.lower():
                    matches.append(
                        {"file": relative, "line": number, "text": line.strip()[:200]}
                    )
                    if len(matches) >= max_results:
                        return {"query": query, "matches": matches, "truncated": True}
        return {"query": query, "matches": matches, "truncated": False}


def build_example_server(workspace_dir: str | Path) -> MCPServer:
    workspace = Workspace(workspace_dir)
    server = MCPServer(name="example-workspace-server", version="0.1.0")

    server.add_tool(
        "calculator",
        "Evaluate an arithmetic expression safely (no eval; + - * / // % ** and parentheses).",
        {
            "type": "object",
            "properties": {"expression": {"type": "string", "minLength": 1, "maxLength": 200}},
            "required": ["expression"],
            "additionalProperties": False,
        },
        lambda args: calculate(args["expression"]),
    )
    server.add_tool(
        "text_stats",
        "Word/character/sentence counts, reading time and top words for a text.",
        {
            "type": "object",
            "properties": {"text": {"type": "string", "minLength": 1}},
            "required": ["text"],
            "additionalProperties": False,
        },
        lambda args: text_stats(args["text"]),
    )
    server.add_tool(
        "workspace_search",
        "Case-insensitive text search confined to the sandbox workspace directory.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1},
                "maxResults": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        lambda args: workspace.search(args["query"], args.get("maxResults", 20)),
    )

    server.add_resource(
        "workspace://index",
        "Workspace index",
        "List of searchable files in the sandbox workspace.",
        workspace.index_text,
    )

    def resource_reader(uri: str) -> dict[str, Any]:
        prefix = "workspace://file/"
        if uri.startswith(prefix):
            return workspace.read(unquote(uri[len(prefix):]))
        raise JsonRpcError(
            ErrorCode.RESOURCE_NOT_FOUND, f"resource not found: {uri}", data={"uri": uri}
        )

    server.set_resource_reader(resource_reader)

    server.add_prompt(
        "summarize",
        "Summarize a document in a chosen style.",
        lambda args: [
            {
                "role": "user",
                "content": {
                    "type": "text",
                    "text": f"Summarize the following document in a {args.get('style', 'concise')} "
                            f"style:\n\n{args['document']}",
                },
            }
        ],
        arguments=[
            {"name": "document", "description": "Text to summarize", "required": True},
            {"name": "style", "description": "e.g. concise, bullet points", "required": False},
        ],
    )
    server.add_prompt(
        "code_review",
        "Review a code snippet for bugs, clarity and tests.",
        lambda args: [
            {
                "role": "user",
                "content": {
                    "type": "text",
                    "text": "Review this code for correctness bugs first, then clarity, "
                            f"then missing tests:\n\n```{args.get('language', '')}\n"
                            f"{args['code']}\n```",
                },
            }
        ],
        arguments=[
            {"name": "code", "description": "Code to review", "required": True},
            {"name": "language", "description": "Programming language", "required": False},
        ],
    )
    return server
