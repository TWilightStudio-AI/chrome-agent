"""chrome-agent JSON command line.

Every command prints exactly one JSON object on stdout:
  success: {"ok": true, "command": "...", "result": {...}}
  failure: {"ok": false, "command": "...", "error": {"code": "...", "message": "..."}}
Exit codes: 0 ok, 1 operation failed, 2 bad arguments / configuration.
"""
import argparse
import json
from pathlib import Path
import sys

from . import __version__
from .agent import ChromeAgent
from .config import ChromeAgentError, resolve
from .pool import DEFAULT_POOL_TTL, DEFAULT_TASK_TIMEOUT, DEFAULT_WAIT_SECONDS

ARG_ERRORS = {"bad_args", "bad_config", "unsafe_config", "unsafe_host"}


def _common(suppress):
    """Global options, accepted before or after the command. The copy attached to sub-commands uses
    SUPPRESS defaults so it never overwrites a value given before the command name."""
    p = argparse.ArgumentParser(add_help=False)
    kw = {"default": argparse.SUPPRESS} if suppress else {"default": None}
    p.add_argument("--config", help="path to config.json (default: ~/.chrome-agent/config.json)", **kw)
    p.add_argument("--home", help="state/output folder (default ~/.chrome-agent or CHROME_AGENT_HOME)", **kw)
    p.add_argument("--port", type=int, help="CDP port on 127.0.0.1 (default 9222)", **kw)
    p.add_argument("--profile", help="Chrome profile directory or alias from the config", **kw)
    p.add_argument("--user-data-dir", help="isolated Chrome user-data-dir (default ~/.chrome-agent/user-data)",
                   **kw)
    p.add_argument("--mode", choices=("offscreen", "headless"), help="window mode (default offscreen)", **kw)
    return p


def _add_turn_options(p):
    p.add_argument("prompt", nargs="?", help="prompt text (or pass --prompt-file)")
    p.add_argument("--prompt-file", help="read UTF-8 prompt text from a file")
    p.add_argument("--out", help="output Markdown/text path")
    p.add_argument("--input-selector", help="CSS selector for composer input (auto-detected if omitted)")
    p.add_argument("--submit-selector", help="CSS selector for submit button (auto-detected or Enter)")
    p.add_argument("--response-selector", help="CSS selector for response blocks")
    p.add_argument("--stop-selector", help="CSS selector visible while response is still streaming")
    p.add_argument("--settle-seconds", type=float, default=0.4, help="seconds text must stay stable (default 0.4)")
    p.add_argument("--timeout", type=float, default=DEFAULT_TASK_TIMEOUT,
                   help="total convergence timeout in seconds (default 420)")
    p.add_argument("--wait-seconds", type=float, default=DEFAULT_WAIT_SECONDS,
                   help="sync wait before background handoff (default 145, max 165)")
    p.add_argument("--background", action="store_true", help="hand off to background worker immediately")
    p.add_argument("--summary-head", action="store_true",
                   help="prepend a structured outline and verified Lxx-Lyy line-number section index")
    p.add_argument("--force-overwrite-draft", action="store_true",
                   help="explicitly clear and overwrite an unsent draft")


