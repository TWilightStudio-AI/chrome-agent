"""chrome-agent MCP server: concurrent non-blocking JSON-RPC 2.0 over stdio, standard library only.

Implements the parts of the Model Context Protocol a tool server needs: ``initialize``,
``notifications/initialized``, ``ping``, ``tools/list`` and ``tools/call``. Supports both
newline-delimited JSON-RPC and ``Content-Length`` framing, concurrent ``tools/call`` execution
(so ``chrome_task_status``, ``chrome_status`` and ``ping`` stay non-blocking while a 145s
``chrome_dispatch`` / ``chrome_followup`` call is waiting), strict boolean/number validation,
and resilient handling of malformed JSON-RPC payloads (``null``, scalars, empty batch ``[]``,
and lone UTF-16 surrogates).

Run:  chrome-agent-mcp [--config PATH] [--port 9222] [--profile NAME]
"""
import argparse
import base64
import concurrent.futures
import json
import math
import sys
import threading
import traceback

from . import __version__
from .agent import ChromeAgent
from .config import ChromeAgentError, resolve
from .pool import DEFAULT_POOL_TTL, DEFAULT_TASK_TIMEOUT, DEFAULT_WAIT_SECONDS, validate_confined_out_name

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "chrome-agent", "version": __version__}
INSTRUCTIONS = ("Drives an isolated, off-screen Google Chrome on 127.0.0.1. Call chrome_start first. "
                "Long web tasks use chrome_dispatch / chrome_followup (145s sync wait, then graceful "
                "background handoff with task_id) and chrome_task_status. Draft Guard protects unsent "
                "composer text automatically. Never type passwords or one-time codes; if a page shows "
                "2-step verification, a CAPTCHA or an 'are you a robot' check, stop and hand over to "
                "the human: with their agreement call chrome_show, wait for them to finish, then call chrome_hide.")
MAX_CONTENT_LENGTH = 64 * 1024 * 1024
MAX_JSON_DEPTH = 64


def _check_json_depth(root, max_depth=MAX_JSON_DEPTH):
    """Iterative nesting check so deeply nested payloads fail cleanly without RecursionError."""
    stack = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        if depth > max_depth:
            raise ValueError("JSON nesting depth exceeds %d" % max_depth)
        if isinstance(cur, list):
            for item in cur:
                if isinstance(item, (list, dict)):
                    stack.append((item, depth + 1))
        elif isinstance(cur, dict):
            for val in cur.values():
                if isinstance(val, (list, dict)):
                    stack.append((val, depth + 1))
    return root


def _safe_json_loads(text):
    obj = json.loads(text)
    return _check_json_depth(obj)


def _obj(props, required=()):
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


_S = {"type": "string"}
_B = {"type": "boolean"}
_N = {"type": "number"}
_TARGET = {"type": "string", "description": "tab id or unique id prefix (default: newest tab chrome-agent opened)"}
_FRAME = {"type": "string", "description": "iframe name or url substring"}

_TURN_COMMON_PROPS = {
    "prompt": dict(_S, description="prompt text to insert and submit"),
    "profile": dict(_S, description="Chrome profile directory or alias"),
    "input_selector": dict(_S, description="optional CSS selector for composer input (auto-detected if omitted)"),
    "submit_selector": dict(_S, description="optional CSS selector for submit button (auto-detected or Enter)"),
    "response_selector": dict(_S, description="optional CSS selector for response containers"),
    "stop_selector": dict(_S, description="optional CSS selector visible while response is still streaming"),
    "settle_seconds": dict(_N, description="seconds response text must stabilize (default 0.4)"),
    "timeout": dict(_N, description="total convergence timeout in seconds (default 420, max 7200)"),
    "wait_seconds": dict(_N, description="sync wait window before background handoff (default 145, max 165)"),
    "background": dict(_B, description="if true, hand off to background immediately and return task_id"),
    "out_path": dict(_S, description="plain file name (.md/.txt/.json) saved in the chrome-agent outputs folder"),
    "summary_head": dict(_B, description="if true, prepend a structured outline and verified Lxx-Lyy line-number section index"),
    "force_overwrite_draft": dict(_B, description="strict boolean: clear and overwrite an unsent draft if true"),
}

