"""Configuration, defaults and the loopback safety boundary.

Precedence (later wins): built-in defaults < config file < environment < command-line flags.
The CDP host is *always* 127.0.0.1; there is deliberately no option to change it.
"""
import json
import os
import re
import sys
from pathlib import Path

LOOPBACK = "127.0.0.1"
DEFAULT_PORT = 9222
DEFAULT_PROFILE = "Default"
OFFSCREEN_POINT = (-7200, 0)
ONSCREEN_POINT = (120, 80)  # used by the explicit `show` command only
DEFAULT_WINDOW_SIZE = (1280, 800)

# Chrome's three anti-throttling switches: background/occluded pages keep running timers,
# requestAnimationFrame and a "visible" visibilityState.
ANTI_THROTTLE_FLAGS = (
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-background-timer-throttling",
)

# Profile directory names Chrome itself uses ("Default", "Profile 1", ...) plus simple custom names.
_PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,63}$")


class ChromeAgentError(RuntimeError):
    """An error with a stable machine-readable code (used by the CLI and the MCP server)."""

    def __init__(self, message, code="error"):
        super().__init__(message)
        self.code = code


def default_home():
    """Per-user state folder: ~/.chrome-agent (override with CHROME_AGENT_HOME)."""
    env = os.environ.get("CHROME_AGENT_HOME")
    return Path(env).expanduser() if env else Path.home() / ".chrome-agent"


def default_chrome_candidates():
    if sys.platform == "win32":
        roots = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        return [str(Path(r) / "Google" / "Chrome" / "Application" / "chrome.exe") for r in roots if r]
    if sys.platform == "darwin":
        return ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
    return ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/opt/google/chrome/chrome",
            "/usr/bin/chromium", "/usr/bin/chromium-browser"]


def find_chrome(explicit=None):
    for candidate in ([explicit] if explicit else []) + default_chrome_candidates():
        if candidate and Path(candidate).is_file():
            return str(Path(candidate))
    raise ChromeAgentError("Google Chrome was not found; set chrome_path in the config file", "chrome_not_found")


def validate_port(port):
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise ChromeAgentError("port must be an integer", "bad_args") from None
    if not 1024 <= port <= 65535:
        raise ChromeAgentError("port must be between 1024 and 65535", "bad_args")
    return port


def validate_profile(name):
    if not isinstance(name, str) or not _PROFILE_RE.match(name) or name in (".", ".."):
        raise ChromeAgentError("profile must be a Chrome profile directory name such as "
                               "'Default' or 'Profile 2'", "bad_args")
    return name


def validate_host(host):
    if host not in (None, LOOPBACK):
        raise ChromeAgentError("chrome-agent only talks to 127.0.0.1; remote CDP hosts are refused",
                               "unsafe_host")
    return LOOPBACK


def everyday_profile_roots():
    """Locations of the user's normal Chrome/Chromium profiles; chrome-agent never uses them."""
    home = Path.home()
    roots = [home / "Library" / "Application Support" / "Google" / "Chrome",
             home / "Library" / "Application Support" / "Chromium",
             home / ".config" / "google-chrome", home / ".config" / "chromium"]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots += [Path(local) / "Google" / "Chrome" / "User Data", Path(local) / "Chromium" / "User Data"]
    return roots


def validate_user_data_dir(path):
    """Refuse the everyday browser profile (or anything inside it): the agent must stay isolated."""
    path = Path(path).expanduser()
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path.absolute()
    low = str(resolved).replace("\\", "/").lower()
    for root in everyday_profile_roots():
        r = str(root.absolute()).replace("\\", "/").lower()
        if low == r or low.startswith(r + "/"):
            raise ChromeAgentError("user_data_dir points at your everyday Chrome profile; chrome-agent needs "
                                   "its own isolated folder", "unsafe_config")
    if "/google/chrome/user data" in low:
        raise ChromeAgentError("user_data_dir looks like an everyday Chrome profile folder", "unsafe_config")
    return path


def _pair(value, name):
    try:
        a, b = value
        return int(a), int(b)
    except (TypeError, ValueError):
        raise ChromeAgentError("%s must be a list of two integers" % name, "bad_config") from None


