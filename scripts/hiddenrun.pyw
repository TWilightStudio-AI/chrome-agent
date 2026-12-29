"""hiddenrun.pyw - run a console program with no visible window, wait for it, return its exit code.

Run it with pythonw.exe (a GUI-subsystem interpreter, so the launcher itself has no console):
    pythonw.exe -I hiddenrun.pyw <program> [arguments...]

Why: when Windows Terminal is the default terminal, every console program a scheduled task starts
opens a terminal window -- even "powershell -WindowStyle Hidden". CREATE_NO_WINDOW (0x08000000)
gives the child a console with no window, and every descendant that inherits it stays hidden.
A script run by the signed pythonw.exe avoids shipping an unsigned launcher executable that
Smart App Control might block.

Everything on the raw command line after this script's own path is handed to CreateProcess
untouched, so quoting is exactly what the program would have seen if started directly.
Start failures go to hiddenrun_errors.log next to this file (there is no console to print to).
"""
import ctypes
import datetime
import os
import subprocess

CREATE_NO_WINDOW = 0x08000000
HERE = os.path.dirname(os.path.abspath(__file__))


def log(message):
    try:
        with open(os.path.join(HERE, "hiddenrun_errors.log"), "a", encoding="utf-8") as f:
            f.write(datetime.datetime.now().isoformat() + " " + message + "\n")
    except OSError:
        pass


def command_after_self(cmdline, me=None):
    """Return what follows this script's path token, split with the C runtime argv[0] rule
    (quotes toggle, a space or tab outside quotes ends the token)."""
    me = os.path.normcase(os.path.abspath(me or __file__))
    i, n = 0, len(cmdline)
    while i < n:
        while i < n and cmdline[i] in " \t":
            i += 1
        start, quoted = i, False
        while i < n and (quoted or cmdline[i] not in " \t"):
            if cmdline[i] == '"':
                quoted = not quoted
            i += 1
        token = cmdline[start:i].replace('"', "")
        if token and os.path.normcase(os.path.abspath(token)) == me:
            return cmdline[i:].lstrip(" \t")
    return ""


def main():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCommandLineW.restype = ctypes.c_wchar_p
    command = command_after_self(kernel32.GetCommandLineW() or "")
    if not command:
        log("no command given")
        return 87
    try:
        child = subprocess.Popen(command, creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL)
    except OSError as exc:
        log("start failed (%s %s): %s" % (getattr(exc, "winerror", None), exc.strerror, command))
        return getattr(exc, "winerror", None) or 1
    return child.wait()


if __name__ == "__main__":
    code = main()
    # ExitProcess keeps the full 32-bit exit code (sys.exit would mangle values above 2**31).
    k32 = ctypes.WinDLL("kernel32")
    k32.ExitProcess.argtypes = [ctypes.c_uint]
    k32.ExitProcess(code & 0xFFFFFFFF)