TOOLS = [
    {"name": "chrome_status", "description": "Is the agent Chrome running? Returns pid, port, tab count.",
     "inputSchema": _obj({})},
    {"name": "chrome_start", "description": "Launch the isolated agent Chrome off-screen (no focus change).",
     "inputSchema": _obj({"url": dict(_S, description="first page (http/https/about:blank)")})},
    {"name": "chrome_stop", "description": "Close the agent Chrome (only the one chrome-agent started).",
     "inputSchema": _obj({"force": _B})},
    {"name": "chrome_open", "description": "Open a url in a new off-screen tab; returns the tab id.",
     "inputSchema": _obj({"url": _S, "profile": dict(_S, description="Chrome profile directory or alias")},
                         ["url"])},
    {"name": "chrome_navigate", "description": "Load a url in an existing tab.",
     "inputSchema": _obj({"url": _S, "target": _TARGET}, ["url"])},
    {"name": "chrome_tabs", "description": "List tabs; owned=true means chrome-agent opened it.",
     "inputSchema": _obj({})},
    {"name": "chrome_info", "description": "Title, url, readyState and visibilityState of a tab.",
     "inputSchema": _obj({"target": _TARGET})},
    {"name": "chrome_frames", "description": "List the frames (iframes) of a tab.",
     "inputSchema": _obj({"target": _TARGET})},
    {"name": "chrome_eval", "description": "Evaluate a JavaScript expression in a tab (or iframe) and "
     "return its JSON value. Awaits promises.",
     "inputSchema": _obj({"expression": _S, "target": _TARGET, "frame": _FRAME}, ["expression"])},
    {"name": "chrome_click", "description": "Real mouse click on the element matching a CSS selector. new_tabs lists pages the click "
     "opened (for example an OAuth popup); pass their id as target.",
     "inputSchema": _obj({"selector": _S, "target": _TARGET, "frame": _FRAME}, ["selector"])},
    {"name": "chrome_type", "description": "Type text, optionally focusing a CSS selector first. "
     "Guarded by Draft Guard when clear=true. Do not use for passwords or verification codes.",
     "inputSchema": _obj({"text": _S, "selector": _S, "target": _TARGET, "frame": _FRAME,
                          "submit": _B, "clear": _B, "force_overwrite_draft": _B}, ["text"])},
    {"name": "chrome_inspect_draft", "description": "Read-only Draft Guard check: inspect whether a tab's editable "
     "composer holds unsent text (returns has_draft and draft_chars without exposing plaintext).",
     "inputSchema": _obj({"target": _TARGET, "selector": _S, "frame": _FRAME})},
    {"name": "chrome_screenshot", "description": "Screenshot a tab; returns the image and the saved path.",
     "inputSchema": _obj({"path": dict(_S, description="plain file name (.png/.jpg), saved in the "
                                               "chrome-agent shots folder"),
                          "target": _TARGET, "full_page": _B, "overwrite": _B})},
    {"name": "chrome_show", "description": "Move the window of a tab onto the screen so the user can sign in or "
     "pass a verification themselves. Call only when the user asked or agreed; call chrome_hide afterwards.",
     "inputSchema": _obj({"target": _TARGET})},
    {"name": "chrome_hide", "description": "Park the window of a tab (default: all windows) off-screen again.",
     "inputSchema": _obj({"target": _TARGET})},
    {"name": "chrome_close", "description": "Close a tab chrome-agent opened (Draft Guard refuses if an unsent draft is present).",
     "inputSchema": _obj({"target": _TARGET, "force": _B, "force_clear_draft": _B}, ["target"])},
    {"name": "chrome_cleanup", "description": "Close stale tabs chrome-agent opened (skips busy tabs, foreign tabs and tabs with unsent drafts).",
     "inputSchema": _obj({"max_age_minutes": _N, "dry_run": _B, "force_clear_draft": _B})},
    {"name": "chrome_prepare_pool", "description": "Pre-warm off-screen standby tabs in the pool so subsequent "
     "chrome_dispatch calls start with zero navigation cold-start.",
     "inputSchema": _obj({"url": dict(_S, description="URL to pre-warm (default about:blank)"),
                          "count": dict(_N, description="standby tab count (1..10, default 1)"),
                          "profile": dict(_S, description="Chrome profile directory or alias"),
                          "ttl_seconds": dict(_N, description="slot TTL in seconds (default 1800)")})},
    {"name": "chrome_pool_status", "description": "Read-only inspection of pre-warmed standby tabs and all "
     "preserved draft tabs (listed per profile without overwriting).",
     "inputSchema": _obj({"profile": dict(_S, description="optional profile filter")})},
    {"name": "chrome_clean_pool", "description": "Close idle or expired pre-warmed pool tabs while automatically "
     "skipping in-use tabs and preserving tabs with unsent drafts.",
     "inputSchema": _obj({"profile": dict(_S, description="optional profile filter"),
                          "expired_only": _B, "dry_run": _B, "force_clear_draft": _B})},
    {"name": "chrome_dispatch", "description": "Submit a prompt in a pre-warmed or newly opened tab with Draft Guard "
     "protection. Waits synchronously up to wait_seconds (default 145s); if still running, hands off cleanly to "
     "the background without disconnecting and returns status='running' + task_id.",
     "inputSchema": _obj(dict(_TURN_COMMON_PROPS,
                              url=dict(_S, description="URL to open or claim from the pool"),
                              chat_url=dict(_S, description="optional conversation URL to open or resume")),
                         ["prompt"])},
    {"name": "chrome_followup", "description": "Submit a multi-turn follow-up prompt on an existing conversation tab "
     "(target, conv_id, or chat_url — re-opening chat_url automatically if its tab was closed) with Draft Guard "
     "protection and 145s sync-to-background handoff.",
     "inputSchema": _obj(dict(_TURN_COMMON_PROPS, target=_TARGET,
                              conv_id=dict(_S, description="conversation tab id returned by chrome_dispatch"),
                              chat_url=dict(_S, description="conversation URL to resume (reuses open tab or re-opens if closed)")),
                         ["prompt"])},
    {"name": "chrome_task_status", "description": "Non-blocking status check for a running or completed task_id "
     "(or list_all=true). Detects dead workers, recycled PIDs and expired deadlines automatically.",
     "inputSchema": _obj({"task_id": dict(_S, description="task_id returned by chrome_dispatch / chrome_followup"),
                          "list_all": _B, "include_text": _B})},
    {"name": "chrome_doctor", "description": "Check Chrome, the state folder and the loopback boundary.",
     "inputSchema": _obj({})},
]
TOOL_SCHEMAS = {t["name"]: t["inputSchema"] for t in TOOLS}  # single source of truth
TOOL_NAMES = frozenset(TOOL_SCHEMAS)


