"""Sign-in hand-over: show/hide window bounds, OAuth popup handling after a click (mock CDP)."""
import ast
import os
import unittest
from unittest import mock

from test_agent import Fixture

from chrome_agent import agent as agent_mod
from chrome_agent.config import OFFSCREEN_POINT, ONSCREEN_POINT, ChromeAgentError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAIN = "AAAA1111BBBB2222CCCC3333DDDD4444"
OTHER = "EEEE5555FFFF6666AAAA7777BBBB8888"
POPUP = "9999000011112222333344445555AAAA"


class Windows(object):
    """Fake window table; a mouse release can open a new page."""

    def __init__(self, opens=None, popup_window=50):
        self.pages = [{"targetId": MAIN, "type": "page", "url": "https://example.com/"},
                      {"targetId": OTHER, "type": "page", "url": "about:blank"}]
        self.window_of = {MAIN: 5, OTHER: 6, POPUP: popup_window}
        self.opens = opens
        self.moves = []

    def handlers(self):
        def targets(params, msg):
            return {"targetInfos": list(self.pages)}

        def window(params, msg):
            return {"windowId": self.window_of[params["targetId"]], "bounds": {}}

        def set_bounds(params, msg):
            if "left" in params["bounds"]:
                self.moves.append((params["windowId"], params["bounds"]["left"], params["bounds"]["top"]))
            return {}

        def mouse(params, msg):
            if params["type"] == "mouseReleased" and self.opens:
                self.pages.append(dict(self.opens, targetId=POPUP, type="page"))
                self.opens = None
            return {}
        return {"Target.getTargets": targets, "Browser.getWindowForTarget": window,
                "Browser.setWindowBounds": set_bounds, "Input.dispatchMouseEvent": mouse}


def fixture(windows, **kw):
    f = Fixture(**kw)
    plain = f._sock

    def sock(url):
        s = plain(url)
        s.handlers.update(windows.handlers())
        return s
    f._sock = sock
    return f


class ShowHideTests(unittest.TestCase):
    def test_show_moves_only_that_window_on_screen(self):
        w = Windows()
        f = fixture(w, owned={MAIN: {"opened": 1}})
        with f.http():
            res = f.agent.show()
        self.assertEqual(res["id"], MAIN)
        self.assertEqual(w.moves, [(5,) + ONSCREEN_POINT])
        self.assertNotIn("Page.bringToFront", f.all_methods())
        self.assertNotIn("Target.activateTarget", f.all_methods())

    def test_hide_one_and_all(self):
        w = Windows()
        f = fixture(w)
        with f.http(), mock.patch.object(agent_mod, "IS_MAC", False):
            f.agent.hide(target="EEEE55")
            self.assertEqual(w.moves, [(6,) + OFFSCREEN_POINT])
            del w.moves[:]
            res = f.agent.hide()
        self.assertEqual(sorted(w.moves), [(5,) + OFFSCREEN_POINT, (6,) + OFFSCREEN_POINT])
        self.assertTrue(res["hidden"])
        self.assertEqual(len(res["windows"]), 2)

    def test_hide_reports_failure(self):
        f = Fixture()
        plain = f._sock

        def sock(url):
            s = plain(url)
            s.handlers["Browser.getWindowForTarget"] = {"__error__": "gone"}
            return s
        f._sock = sock
        with f.http(), self.assertRaises(ChromeAgentError):
            f.agent.hide()

    def test_headless_has_no_window(self):
        f = Fixture()
        f.settings.mode = "headless"
        for op in (f.agent.show, f.agent.hide):
            with self.assertRaises(ChromeAgentError) as cm:
                op()
            self.assertEqual(cm.exception.code, "unsupported")

    def test_show_refuses_foreign_browser(self):
        f = Fixture()
        with f.http("ws://127.0.0.1:1/devtools/browser/other"), self.assertRaises(ChromeAgentError) as cm:
            f.agent.show()
        self.assertEqual(cm.exception.code, "not_ours")

    def test_onscreen_point_is_used_by_show_only(self):
        src = os.path.join(ROOT, "src", "chrome_agent")
        users = []
        for name in sorted(os.listdir(src)):
            if not name.endswith(".py") or name == "config.py":
                continue
            with open(os.path.join(src, name), encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
            for fn in ast.walk(tree):
                if isinstance(fn, ast.FunctionDef) and any(
                        isinstance(n, ast.Name) and n.id == "ONSCREEN_POINT" for n in ast.walk(fn)):
                    users.append((name, fn.name))
        self.assertEqual(users, [("agent.py", "show")])


@mock.patch.object(agent_mod, "CLICK_SETTLE", 0.2)
@mock.patch.object(agent_mod, "IS_MAC", False)
class PopupTests(unittest.TestCase):
    OAUTH = {"url": "https://accounts.google.com/o/oauth2/auth", "openerId": MAIN}

    def click(self, windows):
        f = fixture(windows, owned={MAIN: {"opened": 1}})
        with f.http():
            return f, f.agent.click("#sso")

    def test_popup_is_listed_and_parked(self):
        w = Windows(opens=self.OAUTH)
        f, res = self.click(w)
        self.assertEqual(res["new_tabs"], [{"id": POPUP, "url": self.OAUTH["url"], "opener": MAIN}])
        self.assertEqual(w.moves, [(50,) + OFFSCREEN_POINT])
        with f.http():
            tabs = {t["id"]: t for t in f.agent.tabs()}
            self.assertEqual(tabs[POPUP]["opener"], MAIN)
            self.assertFalse(tabs[POPUP]["owned"])
            self.assertIsNone(tabs[MAIN]["opener"])
            # commands without --target go back to the tab chrome-agent opened
            self.assertEqual(f.agent.eval("1")["id"], MAIN)

    def test_new_tab_in_the_same_window_leaves_the_window_alone(self):
        w = Windows(opens=self.OAUTH, popup_window=5)
        _, res = self.click(w)
        self.assertEqual(len(res["new_tabs"]), 1)
        self.assertEqual(w.moves, [])

    def test_same_tab_redirect_has_no_new_tabs(self):
        _, res = self.click(Windows())
        self.assertEqual(res["new_tabs"], [])


class DocsTests(unittest.TestCase):
    def test_readme_en_matches_readme(self):
        with open(os.path.join(ROOT, "README.md"), "rb") as a, open(os.path.join(ROOT, "README.en.md"), "rb") as b:
            self.assertEqual(a.read(), b.read())


if __name__ == "__main__":
    unittest.main()
