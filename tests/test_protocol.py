import unittest

from mcp_toolkit import MCPServer
from mcp_toolkit.errors import ErrorCode
from mcp_toolkit.validation import validate


def make_server():
    server = MCPServer(name="test", version="1.0")
    server.add_tool(
        "echo",
        "Echo text",
        {
            "type": "object",
            "properties": {"text": {"type": "string", "minLength": 1}},
            "required": ["text"],
            "additionalProperties": False,
        },
        lambda args: {"echo": args["text"]},
    )
    server.add_tool(
        "boom", "Always fails", {"type": "object", "properties": {}},
        lambda args: (_ for _ in ()).throw(RuntimeError("kaboom")),
    )
    server.add_resource("test://hello", "Hello", "greeting", lambda: "hello world")
    server.add_prompt(
        "greet", "Greet someone",
        lambda args: [{"role": "user", "content": {"type": "text",
                        "text": f"Say hello to {args['name']}"}}],
        arguments=[{"name": "name", "required": True}],
    )
    return server


def req(method, params=None, id=1):
    return {"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}


def initialized_server():
    server = make_server()
    server.handle_message(req("initialize", {"protocolVersion": "2024-11-05",
                                             "capabilities": {}, "clientInfo": {"name": "t"}}))
    return server


class HandshakeTests(unittest.TestCase):
    def test_initialize_returns_capabilities_and_server_info(self):
        response = make_server().handle_message(req("initialize"))
        result = response["result"]
        self.assertEqual(result["serverInfo"], {"name": "test", "version": "1.0"})
        self.assertIn("tools", result["capabilities"])
        self.assertIn("resources", result["capabilities"])
        self.assertIn("prompts", result["capabilities"])

    def test_tools_before_initialize_rejected(self):
        response = make_server().handle_message(req("tools/list"))
        self.assertEqual(response["error"]["code"], ErrorCode.NOT_INITIALIZED)

    def test_ping_works_before_initialize(self):
        self.assertEqual(make_server().handle_message(req("ping"))["result"], {})

    def test_notification_gets_no_response(self):
        server = initialized_server()
        self.assertIsNone(server.handle_message(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_unknown_method(self):
        response = initialized_server().handle_message(req("nope/nope"))
        self.assertEqual(response["error"]["code"], ErrorCode.METHOD_NOT_FOUND)

    def test_bad_jsonrpc_version(self):
        response = make_server().handle_message(
            {"jsonrpc": "1.0", "id": 9, "method": "ping"})
        self.assertEqual(response["error"]["code"], ErrorCode.INVALID_REQUEST)
        self.assertEqual(response["id"], 9)

    def test_non_object_request(self):
        response = make_server().handle_message("hello")
        self.assertEqual(response["error"]["code"], ErrorCode.INVALID_REQUEST)

    def test_batch_requests(self):
        server = initialized_server()
        responses = server.handle_message([req("ping", id=1), req("tools/list", id=2)])
        self.assertEqual([r["id"] for r in responses], [1, 2])

    def test_empty_batch_is_invalid(self):
        response = make_server().handle_message([])
        self.assertEqual(response["error"]["code"], ErrorCode.INVALID_REQUEST)


class ToolTests(unittest.TestCase):
    def test_tools_list_shape(self):
        tools = initialized_server().handle_message(req("tools/list"))["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, {"echo", "boom"})
        echo = next(t for t in tools if t["name"] == "echo")
        self.assertEqual(echo["inputSchema"]["required"], ["text"])

    def test_tool_call_success(self):
        response = initialized_server().handle_message(
            req("tools/call", {"name": "echo", "arguments": {"text": "hi"}}))
        self.assertFalse(response["result"]["isError"])
        self.assertIn('"echo": "hi"', response["result"]["content"][0]["text"])

    def test_unknown_tool_is_invalid_params(self):
        response = initialized_server().handle_message(
            req("tools/call", {"name": "ghost", "arguments": {}}))
        self.assertEqual(response["error"]["code"], ErrorCode.INVALID_PARAMS)

    def test_missing_required_argument_reports_validation_errors(self):
        response = initialized_server().handle_message(
            req("tools/call", {"name": "echo", "arguments": {}}))
        self.assertEqual(response["error"]["code"], ErrorCode.INVALID_PARAMS)
        self.assertTrue(response["error"]["data"]["validationErrors"])

    def test_additional_property_rejected(self):
        response = initialized_server().handle_message(
            req("tools/call", {"name": "echo", "arguments": {"text": "hi", "x": 1}}))
        self.assertEqual(response["error"]["code"], ErrorCode.INVALID_PARAMS)

    def test_wrong_argument_type_rejected(self):
        response = initialized_server().handle_message(
            req("tools/call", {"name": "echo", "arguments": {"text": 42}}))
        self.assertEqual(response["error"]["code"], ErrorCode.INVALID_PARAMS)

    def test_tool_exception_is_iserror_result_not_protocol_error(self):
        response = initialized_server().handle_message(
            req("tools/call", {"name": "boom", "arguments": {}}))
        self.assertNotIn("error", response)
        self.assertTrue(response["result"]["isError"])
        self.assertIn("kaboom", response["result"]["content"][0]["text"])

    def test_duplicate_tool_registration_rejected(self):
        server = make_server()
        with self.assertRaises(ValueError):
            server.add_tool("echo", "again", {}, lambda a: None)


class ResourcePromptTests(unittest.TestCase):
    def test_resources_list_and_read(self):
        server = initialized_server()
        resources = server.handle_message(req("resources/list"))["result"]["resources"]
        self.assertEqual(resources[0]["uri"], "test://hello")
        contents = server.handle_message(
            req("resources/read", {"uri": "test://hello"}))["result"]["contents"]
        self.assertEqual(contents[0]["text"], "hello world")

    def test_unknown_resource_error_code(self):
        response = initialized_server().handle_message(
            req("resources/read", {"uri": "test://missing"}))
        self.assertEqual(response["error"]["code"], ErrorCode.RESOURCE_NOT_FOUND)

    def test_prompts_list_and_get(self):
        server = initialized_server()
        prompts = server.handle_message(req("prompts/list"))["result"]["prompts"]
        self.assertEqual(prompts[0]["name"], "greet")
        result = server.handle_message(
            req("prompts/get", {"name": "greet", "arguments": {"name": "Ada"}}))["result"]
        self.assertIn("Ada", result["messages"][0]["content"]["text"])

    def test_prompt_missing_required_argument(self):
        response = initialized_server().handle_message(
            req("prompts/get", {"name": "greet", "arguments": {}}))
        self.assertEqual(response["error"]["code"], ErrorCode.INVALID_PARAMS)
        self.assertEqual(response["error"]["data"]["missing"], ["name"])


class ValidationTests(unittest.TestCase):
    def test_nested_object_and_array(self):
        schema = {"type": "object", "properties": {
            "items": {"type": "array", "minItems": 1,
                      "items": {"type": "integer", "minimum": 0}}}}
        self.assertEqual(validate(schema, {"items": [1, 2]}), [])
        self.assertTrue(validate(schema, {"items": []}))
        self.assertTrue(validate(schema, {"items": [-1]}))
        self.assertTrue(validate(schema, {"items": ["x"]}))

    def test_bool_is_not_integer(self):
        self.assertTrue(validate({"type": "integer"}, True))
        self.assertEqual(validate({"type": "boolean"}, True), [])

    def test_enum_and_pattern(self):
        self.assertEqual(validate({"enum": ["a", "b"]}, "a"), [])
        self.assertTrue(validate({"enum": ["a"]}, "z"))
        self.assertTrue(validate({"type": "string", "pattern": "^x+$"}, "xy"))

    def test_additional_properties_schema_types_map_values(self):
        schema = {"type": "object",
                  "additionalProperties": {"type": "integer", "minimum": 0}}
        self.assertEqual(validate(schema, {"a": 1, "b": 2}), [])
        errors = validate(schema, {"a": 1, "b": "x", "c": -1})
        self.assertEqual(len(errors), 2)
        self.assertTrue(any(e.startswith("$.b") for e in errors))
        self.assertTrue(any(e.startswith("$.c") for e in errors))

    def test_additional_properties_schema_skips_named_properties(self):
        schema = {"type": "object",
                  "properties": {"name": {"type": "string"}},
                  "additionalProperties": {"type": "integer"}}
        # "name" is checked against its own schema only, not the map schema.
        self.assertEqual(validate(schema, {"name": "Ada", "score": 3}), [])
        self.assertTrue(validate(schema, {"name": "Ada", "score": "3"}))


if __name__ == "__main__":
    unittest.main()