_PY_TYPES = {"string": (str,), "boolean": (bool,), "number": (int, float)}


def _require(args, properties):
    unknown = set(args) - set(properties)
    if unknown:
        raise ChromeAgentError("unknown argument(s): %s" % ", ".join(sorted(unknown)), "bad_args")
    for key, value in args.items():
        if value is None:
            continue
        want = properties[key].get("type")
        ok = isinstance(value, _PY_TYPES.get(want, (object,)))
        if ok and want == "number" and (isinstance(value, bool) or not math.isfinite(float(value))):
            ok = False
        if ok and want == "string" and any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
            ok = False
        if not ok:
            raise ChromeAgentError("argument %r must be a %s" % (key, want), "bad_args")


def call_tool(agent, name, args):
    """Run one tool; returns (result_dict, extra_content_list)."""
    if not isinstance(args, dict):
        raise ChromeAgentError("arguments must be an object", "bad_args")
    schema = TOOL_SCHEMAS.get(name)
    if schema is None:
        raise ChromeAgentError("unknown tool %r" % name, "unknown_tool")
    _require(args, schema["properties"])
    for key in schema["required"]:
        if key not in args or args[key] is None:
            raise ChromeAgentError("missing required argument %r" % key, "bad_args")
    g = args.get
    if name == "chrome_status":
        return agent.status(), []
    if name == "chrome_start":
        return agent.start(url=g("url") or "about:blank"), []
    if name == "chrome_stop":
        return agent.stop(force=bool(g("force"))), []
    if name == "chrome_open":
        # aliases ("work") are resolved to profile directories inside ChromeAgent.open()
        return agent.open(g("url"), profile=g("profile")), []
    if name == "chrome_navigate":
        return agent.navigate(g("url"), target=g("target")), []
    if name == "chrome_tabs":
        return {"tabs": agent.tabs()}, []
    if name == "chrome_info":
        return agent.info(target=g("target")), []
    if name == "chrome_frames":
        return agent.frames(target=g("target")), []
    if name == "chrome_eval":
        return agent.eval(g("expression"), target=g("target"), frame=g("frame")), []
    if name == "chrome_click":
        return agent.click(g("selector"), target=g("target"), frame=g("frame")), []
    if name == "chrome_type":
        kw = {"selector": g("selector"), "target": g("target"), "frame": g("frame"),
              "submit": bool(g("submit")), "clear": bool(g("clear"))}
        if g("force_overwrite_draft") is not None:
            kw["force_overwrite_draft"] = bool(g("force_overwrite_draft"))
        return agent.type(g("text"), **kw), []
    if name == "chrome_inspect_draft":
        return agent.inspect_draft(target=g("target"), selector=g("selector"), frame=g("frame")), []
    if name == "chrome_screenshot":
        res = agent.shot(path=g("path"), target=g("target"), full_page=bool(g("full_page")),
                         overwrite=bool(g("overwrite")), confine=True)
        extra = []
        data = getattr(agent, "last_shot", None)
        if isinstance(data, bytes) and len(data) <= 5 * 1024 * 1024:
            extra.append({"type": "image", "data": base64.b64encode(data).decode("ascii"),
                          "mimeType": "image/png" if res.get("format", "png") == "png" else "image/jpeg"})
        return res, extra
    if name == "chrome_show":
        return agent.show(target=g("target")), []
    if name == "chrome_hide":
        return agent.hide(target=g("target")), []
    if name == "chrome_close":
        kw = {"force": bool(g("force"))}
        if g("force_clear_draft") is not None:
            kw["force_clear_draft"] = bool(g("force_clear_draft"))
        return agent.close(g("target"), **kw), []
    if name == "chrome_cleanup":
        age = g("max_age_minutes")
        kw = {"max_age_minutes": 60.0 if age is None else float(age), "dry_run": bool(g("dry_run"))}
        if g("force_clear_draft") is not None:
            kw["force_clear_draft"] = bool(g("force_clear_draft"))
        return agent.cleanup(**kw), []
    if name == "chrome_prepare_pool":
        cnt = g("count")
        ttl = g("ttl_seconds")
        return agent.prepare_pool(
            url=g("url") or "about:blank",
            count=1 if cnt is None else int(cnt),
            profile=g("profile"),
            ttl_seconds=DEFAULT_POOL_TTL if ttl is None else int(ttl),
        ), []
    if name == "chrome_pool_status":
        return agent.pool_status(profile=g("profile")), []
    if name == "chrome_clean_pool":
        return agent.clean_pool(
            profile=g("profile"),
            expired_only=bool(g("expired_only")),
            dry_run=bool(g("dry_run")),
            force_clear_draft=bool(g("force_clear_draft")),
        ), []
    if name == "chrome_dispatch":
        validate_confined_out_name(g("out_path"))
        ws = g("wait_seconds")
        to = g("timeout")
        st = g("settle_seconds")
        return agent.dispatch(
            g("prompt"),
            url=g("url"),
            chat_url=g("chat_url"),
            profile=g("profile"),
            input_selector=g("input_selector"),
            submit_selector=g("submit_selector"),
            response_selector=g("response_selector"),
            stop_selector=g("stop_selector"),
            settle_seconds=0.4 if st is None else float(st),
            timeout=DEFAULT_TASK_TIMEOUT if to is None else float(to),
            wait_seconds=DEFAULT_WAIT_SECONDS if ws is None else float(ws),
            background=bool(g("background")),
            out_path=g("out_path"),
            summary_head=bool(g("summary_head")),
            force_overwrite_draft=bool(g("force_overwrite_draft")),
            confine_out=True,
        ), []
    if name == "chrome_followup":
        validate_confined_out_name(g("out_path"))
        ws = g("wait_seconds")
        to = g("timeout")
        st = g("settle_seconds")
        return agent.followup(
            g("prompt"),
            target=g("target"),
            conv_id=g("conv_id"),
            chat_url=g("chat_url"),
            profile=g("profile"),
            input_selector=g("input_selector"),
            submit_selector=g("submit_selector"),
            response_selector=g("response_selector"),
            stop_selector=g("stop_selector"),
            settle_seconds=0.4 if st is None else float(st),
            timeout=DEFAULT_TASK_TIMEOUT if to is None else float(to),
            wait_seconds=DEFAULT_WAIT_SECONDS if ws is None else float(ws),
            background=bool(g("background")),
            out_path=g("out_path"),
            summary_head=bool(g("summary_head")),
            force_overwrite_draft=bool(g("force_overwrite_draft")),
            confine_out=True,
        ), []
    if name == "chrome_task_status":
        return agent.task_status(
            task_id=g("task_id"),
            list_all=bool(g("list_all")),
            include_text=bool(g("include_text")),
        ), []
    if name == "chrome_doctor":
        return agent.doctor(), []
    raise ChromeAgentError("unknown tool %r" % name, "unknown_tool")


