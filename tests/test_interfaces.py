"""JSON CLI contract and MCP stdio contract (in-process and as a real subprocess)."""
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from fakes import FakeAgent

from chrome_agent import cli, mcp_server
from chrome_agent.config import ChromeAgentError

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")


def run_cli(argv, agent=None):
    agent = agent or FakeAgent()
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv, agent_factory=lambda s: _bind(agent, s))
    lines = [l for l in out.getvalue().splitlines() if l.strip()]
    return code, lines, agent


def _bind(agent, settings):
    agent.s = settings
    return agent


class CliContractTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        os.environ["CHROME_AGENT_HOME"] = self.home

    def tearDown(self):
        os.environ.pop("CHROME_AGENT_HOME", None)

    def test_every_command_prints_exactly_one_json_object(self):
        cases = [["status"], ["start"], ["stop"], ["open", "https://example.com"], ["tabs"], ["info"],
                 ["frames"], ["eval", "1+1"], ["click", "#b"], ["type", "hi", "--selector", "#q", "--submit"],
                 ["shot", "--path", "x.png"], ["close", "AAAA"], ["show"], ["hide", "--target", "AAAA"], ["cleanup", "--dry-run"], ["doctor"],
                 ["navigate", "https://example.com"]]
        for argv in cases:
            code, lines, agent = run_cli(["--port", "19222"] + argv)
            self.assertEqual(code, 0, argv)
            self.assertEqual(len(lines), 1, argv)
            obj = json.loads(lines[0])
            self.assertEqual(obj["ok"], True)
            self.assertEqual(obj["command"], argv[0])
            self.assertIn("result", obj)

    def test_options_reach_the_agent(self):
        code, lines, agent = run_cli(["type", "hello", "--selector", "#q", "--target", "AB12", "--frame",
                                      "inner", "--submit", "--clear"])
        name, args, kwargs = agent.calls[0]
        self.assertEqual(name, "type")
        self.assertEqual(kwargs, {"selector": "#q", "target": "AB12", "frame": "inner", "submit": True,
                                  "clear": True})
        code, lines, agent = run_cli(["--profile", "Profile 2", "open", "https://example.com"])
        self.assertEqual(agent.calls[0][2]["profile"], "Profile 2")
        self.assertEqual(agent.s.profile, "Profile 2")

    def test_default_port_and_loopback(self):
        code, lines, agent = run_cli(["status"])
        self.assertEqual(agent.s.port, 9222)
        self.assertEqual(agent.s.host, "127.0.0.1")

    def test_bad_arguments_are_json(self):
        for argv in (["nope"], [], ["--port", "abc", "status"], ["eval"]):
            code, lines, _ = run_cli(argv)
            self.assertEqual(code, 2, argv)
            obj = json.loads(lines[-1])
            self.assertFalse(obj["ok"])
            self.assertEqual(obj["error"]["code"], "bad_args")

    def test_invalid_port_value_is_bad_args(self):
        code, lines, _ = run_cli(["--port", "80", "status"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(lines[0])["error"]["code"], "bad_args")

    def test_operation_error_exit_1(self):
        code, lines, _ = run_cli(["status"], FakeAgent(fail=ChromeAgentError("gone", "not_running")))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(lines[0])["error"], {"code": "not_running", "message": "gone"})

    def test_unexpected_exception_still_json(self):
        code, lines, _ = run_cli(["status"], FakeAgent(fail=ValueError("x")))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(lines[0])["error"]["code"], "unexpected")


