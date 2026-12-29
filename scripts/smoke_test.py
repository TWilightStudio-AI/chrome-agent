#!/usr/bin/env python3
"""End-to-end smoke test against a real Chrome, fully isolated.

* its own state folder and empty user-data-dir (``--home``, default: a fresh temp folder)
* its own port (default 19222 -- never the everyday 9222)
* a local test site on 127.0.0.1 (no internet needed)
* a foreground sampler (every 15 ms on Windows) proves no window ever takes the focus
* afterwards: our Chrome is gone, no process uses the test user-data-dir, the port is free

    python scripts/smoke_test.py [--home DIR] [--port 19222] [--keep-home]

Prints one JSON report; exit code 0 only if every check passed.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))

from chrome_agent import offscreen  # noqa: E402
from chrome_agent.agent import ChromeAgent, listener_addresses, loopback_only, port_in_use  # noqa: E402
from chrome_agent.config import Settings  # noqa: E402

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>chrome-agent smoke</title></head>
<body><h1 id="h">hello</h1><input id="q"><button id="b" onclick="document.getElementById('h')
.textContent='clicked:'+document.getElementById('q').value">go</button>
<iframe name="inner" src="/frame.html" width="300" height="80"></iframe></body></html>"""
FRAME = """<!doctype html><html><head><meta charset="utf-8"><title>inner</title></head>
<body><p id="f">inside-frame</p></body></html>"""


class Sampler(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.baseline = offscreen.foreground_window()
        self.changes = []
        self.samples = 0
        self.stop_flag = threading.Event()

    def run(self):
        last = self.baseline
        while not self.stop_flag.wait(0.015):
            cur = offscreen.foreground_window()
            self.samples += 1
            if cur != last:
                self.changes.append({"t": round(time.time(), 3), "hwnd": cur[0], "pid": cur[1]})
                last = cur


def processes_using(user_data_dir):
    """PIDs of any process whose command line mentions the test user-data-dir (Windows: CIM, windowless)."""
    needle = str(user_data_dir).replace("'", "''")
    if sys.platform == "win32":
        script = ("Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -and "
              "$_.CommandLine.Contains('%s') } | ForEach-Object { $_.ProcessId }" % needle)
        r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                           capture_output=True, text=True, timeout=60, creationflags=0x08000000,
                           stdin=subprocess.DEVNULL)
        return [int(x) for x in r.stdout.split() if x.isdigit()]
    r = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=20)
    return [int(line.split(None, 1)[0]) for line in r.stdout.splitlines()
            if str(user_data_dir) in line and "smoke_test.py" not in line]


