"""Static guarantees: every Python file parses, no shell=True, no wildcard binds, no focus-stealing
calls, sanitizer positive controls, packaging metadata."""
import ast
import hashlib
import importlib.util
import os
import re
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def py_files():
    for base in ("src", "scripts", "tests"):
        for dirpath, _, files in os.walk(os.path.join(ROOT, base)):
            for f in files:
                if f.endswith((".py", ".pyw")):
                    yield os.path.join(dirpath, f)


def load_sanitizer():
    spec = importlib.util.spec_from_file_location("verify_sanitize", os.path.join(ROOT, "scripts", "verify_sanitize.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class StaticTests(unittest.TestCase):
    def test_all_python_parses(self):
        files = list(py_files())
        self.assertGreater(len(files), 10)
        for path in files:
            with open(path, encoding="utf-8") as f:
                ast.parse(f.read(), path)

    def test_no_shell_true_or_os_system(self):
        for path in py_files():
            if os.path.basename(path) == "test_static.py":
                continue
            tree = ast.parse(open(path, encoding="utf-8").read())
            for node in ast.walk(tree):
                if isinstance(node, ast.keyword) and node.arg == "shell":
                    self.assertFalse(getattr(node.value, "value", False), path)
                if isinstance(node, ast.Attribute) and node.attr in ("system", "popen") and \
                        getattr(node.value, "id", "") == "os":
                    self.fail("os.%s in %s" % (node.attr, path))

    def test_src_never_binds_wildcard_or_steals_focus(self):
        src = os.path.join(ROOT, "src", "chrome_agent")
        for name in os.listdir(src):
            if not name.endswith(".py"):
                continue
            text = open(os.path.join(src, name), encoding="utf-8").read()
            # the only allowed occurrence: netstat's wildcard *foreign* address used to spot listeners
            self.assertNotIn("0.0.0.0", text.replace('"0.0.0.0:0"', ""), name)
            self.assertNotIn("bringToFront", text.replace("no Page.bringToFront", ""), name)
            self.assertNotIn("activateTarget", text, name)
            calls = re.findall(r"SetForegroundWindow\(", text)
            # only restore_foreground() may hand the focus *back* to the user's original window
            self.assertLessEqual(len(calls), 1, name)

    def test_pyproject_entry_points(self):
        text = open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8").read()
        self.assertIn('chrome-agent = "chrome_agent.cli:main"', text)
        self.assertIn('chrome-agent-mcp = "chrome_agent.mcp_server:main"', text)
        self.assertIn('name = "chrome-agent"', text)
        self.assertIn("dependencies = []", text)

    def test_license_is_mit(self):
        text = open(os.path.join(ROOT, "LICENSE"), encoding="utf-8").read()
        self.assertTrue(text.startswith("MIT License"))
        line = [l for l in text.splitlines() if l.startswith("Copyright")][0]
        self.assertEqual(hashlib.sha256(line.encode()).hexdigest(), load_sanitizer().LICENSE_LINE_SHA256)

    def test_required_files_exist(self):
        for rel in ("README.md", "README.en.md", "README.zh-TW.md", "CHANGELOG.md", "LICENSE",
                    "config.example.json", ".gitignore", "docs/ARCHITECTURE.md", "docs/SECURITY.md",
                    "skills/chrome-agent/SKILL.md", "scripts/verify_sanitize.py", "scripts/test_all.py",
                    "scripts/install_keepalive.py", "src/chrome_agent/cli.py", "src/chrome_agent/mcp_server.py",
                    "src/chrome_agent/pool.py"):
            self.assertTrue(os.path.isfile(os.path.join(ROOT, rel)), rel)


class SanitizerTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_sanitizer()
        self.tmp = tempfile.mkdtemp()
        shutil.copy(os.path.join(ROOT, "LICENSE"), os.path.join(self.tmp, "LICENSE"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_clean_tree_passes(self):
        self.write("ok.md", "See https://example.com and user@example.com on 127.0.0.1:9222.\n")
        self.assertEqual(self.mod.scan(self.tmp)["findings"], [])

    def test_positive_controls(self):
        planted = {
            "email": "mail someone@" + "gmail.com",
            "private-ip-192": "host 192." + "168.1.20",
            "private-ip-10": "host 10." + "1.2.3",
            "cgnat-ip-100": "host 100." + "100.1.2",
            "windows-user-path": "C:" + "\\Users\\alice\\x",
            "non-system-drive-path": "E:" + "\\data\\x",
            "macos-user-path": "/Users/" + "alice/x",
            "api-key": "sk-" + "A" * 24,
            "private-key": "-----BEGIN " + "PRIVATE KEY-----",
            "cookie": "SAPISID" + "=abc",
        }
        for i, (rule, text) in enumerate(planted.items()):
            self.write("f%d.txt" % i, text + "\n")
        rules = {f["rule"] for f in self.mod.scan(self.tmp)["findings"]}
        for rule in planted:
            self.assertIn(rule, rules)

    def test_hashed_denylist_hits_without_plaintext(self):
        # the hash of a denied token is in the list; we only check the mechanism with a synthetic token
        token = "zzplantedtoken"
        self.mod.DENY_HASHES = self.mod.DENY_HASHES | {self.mod.token_hash(token)}
        self.write("x.py", "value = '%s_suffix'\n" % token)
        hits = [f for f in self.mod.scan(self.tmp)["findings"] if f["rule"] == "denied-name"]
        self.assertTrue(hits)
        self.assertNotIn(token, hits[0]["match"])  # masked in the report

    def test_binary_and_license_checks(self):
        with open(os.path.join(self.tmp, "shot.png"), "wb") as f:
            f.write(b"\x89PNG\x00\x00")
        rules = {f["rule"] for f in self.mod.scan(self.tmp)["findings"]}
        self.assertIn("binary-file", rules)
        self.write("LICENSE", "MIT License\n\nCopyright (c) 2026 Someone Else\n")
        rules = {f["rule"] for f in self.mod.scan(self.tmp)["findings"]}
        self.assertIn("license-check", rules)

    def test_extra_denylist(self):
        path = os.path.join(tempfile.mkdtemp(), "deny.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("# comment\nsecretword\n")
        self.write("y.md", "a SecretWord here\n")
        os.environ["CHROME_AGENT_EXTRA_DENYLIST"] = path
        try:
            rules = {f["rule"] for f in self.mod.scan(self.tmp)["findings"]}
        finally:
            del os.environ["CHROME_AGENT_EXTRA_DENYLIST"]
        self.assertIn("extra-denylist", rules)


if __name__ == "__main__":
    unittest.main()


class SanitizerSpellingTests(unittest.TestCase):
    def test_dash_dot_space_spellings(self):
        mod = load_sanitizer()
        mod.DENY_HASHES = mod.DENY_HASHES | {mod.token_hash("box_one"), mod.token_hash("boxone")}
        for text in ("host box-one here", "box.one", "Box One", "box_one"):
            self.assertTrue(mod.denied_tokens(text), text)
        self.assertEqual(mod.mask("secretvalue"), "se*********")
