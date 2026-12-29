"""High-level operations shared by the CLI and the MCP server.

Safety rules enforced here (not just documented):
  * CDP is only ever reached on 127.0.0.1; the port must not already belong to someone else.
  * Every command first proves the browser on the port is the one *we* started (pid recorded at
    start must equal the browser pid Chrome reports, and the DevTools socket id must match).
    Your everyday Chrome -- even with debugging enabled on the same port -- is refused, never touched.
  * stop/kill only target the recorded pid of our own browser; tabs are closed only if chrome-agent
    opened them (unless force=True).
  * Nothing activates or raises a window. On Windows new windows are parked at (-7200, 0) with
    SWP_NOACTIVATE while the off-screen guard is armed; on macOS past the right display edge.
"""
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import offscreen, platform_mac, platform_win, pool
from .cdp import Browser, http_json
from .config import ANTI_THROTTLE_FLAGS, LOOPBACK, ONSCREEN_POINT, ChromeAgentError, find_chrome

IS_WINDOWS = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
TARGET_ID_RE = re.compile(r"^[0-9A-Fa-f]{6,32}$")
ALLOWED_SCHEMES = ("http://", "https://")
ALLOWED_EXACT = ("about:blank",)
CLICK_SETTLE = 1.0  # seconds a click is watched for a popup (OAuth / "Continue with ..." windows)


# ---------------------------------------------------------------------------------------- utils
def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def read_json(path, default):
    for attempt in range(10):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except PermissionError:
            time.sleep(0.005 * (attempt + 1))
        except (OSError, ValueError):
            return default
    return default


