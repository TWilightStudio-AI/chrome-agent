"""Test doubles: a scripted CDP websocket and a fake agent."""
import base64
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from chrome_agent.wsclient import WebSocketTimeout  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class FakeCDPSocket(object):
    """Answers CDP calls from a handler table; can inject events before replies."""

    def __init__(self, url=None, timeout=None, handlers=None, events_before=None):
        self.url = url
        self.sent = []
        self.queue = []
        self.closed = False
        self.handlers = dict(DEFAULT_HANDLERS)
        self.handlers.update(handlers or {})
        self.events_before = list(events_before or [])

    def settimeout(self, t):
        pass

    def send(self, text):
        msg = json.loads(text)
        self.sent.append(msg)
        for ev in self.events_before:
            self.queue.append(json.dumps(ev))
        self.events_before = []
        handler = self.handlers.get(msg["method"])
        if handler == "silent":
            return
        if handler is None:
            self.queue.append(json.dumps({"id": msg["id"], "error": {"message": "unknown " + msg["method"]}}))
            return
        result = handler(msg.get("params", {}), msg) if callable(handler) else handler
        if isinstance(result, dict) and "__error__" in result:
            self.queue.append(json.dumps({"id": msg["id"], "error": {"message": result["__error__"]}}))
        else:
            reply = {"id": msg["id"], "result": result}
            if msg.get("sessionId"):
                reply["sessionId"] = msg["sessionId"]
            self.queue.append(json.dumps(reply))

    def recv(self):
        if not self.queue:
            raise WebSocketTimeout()
        return self.queue.pop(0)

    def close(self):
        self.closed = True

    def methods(self):
        return [m["method"] for m in self.sent]


def _eval(params, msg):
    expr = params.get("expression", "")
    if expr == "throw":
        return {"result": {}, "exceptionDetails": {"text": "Uncaught", "exception": {"description": "Error: boom"}}}
    if expr == "big":
        return {"result": {"type": "string", "value": "x" * 300000}}
    if "/*chrome-agent-draft-check*/" in expr:
        return {"result": {"type": "object", "value": {"ok": True, "editor_found": False, "has_draft": False, "chars": 0}}}
    if "/*chrome-agent-verify-insert*/" in expr:
        return {"result": {"type": "object", "value": {"ok": True, "chars": 1}}}
    if "/*chrome-agent-verify-submit*/" in expr:
        return {"result": {"type": "object", "value": {"ok": True, "remaining_chars": 0}}}
    if "getBoundingClientRect" in expr:
        return {"result": {"type": "object", "value": [100.5, 50.25]}}
    if "const el = document.activeElement" in expr:
        return {"result": {"type": "boolean", "value": False}}  # focused field is not a password box
    if "document.activeElement" in expr:
        return {"result": {"type": "boolean", "value": True}}
    if expr == "location.href":
        return {"result": {"type": "string", "value": "https://example.com/"}}
    if expr.startswith("({title"):
        return {"result": {"type": "object", "value": {"title": "T", "url": "https://example.com/",
                                                       "readyState": "complete", "visibilityState": "visible"}}}
    if "readyState" in expr:
        return {"result": {"type": "boolean", "value": True}}
    return {"result": {"type": "number", "value": 42}}


DEFAULT_HANDLERS = {
    "SystemInfo.getProcessInfo": {"processInfo": [{"type": "browser", "id": 4321}, {"type": "renderer", "id": 9}]},
    "Target.getTargets": {"targetInfos": [
        {"targetId": "AAAA1111BBBB2222CCCC3333DDDD4444", "type": "page", "title": "one", "url": "https://example.com/"},
        {"targetId": "EEEE5555FFFF6666AAAA7777BBBB8888", "type": "page", "title": "two", "url": "about:blank"},
        {"targetId": "FRAME000000000000000000000000000", "type": "iframe", "title": "", "url": "https://frame.example.com/x"},
    ]},
    "Target.attachToTarget": {"sessionId": "S1"},
    "Target.detachFromTarget": {},
    "Target.createTarget": {"targetId": "NEW00000000000000000000000000000"},
    "Target.closeTarget": {"success": True},
    "Emulation.setFocusEmulationEnabled": {},
    "Runtime.evaluate": _eval,
    "Input.dispatchMouseEvent": {},
    "Input.insertText": {},
    "Input.dispatchKeyEvent": {},
    "Page.navigate": {"frameId": "F1"},
    "Page.captureScreenshot": {"data": base64.b64encode(PNG).decode("ascii")},
    "Page.getLayoutMetrics": {"cssContentSize": {"width": 800, "height": 3000}},
    "Page.getFrameTree": {"frameTree": {"frame": {"id": "F1", "url": "https://example.com/", "name": ""},
                                        "childFrames": [{"frame": {"id": "F2", "url": "https://example.com/inner.html",
                                                                   "name": "inner"}}]}},
    "Page.createIsolatedWorld": {"executionContextId": 77},
    "Browser.getWindowForTarget": {"windowId": 5, "bounds": {"left": 0, "top": 0, "width": 800, "height": 600,
                                                             "windowState": "normal"}},
    "Browser.setWindowBounds": {},
    "Browser.getWindowBounds": {"bounds": {"left": -7200, "top": 0, "width": 1280, "height": 800,
                                           "windowState": "normal"}},
    "Browser.close": {},
}


class FakeAgent(object):
    """Records calls; returns canned results. Used by CLI and MCP contract tests."""

    def __init__(self, settings=None, fail=None):
        self.s = settings
        self.calls = []
        self.fail = fail

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def method(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if self.fail:
                raise self.fail
            if name == "tabs":
                return [{"id": "AAAA", "title": "t", "url": "https://example.com/", "owned": True}]
            if name == "shot":
                return {"id": "AAAA", "path": kwargs.get("path") or "shot.png", "bytes": 10, "format": "png"}
            return {"called": name}
        return method