def _valid_rpc_id(mid):
    return mid is None or (not isinstance(mid, bool) and isinstance(mid, (str, int, float)))


class Server(object):
    def __init__(self, agent_factory):
        self.agent_factory = agent_factory
        self._agent = None
        self._agent_lock = threading.Lock()
        self._write_lock = threading.Lock()

    @property
    def agent(self):
        if self._agent is None:
            with self._agent_lock:
                if self._agent is None:
                    self._agent = self.agent_factory()
        return self._agent

    def handle(self, msg):
        """Return a response dict, or None for notifications."""
        if not isinstance(msg, dict):
            return _error(None, -32600, "Invalid Request")
        has_id = "id" in msg
        mid = msg.get("id")
        if has_id and not _valid_rpc_id(mid):
            return _error(None, -32600, "Invalid Request: invalid id type")
        try:
            if msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str) or not msg.get("method"):
                return _error(mid if has_id else None, -32600, "Invalid Request")
            method, params = msg["method"], msg.get("params", {})
            if not has_id:
                return None  # notifications/initialized, notifications/cancelled, ...
            if params is None:
                params = {}
            if not isinstance(params, dict):
                return _error(mid, -32602, "params must be an object")
            if method == "initialize":
                wanted = params.get("protocolVersion")
                version = wanted if isinstance(wanted, str) and wanted in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
                return _result(mid, {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                                     "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS})
            if method == "ping":
                return _result(mid, {})
            if method == "tools/list":
                return _result(mid, {"tools": TOOLS})
            if method == "tools/call":
                name = params.get("name")
                if not isinstance(name, str) or not name or name not in TOOL_NAMES:
                    return _error(mid, -32602, "Unknown tool: %s" % (name if isinstance(name, str) else type(name).__name__))
                try:
                    args = params.get("arguments")
                    result, extra = call_tool(self.agent, name, {} if args is None else args)
                    text = json.dumps(result, ensure_ascii=False, default=str)
                    return _result(mid, {"content": [{"type": "text", "text": text}] + extra,
                                         "structuredContent": json.loads(text), "isError": False})
                except ChromeAgentError as exc:
                    err = {"code": exc.code, "message": str(exc)}
                    return _result(mid, {"content": [{"type": "text", "text": json.dumps({"error": err})}],
                                         "structuredContent": {"error": err}, "isError": True})
                except (Exception, RecursionError) as exc:
                    sys.stderr.write(traceback.format_exc())
                    err = {"code": "unexpected", "message": "%s: %s" % (type(exc).__name__, exc)}
                    return _result(mid, {"content": [{"type": "text", "text": json.dumps({"error": err})}],
                                         "structuredContent": {"error": err}, "isError": True})
            return _error(mid, -32601, "Method not found: %s" % method)
        except (Exception, RecursionError) as exc:
            sys.stderr.write(traceback.format_exc())
            if not has_id:
                return None
            return _error(mid, -32603, "Internal error: %s" % type(exc).__name__)

    def handle_message(self, msg):
        """Handle a single JSON-RPC message or batch array (rejecting null, scalars, and empty [])."""
        try:
            if isinstance(msg, list):
                if not msg:
                    return _error(None, -32600, "Invalid Request: empty batch")
                replies = [r for r in (self.handle(m) for m in msg) if r is not None]
                return replies if replies else None
            return self.handle(msg)
        except (Exception, RecursionError) as exc:
            sys.stderr.write(traceback.format_exc())
            return _error(None, -32603, "Internal error: %s" % type(exc).__name__)

    @staticmethod
    def _read_one(stdin):
        """Read one newline-delimited or Content-Length-framed message from text or binary stdin.
        Returns (eof, parsed_msg, framing, error_reply).
        """
        while True:
            raw_line = stdin.readline()
            if not raw_line:
                return True, None, "line", None
            is_bytes = isinstance(raw_line, (bytes, bytearray))
            stripped = raw_line.strip()
            if not stripped:
                continue
            low = stripped.lower()
            cl_prefix = b"content-length:" if is_bytes else "content-length:"
            if low.startswith(cl_prefix):
                raw_len = stripped.split(b":" if is_bytes else ":", 1)[1].strip()
                try:
                    length = int(raw_len)
                    if length < 0 or length > MAX_CONTENT_LENGTH:
                        raise ValueError("length out of range")
                except ValueError:
                    return False, None, "content-length", _error(None, -32700, "Invalid Content-Length")
                while True:
                    hdr = stdin.readline()
                    if not hdr or not hdr.strip():
                        break
                rem = length
                chunks = []
                while rem > 0:
                    piece = stdin.read(rem)
                    if not piece:
                        break
                    chunks.append(piece)
                    rem -= len(piece)
                body = (b"".join(chunks) if is_bytes else "".join(chunks))
                if len(body) < length:
                    return False, None, "content-length", _error(None, -32700, "Unexpected EOF in Content-Length body")
                try:
                    text = body.decode("utf-8") if is_bytes else body
                    return False, _safe_json_loads(text), "content-length", None
                except (UnicodeDecodeError, ValueError, RecursionError, OverflowError):
                    return False, None, "content-length", _error(None, -32700, "Parse error")
            try:
                text = stripped.decode("utf-8") if is_bytes else stripped
                return False, _safe_json_loads(text), "line", None
            except (UnicodeDecodeError, ValueError, RecursionError, OverflowError):
                return False, None, "line", _error(None, -32700, "Parse error")

    def serve(self, stdin=None, stdout=None):
        stdin = stdin or getattr(sys.stdin, "buffer", sys.stdin)
        stdout = stdout or sys.stdout

        def _emit(reply, framing):
            if reply is None:
                return
            with self._write_lock:
                self._write(stdout, reply, framing=framing)

        def _run_async(parsed_msg, framing):
            _emit(self.handle_message(parsed_msg), framing)

        with concurrent.futures.ThreadPoolExecutor(max_workers=16, thread_name_prefix="ca-mcp") as executor:
            while True:
                eof, msg, framing, err_reply = self._read_one(stdin)
                if err_reply is not None:
                    _emit(err_reply, framing)
                    continue
                if eof:
                    break
                def _is_blocking_turn(item):
                    return (isinstance(item, dict) and item.get("method") == "tools/call"
                            and isinstance(item.get("params"), dict)
                            and item["params"].get("name") in ("chrome_dispatch", "chrome_followup"))

                is_async_call = _is_blocking_turn(msg) or (isinstance(msg, list) and any(_is_blocking_turn(x) for x in msg))
                if is_async_call:
                    executor.submit(_run_async, msg, framing)
                else:
                    _emit(self.handle_message(msg), framing)

    @staticmethod
    def _write(stdout, obj, framing="line"):
        try:
            body_str = json.dumps(obj, ensure_ascii=False, default=str)
            if framing == "content-length":
                raw_bytes = body_str.encode("utf-8")
                framed = ("Content-Length: %d\r\n\r\n" % len(raw_bytes)) + body_str
                stdout.write(framed)
            else:
                stdout.write(body_str + "\n")
        except UnicodeEncodeError:  # e.g. a lone surrogate from a page string
            ascii_str = json.dumps(obj, ensure_ascii=True, default=str)
            if framing == "content-length":
                stdout.write(("Content-Length: %d\r\n\r\n" % len(ascii_str.encode("ascii"))) + ascii_str)
            else:
                stdout.write(ascii_str + "\n")
        stdout.flush()


def _result(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="chrome-agent-mcp", description="chrome-agent MCP server (stdio)")
    ap.add_argument("--config")
    ap.add_argument("--home")
    ap.add_argument("--port", type=int)
    ap.add_argument("--profile")
    ap.add_argument("--mode", choices=("offscreen", "headless"))
    a = ap.parse_args(argv)
    # keep stdout for protocol bytes only, in UTF-8 regardless of the console code page
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", newline="\n", errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    try:
        settings = resolve(a.config, port=a.port, profile=a.profile, mode=a.mode, home=a.home)
    except ChromeAgentError as exc:
        sys.stderr.write("chrome-agent-mcp: %s\n" % exc)
        return 2
    Server(lambda: ChromeAgent(settings)).serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
