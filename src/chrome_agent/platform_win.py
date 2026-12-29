"""Windows helpers: windowless process creation, process identity checks and a hidden
Task Scheduler entry for the keepalive loop.

Why CREATE_NO_WINDOW: on machines where Windows Terminal is the default terminal, every console
program started by a scheduled task opens a terminal window -- even ``powershell -WindowStyle Hidden``.
``CREATE_NO_WINDOW`` (0x08000000) gives the child a console without a window, and every descendant
inherits it. The scheduled task therefore runs the signed ``pythonw.exe`` (no console of its own),
which in turn starts children with ``CREATE_NO_WINDOW``.
"""
import os
import subprocess
import sys
from xml.sax.saxutils import escape

CREATE_NO_WINDOW = 0x08000000
SW_SHOWNOACTIVATE = 4
SW_HIDE = 0
STARTF_USESHOWWINDOW = 0x00000001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
TASK_NAME_DEFAULT = "chrome-agent-keepalive"


def hidden_popen_kwargs(show=SW_SHOWNOACTIVATE):
    """kwargs for subprocess.Popen that never create a console window and never activate the
    first top-level window (STARTUPINFO.wShowWindow = SW_SHOWNOACTIVATE)."""
    if sys.platform != "win32":
        return {}
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= STARTF_USESHOWWINDOW
    startup.wShowWindow = show
    return {"creationflags": CREATE_NO_WINDOW, "startupinfo": startup}


def quiet_run(args, timeout=15, **kwargs):
    """subprocess.run with no console window, stdin closed and text output captured."""
    options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                   timeout=timeout, text=True, encoding="utf-8", errors="replace")
    if sys.platform == "win32":
        options["creationflags"] = CREATE_NO_WINDOW
    options.update(kwargs)
    return subprocess.run(args, **options)


def _kernel32():
    import ctypes
    from ctypes import wintypes as W
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = W.HANDLE
    k32.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
    k32.GetExitCodeProcess.argtypes = [W.HANDLE, ctypes.POINTER(W.DWORD)]
    k32.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, ctypes.POINTER(W.DWORD)]
    k32.GetProcessTimes.argtypes = [W.HANDLE] + [ctypes.POINTER(W.FILETIME)] * 4
    k32.CloseHandle.argtypes = [W.HANDLE]
    return ctypes, W, k32


def process_info(pid):
    """{'alive', 'image', 'created'} for a pid, using only a limited-information handle."""
    if sys.platform != "win32":
        return None
    ctypes, W, k32 = _kernel32()
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return {"alive": False, "image": None, "created": None}
    try:
        code = W.DWORD()
        alive = bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == STILL_ACTIVE
        size = W.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        image = buf.value if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)) else None
        times = [W.FILETIME() for _ in range(4)]
        created = None
        if k32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
            created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        return {"alive": alive, "image": image, "created": created}
    finally:
        k32.CloseHandle(handle)


def terminate_tree(pid):
    """Terminate exactly this pid and its children (taskkill /T), windowless."""
    return quiet_run([os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "System32", "taskkill.exe"),
                      "/PID", str(int(pid)), "/T", "/F"]).returncode == 0


def pythonw_path(python=None):
    python = python or sys.executable
    folder, name = os.path.split(python)
    candidate = os.path.join(folder, "pythonw.exe")
    return candidate if os.path.isfile(candidate) else python


def task_xml(command, arguments, interval_minutes=5, description="chrome-agent keepalive", working_dir=None):
    """Task Scheduler XML: run at logon and every N minutes in the interactive session,
    no window, never wake the machine, at most one instance."""
    interval = max(1, int(interval_minutes))
    workdir = "<WorkingDirectory>%s</WorkingDirectory>" % escape(str(working_dir)) if working_dir else ""
    return ("""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>%s</Description></RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><Repetition><Interval>PT%dM</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition></LogonTrigger>
  </Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <WakeToRun>false</WakeToRun>
    <Hidden>true</Hidden>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author"><Exec><Command>%s</Command><Arguments>%s</Arguments>%s</Exec></Actions>
</Task>
""" % (escape(description), interval, escape(command), escape(arguments), workdir))


def quote_arg(arg):
    """Quote one argument for a Windows command line (CommandLineToArgvW rules)."""
    arg = str(arg)
    if arg and not any(c in arg for c in ' \t"'):
        return arg
    out, backslashes = ['"'], 0
    for c in arg:
        if c == "\\":
            backslashes += 1
            continue
        if c == '"':
            out.append("\\" * (backslashes * 2 + 1) + '"')
        else:
            out.append("\\" * backslashes + c)
        backslashes = 0
    out.append("\\" * (backslashes * 2) + '"')
    return "".join(out)


def validate_task_name(name):
    import re
    if not isinstance(name, str) or not re.match(r"^[A-Za-z0-9._-]{1,128}$", name):
        from .config import ChromeAgentError
        raise ChromeAgentError("task name may only contain letters, digits, '.', '_' and '-'", "bad_args")
    return name


def schtasks():
    return os.path.join(os.environ.get("SystemRoot", "C:\\Windows"), "System32", "schtasks.exe")


def install_task(xml_text, name=TASK_NAME_DEFAULT, folder=None):
    import tempfile
    validate_task_name(name)
    fd, path = tempfile.mkstemp(suffix=".xml", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-16") as f:
            f.write(xml_text)
        r = quiet_run([schtasks(), "/Create", "/TN", name, "/XML", path, "/F"], timeout=30)
        return {"ok": r.returncode == 0, "output": (r.stdout or r.stderr).strip()[:500]}
    finally:
        os.unlink(path)


def uninstall_task(name=TASK_NAME_DEFAULT):
    validate_task_name(name)
    r = quiet_run([schtasks(), "/Delete", "/TN", name, "/F"], timeout=30)
    return {"ok": r.returncode == 0, "output": (r.stdout or r.stderr).strip()[:500]}
