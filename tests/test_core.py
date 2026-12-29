"""config, the stdlib websocket client and the CDP client (mock CDP)."""
import base64
import hashlib
import json
import os
import socket
import struct
import tempfile
import threading
import unittest

from fakes import PNG, FakeCDPSocket

from chrome_agent import config
from chrome_agent.cdp import Browser, http_json
from chrome_agent.config import ChromeAgentError, Settings, resolve
from chrome_agent.wsclient import WebSocket, check_loopback_url


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        s = Settings(home=tempfile.mkdtemp())
        self.assertEqual(s.port, 9222)
        self.assertEqual(s.host, "127.0.0.1")
        self.assertEqual(s.offscreen_point, (-7200, 0))
        self.assertEqual(s.profile, "Default")

    def test_port_validation(self):
        for bad in ("abc", 80, 70000, None):
            with self.assertRaises(ChromeAgentError) as cm:
                Settings(port=bad)
            self.assertEqual(cm.exception.code, "bad_args")
        self.assertEqual(Settings(port="19222").port, 19222)

    def test_profile_validation_blocks_traversal_and_injection(self):
        for bad in ("../x", "..", "a/b", "a\\b", "x;rm", "", "--flag", "a\"b"):
            with self.assertRaises(ChromeAgentError):
                Settings(profile=bad)
        self.assertEqual(Settings(profile="Profile 2").profile, "Profile 2")

    def test_remote_host_refused(self):
        with self.assertRaises(ChromeAgentError) as cm:
            config.validate_host("0.0.0.0")
        self.assertEqual(cm.exception.code, "unsafe_host")
        path = os.path.join(tempfile.mkdtemp(), "c.json")
        with open(path, "w") as f:
            json.dump({"host": "192.0.2.10"}, f)
        with self.assertRaises(ChromeAgentError):
            resolve(path)

    def test_extra_args_cannot_override_safety_switches(self):
        for bad in ("--remote-debugging-address=0.0.0.0", "--remote-debugging-port=1", "--user-data-dir=x",
                    "--remote-allow-origins=*", "notaflag"):
            with self.assertRaises(ChromeAgentError):
                Settings(extra_args=[bad])
        self.assertEqual(Settings(extra_args=["--lang=en"]).extra_args, ["--lang=en"])

    def test_profile_alias_and_precedence(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "c.json")
        with open(path, "w") as f:
            json.dump({"port": 19300, "profiles": {"work": {"directory": "Profile 3"}, "main": "Default"},
                       "default_profile": "work", "home": d}, f)
        s = resolve(path)
        self.assertEqual((s.port, s.profile), (19300, "Profile 3"))
        s = resolve(path, port=19301, profile="main")
        self.assertEqual((s.port, s.profile), (19301, "Default"))

    def test_bad_json_config(self):
        path = os.path.join(tempfile.mkdtemp(), "c.json")
        with open(path, "w") as f:
            f.write("{nope")
        with self.assertRaises(ChromeAgentError) as cm:
            resolve(path)
        self.assertEqual(cm.exception.code, "bad_config")

    def test_anti_throttle_flags(self):
        self.assertEqual(set(config.ANTI_THROTTLE_FLAGS), {
            "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling"})


# --------------------------------------------------------------------------- websocket
def _ws_server(handler):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def run():
        conn, _ = srv.accept()
        data = b""
        while b"\r\n\r\n" not in data:
            data += conn.recv(4096)
        key = [l.split(":", 1)[1].strip() for l in data.decode().split("\r\n") if l.lower().startswith("sec-websocket-key")][0]
        assert b"origin:" not in data.lower()
        acc = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      "Sec-WebSocket-Accept: %s\r\n\r\n" % acc).encode())
        handler(conn)
        conn.close()
        srv.close()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return srv.getsockname()[1], t


def _read_frame(conn):
    def exact(n):
        b = b""
        while len(b) < n:
            b += conn.recv(n - len(b))
        return b
    b1, b2 = exact(2)
    n = b2 & 0x7F
    if n == 126:
        n = struct.unpack("!H", exact(2))[0]
    elif n == 127:
        n = struct.unpack("!Q", exact(8))[0]
    assert b2 & 0x80, "client frames must be masked"
    mask = exact(4)
    data = bytes(c ^ mask[i % 4] for i, c in enumerate(exact(n)))
    return b1 & 0x0F, data


def _frame(opcode, payload, fin=True):
    n = len(payload)
    head = bytes([(0x80 if fin else 0) | opcode])
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack("!H", n)
    else:
        head += bytes([127]) + struct.pack("!Q", n)
    return head + payload


