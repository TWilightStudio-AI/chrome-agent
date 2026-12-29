#!/usr/bin/env python3
"""Install or remove the chrome-agent keepalive job.

Windows: a hidden Task Scheduler task (at logon + every N minutes, interactive session, least
privilege) that runs  pythonw.exe -I hiddenrun.pyw python.exe -m chrome_agent.keepalive ...
so neither the task nor any child ever shows a console window.
macOS: a per-user LaunchAgent limited to the Aqua session.

    python scripts/install_keepalive.py install   [--interval 5] [--port 9222] [--config PATH] [--dry-run]
    python scripts/install_keepalive.py uninstall [--dry-run]

--dry-run prints what would be registered without touching the system.
"""
import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "src"
sys.path.insert(0, str(SRC))

from chrome_agent import platform_mac, platform_win  # noqa: E402
from chrome_agent.config import validate_port  # noqa: E402


def keepalive_args(a):
    args = ["-m", "chrome_agent.keepalive", "--port", str(validate_port(a.port))]
    if a.config:
        args += ["--config", str(Path(a.config).expanduser().resolve())]
    if a.cleanup_minutes:
        args += ["--cleanup-minutes", str(float(a.cleanup_minutes))]
    return args


def source_dir():
    """The src folder when running from a checkout (python -m then finds the package via cwd)."""
    import chrome_agent
    pkg = Path(chrome_agent.__file__).resolve().parent.parent
    return str(pkg) if pkg == SRC.resolve() else None


def plan(a):
    platform_win.validate_task_name(a.name)
    platform_mac.validate_label(a.label)
    python = sys.executable
    workdir = source_dir()
    if sys.platform == "win32":
        pythonw = platform_win.pythonw_path(python)
        inner = [python] + keepalive_args(a)
        arguments = " ".join(platform_win.quote_arg(x) for x in
                             ["-I", str(HERE / "hiddenrun.pyw")] + inner)
        xml = platform_win.task_xml(pythonw, arguments, a.interval, working_dir=workdir)
        return {"platform": "windows", "task": a.name, "command": pythonw, "arguments": arguments,
                "working_dir": workdir, "xml": xml}
    if sys.platform == "darwin":
        args = [python] + keepalive_args(a)
        return {"platform": "macos", "label": a.label, "path": str(platform_mac.launch_agent_path(a.label)),
                "program_arguments": args,
                "working_dir": workdir,
                "plist": platform_mac.launch_agent_plist(args, a.interval * 60, a.label,
                                                         working_dir=workdir).decode("utf-8")}
    return {"platform": sys.platform, "note": "use a systemd user timer or cron running: %s %s"
            % (sys.executable, " ".join(keepalive_args(a)))}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("action", choices=("install", "uninstall"))
    ap.add_argument("--interval", type=int, default=5, help="minutes between passes")
    ap.add_argument("--port", type=int, default=9222)
    ap.add_argument("--config")
    ap.add_argument("--cleanup-minutes", type=float)
    ap.add_argument("--name", default=platform_win.TASK_NAME_DEFAULT, help="Windows task name")
    ap.add_argument("--label", default=platform_mac.LABEL_DEFAULT, help="macOS LaunchAgent label")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if a.action == "install":
        p = plan(a)
        if a.dry_run:
            print(json.dumps({"ok": True, "dry_run": True, "plan": p}, ensure_ascii=False, indent=2))
            return 0
        if p["platform"] == "windows":
            res = platform_win.install_task(p["xml"], a.name)
        elif p["platform"] == "macos":
            res = platform_mac.install_launch_agent(p["plist"].encode("utf-8"), a.label)
        else:
            print(json.dumps({"ok": False, "plan": p}))
            return 1
        print(json.dumps({"ok": res["ok"], "result": res}, ensure_ascii=False))
        return 0 if res["ok"] else 1
    if a.dry_run:
        print(json.dumps({"ok": True, "dry_run": True, "would_remove": a.name if sys.platform == "win32"
                          else a.label}))
        return 0
    if sys.platform == "win32":
        res = platform_win.uninstall_task(a.name)
    elif sys.platform == "darwin":
        res = platform_mac.uninstall_launch_agent(a.label)
    else:
        res = {"ok": False, "output": "nothing to remove on this platform"}
    print(json.dumps({"ok": res["ok"], "result": res}, ensure_ascii=False))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