class Settings(object):
    """Resolved settings for one command."""

    def __init__(self, port=DEFAULT_PORT, user_data_dir=None, chrome_path=None, profile=DEFAULT_PROFILE,
                 mode="offscreen", window_size=DEFAULT_WINDOW_SIZE, offscreen_point=OFFSCREEN_POINT,
                 extra_args=(), home=None, allow_eval=True, profiles=None, config_path=None):
        self.home = Path(home).expanduser() if home else default_home()
        self.config_path = str(Path(config_path).expanduser().resolve()) if config_path else None
        self.port = validate_port(port)
        self.host = LOOPBACK
        self.user_data_dir = validate_user_data_dir(user_data_dir if user_data_dir else self.home / "user-data")
        self.chrome_path = chrome_path
        if profiles is not None and not isinstance(profiles, dict):
            raise ChromeAgentError("profiles must be an object of alias -> directory", "bad_config")
        self.profiles = dict(profiles or {})
        self.profile = self.resolve_profile(profile)
        if mode not in ("offscreen", "headless"):
            raise ChromeAgentError("mode must be 'offscreen' or 'headless'", "bad_args")
        self.mode = mode
        self.window_size = _pair(window_size, "window_size")
        self.offscreen_point = _pair(offscreen_point, "offscreen_point")
        self.extra_args = list(_safe_extra_args(extra_args))
        self.allow_eval = bool(allow_eval)

    def resolve_profile(self, name):
        """Alias from the config ("work") -> Chrome profile directory ("Profile 1"), validated."""
        if name in self.profiles:
            entry = self.profiles[name]
            name = entry.get("directory") if isinstance(entry, dict) else entry
        if not isinstance(name, str):
            raise ChromeAgentError("profile alias must map to a directory name", "bad_config")
        return validate_profile(name)

    @property
    def state_file(self):
        return self.home / "state" / ("browser-%d.json" % self.port)

    @property
    def tabs_file(self):
        return self.home / "state" / ("tabs-%d.json" % self.port)

    @property
    def health_file(self):
        return self.home / "state" / ("health-%d.json" % self.port)

    @property
    def pool_file(self):
        return self.home / "state" / ("pool-%d.json" % self.port)

    @property
    def pool_lock_file(self):
        return self.home / "state" / ("pool-%d.lock" % self.port)

    @property
    def tasks_dir(self):
        return self.home / "state" / ("tasks-%d" % self.port)

    def to_public_dict(self):
        return {"port": self.port, "host": self.host, "user_data_dir": str(self.user_data_dir),
                "profile": self.profile, "mode": self.mode, "home": str(self.home),
                "window_size": list(self.window_size), "offscreen_point": list(self.offscreen_point)}


_FORBIDDEN_EXTRA = ("--remote-debugging-address", "--remote-debugging-port", "--remote-debugging-pipe",
                    "--user-data-dir", "--remote-allow-origins")


def _safe_extra_args(args):
    for arg in args or ():
        if not isinstance(arg, str) or not arg.startswith("--"):
            raise ChromeAgentError("extra_args entries must be strings starting with --", "bad_config")
        if arg.split("=", 1)[0].lower() in _FORBIDDEN_EXTRA:
            raise ChromeAgentError("extra_args may not override %s" % arg.split("=", 1)[0], "unsafe_config")
        yield arg


def load_config_file(path):
    if not path:
        candidate = default_home() / "config.json"
        if not candidate.is_file():
            return {}
        path = candidate
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except FileNotFoundError:
        raise ChromeAgentError("config file not found: %s" % path, "bad_config") from None
    except ValueError as exc:
        raise ChromeAgentError("config file is not valid JSON: %s" % exc, "bad_config") from None
    if not isinstance(data, dict):
        raise ChromeAgentError("config file must contain a JSON object", "bad_config")
    validate_host(data.get("host"))
    return data


def resolve(config_path=None, port=None, profile=None, mode=None, user_data_dir=None, home=None):
    data = load_config_file(config_path)
    env_port = os.environ.get("CHROME_AGENT_PORT")
    chosen = profile or data.get("default_profile") or DEFAULT_PROFILE
    resolved_home = home or os.environ.get("CHROME_AGENT_HOME") or data.get("home")
    return Settings(
        port=port if port is not None else (env_port or data.get("port", DEFAULT_PORT)),
        user_data_dir=user_data_dir or os.environ.get("CHROME_AGENT_USER_DATA_DIR") or data.get("user_data_dir"),
        chrome_path=data.get("chrome_path"),
        profile=chosen,
        mode=mode or data.get("mode", "offscreen"),
        window_size=data.get("window_size", DEFAULT_WINDOW_SIZE),
        offscreen_point=data.get("offscreen_point", OFFSCREEN_POINT),
        extra_args=data.get("extra_args", ()),
        home=resolved_home,
        allow_eval=data.get("allow_eval", True),
        profiles=data.get("profiles") or {},
        config_path=config_path,
    )
