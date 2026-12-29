"""ChromeAgent: launch arguments, ownership/identity boundary, tab ownership, url and path checks."""
import json
import os
import socket
import sys
import tempfile
import time
import unittest
from unittest import mock

from fakes import FakeCDPSocket

from chrome_agent import agent as agent_mod
from chrome_agent.agent import ChromeAgent, check_url, loopback_only, write_json
from chrome_agent.cdp import Browser
from chrome_agent.config import ChromeAgentError, Settings

WS = "ws://127.0.0.1:%d/devtools/browser/abc"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Fixture(object):
    def __init__(self, port=None, owned=None, state=True, pid=4321):
        self.port = port or free_port()
        self.home = tempfile.mkdtemp()
        self.settings = Settings(port=self.port, home=self.home, chrome_path=sys.executable)
        self.sockets = []

        def factory(url, timeout=30.0):
            b = Browser(url, timeout=0.5, socket_factory=lambda u, timeout=0: self._sock(u))
            return b
        self.agent = ChromeAgent(self.settings, browser_factory=factory)
        if state:
            write_json(self.settings.state_file, {"pid": pid, "port": self.port, "ws_url": WS % self.port,
                                                  "identity": {}})
        if owned is not None:
            write_json(self.settings.tabs_file, owned)

    def _sock(self, url):
        s = FakeCDPSocket(url)
        self.sockets.append(s)
        return s

    def http(self, ws_url=None):
        ws_url = ws_url or WS % self.port
        return mock.patch.object(agent_mod, "http_json", lambda port, path, timeout=3.0: (
            {"webSocketDebuggerUrl": ws_url, "Browser": "Chrome/1"} if path == "/json/version" else
            [{"type": "page", "id": "A"}]))

    def all_methods(self):
        return [m for s in self.sockets for m in s.methods()]


class ArgsTests(unittest.TestCase):
    def test_offscreen_args(self):
        f = Fixture(state=False)
        args = f.agent.build_args("chrome")
        self.assertIn("--remote-debugging-port=%d" % f.port, args)
        self.assertIn("--user-data-dir=%s" % f.settings.user_data_dir, args)
        for flag in ("--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
                     "--disable-background-timer-throttling", "--no-first-run"):
            self.assertIn(flag, args)
        if sys.platform == "win32":
            self.assertIn("--window-position=-7200,0", args)
        self.assertEqual(args[-1], "about:blank")
        self.assertFalse(any("0.0.0.0" in a for a in args))

    def test_headless_args_pin_loopback(self):
        f = Fixture(state=False)
        f.settings.mode = "headless"
        args = f.agent.build_args("chrome")
        self.assertIn("--headless=new", args)
        self.assertIn("--remote-debugging-address=127.0.0.1", args)
        self.assertFalse(any(a.startswith("--window-position") for a in args))

    def test_profile_arg(self):
        f = Fixture(state=False)
        self.assertIn("--profile-directory=Profile 4", f.agent.build_args("chrome", profile="Profile 4"))


class UrlTests(unittest.TestCase):
    def test_allowed(self):
        for u in ("https://example.com/a?b=1", "http://127.0.0.1:8000/", "about:blank"):
            self.assertEqual(check_url(u), u)

    def test_refused(self):
        for u in ("javascript:alert(1)", "file:///etc/passwd", "chrome://settings", "data:text/html,x",
                  "", None, "https://x\n.example.com", "view-source:https://example.com"):
            with self.assertRaises(ChromeAgentError):
                check_url(u)