class WebSocketTests(unittest.TestCase):
    def test_echo_ping_fragments_and_large(self):
        def handler(conn):
            op, data = _read_frame(conn)
            conn.sendall(_frame(0x9, b"hb"))                      # ping first
            conn.sendall(_frame(0x1, data[:3], fin=False) + _frame(0x0, data[3:]))  # fragmented echo
            op2, pong = _read_frame(conn)
            assert op2 == 0xA and pong == b"hb"
            op, big = _read_frame(conn)
            conn.sendall(_frame(0x1, big))
            _read_frame(conn)  # close
        port, t = _ws_server(handler)
        ws = WebSocket("ws://127.0.0.1:%d/devtools/browser/x" % port, timeout=5)
        ws.send('{"hello": "世界"}')
        self.assertEqual(ws.recv(), '{"hello": "世界"}')
        big = "y" * 70000
        ws.send(big)
        self.assertEqual(ws.recv(), big)
        ws.close()
        t.join(5)

    def test_non_loopback_refused(self):
        for url in ("ws://192.0.2.1:9222/x", "wss://127.0.0.1:9222/x", "ws://example.com/x"):
            with self.assertRaises(ChromeAgentError) as cm:
                check_loopback_url(url)
            self.assertEqual(cm.exception.code, "unsafe_host")

    def test_http_json_only_json_paths(self):
        with self.assertRaises(ChromeAgentError):
            http_json(9, "/etc/passwd")
        with self.assertRaises(ChromeAgentError) as cm:
            http_json(1, "/json/version", timeout=0.5)
        self.assertEqual(cm.exception.code, "not_running")


# --------------------------------------------------------------------------- CDP (mock)
def make_browser(**kw):
    holder = {}

    def factory(url, timeout=30.0):
        holder["ws"] = FakeCDPSocket(url, timeout, **kw)
        return holder["ws"]
    b = Browser("ws://127.0.0.1:9/devtools/browser/x", timeout=0.5, socket_factory=factory)
    return b, holder["ws"]


