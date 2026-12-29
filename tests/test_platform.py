"""Platform parameters: windowless process flags, off-screen SetWindowPos flags, Task Scheduler XML,
LaunchAgent plist, Windows argument quoting, hiddenrun command-line parsing, keepalive health."""
import importlib.util
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from chrome_agent import keepalive, offscreen, platform_mac, platform_win
from chrome_agent.config import ChromeAgentError, Settings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


class WindowsFlagTests(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(platform_win.CREATE_NO_WINDOW, 0x08000000)
        self.assertEqual(platform_win.SW_SHOWNOACTIVATE, 4)
        self.assertTrue(offscreen.OFFSCREEN_SWP_FLAGS & offscreen.SWP_NOACTIVATE)
        self.assertTrue(offscreen.OFFSCREEN_SWP_FLAGS & offscreen.SWP_NOZORDER)
        self.assertTrue(offscreen.OFFSCREEN_SWP_FLAGS & offscreen.SWP_NOSIZE)

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_hidden_popen_kwargs(self):
        kw = platform_win.hidden_popen_kwargs()
        self.assertEqual(kw["creationflags"] & 0x08000000, 0x08000000)
        self.assertEqual(kw["startupinfo"].wShowWindow, 4)
        self.assertTrue(kw["startupinfo"].dwFlags & 1)

    def test_rect_on_screen(self):
        screen = (0, 0, 1920, 1080)
        self.assertFalse(offscreen.rect_on_screen((-7200, 0, -5920, 800), screen))
        self.assertTrue(offscreen.rect_on_screen((100, 100, 900, 700), screen))
        self.assertTrue(offscreen.rect_on_screen((-100, 0, 50, 10), screen))

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_process_info_self(self):
        info = platform_win.process_info(os.getpid())
        self.assertTrue(info["alive"])
        self.assertTrue(info["image"].lower().endswith(".exe"))
        self.assertFalse(platform_win.process_info(0x7FFFFFF0)["alive"])


class TaskXmlTests(unittest.TestCase):
    def test_xml_is_valid_hidden_least_privilege_and_escaped(self):
        xml = platform_win.task_xml("C:\\Program Files\\Python\\pythonw.exe", '-I "a & b<c>" x', 7,
                                    working_dir="C:\\work & co")
        root = ET.fromstring(xml.replace('encoding="UTF-16"', ""))
        self.assertEqual(root.find(".//t:Hidden", NS).text, "true")
        self.assertEqual(root.find(".//t:RunLevel", NS).text, "LeastPrivilege")
        self.assertEqual(root.find(".//t:LogonType", NS).text, "InteractiveToken")
        self.assertEqual(root.find(".//t:Interval", NS).text, "PT7M")
        self.assertEqual(root.find(".//t:WakeToRun", NS).text, "false")
        self.assertEqual(root.find(".//t:MultipleInstancesPolicy", NS).text, "IgnoreNew")
        self.assertEqual(root.find(".//t:Arguments", NS).text, '-I "a & b<c>" x')
        self.assertEqual(root.find(".//t:WorkingDirectory", NS).text, "C:\\work & co")

    def test_quote_arg_roundtrip(self):
        samples = ["plain", "with space", 'quo"te', "trail\\", "C:\\Program Files\\x\\", 'a\\"b', "", "tab\there"]
        line = " ".join(platform_win.quote_arg(s) for s in samples)
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            CommandLineToArgvW = ctypes.windll.shell32.CommandLineToArgvW
            CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
            CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
            n = ctypes.c_int()
            argv = CommandLineToArgvW("prog.exe " + line, ctypes.byref(n))
            parsed = [argv[i] for i in range(1, n.value)]
            ctypes.windll.kernel32.LocalFree(argv)
            self.assertEqual(parsed, samples)
        else:
            self.assertIn('"with space"', line)

    def test_install_dry_run_plan(self):
        spec = importlib.util.spec_from_file_location("install_keepalive",
                                                      os.path.join(ROOT, "scripts", "install_keepalive.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        args = mod.argparse.Namespace(port=19400, config=None, cleanup_minutes=None, interval=5,
                                      name="t", label="l")
        plan = mod.plan(args)
        if sys.platform == "win32":
            self.assertTrue(plan["command"].lower().endswith("pythonw.exe") or plan["command"].lower().endswith(".exe"))
            self.assertIn("hiddenrun.pyw", plan["arguments"])
            self.assertIn("chrome_agent.keepalive", plan["arguments"])
            self.assertIn("19400", plan["arguments"])
        with self.assertRaises(ChromeAgentError):
            mod.keepalive_args(mod.argparse.Namespace(port=22, config=None, cleanup_minutes=None))


class MacTests(unittest.TestCase):
    def test_launch_agent_plist(self):
        data = plistlib.loads(platform_mac.launch_agent_plist(["/usr/bin/python3", "-m", "chrome_agent.keepalive"],
                                                              30, working_dir="/opt/x"))
        self.assertEqual(data["LimitLoadToSessionType"], "Aqua")
        self.assertEqual(data["StartInterval"], 60)  # clamped minimum
        self.assertEqual(data["ProcessType"], "Background")
        self.assertTrue(data["RunAtLoad"])
        self.assertEqual(data["WorkingDirectory"], "/opt/x")
        self.assertEqual(data["ProgramArguments"][1:], ["-m", "chrome_agent.keepalive"])

    def test_parking(self):
        displays = [(0, 0, 1440, 900), (1440, -200, 3360, 880)]
        x, y = platform_mac.parking_point(displays)
        self.assertGreater(x, 3360)
        bounds = {"left": x, "top": y, "width": 1280, "height": 800}
        self.assertTrue(platform_mac.is_parked(bounds, displays))
        self.assertFalse(platform_mac.is_parked({"left": 10, "top": 10, "width": 100, "height": 100}, displays))
        self.assertEqual(platform_mac.parking_point([]), (-7200, 0))

    def test_background_launch(self):
        self.assertEqual(platform_mac.background_launch_prefix()[:3], ["/usr/bin/open", "-g", "-n"])


class HiddenRunTests(unittest.TestCase):
    def load(self):
        path = os.path.join(ROOT, "scripts", "hiddenrun.pyw")
        spec = importlib.util.spec_from_loader("hiddenrun", loader=None)
        mod = importlib.util.module_from_spec(spec)
        mod.__dict__["__file__"] = path
        with open(path, encoding="utf-8") as f:
            code = f.read().split('if __name__ == "__main__":')[0]
        exec(compile(code, path, "exec"), mod.__dict__)
        return mod, path

    def test_command_after_self(self):
        mod, path = self.load()
        line = '"C:\\py\\pythonw.exe" -I "%s" "C:\\Program Files\\x.exe" --a "b c"' % path
        self.assertEqual(mod.command_after_self(line, path), '"C:\\Program Files\\x.exe" --a "b c"')
        self.assertEqual(mod.command_after_self("pythonw.exe other.py", path), "")
        self.assertEqual(mod.CREATE_NO_WINDOW, 0x08000000)

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_runs_hidden_and_returns_exit_code(self):
        mod, path = self.load()
        pythonw = platform_win.pythonw_path()
        r = subprocess.run([pythonw, "-I", path, sys.executable, "-c", "import sys; sys.exit(7)"],
                           timeout=60, creationflags=0x08000000)
        self.assertEqual(r.returncode, 7)


class KeepaliveTests(unittest.TestCase):
    def test_health_written_on_failure(self):
        s = Settings(port=19411, home=tempfile.mkdtemp())

        class A(object):
            def __init__(self):
                self.s = s

            def status(self):
                return {"running": False, "port_in_use_by_other": True}
        h = keepalive.run_once(A())
        self.assertFalse(h["ok"])
        self.assertEqual(h["code"], "port_in_use")
        with open(s.health_file, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["code"], "port_in_use")

    def test_health_starts_when_down(self):
        s = Settings(port=19412, home=tempfile.mkdtemp())
        state = {"running": False}

        class A(object):
            def __init__(self):
                self.s = s

            def status(self):
                return dict(state, pid=1 if state["running"] else None, tabs=1)

            def start(self):
                state["running"] = True
                return {"pid": 1, "foreground_unchanged": True, "loopback_only": True, "windows_docked": []}
        h = keepalive.run_once(A())
        self.assertTrue(h["ok"])
        self.assertEqual(h["action"], "started")


if __name__ == "__main__":
    unittest.main()