class OwnershipTests(unittest.TestCase):
    def test_foreign_browser_on_port_is_refused(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(64)
        try:
            f = Fixture(port=srv.getsockname()[1], state=False)
            for call in (f.agent.connect, f.agent.stop, f.agent.start):
                with self.assertRaises(ChromeAgentError) as cm:
                    call()
                self.assertIn(cm.exception.code, ("not_ours", "port_in_use"))
            self.assertTrue(f.agent.status()["port_in_use_by_other"])
        finally:
            srv.close()

    def test_websocket_mismatch_is_refused(self):
        f = Fixture()
        with f.http(ws_url="ws://127.0.0.1:1/devtools/browser/other"):
            with self.assertRaises(ChromeAgentError) as cm:
                f.agent.connect()
        self.assertEqual(cm.exception.code, "not_ours")
        self.assertEqual(f.sockets, [])  # never even opened a CDP socket

    def test_pid_mismatch_is_refused(self):
        f = Fixture(pid=999)
        with f.http():
            with self.assertRaises(ChromeAgentError) as cm:
                f.agent.connect()
        self.assertEqual(cm.exception.code, "not_ours")

    def test_status_not_running(self):
        f = Fixture(state=False)
        st = f.agent.status()
        self.assertFalse(st["running"])
        self.assertEqual(st["host"], "127.0.0.1")

    def test_stop_without_state_is_noop(self):
        f = Fixture(state=False)
        self.assertEqual(f.agent.stop()["reason"], "not_running")


class TabTests(unittest.TestCase):
    A = "AAAA1111BBBB2222CCCC3333DDDD4444"
    B = "EEEE5555FFFF6666AAAA7777BBBB8888"

    def test_tabs_marks_owned(self):
        f = Fixture(owned={self.A: {"opened": time.time()}})
        with f.http():
            tabs = f.agent.tabs()
        self.assertEqual({t["id"]: t["owned"] for t in tabs}, {self.A: True, self.B: False})

    def test_close_refuses_untracked_tab(self):
        f = Fixture(owned={})
        with f.http():
            with self.assertRaises(ChromeAgentError) as cm:
                f.agent.close(self.B)
            self.assertEqual(cm.exception.code, "not_owned")
            self.assertNotIn("Target.closeTarget", f.all_methods())
            self.assertTrue(f.agent.close(self.B, force=True)["closed"])

    def test_target_prefix_resolution(self):
        f = Fixture(owned={self.A: {"opened": 1}})
        with f.http():
            self.assertEqual(f.agent.info(target="aaaa11")["id"], self.A)
            with self.assertRaises(ChromeAgentError):
                f.agent.info(target="zz;rm")
            with self.assertRaises(ChromeAgentError):
                f.agent.info(target="999999")

    def test_default_target_is_newest_owned(self):
        f = Fixture(owned={self.A: {"opened": 1}, self.B: {"opened": 2}})
        with f.http():
            self.assertEqual(f.agent.info()["id"], self.B)

    def test_cleanup_only_touches_owned(self):
        f = Fixture(owned={self.B: {"opened": time.time()}, "GONE": {"opened": 1}})
        with f.http():
            res = f.agent.cleanup(max_age_minutes=60)
        self.assertEqual([c["id"] for c in res["closed"]], [self.B])  # about:blank -> stale
        self.assertEqual(res["forgotten"], ["GONE"])
        closes = [m for s in f.sockets for m in s.sent if m["method"] == "Target.closeTarget"]
        self.assertEqual([m["params"]["targetId"] for m in closes], [self.B])

    def test_cleanup_never_closes_the_last_tab(self):
        f = Fixture(owned={self.B: {"opened": 1}})
        one = {"targetInfos": [{"targetId": self.B, "type": "page", "url": "about:blank", "title": ""}]}
        orig = f._sock

        def sock(url):
            s = orig(url)
            s.handlers["Target.getTargets"] = one
            return s
        f._sock = sock
        with f.http():
            res = f.agent.cleanup(max_age_minutes=0)
        self.assertEqual(res["closed"], [])
        self.assertEqual(res["kept"], [self.B])
        self.assertNotIn("Target.closeTarget", f.all_methods())

    def test_cleanup_dry_run(self):
        f = Fixture(owned={self.B: {"opened": time.time()}})
        with f.http():
            res = f.agent.cleanup(dry_run=True)
        self.assertTrue(res["dry_run"])
        self.assertNotIn("Target.closeTarget", f.all_methods())

    def test_eval_can_be_disabled(self):
        f = Fixture()
        f.settings.allow_eval = False
        with self.assertRaises(ChromeAgentError) as cm:
            f.agent.eval("1")
        self.assertEqual(cm.exception.code, "disabled")

    def test_shot_path_rules(self):
        f = Fixture(owned={self.A: {"opened": 1}})
        with self.assertRaises(ChromeAgentError):
            f.agent.shot(path=os.path.join(f.home, "x.exe"))
        existing = os.path.join(f.home, "e.png")
        open(existing, "wb").close()
        with self.assertRaises(ChromeAgentError) as cm:
            f.agent.shot(path=existing)
        self.assertEqual(cm.exception.code, "exists")
        with f.http():
            res = f.agent.shot(path=os.path.join(f.home, "sub", "ok.png"))
        self.assertTrue(os.path.getsize(res["path"]) > 8)

    def test_open_refuses_bad_url_before_connecting(self):
        f = Fixture()
        with self.assertRaises(ChromeAgentError):
            f.agent.open("javascript:alert(1)")
        self.assertEqual(f.sockets, [])


class MiscTests(unittest.TestCase):
    def test_loopback_only(self):
        self.assertTrue(loopback_only(["127.0.0.1:9222", "[::1]:9222"]))
        self.assertFalse(loopback_only(["0.0.0.0:9222"]))
        self.assertFalse(loopback_only(["[::]:9222"]))

    def test_doctor_shape(self):
        f = Fixture(state=False)
        d = f.agent.doctor()
        names = [c["check"] for c in d["checks"]]
        self.assertIn("host is loopback", names)
        self.assertIn("settings", d)
        json.dumps(d)


if __name__ == "__main__":
    unittest.main()


class ReviewFixTests(unittest.TestCase):
    """Regression tests for the independent review (round 1)."""

    def test_everyday_chrome_profile_is_refused(self):
        from chrome_agent.config import everyday_profile_roots
        for root in everyday_profile_roots():
            with self.assertRaises(ChromeAgentError) as cm:
                Settings(user_data_dir=root / "Default")
            self.assertEqual(cm.exception.code, "unsafe_config")

    def test_bad_config_shapes(self):
        for kw in ({"window_size": 5}, {"offscreen_point": ["a", 1]}, {"profiles": ["x"]}):
            with self.assertRaises(ChromeAgentError) as cm:
                Settings(home=tempfile.mkdtemp(), **kw)
            self.assertEqual(cm.exception.code, "bad_config")

    def test_profile_alias_used_by_open(self):
        f = Fixture(owned={})
        f.settings.profiles = {"work": {"directory": "Profile 1"}}
        seen = {}
        f.agent._open_in_profile = lambda browser, url, profile: seen.setdefault("p", profile) and \
            "AAAA1111BBBB2222CCCC3333DDDD4444"
        with f.http():
            f.agent.open("https://example.com", profile="work")
        self.assertEqual(seen["p"], "Profile 1")

    def test_open_with_startup_profile_uses_cdp(self):
        f = Fixture(owned={})
        called = []
        f.agent._open_in_profile = lambda *a: called.append(a)
        with f.http():
            f.agent.open("https://example.com", profile="Default")
        self.assertEqual(called, [])
        self.assertIn("Target.createTarget", f.all_methods())

    def test_loopback_only_unknown_is_not_a_pass(self):
        self.assertIsNone(loopback_only([]))

    def test_mcp_screenshot_path_confined(self):
        f = Fixture(owned={self.__class__.A: {"opened": 1}})
        for bad in ("../x.png", "sub/x.png", os.path.join(f.home, "x.png")):
            with self.assertRaises(ChromeAgentError):
                f.agent.shot(path=bad, confine=True)
        with f.http():
            res = f.agent.shot(path="ok.png", confine=True)
        self.assertEqual(os.path.dirname(res["path"]), os.path.join(f.home, "shots"))
        self.assertTrue(f.agent.last_shot.startswith(b"\x89PNG"))

    A = "AAAA1111BBBB2222CCCC3333DDDD4444"