def private_dir(path):
    """Create a folder readable only by the current user (0700 on POSIX)."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if not IS_WINDOWS:
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return path


def write_json(path, value):
    """Atomic write through a unique temp file in the same folder (safe with concurrent writers)."""
    import tempfile
    path = Path(path)
    private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.write("\n")
        if not IS_WINDOWS:
            os.chmod(tmp, 0o600)
        last_err = None
        for attempt in range(30):
            try:
                os.replace(tmp, path)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.005 * (attempt + 1))
        if last_err is not None:
            raise last_err
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def port_in_use(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((LOOPBACK, int(port))) == 0


def check_url(url):
    if not isinstance(url, str) or not url or any(ord(c) < 32 for c in url):
        raise ChromeAgentError("url must be a non-empty string without control characters", "bad_args")
    low = url.lower()
    if low.startswith(ALLOWED_SCHEMES) or low in ALLOWED_EXACT:
        return url
    raise ChromeAgentError("only http(s):// and about:blank urls are allowed", "bad_args")


def process_alive(pid):
    if not pid:
        return False
    if IS_WINDOWS:
        info = platform_win.process_info(pid)
        return bool(info and info["alive"])
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def process_identity(pid):
    """Something that changes if the pid is reused by another program."""
    if IS_WINDOWS:
        info = platform_win.process_info(pid) or {}
        return {"image": info.get("image"), "created": info.get("created")}
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-o", "comm=", "-p", str(int(pid))],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ""
    return {"image": out[24:].strip() or None, "created": out[:24].strip() or None}


def process_cmdline(pid):
    """Full command line of a pid on macOS/Linux ('' if unknown)."""
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/%d/cmdline" % int(pid), "rb") as f:
                return f.read().replace(b"\0", b" ").decode("utf-8", "replace")
        return subprocess.run(["/bin/ps", "-ww", "-o", "command=", "-p", str(int(pid))],
                              capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def system_tool(name):
    """Absolute path of a Windows system tool (never resolved through the current directory)."""
    return os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "System32", name)


def listener_addresses(port):
    """Local addresses that LISTEN on the port (to prove CDP is not exposed beyond loopback)."""
    port = int(port)
    try:
        if IS_WINDOWS:
            addrs = set()
            for proto in ("TCP", "TCPv6"):
                out = platform_win.quiet_run([system_tool("netstat.exe"), "-ano", "-p", proto], timeout=10).stdout
                for r in (row.split() for row in out.splitlines()):
                    # listening rows have a wildcard foreign address; this does not depend on the
                    # (localized) state column
                    if len(r) >= 5 and r[0] == "TCP" and r[2] in ("0.0.0.0:0", "[::]:0") \
                            and r[1].rsplit(":", 1)[-1] == str(port):
                        addrs.add(r[1])
            return sorted(addrs)
        lsof = "/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else "/usr/bin/lsof"
        out = subprocess.run([lsof, "-nP", "-iTCP:%d" % port, "-sTCP:LISTEN", "-Fn"],
                             capture_output=True, text=True, timeout=8).stdout
        return sorted({line[1:] for line in out.splitlines() if line.startswith("n")})
    except (OSError, subprocess.SubprocessError):
        return []


def loopback_only(addresses):
    """True / False, or None when nothing could be observed (no evidence is not a pass)."""
    if not addresses:
        return None
    return all(a.startswith(("127.0.0.1:", "[::1]:")) for a in addresses)


# ----------------------------------------------------------------------------------- the agent
class ChromeAgent(object):
    _read_json = staticmethod(read_json)
    _write_json = staticmethod(write_json)
    _now_iso = staticmethod(now_iso)
    _process_alive = staticmethod(process_alive)
    _process_identity = staticmethod(process_identity)
    _check_url = staticmethod(check_url)

    def __init__(self, settings, browser_factory=Browser):
        self.s = settings
        self.browser_factory = browser_factory

    # -- state ---------------------------------------------------------------------------
    def state(self):
        return read_json(self.s.state_file, None)

    def _tabs(self):
        return read_json(self.s.tabs_file, {})

    def _save_tabs(self, tabs):
        write_json(self.s.tabs_file, tabs)

    def build_args(self, chrome, profile=None, url="about:blank"):
        s = self.s
        args = [chrome, "--user-data-dir=%s" % s.user_data_dir, "--remote-debugging-port=%d" % s.port,
                "--no-first-run", "--no-default-browser-check", "--disable-features=Translate",
                "--profile-directory=%s" % (profile or s.profile)]
        args += list(ANTI_THROTTLE_FLAGS)
        if s.mode == "headless":
            args += ["--headless=new", "--remote-debugging-address=%s" % LOOPBACK,
                     "--window-size=%d,%d" % s.window_size]
        else:
            x, y = s.offscreen_point if not IS_MAC else platform_mac.parking_point(platform_mac.display_bounds())
            args += ["--window-position=%d,%d" % (x, y), "--window-size=%d,%d" % s.window_size]
        args += s.extra_args
        args.append(url)
        return args

    # -- identity ------------------------------------------------------------------------
    def _verify(self, state=None):
        """Return the browser websocket url if the browser on our port is provably ours."""
        state = state or self.state()
        if not state:
            if port_in_use(self.s.port):
                raise ChromeAgentError("port %d belongs to a browser chrome-agent did not start; refusing to "
                                       "touch it (pick another --port)" % self.s.port, "not_ours")
            raise ChromeAgentError("chrome-agent is not running on port %d (run start)" % self.s.port,
                                   "not_running")
        version = http_json(self.s.port, "/json/version")
        ws_url = version.get("webSocketDebuggerUrl", "")
        if ws_url != state.get("ws_url"):
            raise ChromeAgentError("the browser on port %d is not the one chrome-agent started" % self.s.port,
                                   "not_ours")
        return ws_url

    def connect(self):
        ws_url = self._verify()
        browser = self.browser_factory(ws_url)
        try:
            pid = browser.browser_pid()
        except Exception:
            browser.close()
            raise
        if pid != self.state().get("pid"):
            browser.close()
            raise ChromeAgentError("browser pid changed; refusing to continue", "not_ours")
        return browser

    # -- lifecycle -----------------------------------------------------------------------
    def status(self):
        state = self.state()
        out = {"running": False, "port": self.s.port, "host": LOOPBACK, "profile": self.s.profile,
               "user_data_dir": str(self.s.user_data_dir), "mode": self.s.mode}
        if not state:
            out["port_in_use_by_other"] = port_in_use(self.s.port)
            return out
        out.update({"pid": state.get("pid"), "started_at": state.get("started_at"), "mode": state.get("mode")})
        try:
            self._verify(state)
        except ChromeAgentError as exc:
            out["stale_state"] = True
            out["reason"] = exc.code
            out["pid_alive"] = process_alive(state.get("pid"))
            out["port_in_use_by_other"] = exc.code == "not_ours" or port_in_use(self.s.port)
            return out
        try:
            pages = http_json(self.s.port, "/json/list")
        except ChromeAgentError:
            pages = []
        out["running"] = True
        out["tabs"] = sum(1 for p in pages if p.get("type") == "page")
        return out

    def start(self, url="about:blank"):
        check_url(url)
        state = self.state()
        if state:
            try:
                self._verify(state)
                return {"started": False, "already_running": True, **self.status()}
            except ChromeAgentError as exc:
                if exc.code == "not_ours" and port_in_use(self.s.port):
                    raise
                os.remove(self.s.state_file)  # stale (browser gone)
        if port_in_use(self.s.port):
            raise ChromeAgentError("port %d is already in use by another program; refusing to start "
                                   "(pick another --port)" % self.s.port, "port_in_use")
        chrome = find_chrome(self.s.chrome_path)
        private_dir(self.s.home)
        private_dir(self.s.user_data_dir)
        args = self.build_args(chrome, url=url)
        watch = offscreen.ForegroundWatch()
        guard = None
        popen_kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            close_fds=True)
        if IS_WINDOWS:
            popen_kwargs.update(platform_win.hidden_popen_kwargs())
        elif not IS_MAC:
            popen_kwargs["start_new_session"] = True
        if IS_MAC and self.s.mode == "offscreen":
            bundles = [p for p in Path(chrome).parents if p.suffix == ".app"]
            if not bundles:
                raise ChromeAgentError("chrome_path must point inside a .app bundle on macOS", "bad_config")
            app = str(bundles[-1])
            proc = subprocess.Popen(platform_mac.background_launch_prefix() + [app, "--args"] + args[1:],
                                    **popen_kwargs)
        else:
            proc = subprocess.Popen(args, **popen_kwargs)
        if IS_WINDOWS and self.s.mode == "offscreen":
            guard = offscreen.OffscreenGuard({proc.pid}, self.s.offscreen_point).start()
        try:
            deadline = time.monotonic() + 25
            version = None
            while time.monotonic() < deadline:
                try:
                    version = http_json(self.s.port, "/json/version", timeout=1)
                    break
                except ChromeAgentError:
                    if IS_WINDOWS and proc.poll() is not None:
                        raise ChromeAgentError("Chrome exited at once (code %s): the user-data-dir is probably "
                                               "already used by another Chrome" % proc.returncode,
                                               "profile_in_use")
                    time.sleep(0.2)
            if not version:
                raise ChromeAgentError("Chrome did not open its DevTools endpoint in time", "start_timeout")
            ws_url = version["webSocketDebuggerUrl"]
            with self.browser_factory(ws_url) as browser:
                pid = browser.browser_pid()
                self._check_launched(pid, proc)
                if guard:
                    guard.add_pid(pid)
                docked = self._dock_all(browser)
            if guard:
                time.sleep(0.8)  # let late bubbles and the first paint pass through the guard
        except Exception:
            if guard:
                guard.stop()
            self._kill_failed_launch(proc)
            raise
        moved = []
        if guard:
            guard.stop()
            moved = [{"hwnd": m[0], "ms": m[2], "why": m[3]} for m in guard.moved]
        watch.pids.add(pid)
        fg = watch.finish() if self.s.mode == "offscreen" else watch.report()
        state = {"pid": pid, "port": self.s.port, "ws_url": ws_url, "started_at": now_iso(),
                 "mode": self.s.mode, "user_data_dir": str(self.s.user_data_dir), "profile": self.s.profile,
                 "identity": process_identity(pid)}
        write_json(self.s.state_file, state)
        self._save_tabs({})
        listeners = listener_addresses(self.s.port)
        return {"started": True, "pid": pid, "port": self.s.port, "host": LOOPBACK, "mode": self.s.mode,
                "browser": version.get("Browser"), "windows_docked": docked, "guard_moves": moved,
                "listen": listeners, "loopback_only": loopback_only(listeners), **fg}

    def _check_launched(self, pid, proc):
        """Prove the DevTools endpoint belongs to the Chrome we just launched."""
        if IS_WINDOWS:
            if pid != proc.pid:
                raise ChromeAgentError("DevTools answered from pid %s, not the Chrome we started" % pid, "not_ours")
            return
        if pid == proc.pid:
            return
        # macOS (`open -g`) and Linux wrapper scripts (/usr/bin/google-chrome is a shell script) start
        # Chrome indirectly; then the browser's command line must carry exactly our user-data-dir
        if "--user-data-dir=%s" % self.s.user_data_dir not in process_cmdline(pid):
            raise ChromeAgentError("DevTools answered from pid %s, which does not use our user-data-dir" % pid,
                                   "not_ours")

    def _kill_failed_launch(self, proc):
        if proc.poll() is not None:
            if not IS_MAC:
                return
        if IS_WINDOWS:
            platform_win.terminate_tree(proc.pid)
        elif not IS_MAC:
            _posix_kill(proc.pid)
        else:
            # `open` has exited; find the Chrome that uses exactly our user-data-dir and stop it
            try:
                out = subprocess.run(["/usr/bin/pgrep", "-f", "--", "--user-data-dir=%s" % self.s.user_data_dir],
                                     capture_output=True, text=True, timeout=5).stdout
                for pid in (int(x) for x in out.split() if x.isdigit()):
                    if "--user-data-dir=%s" % self.s.user_data_dir in process_cmdline(pid):
                        _posix_kill(pid)
            except (OSError, subprocess.SubprocessError):
                pass

    def _dock_point(self):
        if IS_MAC:
            return platform_mac.parking_point(platform_mac.display_bounds())
        return self.s.offscreen_point

    def _dock_target(self, browser, target_id):
        if self.s.mode == "headless":
            return None
        x, y = self._dock_point()
        try:
            window = browser.window_for_target(target_id)
            bounds = browser.set_window_bounds(window["windowId"], {"left": x, "top": y})
            out = {"window_id": window["windowId"], "left": bounds.get("left"), "top": bounds.get("top")}
            if IS_MAC and bounds.get("width"):
                out["parked"] = platform_mac.is_parked(bounds, platform_mac.display_bounds())
            return out
        except ChromeAgentError:
            return None

    def _dock_all(self, browser):
        return [d for d in (self._dock_target(browser, t["targetId"]) for t in browser.targets()) if d]

    def stop(self, force=False):
        state = self.state()
        if not state:
            if port_in_use(self.s.port):
                raise ChromeAgentError("port %d is held by a browser chrome-agent did not start; not stopping it"
                                       % self.s.port, "not_ours")
            return {"stopped": False, "reason": "not_running", "port": self.s.port}
        pid = state.get("pid")
        same_process = process_alive(pid) and process_identity(pid) == state.get("identity")
        closed_via_cdp = False
        try:
            ws_url = self._verify(state)
            with self.browser_factory(ws_url) as browser:
                if browser.browser_pid() != pid:
                    raise ChromeAgentError("browser pid changed; refusing to stop", "not_ours")
                try:
                    browser.send("Browser.close", timeout=5)
                except ChromeAgentError:
                    pass  # Chrome usually drops the socket while closing
                closed_via_cdp = True
        except ChromeAgentError as exc:
            if exc.code == "not_ours" and port_in_use(self.s.port):
                raise
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline and process_alive(pid) and same_process:
            time.sleep(0.2)
        killed = False
        # re-check right before killing: the pid must still be the very process we started
        same_process = same_process and process_identity(pid) == state.get("identity")
        if same_process and process_alive(pid) and (force or closed_via_cdp):
            killed = platform_win.terminate_tree(pid) if IS_WINDOWS else _posix_kill(pid)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and port_in_use(self.s.port):
            time.sleep(0.2)
        still = process_alive(pid) and same_process
        if not still:
            for path in (self.s.state_file, self.s.tabs_file, self.s.pool_file, self.s.pool_lock_file):
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
        return {"stopped": not still, "pid": pid, "closed_via_cdp": closed_via_cdp, "killed": killed,
                "port_released": not port_in_use(self.s.port)}

    # -- tabs ----------------------------------------------------------------------------
    def tabs(self):
        with self.connect() as browser:
            pages = browser.targets()
        owned = self._tabs()
        return [{"id": p["targetId"], "title": p.get("title", ""), "url": p.get("url", ""),
                 "owned": p["targetId"] in owned, "opener": p.get("openerId")} for p in pages]

    def resolve_target(self, browser, target=None):
        pages = browser.targets()
        ids = [p["targetId"] for p in pages]
        if target:
            if not TARGET_ID_RE.match(target):
                raise ChromeAgentError("target must be a tab id (hex) or an id prefix", "bad_args")
            hits = [i for i in ids if i.upper().startswith(target.upper())]
            if len(hits) != 1:
                raise ChromeAgentError("tab %r not found (or prefix not unique)" % target, "not_found")
            return hits[0]
        owned = self._tabs()
        mine = sorted((v.get("opened", 0), k) for k, v in owned.items() if k in ids)
        if mine:
            return mine[-1][1]
        if ids:
            return ids[0]
        raise ChromeAgentError("no open tab", "not_found")

    def open(self, url, profile=None, wait=True):
        check_url(url)
        # tabs of the start-up profile come from CDP; any other profile needs the command-line hand-off
        started_profile = (self.state() or {}).get("profile", self.s.profile)
        profile = self.s.resolve_profile(profile) if profile else None
        profile = profile if profile and profile != started_profile else None
        with self.connect() as browser:
            pid = self.state()["pid"]
            watch = offscreen.ForegroundWatch([pid])
            guard = None
            if IS_WINDOWS and self.s.mode == "offscreen":
                guard = offscreen.OffscreenGuard({pid}, self.s.offscreen_point).start()
            try:
                if profile:
                    target_id = self._open_in_profile(browser, url, profile)
                else:
                    x, y = self._dock_point()
                    w, h = self.s.window_size
                    window = None if self.s.mode == "headless" else {"left": x, "top": y, "width": w, "height": h}
                    target_id = browser.create_target("about:blank", window=window)
                docked = self._dock_target(browser, target_id)
                page = browser.attach(target_id)
                if not profile and url != "about:blank":
                    page.navigate(url)
                elif wait:
                    # the hand-off tab starts on about:blank; wait for the real document to commit
                    deadline = time.monotonic() + 20
                    while url != "about:blank" and time.monotonic() < deadline:
                        try:
                            if page.evaluate("location.href", timeout=5) != "about:blank":
                                break
                        except ChromeAgentError:
                            pass
                        time.sleep(0.2)
                    page.wait_ready()
                info = page.info()
                page.detach()
            finally:
                if guard:
                    time.sleep(0.3)
                    guard.stop()
            fg = watch.finish() if self.s.mode == "offscreen" else watch.report()
        tabs = self._tabs()
        tabs[target_id] = {"opened": time.time(), "url": url, "profile": profile or started_profile}
        self._save_tabs(tabs)
        return {"id": target_id, "title": info.get("title"), "url": info.get("url"), "docked": docked,
                "visibilityState": info.get("visibilityState"),
                "guard_moves": len(guard.moved) if guard else 0, **fg}

    def _open_in_profile(self, browser, url, profile):
        """Open url in another profile of the same user-data-dir: hand the command line to the running
        Chrome (it forwards and exits) while the off-screen guard is armed, then find the new tab."""
        if self.s.mode == "headless":
            raise ChromeAgentError("headless mode serves one profile; start another port for another profile",
                                   "unsupported")
        from .config import validate_profile
        validate_profile(profile)
        before = {t["targetId"] for t in browser.targets()}
        chrome = find_chrome(self.s.chrome_path)
        x, y = self._dock_point()
        args = [chrome, "--user-data-dir=%s" % self.s.user_data_dir, "--profile-directory=%s" % profile,
                "--new-window", "--window-position=%d,%d" % (x, y), url]
        kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if IS_WINDOWS:
            kwargs.update(platform_win.hidden_popen_kwargs())
        proc = subprocess.Popen(args, **kwargs)
        deadline = time.monotonic() + 15
        fallback = None
        try:
            while time.monotonic() < deadline:
                new = [t for t in browser.targets() if t["targetId"] not in before]
                # the new tab shows about:blank for a moment before Chrome commits the url
                loaded = [t for t in new if t.get("url", "about:blank") != "about:blank" or url == "about:blank"]
                if loaded:
                    return loaded[0]["targetId"]
                if new:
                    fallback = new[0]["targetId"]
                time.sleep(0.2)
        finally:
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()  # the hand-off process only forwards the command line; it must not linger
        if fallback:
            return fallback
        raise ChromeAgentError("Chrome did not open a tab for profile %r" % profile, "timeout")

    def close(self, target, force=False, force_clear_draft=False):
        if not target:
            raise ChromeAgentError("close needs a tab id", "bad_args")
        force = pool.strict_bool(force, "force", False)
        force_clear_draft = pool.strict_bool(force_clear_draft, "force_clear_draft", False)
        with self.connect() as browser:
            pages_map = {p["targetId"]: p for p in browser.targets()}
            target_id = self.resolve_target(browser, target)
            tabs = self._tabs()
            if target_id not in tabs and not force:
                raise ChromeAgentError("tab %s was not opened by chrome-agent; pass force to close it anyway"
                                       % target_id, "not_owned")
            if pool.target_is_in_use_by_live_worker(self, target_id) and not force:
                raise ChromeAgentError("tab %s is in use by a running task" % target_id, "in_use")
            live_url = (pages_map.get(target_id) or {}).get("url", "")
            prof = (tabs.get(target_id) or {}).get("profile") or (self.state() or {}).get("profile", self.s.profile)
            if not force_clear_draft and not pool.is_blank_or_error_url(live_url):
                probe = pool.inspect_target_draft(browser, target_id, url=live_url)
                if probe["has_draft"] or not probe["probe_ok"]:
                    why = "has_draft" if probe["has_draft"] else "draft_unreadable"
                    pool.register_preserved_draft(self, prof, target_id, probe["draft_chars"],
                                                  reason=why, url=live_url)
                    raise ChromeAgentError(
                        "tab %s holds an unsent draft (or unreadable composer); Draft Guard refused to close it "
                        "(pass force_clear_draft to close anyway)" % target_id,
                        "draft_conflict",
                    )
            ok = browser.close_target(target_id)
        tabs.pop(target_id, None)
        self._save_tabs(tabs)
        pool.release_pool_slot_claim(self, prof, target_id, consume=True)
        return {"closed": ok, "id": target_id}

    def cleanup(self, max_age_minutes=60, dry_run=False, force_clear_draft=False):
        """Close tabs chrome-agent opened that are older than max_age or blank/errored.
        Tabs it did not open, tabs in use by a running task, and tabs with unsent drafts are never closed."""
        dry_run = pool.strict_bool(dry_run, "dry_run", False)
        force_clear_draft = pool.strict_bool(force_clear_draft, "force_clear_draft", False)
        max_age_minutes = pool.strict_number(max_age_minutes, "max_age_minutes", 60.0, minimum=0.0)
        with self.connect() as browser:
            pages = {p["targetId"]: p for p in browser.targets()}
            tabs = self._tabs()
            closed, kept, gone, draft_protected = [], [], [], []
            for tid, rec in list(tabs.items()):
                if tid not in pages:
                    gone.append(tid)
                    tabs.pop(tid)
                    continue
                if pool.target_is_in_use_by_live_worker(self, tid):
                    kept.append(tid)
                    continue
                url = pages[tid].get("url", "")
                age = (time.time() - rec.get("opened", 0)) / 60.0
                stale = age >= max_age_minutes or url.startswith(("about:blank", "chrome-error://"))
                if stale and len(pages) - len([c for c in closed]) <= 1:
                    kept.append(tid)  # never close the last tab: Chrome would exit with it
                    continue
                if stale:
                    if not force_clear_draft and not pool.is_blank_or_error_url(url):
                        probe = pool.inspect_target_draft(browser, tid, url=url)
                        if probe["has_draft"] or not probe["probe_ok"]:
                            why = "has_draft" if probe["has_draft"] else "draft_unreadable"
                            prof = rec.get("profile") or (self.state() or {}).get("profile", self.s.profile)
                            if not dry_run:
                                pool.register_preserved_draft(self, prof, tid, probe["draft_chars"],
                                                              reason=why, url=url)
                            draft_protected.append({"id": tid, "url": url, "reason": why,
                                                    "draft_chars": probe["draft_chars"]})
                            kept.append(tid)
                            continue
                    if not dry_run:
                        browser.close_target(tid)
                        tabs.pop(tid)
                    closed.append({"id": tid, "url": url, "age_minutes": round(age, 1)})
                else:
                    kept.append(tid)
        if not dry_run:
            self._save_tabs(tabs)
        return {"dry_run": dry_run, "closed": closed, "kept": kept, "forgotten": gone,
                "draft_protected": draft_protected,
                "untracked_tabs_left_alone": len([p for p in pages if p not in tabs and p not in
                                                  {c["id"] for c in closed}])}

    # -- page actions --------------------------------------------------------------------
    def _with_page(self, target, fn):
        with self.connect() as browser:
            target_id = self.resolve_target(browser, target)
            page = browser.attach(target_id)
            try:
                return target_id, fn(page)
            finally:
                page.detach()

    def eval(self, expression, target=None, frame=None):
        if not self.s.allow_eval:
            raise ChromeAgentError("eval is disabled by the config (allow_eval: false)", "disabled")
        if not isinstance(expression, str) or not expression.strip():
            raise ChromeAgentError("expression must be a non-empty string", "bad_args")
        tid, value = self._with_page(target, lambda p: p.evaluate(expression, frame=frame))
        return {"id": tid, "value": value}

    def navigate(self, url, target=None):
        check_url(url)
        tid, info = self._with_page(target, lambda p: (p.navigate(url), p.info())[1])
        return {"id": tid, **info}

    def info(self, target=None):
        tid, info = self._with_page(target, lambda p: p.info())
        return {"id": tid, **info}

    def frames(self, target=None):
        tid, frames = self._with_page(target, lambda p: p.frames())
        return {"id": tid, "frames": frames}

    def click(self, selector, target=None, frame=None):
        if not selector:
            raise ChromeAgentError("click needs a CSS selector", "bad_args")
        with self.connect() as browser:
            target_id = self.resolve_target(browser, target)
            page = browser.attach(target_id)
            before = {t["targetId"] for t in browser.targets()}
            pid = self.state()["pid"]
            watch = offscreen.ForegroundWatch([pid])
            guard = None
            if IS_WINDOWS and self.s.mode == "offscreen":
                guard = offscreen.OffscreenGuard({pid}, self.s.offscreen_point).start()
            try:
                res = page.click(selector, frame=frame)
                new_tabs = self._park_popups(browser, target_id, before)
            finally:
                if guard:
                    guard.stop()
                if self.s.mode == "offscreen":
                    watch.finish()
                page.detach()
        return {"id": target_id, **res, "new_tabs": new_tabs}

    def _window_id(self, browser, target_id):
        try:
            return browser.window_for_target(target_id)["windowId"]
        except ChromeAgentError:
            return None

    def _park_popups(self, browser, source_id, before):
        """Wait briefly for pages opened by a click and park new popup *windows* off-screen. A new tab
        in the source window is left where that window is."""
        deadline = time.monotonic() + CLICK_SETTLE
        found = {}
        source_window = None if self.s.mode == "headless" else self._window_id(browser, source_id)
        while True:
            for t in browser.targets():
                tid = t["targetId"]
                if tid in before:
                    continue
                if tid not in found and self.s.mode != "headless":
                    window = self._window_id(browser, tid)
                    if window is not None and window != source_window:
                        self._dock_target(browser, tid)
                found[tid] = {"id": tid, "url": t.get("url", ""), "opener": t.get("openerId")}
            if time.monotonic() >= deadline:
                return list(found.values())
            time.sleep(0.1)

    # -- human hand-over -----------------------------------------------------------------
    def show(self, target=None):
        """Move one of our windows onto the primary display so a human can sign in or pass a check.
        This is the only operation that puts a window on-screen; it never asks for keyboard focus."""
        if self.s.mode == "headless":
            raise ChromeAgentError("headless mode has no window to show; restart in offscreen mode", "unsupported")
        with self.connect() as browser:
            target_id = self.resolve_target(browser, target)
            window = browser.window_for_target(target_id)
            x, y = ONSCREEN_POINT
            bounds = browser.set_window_bounds(window["windowId"], {"left": x, "top": y})
        return {"id": target_id, "shown": True, "window_id": window["windowId"],
                "left": bounds.get("left"), "top": bounds.get("top")}

    def hide(self, target=None):
        """Park the window of a tab (without target: every window) off-screen again."""
        if self.s.mode == "headless":
            raise ChromeAgentError("headless mode has no window to hide", "unsupported")
        with self.connect() as browser:
            if target:
                ids = [self.resolve_target(browser, target)]
            else:
                ids = [t["targetId"] for t in browser.targets()]
            docked = [self._dock_target(browser, i) for i in ids]
        if not ids or not all(docked):
            raise ChromeAgentError("could not move every window off-screen; run hide again", "cdp_error")
        windows = {d["window_id"]: d for d in docked}
        return {"hidden": True, "windows": list(windows.values())}

    def type(self, text, selector=None, target=None, frame=None, submit=False, clear=False,
             force_overwrite_draft=False):
        if not isinstance(text, str):
            raise ChromeAgentError("text must be a string", "bad_args")
        submit = pool.strict_bool(submit, "submit", False)
        clear = pool.strict_bool(clear, "clear", False)
        force_overwrite_draft = pool.strict_bool(force_overwrite_draft, "force_overwrite_draft", False)

        def _do(p):
            if clear and not force_overwrite_draft:
                probe = pool.inspect_page_draft(p, selector=selector, frame=frame, include_active=True)
                if not probe["probe_ok"]:
                    raise ChromeAgentError(
                        "composer draft check failed; Draft Guard failed closed and refused to clear field "
                        "(pass force_overwrite_draft to override)",
                        "draft_unreadable",
                    )
                if probe["has_draft"]:
                    raise ChromeAgentError(
                        "unsent draft (%d chars) in target field; Draft Guard refused to overwrite "
                        "(pass force_overwrite_draft to overwrite)" % probe["draft_chars"],
                        "draft_conflict",
                    )
            elif clear and selector is None:
                p.evaluate("(() => { const el = document.activeElement; if (!el) return false;"
                           " if ('value' in el && typeof el.value === 'string') { el.value = ''; return true; }"
                           " if (el.isContentEditable) { el.textContent = ''; return true; }"
                           " return false; })()", frame=frame)
            return p.type_text(text, selector, frame, submit, clear)

        tid, res = self._with_page(target, _do)
        return {"id": tid, **res}

    def inspect_draft(self, target=None, selector=None, frame=None):
        selector = pool.strict_optional_str(selector, "selector")
        frame = pool.strict_optional_str(frame, "frame")
        tid, probe = self._with_page(target, lambda p: pool.inspect_page_draft(p, selector=selector, frame=frame))
        return {"id": tid, **probe}

    # -- pre-warmed pool & 145s async tasks ----------------------------------------------
    def prepare_pool(self, url="about:blank", count=1, profile=None, ttl_seconds=pool.DEFAULT_POOL_TTL):
        return pool.prepare_pool(self, url=url, count=count, profile=profile, ttl_seconds=ttl_seconds)

    def pool_status(self, profile=None):
        return pool.pool_status(self, profile=profile)

    def clean_pool(self, profile=None, expired_only=False, dry_run=False, force_clear_draft=False):
        return pool.clean_pool(self, profile=profile, expired_only=expired_only, dry_run=dry_run,
                               force_clear_draft=force_clear_draft)

    def dispatch(self, prompt, **kwargs):
        return pool.dispatch_task(self, prompt, **kwargs)

    def followup(self, prompt, **kwargs):
        return pool.followup_task(self, prompt, **kwargs)

    def task_status(self, task_id=None, list_all=False, include_text=False):
        return pool.task_status(self, task_id=task_id, list_all=list_all, include_text=include_text)

    def _run_task_worker(self, spec_path):
        return pool.converge_turn_worker(self, spec_path)

    def shot(self, path=None, target=None, full_page=False, overwrite=False, confine=False):
        """confine=True (used by the MCP server): only a plain file name inside <home>/shots."""
        if path and confine:
            name = Path(path).name
            if name != str(path) or name in ("", ".", ".."):
                raise ChromeAgentError("screenshot path must be a plain file name; it is saved in %s"
                                       % (self.s.home / "shots"), "bad_args")
            path = self.s.home / "shots" / name
        elif path:
            path = Path(path).expanduser()
        else:
            path = self.s.home / "shots" / ("shot-%s.png" % time.strftime("%Y%m%d-%H%M%S"))
        suffix = path.suffix.lower()
        if suffix not in (".png", ".jpg", ".jpeg"):
            raise ChromeAgentError("screenshot path must end with .png, .jpg or .jpeg", "bad_args")
        if path.exists() and not overwrite:
            raise ChromeAgentError("%s exists; pass overwrite to replace it" % path, "exists")
        fmt = "png" if suffix == ".png" else "jpeg"
        tid, data = self._with_page(target, lambda p: p.screenshot(fmt, full_page))
        if path.parent == self.s.home / "shots":
            private_dir(path.parent)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        if not IS_WINDOWS:
            os.chmod(path, 0o600)
        self.last_shot = data
        return {"id": tid, "path": str(path), "bytes": len(data), "format": fmt}

    # -- diagnostics ---------------------------------------------------------------------
    def doctor(self):
        checks = []

        def add(name, ok, detail=""):
            checks.append({"check": name, "ok": bool(ok), "detail": detail})
        add("python>=3.10", sys.version_info >= (3, 10), sys.version.split()[0])
        add("platform", True, sys.platform)
        try:
            add("chrome found", True, find_chrome(self.s.chrome_path))
        except ChromeAgentError as exc:
            add("chrome found", False, str(exc))
        add("host is loopback", self.s.host == LOOPBACK, self.s.host)
        try:
            self.s.home.mkdir(parents=True, exist_ok=True)
            probe = self.s.home / ".write-test"
            probe.write_text("ok")
            probe.unlink()
            add("home writable", True, str(self.s.home))
        except OSError as exc:
            add("home writable", False, str(exc))
        st = self.status()
        if st.get("running"):
            listeners = listener_addresses(self.s.port)
            add("chrome-agent running", True, "pid %s" % st.get("pid"))
            lo = loopback_only(listeners)
            add("cdp listens on loopback only", lo is True,
                ", ".join(listeners) if listeners else "could not read the listening sockets (unverified)")
        elif st.get("port_in_use_by_other"):
            add("port free", False, "port %d is used by another program" % self.s.port)
        else:
            add("port free", True, "port %d" % self.s.port)
        return {"ok": all(c["ok"] for c in checks), "checks": checks, "settings": self.s.to_public_dict()}


def _posix_kill(pid):
    import signal
    try:
        os.kill(int(pid), signal.SIGTERM)
        return True
    except OSError:
        return False