class CDPTests(unittest.TestCase):
    def test_send_buffers_events_and_returns_result(self):
        b, ws = make_browser(events_before=[{"method": "Target.targetCreated", "params": {}}])
        self.assertEqual(b.browser_pid(), 4321)
        self.assertEqual(b.events[0]["method"], "Target.targetCreated")
        ev = b.wait_event("Target.targetCreated", timeout=0.2)
        self.assertEqual(ev["method"], "Target.targetCreated")

    def test_error_and_timeout(self):
        b, ws = make_browser(handlers={"X.fail": {"__error__": "nope"}, "X.silent": "silent"})
        with self.assertRaises(ChromeAgentError) as cm:
            b.send("X.fail")
        self.assertEqual(cm.exception.code, "cdp_error")
        self.assertEqual(b.send("X.fail", check=False), {})
        with self.assertRaises(ChromeAgentError) as cm:
            b.send("X.silent", timeout=0.2)
        self.assertEqual(cm.exception.code, "timeout")

    def test_targets_filter(self):
        b, _ = make_browser()
        self.assertEqual(len(b.targets()), 2)
        self.assertEqual(len(b.targets("iframe")), 1)

    def test_create_target_falls_back_without_window_params(self):
        calls = []

        def create(params, msg):
            calls.append(params)
            if "left" in params:
                return {"__error__": "Invalid parameters"}
            return {"targetId": "T2"}
        b, _ = make_browser(handlers={"Target.createTarget": create})
        self.assertEqual(b.create_target("about:blank", window={"left": -7200, "top": 0}), "T2")
        self.assertTrue(calls[0]["background"] and calls[0]["newWindow"])
        self.assertNotIn("left", calls[1])

    def test_page_evaluate_variants(self):
        b, ws = make_browser()
        p = b.attach("AAAA1111BBBB2222CCCC3333DDDD4444")
        self.assertIn("Emulation.setFocusEmulationEnabled", ws.methods())
        self.assertEqual(p.evaluate("1+1"), 42)
        with self.assertRaises(ChromeAgentError) as cm:
            p.evaluate("throw")
        self.assertEqual(cm.exception.code, "js_error")
        with self.assertRaises(ChromeAgentError) as cm:
            p.evaluate("big")
        self.assertEqual(cm.exception.code, "too_large")

    def test_frames_and_iframe_context(self):
        b, ws = make_browser()
        p = b.attach("AAAA1111BBBB2222CCCC3333DDDD4444")
        frames = p.frames()
        self.assertEqual([f["name"] for f in frames], ["", "inner"])
        p.evaluate("1", frame="inner")
        ev = [m for m in ws.sent if m["method"] == "Runtime.evaluate"][-1]
        self.assertEqual(ev["params"]["contextId"], 77)
        p.evaluate("1", frame="frame.example.com")  # out-of-process iframe target
        attach = [m for m in ws.sent if m["method"] == "Target.attachToTarget"][-1]
        self.assertEqual(attach["params"]["targetId"], "FRAME000000000000000000000000000")
        detach = [m for m in ws.sent if m["method"] == "Target.detachFromTarget"]
        self.assertEqual(detach[-1]["params"]["sessionId"], "S1")  # temporary iframe session released
        with self.assertRaises(ChromeAgentError) as cm:
            p.evaluate("1", frame="missing")
        self.assertEqual(cm.exception.code, "not_found")

    def test_click_dispatches_real_mouse_events(self):
        b, ws = make_browser()
        p = b.attach("AAAA1111BBBB2222CCCC3333DDDD4444")
        res = p.click("#go")
        self.assertEqual(res["method"], "mouse")
        mouse = [m["params"]["type"] for m in ws.sent if m["method"] == "Input.dispatchMouseEvent"]
        self.assertEqual(mouse, ["mouseMoved", "mousePressed", "mouseReleased"])
        # selector is passed as a JSON string literal, never spliced raw into the script
        ev = [m for m in ws.sent if m["method"] == "Runtime.evaluate"][-1]["params"]["expression"]
        self.assertIn('querySelector("#go")', ev)

    def test_selector_injection_is_quoted(self):
        b, ws = make_browser()
        p = b.attach("AAAA1111BBBB2222CCCC3333DDDD4444")
        evil = '"); alert(1); ("'
        p.type_text("hi", selector=evil)
        ev = [m for m in ws.sent if m["method"] == "Runtime.evaluate"][-1]["params"]["expression"]
        self.assertIn(json.dumps(evil), ev)

    def test_type_and_submit(self):
        b, ws = make_browser()
        p = b.attach("AAAA1111BBBB2222CCCC3333DDDD4444")
        r = p.type_text("héllo", selector="#q", submit=True)
        self.assertEqual(r["typed"], 5)
        self.assertIn("Input.insertText", ws.methods())
        keys = [m["params"]["type"] for m in ws.sent if m["method"] == "Input.dispatchKeyEvent"]
        self.assertEqual(keys, ["keyDown", "keyUp"])

    def test_screenshot(self):
        b, ws = make_browser()
        p = b.attach("AAAA1111BBBB2222CCCC3333DDDD4444")
        self.assertEqual(p.screenshot(), PNG)
        p.screenshot(full_page=True)
        shot = [m for m in ws.sent if m["method"] == "Page.captureScreenshot"][-1]["params"]
        self.assertTrue(shot["captureBeyondViewport"])
        self.assertEqual(shot["clip"]["height"], 3000)

    def test_no_focus_stealing_calls(self):
        b, ws = make_browser()
        p = b.attach("AAAA1111BBBB2222CCCC3333DDDD4444")
        p.click("#go")
        p.type_text("x")
        p.screenshot()
        self.assertNotIn("Page.bringToFront", ws.methods())
        self.assertNotIn("Target.activateTarget", ws.methods())


if __name__ == "__main__":
    unittest.main()


class ReviewFixCoreTests(unittest.TestCase):
    def test_refuses_password_fields(self):
        def ev(params, msg):
            if "querySelector" in params["expression"]:
                return {"result": {"type": "string", "value": "secret"}}
            return {"result": {"type": "boolean", "value": True}}
        b, ws = make_browser(handlers={"Runtime.evaluate": ev})
        p = b.attach("AAAA1111BBBB2222CCCC3333DDDD4444")
        with self.assertRaises(ChromeAgentError) as cm:
            p.type_text("hunter2", selector="#pw")
        self.assertEqual(cm.exception.code, "secret_field")
        with self.assertRaises(ChromeAgentError):
            p.type_text("123456")  # focused element reported as a secret field
        self.assertNotIn("Input.insertText", ws.methods())

    def test_close_target_error_is_false(self):
        b, _ = make_browser(handlers={"Target.closeTarget": {"__error__": "No target with given id"}})
        self.assertFalse(b.close_target("X"))

    def test_malformed_frame_rejected(self):
        def handler(conn):
            _read_frame(conn)
            conn.sendall(bytes([0x80 | 0x40 | 0x1, 1]) + b"x")  # RSV1 set
            try:
                conn.recv(10)
            except OSError:
                pass
        port, t = _ws_server(handler)
        ws = WebSocket("ws://127.0.0.1:%d/x" % port, timeout=5)
        ws.send("hi")
        with self.assertRaises(ChromeAgentError) as cm:
            ws.recv()
        self.assertEqual(cm.exception.code, "protocol")
        ws.close()
        t.join(5)