def build_parser():
    common = _common(suppress=False)
    sub_common = _common(suppress=True)

    ap = argparse.ArgumentParser(prog="chrome-agent", description="Drive an isolated off-screen Chrome; "
                                 "every command prints one JSON object.", parents=[common])
    ap.add_argument("--version", action="version", version="chrome-agent " + __version__)
    sub = ap.add_subparsers(dest="command", metavar="command")
    sub.required = True

    def cmd(name, help_text):
        return sub.add_parser(name, help=help_text, parents=[sub_common])

    cmd("status", "is the agent browser running?")
    p = cmd("start", "launch the isolated Chrome off-screen (or headless)")
    p.add_argument("--url", default="about:blank")
    p = cmd("stop", "close the agent browser (only the one chrome-agent started)")
    p.add_argument("--force", action="store_true", help="terminate our own pid if a clean close fails")
    p = cmd("open", "open a url in a new off-screen tab")
    p.add_argument("url")
    p = cmd("navigate", "load a url in an existing tab")
    p.add_argument("url")
    p.add_argument("--target")
    cmd("tabs", "list tabs (owned = opened by chrome-agent)")
    p = cmd("info", "title / url / readyState / visibilityState of a tab")
    p.add_argument("--target")
    p = cmd("frames", "list frames (iframes) of a tab")
    p.add_argument("--target")
    p = cmd("eval", "evaluate a JavaScript expression, return its JSON value")
    p.add_argument("expression")
    p.add_argument("--target")
    p.add_argument("--frame", help="iframe name or url substring")
    p = cmd("click", "real mouse click on the element matching a CSS selector")
    p.add_argument("selector")
    p.add_argument("--target")
    p.add_argument("--frame")
    p = cmd("type", "type text (optionally into a selector)")
    p.add_argument("text")
    p.add_argument("--selector")
    p.add_argument("--target")
    p.add_argument("--frame")
    p.add_argument("--submit", action="store_true", help="press Enter afterwards")
    p.add_argument("--clear", action="store_true", help="empty the field first (guarded by Draft Guard)")
    p.add_argument("--force-overwrite-draft", action="store_true",
                   help="allow --clear to overwrite an existing unsent draft")
    p = cmd("inspect-draft", "check whether a tab composer holds an unsent draft (no plaintext returned)")
    p.add_argument("--target")
    p.add_argument("--selector")
    p.add_argument("--frame")
    p = cmd("shot", "save a screenshot (png/jpg)")
    p.add_argument("--path")
    p.add_argument("--target")
    p.add_argument("--full-page", action="store_true")
    p.add_argument("--overwrite", action="store_true")
    p = cmd("show", "move a window on-screen so a human can sign in (the only command that does)")
    p.add_argument("--target")
    p = cmd("hide", "park the window off-screen again (without --target: all windows)")
    p.add_argument("--target")
    p = cmd("close", "close a tab chrome-agent opened (guarded by Draft Guard)")
    p.add_argument("target")
    p.add_argument("--force", action="store_true", help="also close tabs chrome-agent did not open")
    p.add_argument("--force-clear-draft", action="store_true", help="close even if an unsent draft is detected")
    p = cmd("cleanup", "close stale tabs chrome-agent opened (skips busy and draft-holding tabs)")
    p.add_argument("--max-age", type=float, default=60.0, help="minutes (default 60)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force-clear-draft", action="store_true", help="also close stale tabs holding drafts")

    # v1.1 pre-warmed tab pool
    p = cmd("prepare-pool", "pre-warm off-screen standby tabs in the pool")
    p.add_argument("--url", default="about:blank", help="URL to pre-warm (default about:blank)")
    p.add_argument("--count", type=int, default=1, help="standby tab count for this profile (1..10)")
    p.add_argument("--ttl", type=int, default=DEFAULT_POOL_TTL, help="TTL in seconds (default 1800)")
    cmd("pool-status", "inspect pre-warmed standby tabs and preserved draft tabs")
    p = cmd("clean-pool", "close idle/expired pre-warmed tabs (skips in-use and draft-holding tabs)")
    p.add_argument("--expired-only", action="store_true", help="only reap expired or dead-worker slots")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force-clear-draft", action="store_true", help="close pool tabs even if they hold drafts")

    # v1.1 145s sync-to-background dispatch, followup & task-status
    p = cmd("dispatch", "submit a prompt in a new or pre-warmed tab (145s sync wait, then background handoff)")
    p.add_argument("--url", help="page URL to open or claim from the pre-warmed pool")
    p.add_argument("--chat-url", help="conversation URL to open or resume")
    _add_turn_options(p)
    p = cmd("followup", "submit a multi-turn follow-up prompt on an existing conversation tab or --chat-url")
    p.add_argument("--target", help="existing tab id or unique prefix")
    p.add_argument("--conv-id", help="alias for --target")
    p.add_argument("--chat-url", help="resume conversation by URL (reuses open tab or re-opens URL if closed)")
    _add_turn_options(p)
    p = cmd("task-status", "non-blocking status lookup for a background task_id (or --all)")
    p.add_argument("task_id", nargs="?")
    p.add_argument("--all", dest="list_all", action="store_true", help="list recent tasks")
    p.add_argument("--include-text", action="store_true", help="include converged response text in JSON")

    p = sub.add_parser("_task-worker", parents=[sub_common])
    p.add_argument("spec_path")

    cmd("doctor", "check the environment and the loopback boundary")
    return ap


def _read_cli_prompt(a):
    has_inline = a.prompt is not None and bool(a.prompt.strip())
    has_file = bool(a.prompt_file)
    if has_inline and has_file:
        raise ChromeAgentError("pass either prompt text or --prompt-file, not both", "bad_args")
    if not has_inline and not has_file:
        raise ChromeAgentError("missing prompt: pass prompt text or --prompt-file", "bad_args")
    if has_file:
        fp = Path(a.prompt_file).expanduser()
        if not fp.is_file():
            raise ChromeAgentError("prompt file not found: %s" % fp, "bad_args")
        return fp.read_text(encoding="utf-8")
    return a.prompt