class McpInProcessTests(unittest.TestCase):
    def setUp(self):
        self.agent = FakeAgent()
        self.server = mcp_server.Server(lambda: self.agent)

    def call(self, method, params=None, mid=1):
        msg = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        return self.server.handle(msg)

    def test_initialize(self):
        r = self.call("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                     "clientInfo": {"name": "t", "version": "1"}})["result"]
        self.assertEqual(r["protocolVersion"], "2025-03-26")
        self.assertEqual(r["serverInfo"]["name"], "chrome-agent")
        self.assertIn("tools", r["capabilities"])
        r = self.call("initialize", {"protocolVersion": "1999-01-01"})["result"]
        self.assertEqual(r["protocolVersion"], mcp_server.SUPPORTED_PROTOCOLS[0])

    def test_notifications_get_no_reply(self):
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_tools_list_schemas(self):
        tools = self.call("tools/list")["result"]["tools"]
        names = {t["name"] for t in tools}
        for n in ("chrome_start", "chrome_stop", "chrome_open", "chrome_tabs", "chrome_eval", "chrome_click",
                  "chrome_type", "chrome_screenshot", "chrome_close", "chrome_cleanup", "chrome_status",
                  "chrome_doctor", "chrome_show", "chrome_hide"):
            self.assertIn(n, names)
        for t in tools:
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertFalse(t["inputSchema"]["additionalProperties"])
            self.assertTrue(t["description"])

    def test_tools_call_success(self):
        r = self.call("tools/call", {"name": "chrome_eval", "arguments": {"expression": "1+1", "frame": "x"}})
        res = r["result"]
        self.assertFalse(res["isError"])
        self.assertEqual(json.loads(res["content"][0]["text"]), {"called": "eval"})
        self.assertEqual(self.agent.calls[-1][2]["frame"], "x")

    def test_tools_call_validation(self):
        r = self.call("tools/call", {"name": "chrome_eval", "arguments": {}})["result"]
        self.assertTrue(r["isError"])
        self.assertEqual(r["structuredContent"]["error"]["code"], "bad_args")
        r = self.call("tools/call", {"name": "chrome_open", "arguments": {"url": "x", "evil": 1}})["result"]
        self.assertTrue(r["isError"])
        r = self.call("tools/call", {"name": "chrome_open", "arguments": "notadict"})["result"]
        self.assertTrue(r["isError"])
        self.assertEqual(self.call("tools/call", {"name": "rm_rf"})["error"]["code"], -32602)

    def test_cleanup_zero_age_is_respected(self):
        self.call("tools/call", {"name": "chrome_cleanup", "arguments": {"max_age_minutes": 0}})
        self.assertEqual(self.agent.calls[-1][2]["max_age_minutes"], 0.0)

    def test_tool_error_is_reported_not_raised(self):
        self.agent.fail = ChromeAgentError("refused", "not_ours")
        r = self.call("tools/call", {"name": "chrome_status", "arguments": {}})["result"]
        self.assertTrue(r["isError"])
        self.assertEqual(r["structuredContent"]["error"]["code"], "not_ours")

    def test_protocol_errors(self):
        self.assertEqual(self.call("does/not/exist")["error"]["code"], -32601)
        self.assertEqual(self.server.handle({"id": 1, "method": "ping"})["error"]["code"], -32600)
        self.assertEqual(self.call("ping")["result"], {})
        out = io.StringIO()
        self.server.serve(io.StringIO("not json\n\n" + json.dumps(
            [{"jsonrpc": "2.0", "id": 7, "method": "ping"}, {"jsonrpc": "2.0", "method": "n"}]) + "\n"), out)
        lines = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1], [{"jsonrpc": "2.0", "id": 7, "result": {}}])


class McpSubprocessTests(unittest.TestCase):
    """The real entry point over real stdio pipes."""

    def test_stdio_roundtrip(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        env = dict(os.environ, CHROME_AGENT_HOME=tempfile.mkdtemp(), PYTHONPATH=SRC)
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "chrome_status", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "chrome_open", "arguments": {"url": "javascript:alert(1)"}}},
        ]
        kwargs = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
        p = subprocess.run([sys.executable, "-m", "chrome_agent.mcp_server", "--port", str(port)],
                           input="".join(json.dumps(m) + "\n" for m in msgs), capture_output=True, text=True,
                           encoding="utf-8", env=env, timeout=60, **kwargs)
        replies = [json.loads(l) for l in p.stdout.splitlines() if l.strip()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4], p.stderr)
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertGreaterEqual(len(replies[1]["result"]["tools"]), 12)
        status = replies[2]["result"]["structuredContent"]
        self.assertFalse(status["running"])
        self.assertEqual(status["port"], port)
        self.assertTrue(replies[3]["result"]["isError"])
        self.assertEqual(replies[3]["result"]["structuredContent"]["error"]["code"], "bad_args")

    def test_cli_subprocess_json(self):
        env = dict(os.environ, CHROME_AGENT_HOME=tempfile.mkdtemp(), PYTHONPATH=SRC)
        kwargs = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
        p = subprocess.run([sys.executable, "-m", "chrome_agent", "--port", "19555", "status"],
                           capture_output=True, text=True, encoding="utf-8", env=env, timeout=60, **kwargs)
        obj = json.loads(p.stdout)
        self.assertTrue(obj["ok"])
        self.assertEqual(obj["result"]["port"], 19555)


if __name__ == "__main__":
    unittest.main()


class McpReviewFixTests(unittest.TestCase):
    def setUp(self):
        self.agent = FakeAgent()
        self.server = mcp_server.Server(lambda: self.agent)

    def call(self, name, args):
        return self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": name, "arguments": args}})

    def test_argument_types_checked(self):
        for name, args in (("chrome_type", {"text": 5}), ("chrome_type", {"text": "x", "submit": "false"}),
                           ("chrome_cleanup", {"max_age_minutes": True}), ("chrome_open", {"url": ["x"]})):
            r = self.call(name, args)["result"]
            self.assertTrue(r["isError"], (name, args))
            self.assertEqual(r["structuredContent"]["error"]["code"], "bad_args")

    def test_params_must_be_object(self):
        r = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": []})
        self.assertEqual(r["error"]["code"], -32602)

    def test_unexpected_error_has_structured_content(self):
        self.agent.fail = ValueError("x")
        r = self.call("chrome_status", {})["result"]
        self.assertEqual(r["structuredContent"]["error"]["code"], "unexpected")

    def test_screenshot_is_confined(self):
        self.call("chrome_screenshot", {"path": "a.png"})
        self.assertTrue(self.agent.calls[-1][2]["confine"])

    def test_surrogate_does_not_kill_server(self):
        out = io.StringIO()
        class Strict(io.StringIO):
            def write(self, s):
                s.encode("utf-8")
                return super().write(s)
        out = Strict()
        mcp_server.Server._write(out, {"x": "\ud800"})
        self.assertIn("\\ud800", out.getvalue())
