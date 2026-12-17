import json
import tempfile
import unittest
from pathlib import Path

from mcp_toolkit import InProcessTransport, MCPClient, build_example_server
from mcp_toolkit.errors import ClientError
from mcp_toolkit.example import calculate, text_stats


class ExampleServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "notes.md").write_text("Drift alerts matter.\nGateway fallback works.\n")
        (root / "sub").mkdir()
        (root / "sub" / "plan.txt").write_text("drift roadmap\n")
        self.client = MCPClient(InProcessTransport(build_example_server(root)))
        self.client.initialize()

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def call_json(self, name, arguments):
        result = self.client.call_tool(name, arguments)
        self.assertFalse(result["isError"], result)
        return json.loads(result["content"][0]["text"])

    def test_example_tools_listed(self):
        names = [t["name"] for t in self.client.list_tools()]
        self.assertEqual(names, ["calculator", "text_stats", "workspace_search"])

    def test_calculator_tool(self):
        self.assertEqual(self.call_json("calculator", {"expression": "2 + 3 * 4"})["result"], 14)

    def test_calculator_rejects_code(self):
        result = self.client.call_tool("calculator", {"expression": "__import__('os')"})
        self.assertTrue(result["isError"])

    def test_calculator_division_by_zero_is_tool_error(self):
        result = self.client.call_tool("calculator", {"expression": "1/0"})
        self.assertTrue(result["isError"])

    def test_text_stats_tool(self):
        stats = self.call_json("text_stats", {"text": "one two two. Three!"})
        self.assertEqual(stats["words"], 4)
        self.assertEqual(stats["topWords"][0], {"word": "two", "count": 2})

    def test_workspace_search_finds_matches_with_lines(self):
        found = self.call_json("workspace_search", {"query": "DRIFT"})
        files = {(m["file"], m["line"]) for m in found["matches"]}
        self.assertIn(("notes.md", 1), files)
        self.assertIn(("sub/plan.txt", 1), files)

    def test_workspace_search_no_matches(self):
        found = self.call_json("workspace_search", {"query": "nonexistent-term"})
        self.assertEqual(found["matches"], [])

    def test_workspace_index_resource(self):
        contents = self.client.read_resource("workspace://index")
        self.assertIn("notes.md", contents[0]["text"])

    def test_workspace_file_resource(self):
        contents = self.client.read_resource("workspace://file/sub/plan.txt")
        self.assertIn("drift roadmap", contents[0]["text"])

    def test_path_traversal_rejected(self):
        with self.assertRaises(ClientError):
            self.client.read_resource("workspace://file/../../etc/passwd")

    def test_missing_workspace_file(self):
        with self.assertRaises(ClientError) as ctx:
            self.client.read_resource("workspace://file/nope.txt")
        self.assertEqual(ctx.exception.code, -32002)

    def test_prompts(self):
        names = [p["name"] for p in self.client.list_prompts()]
        self.assertEqual(names, ["summarize", "code_review"])
        prompt = self.client.get_prompt("code_review", {"code": "x=1", "language": "python"})
        self.assertIn("x=1", prompt["messages"][0]["content"]["text"])


class PureFunctionTests(unittest.TestCase):
    def test_calculate_precedence_and_power(self):
        self.assertEqual(calculate("2 ** 10")["result"], 1024)
        self.assertEqual(calculate("-(3 + 4)")["result"], -7)

    def test_calculate_huge_exponent_rejected(self):
        with self.assertRaises(ValueError):
            calculate("2 ** 10000")

    def test_text_stats_emptyish(self):
        stats = text_stats("hello")
        self.assertEqual(stats["words"], 1)
        self.assertEqual(stats["sentences"], 1)


if __name__ == "__main__":
    unittest.main()
