"""Keepalive: make sure the off-screen agent Chrome is up, clean stale tabs it opened, and write
health JSON. Meant to be run every few minutes by Task Scheduler (Windows, via pythonw +
CREATE_NO_WINDOW) or a LaunchAgent (macOS, Aqua session). One pass per invocation; ``--loop`` for
a long-running process instead.
"""
import argparse
import json
import sys
import time

from .agent import ChromeAgent, now_iso, write_json
from .config import ChromeAgentError, resolve


def run_once(agent, cleanup_minutes=None):
    health = {"time": now_iso(), "port": agent.s.port, "profile": agent.s.profile}
    try:
        status = agent.status()
        if not status.get("running"):
            if status.get("port_in_use_by_other"):
                raise ChromeAgentError("port %d is used by another program" % agent.s.port, "port_in_use")
            started = agent.start()
            health["action"] = "started"
            health["start"] = {k: started.get(k) for k in ("pid", "foreground_unchanged", "loopback_only",
                                                           "windows_docked")}
        else:
            health["action"] = "none"
        if cleanup_minutes:
            res = agent.cleanup(max_age_minutes=cleanup_minutes)
            health["cleanup_closed"] = len(res["closed"])
        status = agent.status()
        health.update(ok=bool(status.get("running")), pid=status.get("pid"), tabs=status.get("tabs"))
    except ChromeAgentError as exc:
        health.update(ok=False, error=str(exc), code=exc.code)
    except Exception as exc:  # keep the health file truthful even on unexpected failures
        health.update(ok=False, error="%s: %s" % (type(exc).__name__, exc), code="unexpected")
    try:
        write_json(agent.s.health_file, health)
    except OSError as exc:  # disk full / permissions: still report on stdout
        health["health_file_error"] = str(exc)
    return health


def main(argv=None):
    ap = argparse.ArgumentParser(prog="chrome-agent-keepalive", description=__doc__.splitlines()[0])
    ap.add_argument("--config")
    ap.add_argument("--port", type=int)
    ap.add_argument("--profile")
    ap.add_argument("--cleanup-minutes", type=float, default=None,
                    help="close tabs chrome-agent opened that are older than this")
    ap.add_argument("--loop", type=float, default=0, help="repeat every N seconds instead of one pass")
    a = ap.parse_args(argv)
    try:
        agent = ChromeAgent(resolve(a.config, port=a.port, profile=a.profile))
    except ChromeAgentError as exc:
        print(json.dumps({"ok": False, "error": str(exc), "code": exc.code}))
        return 2
    while True:
        health = run_once(agent, a.cleanup_minutes)
        print(json.dumps(health, ensure_ascii=False))
        sys.stdout.flush()
        if not a.loop:
            return 0 if health.get("ok") else 1
        time.sleep(max(30.0, a.loop))


if __name__ == "__main__":
    sys.exit(main())
