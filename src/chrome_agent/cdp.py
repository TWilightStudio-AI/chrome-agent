"""Generic Chrome DevTools Protocol client: one browser-level socket, flattened target sessions,
tab lifecycle, iframe-aware evaluation, real mouse/keyboard input and screenshots.

Nothing in here focuses, raises or activates a window: there is no Page.bringToFront on purpose.
"""
import base64
import http.client
import json
import time
import urllib.error
import urllib.request

from .config import LOOPBACK, ChromeAgentError
from .wsclient import WebSocket, WebSocketTimeout

MAX_EVAL_RESULT = 200_000  # characters of JSON returned to an agent


def http_json(port, path, timeout=3.0):
    """GET http://127.0.0.1:<port><path> and decode JSON (loopback only, never a proxy)."""
    if not path.startswith("/json"):
        raise ChromeAgentError("only /json endpoints are used", "bad_args")
    url = "http://%s:%d%s" % (LOOPBACK, int(port), path)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(url, timeout=timeout) as resp:
            return json.loads(resp.read(8 * 1024 * 1024).decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        raise ChromeAgentError("no DevTools endpoint on 127.0.0.1:%d (%s)" % (int(port), exc),
                               "not_running") from None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect away from the loopback DevTools endpoint."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.URLError("redirect refused")


class Browser(object):
    """A browser-level CDP connection. Use as a context manager."""

    def __init__(self, ws_url, timeout=30.0, socket_factory=WebSocket):
        self.ws_url = ws_url
        self.ws = socket_factory(ws_url, timeout=timeout)
        self.default_timeout = timeout
        self._id = 0
        self.events = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass

    def send(self, method, params=None, session_id=None, timeout=None, check=True):
        self._id += 1
        msg_id = self._id
        msg = {"id": msg_id, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        self.ws.send(json.dumps(msg))
        deadline = time.monotonic() + (timeout or self.default_timeout)
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ChromeAgentError("%s got no answer in time" % method, "timeout")
                self.ws.settimeout(left)
                try:
                    reply = json.loads(self.ws.recv())
                except WebSocketTimeout:
                    raise ChromeAgentError("%s got no answer in time" % method, "timeout") from None
                if reply.get("id") == msg_id:
                    if "error" in reply:
                        if check:
                            raise ChromeAgentError("%s failed: %s" % (method, reply["error"].get("message")),
                                                   "cdp_error")
                        return {}
                    return reply.get("result", {})
                if "method" in reply:
                    self.events.append(reply)
                    del self.events[:-500]
        finally:
            try:
                self.ws.settimeout(self.default_timeout)
            except Exception:
                pass

    def wait_event(self, method, session_id=None, timeout=10.0):
        deadline = time.monotonic() + timeout
        while True:
            for i, ev in enumerate(self.events):
                if ev.get("method") == method and (session_id is None or ev.get("sessionId") == session_id):
                    return self.events.pop(i)
            left = deadline - time.monotonic()
            if left <= 0:
                raise ChromeAgentError("no %s event in time" % method, "timeout")
            self.ws.settimeout(left)
            try:
                msg = json.loads(self.ws.recv())
            except WebSocketTimeout:
                continue
            finally:
                self.ws.settimeout(self.default_timeout)
            if "method" in msg:
                self.events.append(msg)
                del self.events[:-500]

    # -- browser-wide helpers -----------------------------------------------------------
    def browser_pid(self):
        info = self.send("SystemInfo.getProcessInfo", timeout=10)
        pids = [p.get("id") for p in info.get("processInfo", []) if p.get("type") == "browser"]
        return int(pids[0]) if pids else None

    def targets(self, kind="page"):
        infos = self.send("Target.getTargets").get("targetInfos", [])
        return [t for t in infos if kind is None or t.get("type") == kind]

    def create_target(self, url, window=None, background=True):
        params = {"url": url, "newWindow": True, "background": bool(background)}
        if window:
            params.update(window)
        try:
            return self.send("Target.createTarget", params)["targetId"]
        except ChromeAgentError:
            # older Chrome does not know left/top/width/height/windowState
            return self.send("Target.createTarget", {"url": url, "newWindow": True,
                                                     "background": bool(background)})["targetId"]

    def close_target(self, target_id):
        try:
            return bool(self.send("Target.closeTarget", {"targetId": target_id}).get("success", True))
        except ChromeAgentError:
            return False

    def window_for_target(self, target_id):
        return self.send("Browser.getWindowForTarget", {"targetId": target_id})

    def set_window_bounds(self, window_id, bounds):
        if any(k in bounds for k in ("left", "top", "width", "height")):
            self.send("Browser.setWindowBounds", {"windowId": window_id, "bounds": {"windowState": "normal"}},
                      check=False)
        self.send("Browser.setWindowBounds", {"windowId": window_id, "bounds": bounds})
        return self.send("Browser.getWindowBounds", {"windowId": window_id}).get("bounds", {})

    def attach(self, target_id, emulate_focus=True):
        sid = self.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]
        page = Page(self, target_id, sid)
        if emulate_focus:
            # keep the page believing it has focus so it renders while the window is off-screen
            page.send("Emulation.setFocusEmulationEnabled", {"enabled": True}, check=False)
        return page


def _js_string(value):
    return json.dumps(value)


class Page(object):
    def __init__(self, browser, target_id, session_id):
        self.browser = browser
        self.target_id = target_id
        self.sid = session_id

    def send(self, method, params=None, timeout=None, check=True):
        return self.browser.send(method, params, self.sid, timeout, check)

    def detach(self):
        try:
            self.browser.send("Target.detachFromTarget", {"sessionId": self.sid}, check=False, timeout=5)
        except ChromeAgentError:
            pass  # the browser or tab is already gone; nothing to release

    # -- frames --------------------------------------------------------------------------
    def frames(self):
        tree = self.send("Page.getFrameTree").get("frameTree", {})
        out = []

        def walk(node, depth):
            f = node.get("frame", {})
            out.append({"id": f.get("id"), "name": f.get("name", ""), "url": f.get("url", ""), "depth": depth})
            for child in node.get("childFrames", []) or []:
                walk(child, depth + 1)
        if tree:
            walk(tree, 0)
        return out

    def _context_for(self, frame):
        """Return (session_id, context_id, temporary) for a frame given by name or URL substring.
        Same-process frames get an isolated world; out-of-process iframes are attached as targets
        (temporary=True: the caller detaches that session afterwards)."""
        if not frame:
            return self.sid, None, False
        for f in self.frames()[1:]:
            if frame == f["name"] or frame in f["url"]:
                ctx = self.send("Page.createIsolatedWorld", {"frameId": f["id"], "worldName": "chrome-agent",
                                                              "grantUniveralAccess": False})
                return self.sid, ctx["executionContextId"], False
        for t in self.browser.targets("iframe"):
            if frame in t.get("url", ""):
                sid = self.browser.send("Target.attachToTarget", {"targetId": t["targetId"], "flatten": True})
                return sid["sessionId"], None, True
        raise ChromeAgentError("no iframe matches %r" % frame, "not_found")

    # -- evaluation ----------------------------------------------------------------------
    def evaluate(self, expression, frame=None, await_promise=True, timeout=30.0):
        sid, ctx, temporary = self._context_for(frame)
        params = {"expression": expression, "returnByValue": True, "awaitPromise": bool(await_promise),
                  "userGesture": True}
        if ctx:
            params["contextId"] = ctx
        try:
            result = self.browser.send("Runtime.evaluate", params, sid, timeout)
        finally:
            if temporary:
                self.browser.send("Target.detachFromTarget", {"sessionId": sid}, check=False)
        if "exceptionDetails" in result:
            d = result["exceptionDetails"]
            text = (d.get("exception") or {}).get("description") or d.get("text") or "exception"
            raise ChromeAgentError("JavaScript error: %s" % text[:500], "js_error")
        value = result.get("result", {}).get("value")
        encoded = json.dumps(value, ensure_ascii=False, default=str)
        if len(encoded) > MAX_EVAL_RESULT:
            raise ChromeAgentError("result is larger than %d characters; return less data" % MAX_EVAL_RESULT,
                                   "too_large")
        return value

    def info(self):
        return self.evaluate("({title: document.title, url: location.href, readyState: document.readyState,"
                             " visibilityState: document.visibilityState})")

    def navigate(self, url, timeout=30.0):
        result = self.send("Page.navigate", {"url": url}, timeout=timeout)
        if result.get("errorText"):
            raise ChromeAgentError("navigation failed: %s" % result["errorText"], "navigation_failed")
        self.wait_ready(timeout)
        return result

    def wait_ready(self, timeout=30.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.evaluate("document.readyState !== 'loading'", timeout=5):
                    return True
            except ChromeAgentError:
                pass
            time.sleep(0.2)
        raise ChromeAgentError("page did not finish loading in time", "timeout")

    def wait_for(self, selector, timeout=15.0, frame=None):
        deadline = time.monotonic() + timeout
        expr = "!!document.querySelector(%s)" % _js_string(selector)
        while time.monotonic() < deadline:
            if self.evaluate(expr, frame=frame, timeout=5):
                return True
            time.sleep(0.25)
        raise ChromeAgentError("selector %r did not appear in time" % selector, "timeout")

    # -- input ---------------------------------------------------------------------------
    def element_center(self, selector, frame=None):
        expr = ("(() => { const el = document.querySelector(%s); if (!el) return null;"
                " el.scrollIntoView({block: 'center', inline: 'center'});"
                " const r = el.getBoundingClientRect(); if (!r.width || !r.height) return null;"
                " return [r.x + r.width / 2, r.y + r.height / 2]; })()" % _js_string(selector))
        return self.evaluate(expr, frame=frame)

    def click(self, selector, frame=None):
        if frame:
            # coordinates inside a frame are frame-relative; use a DOM click there
            ok = self.evaluate("(() => { const el = document.querySelector(%s); if (!el) return false;"
                               " el.scrollIntoView({block: 'center'}); el.click(); return true; })()"
                               % _js_string(selector), frame=frame)
            if not ok:
                raise ChromeAgentError("element %r not found in frame" % selector, "not_found")
            return {"method": "dom", "selector": selector}
        xy = self.element_center(selector)
        if not xy:
            raise ChromeAgentError("element %r not found or not visible" % selector, "not_found")
        self.click_xy(xy[0], xy[1])
        return {"method": "mouse", "selector": selector, "x": round(xy[0], 1), "y": round(xy[1], 1)}

    def click_xy(self, x, y):
        self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        for kind in ("mousePressed", "mouseReleased"):
            self.send("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "button": "left",
                                                   "clickCount": 1})

    def type_text(self, text, selector=None, frame=None, submit=False, clear=False):
        if selector:
            focused = self.evaluate("(() => { const el = document.querySelector(%s); if (!el) return false;"
                                    " if ((el.type || '').toLowerCase() === 'password'"
                                    " || el.autocomplete === 'one-time-code') return 'secret';"
                                    " el.scrollIntoView({block: 'center'}); el.focus();"
                                    " if (%s && 'value' in el) { el.value = ''; }"
                                    " return document.activeElement === el; })()"
                                    % (_js_string(selector), "true" if clear else "false"), frame=frame)
            if focused == "secret":
                raise ChromeAgentError("refusing to type into a password / one-time-code field; hand over "
                                       "to the human", "secret_field")
            if not focused:
                raise ChromeAgentError("element %r not found or not focusable" % selector, "not_found")
        else:
            active = self.evaluate("(() => { const el = document.activeElement;"
                                   " return !!el && ((el.type || '').toLowerCase() === 'password'"
                                   " || el.autocomplete === 'one-time-code'); })()", frame=frame)
            if active:
                raise ChromeAgentError("the focused field is a password / one-time-code field; hand over "
                                       "to the human", "secret_field")
        self.send("Input.insertText", {"text": text})
        if submit:
            self.key("Enter", "Enter", 13, text="\r")
        return {"typed": len(text), "selector": selector, "submitted": bool(submit)}

    def key(self, key, code=None, vk=0, text=None):
        down = {"type": "keyDown", "key": key, "code": code or key, "windowsVirtualKeyCode": vk}
        if text:
            down["text"] = text
        self.send("Input.dispatchKeyEvent", down)
        self.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "code": code or key,
                                             "windowsVirtualKeyCode": vk})

    # -- screenshots ---------------------------------------------------------------------
    def screenshot(self, fmt="png", full_page=False, quality=None):
        params = {"format": fmt}
        if fmt == "jpeg" and quality:
            params["quality"] = int(quality)
        if full_page:
            metrics = self.send("Page.getLayoutMetrics")
            size = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
            if size:
                params["clip"] = {"x": 0, "y": 0, "width": min(size.get("width", 0), 16384),
                                  "height": min(size.get("height", 0), 16384), "scale": 1}
                params["captureBeyondViewport"] = True
        data = self.send("Page.captureScreenshot", params, timeout=60)["data"]
        return base64.b64decode(data)