def memory_mb(user_data_dir):
    """Total working set (MB) and process count of every process of the test browser (Windows)."""
    if sys.platform != "win32":
        return None
    needle = str(user_data_dir).replace("'", "''")
    script = ("$p = Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -and "
          "$_.CommandLine.Contains('%s') }; '{0} {1}' -f ($p | Measure-Object WorkingSetSize -Sum).Sum, "
          "@($p).Count" % needle)
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                       capture_output=True, text=True, timeout=60, creationflags=0x08000000,
                       stdin=subprocess.DEVNULL)
    total, count = (r.stdout.split() + ["0", "0"])[:2]
    return {"working_set_mb": round(int(total or 0) / 1048576, 1), "processes": int(count or 0)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--home")
    ap.add_argument("--port", type=int, default=19222)
    ap.add_argument("--keep-home", action="store_true")
    a = ap.parse_args()
    if a.port == 9222:
        print(json.dumps({"ok": False, "error": "the smoke test never uses 9222"}))
        return 2
    home = Path(a.home) if a.home else Path(tempfile.mkdtemp(prefix="chrome-agent-smoke-"))
    home.mkdir(parents=True, exist_ok=True)
    site = home / "site"
    site.mkdir(exist_ok=True)
    (site / "index.html").write_text(PAGE, encoding="utf-8")
    (site / "frame.html").write_text(FRAME, encoding="utf-8")

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(site)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % httpd.server_address[1]

    report = {"port": a.port, "home": str(home), "steps": {}, "checks": {}}
    checks = report["checks"]
    steps = report["steps"]
    if port_in_use(a.port):
        print(json.dumps({"ok": False, "error": "port %d already in use" % a.port}))
        return 2
    agent = ChromeAgent(Settings(port=a.port, home=home, mode="offscreen"))
    sampler = Sampler()
    sampler.start()
    pid = None
    try:
        t0 = time.time()
        steps["start"] = agent.start()
        pid = steps["start"]["pid"]
        steps["start"]["seconds"] = round(time.time() - t0, 2)
        checks["start_loopback_only"] = steps["start"]["loopback_only"]
        time.sleep(3)
        report["memory_idle"] = memory_mb(agent.s.user_data_dir)
        opened = agent.open(base + "/index.html")
        steps["open"] = opened
        tid = opened["id"]
        checks["title_read"] = agent.info(tid)["title"] == "chrome-agent smoke"
        steps["eval"] = agent.eval("document.getElementById('h').textContent + '|' + document.visibilityState",
                                   target=tid)
        checks["eval_ok"] = steps["eval"]["value"].startswith("hello|")
        checks["visibility_visible"] = steps["eval"]["value"].endswith("|visible")
        steps["type"] = agent.type("abc", selector="#q", target=tid)
        steps["click"] = agent.click("#b", target=tid)
        time.sleep(0.3)
        checks["click_and_type_ok"] = agent.eval("document.getElementById('h').textContent",
                                                 target=tid)["value"] == "clicked:abc"
        steps["frames"] = agent.frames(target=tid)
        fr = agent.eval("document.getElementById('f').textContent", target=tid, frame="inner")
        checks["iframe_eval_ok"] = fr["value"] == "inside-frame"
        shot = agent.shot(path=str(home / "shot.png"), target=tid)
        steps["shot"] = shot
        with open(shot["path"], "rb") as f:
            checks["screenshot_png"] = f.read(8) == b"\x89PNG\r\n\x1a\n" and shot["bytes"] > 1000
        # second Chrome profile in the same isolated user-data-dir (command-line hand-off + guard)
        second = agent.open(base + "/index.html?profile2", profile="Profile 2")
        steps["open_profile2"] = second
        checks["profile2_tab_opened"] = second["title"] == "chrome-agent smoke"
        checks["profile2_dir_created"] = (agent.s.user_data_dir / "Profile 2").is_dir()
        if sys.platform == "win32":
            facts = [offscreen.window_facts(h) for h in offscreen.browser_windows({pid})]
            visible = [f for f in facts if f["visible"]]
            steps["windows"] = visible
            checks["all_windows_offscreen"] = bool(visible) and not any(f["on_screen"] for f in visible)
            checks["no_window_foreground"] = not any(f["foreground"] for f in facts)
        steps["tabs"] = agent.tabs()
        checks["tab_listed_as_owned"] = any(t["id"] == tid and t["owned"] for t in steps["tabs"])
        report["memory_three_tabs"] = memory_mb(agent.s.user_data_dir)
        steps["close_profile2"] = agent.close(second["id"])
        steps["close"] = agent.close(tid)
        checks["tab_closed"] = steps["close"]["closed"] and all(t["id"] != tid for t in agent.tabs())
        steps["cleanup"] = agent.cleanup(max_age_minutes=0, dry_run=True)
        steps["doctor"] = agent.doctor()
        checks["doctor_ok"] = steps["doctor"]["ok"]
    except Exception as exc:
        report["error"] = "%s: %s" % (type(exc).__name__, exc)
    finally:
        try:
            steps["stop"] = agent.stop(force=True)
        except Exception as exc:
            report["stop_error"] = "%s: %s" % (type(exc).__name__, exc)
        time.sleep(1.0)
        sampler.stop_flag.set()
        sampler.join(2)
        httpd.shutdown()
    checks["stopped"] = bool(steps.get("stop", {}).get("stopped"))
    checks["port_released"] = not port_in_use(a.port)
    left = processes_using(agent.s.user_data_dir)
    report["residual_pids"] = left
    checks["zero_residual_processes"] = not left
    if sys.platform == "win32":
        report["foreground"] = {"baseline_hwnd": sampler.baseline[0], "samples": sampler.samples,
                                "changes": sampler.changes, "final_hwnd": offscreen.foreground_window()[0]}
        checks["foreground_never_changed"] = not sampler.changes
    report["ok"] = "error" not in report and all(checks.values())
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    if not a.keep_home and not a.home:
        shutil.rmtree(home, ignore_errors=True)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