def dispatch(agent, a):
    c = a.command
    if c == "status":
        return agent.status()
    if c == "start":
        return agent.start(url=a.url)
    if c == "stop":
        return agent.stop(force=a.force)
    if c == "open":
        # aliases ("work") are resolved to profile directories inside ChromeAgent.open()
        return agent.open(a.url, profile=a.profile)
    if c == "navigate":
        return agent.navigate(a.url, target=a.target)
    if c == "tabs":
        return {"tabs": agent.tabs()}
    if c == "info":
        return agent.info(target=a.target)
    if c == "frames":
        return agent.frames(target=a.target)
    if c == "eval":
        return agent.eval(a.expression, target=a.target, frame=a.frame)
    if c == "click":
        return agent.click(a.selector, target=a.target, frame=a.frame)
    if c == "type":
        kw = {"selector": a.selector, "target": a.target, "frame": a.frame,
              "submit": a.submit, "clear": a.clear}
        if a.force_overwrite_draft:
            kw["force_overwrite_draft"] = True
        return agent.type(a.text, **kw)
    if c == "inspect-draft":
        return agent.inspect_draft(target=a.target, selector=a.selector, frame=a.frame)
    if c == "shot":
        # a human at the command line may save anywhere; the MCP server confines paths (confine=True)
        return agent.shot(path=a.path, target=a.target, full_page=a.full_page, overwrite=a.overwrite)
    if c == "show":
        return agent.show(target=a.target)
    if c == "hide":
        return agent.hide(target=a.target)
    if c == "close":
        kw = {"force": a.force}
        if a.force_clear_draft:
            kw["force_clear_draft"] = True
        return agent.close(a.target, **kw)
    if c == "cleanup":
        kw = {"max_age_minutes": a.max_age, "dry_run": a.dry_run}
        if a.force_clear_draft:
            kw["force_clear_draft"] = True
        return agent.cleanup(**kw)
    if c == "prepare-pool":
        return agent.prepare_pool(url=a.url, count=a.count, profile=a.profile, ttl_seconds=a.ttl)
    if c == "pool-status":
        return agent.pool_status(profile=a.profile)
    if c == "clean-pool":
        return agent.clean_pool(profile=a.profile, expired_only=a.expired_only, dry_run=a.dry_run,
                                force_clear_draft=a.force_clear_draft)
    if c == "dispatch":
        prompt = _read_cli_prompt(a)
        return agent.dispatch(
            prompt, url=a.url, chat_url=a.chat_url, profile=a.profile, input_selector=a.input_selector,
            submit_selector=a.submit_selector, response_selector=a.response_selector,
            stop_selector=a.stop_selector, settle_seconds=a.settle_seconds, timeout=a.timeout,
            wait_seconds=a.wait_seconds, background=a.background, out_path=a.out,
            summary_head=a.summary_head, force_overwrite_draft=a.force_overwrite_draft,
        )
    if c == "followup":
        prompt = _read_cli_prompt(a)
        return agent.followup(
            prompt, target=a.target, conv_id=a.conv_id, chat_url=a.chat_url, profile=a.profile,
            input_selector=a.input_selector, submit_selector=a.submit_selector,
            response_selector=a.response_selector, stop_selector=a.stop_selector,
            settle_seconds=a.settle_seconds, timeout=a.timeout, wait_seconds=a.wait_seconds,
            background=a.background, out_path=a.out, summary_head=a.summary_head,
            force_overwrite_draft=a.force_overwrite_draft,
        )
    if c == "task-status":
        return agent.task_status(task_id=a.task_id, list_all=a.list_all, include_text=a.include_text)
    if c == "doctor":
        return agent.doctor()
    raise ChromeAgentError("unknown command %r" % c, "bad_args")


def emit(obj):
    text = json.dumps(obj, ensure_ascii=False, default=str)
    try:
        sys.stdout.write(text + "\n")
    except UnicodeEncodeError:
        sys.stdout.write(json.dumps(obj, ensure_ascii=True, default=str) + "\n")
    sys.stdout.flush()


def main(argv=None, agent_factory=ChromeAgent):
    parser = build_parser()
    try:
        a = parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code in (0, None):
            return 0
        emit({"ok": False, "command": None, "error": {"code": "bad_args", "message": "invalid arguments "
                                                       "(see chrome-agent --help)"}})
        return 2
    try:
        settings = resolve(a.config, port=a.port, profile=a.profile, mode=a.mode,
                           user_data_dir=a.user_data_dir, home=a.home)
        agent = agent_factory(settings)
        if a.command == "_task-worker":
            return agent._run_task_worker(a.spec_path)
        result = dispatch(agent, a)
        emit({"ok": True, "command": a.command, "result": result})
        return 0
    except ChromeAgentError as exc:
        emit({"ok": False, "command": a.command, "error": {"code": exc.code, "message": str(exc)}})
        return 2 if exc.code in ARG_ERRORS else 1
    except KeyboardInterrupt:
        emit({"ok": False, "command": a.command, "error": {"code": "interrupted", "message": "interrupted"}})
        return 1
    except Exception as exc:  # never print a traceback instead of JSON
        emit({"ok": False, "command": a.command,
              "error": {"code": "unexpected", "message": "%s: %s" % (type(exc).__name__, exc)}})
        return 1


if __name__ == "__main__":
    sys.exit(main())
