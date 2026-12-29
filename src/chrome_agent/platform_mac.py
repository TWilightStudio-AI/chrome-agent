"""macOS helpers: Aqua LaunchAgent for the keepalive loop, display bounds and edge parking.

A LaunchAgent runs inside the logged-in Aqua session, so Chrome gets a real window server
connection (no "headless" fingerprint) while ``open -g`` keeps it from coming to the front.
Windows are parked past the right edge of all displays with ``Browser.setWindowBounds`` --
CDP only, no Accessibility permission required.
"""
import os
import plistlib
import subprocess
import sys
from pathlib import Path

LABEL_DEFAULT = "io.github.chrome-agent.keepalive"


def _default_home():
    from .config import default_home  # honours CHROME_AGENT_HOME
    return default_home()


def validate_label(label):
    import re
    if not isinstance(label, str) or not re.match(r"^[A-Za-z0-9._-]{1,128}$", label) or label.startswith("."):
        from .config import ChromeAgentError
        raise ChromeAgentError("label may only contain letters, digits, '.', '_' and '-'", "bad_args")
    return label


def launch_agent_path(label=LABEL_DEFAULT):
    validate_label(label)
    return Path.home() / "Library" / "LaunchAgents" / ("%s.plist" % label)


def launch_agent_plist(program_args, interval_seconds=300, label=LABEL_DEFAULT, log_dir=None, working_dir=None):
    """Plist bytes for a per-user LaunchAgent limited to the Aqua session."""
    log_dir = Path(log_dir) if log_dir else _default_home() / "logs"
    body = {
        "Label": label,
        "ProgramArguments": [str(a) for a in program_args],
        "RunAtLoad": True,
        "StartInterval": max(60, int(interval_seconds)),
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "StandardOutPath": str(log_dir / "keepalive.out.log"),
        "StandardErrorPath": str(log_dir / "keepalive.err.log"),
    }
    if working_dir:
        body["WorkingDirectory"] = str(working_dir)
    return plistlib.dumps(body)


def background_launch_prefix():
    """Prefix for starting Chrome without activating it: open -g (background) -n (new instance)."""
    return ["/usr/bin/open", "-g", "-n", "-a"]


def display_bounds():
    """[(left, top, right, bottom)] for every active display, via CoreGraphics."""
    if sys.platform != "darwin":
        return []
    import ctypes as C

    class Point(C.Structure):
        _fields_ = [("x", C.c_double), ("y", C.c_double)]

    class Size(C.Structure):
        _fields_ = [("width", C.c_double), ("height", C.c_double)]

    class Rect(C.Structure):
        _fields_ = [("origin", Point), ("size", Size)]

    cg = C.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cg.CGDisplayBounds.argtypes = [C.c_uint32]
    cg.CGDisplayBounds.restype = Rect
    ids = (C.c_uint32 * 32)()
    count = C.c_uint32()
    if cg.CGGetActiveDisplayList(len(ids), ids, C.byref(count)) or not count.value:
        return []
    out = []
    for i in range(count.value):
        r = cg.CGDisplayBounds(ids[i])
        out.append((r.origin.x, r.origin.y, r.origin.x + r.size.width, r.origin.y + r.size.height))
    return out


def parking_point(displays, margin=200):
    """A point just past the right edge of the right-most display (macOS refuses far negative x)."""
    if not displays:
        return (-7200, 0)
    right = max(d[2] for d in displays)
    top = min(d[1] for d in displays)
    return (int(right + margin), int(top))


def intersects(bounds, display):
    x, y, w, h = bounds["left"], bounds["top"], bounds["width"], bounds["height"]
    left, top, right, bottom = display
    return x < right and x + w > left and y < bottom and y + h > top


def is_parked(bounds, displays):
    return bool(displays) and not any(intersects(bounds, d) for d in displays)


def frontmost_pid():
    """PID of the frontmost Aqua application (0 if unknown)."""
    if sys.platform != "darwin":
        return 0
    try:
        out = subprocess.run(["/usr/bin/lsappinfo", "front"], capture_output=True, text=True, timeout=5).stdout
        asn = out.strip()
        if not asn:
            return 0
        info = subprocess.run(["/usr/bin/lsappinfo", "info", "-only", "pid", asn],
                              capture_output=True, text=True, timeout=5).stdout
        digits = "".join(c for c in info.split("=")[-1] if c.isdigit())
        return int(digits) if digits else 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0


def install_launch_agent(plist_bytes, label=LABEL_DEFAULT):
    path = launch_agent_path(label)
    path.parent.mkdir(parents=True, exist_ok=True)
    (_default_home() / "logs").mkdir(parents=True, exist_ok=True)
    path.write_bytes(plist_bytes)
    os.chmod(path, 0o644)
    uid = os.getuid()
    subprocess.run(["/bin/launchctl", "bootout", "gui/%d/%s" % (uid, label)], capture_output=True)
    r = subprocess.run(["/bin/launchctl", "bootstrap", "gui/%d" % uid, str(path)], capture_output=True, text=True)
    return {"ok": r.returncode == 0, "path": str(path), "output": (r.stdout or r.stderr).strip()[:500]}


def uninstall_launch_agent(label=LABEL_DEFAULT):
    path = launch_agent_path(label)
    r = subprocess.run(["/bin/launchctl", "bootout", "gui/%d/%s" % (os.getuid(), label)],
                       capture_output=True, text=True)
    if path.exists():
        path.unlink()
    return {"ok": True, "path": str(path), "output": (r.stdout or r.stderr).strip()[:500]}
