#!/usr/bin/env python3
"""Run every offline check: byte-compile, unit tests (mock CDP, CLI JSON contract, MCP stdio contract,
platform parameters, safety boundaries) and the sanitization scan. No browser is started.

    python scripts/test_all.py [-v]

Prints a JSON summary as the last line; exit code 0 only if everything passed.
"""
import compileall
import io
import json
import os
import subprocess
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "tests"))


def main():
    verbose = "-v" in sys.argv
    t0 = time.time()
    summary = {}
    quiet = io.StringIO()
    ok_compile = all(compileall.compile_dir(os.path.join(ROOT, d), quiet=1, force=True, legacy=False)
                     for d in ("src", "scripts", "tests"))
    summary["compile"] = ok_compile
    suite = unittest.defaultTestLoader.discover(os.path.join(ROOT, "tests"), top_level_dir=os.path.join(ROOT, "tests"))
    stream = sys.stderr if verbose else quiet
    result = unittest.TextTestRunner(stream=stream, verbosity=2 if verbose else 1).run(suite)
    summary["tests_run"] = result.testsRun
    summary["failures"] = len(result.failures)
    summary["errors"] = len(result.errors)
    summary["skipped"] = len(result.skipped)
    for case, tb in result.failures + result.errors:
        sys.stderr.write("\n=== %s\n%s\n" % (case.id(), tb))
    kwargs = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
    san = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "verify_sanitize.py")],
                         capture_output=True, text=True, encoding="utf-8", **kwargs)
    summary["sanitize"] = san.stdout.strip().splitlines()[0] if san.stdout.strip() else san.stderr.strip()
    summary["sanitize_ok"] = san.returncode == 0
    summary["seconds"] = round(time.time() - t0, 1)
    summary["ok"] = ok_compile and result.wasSuccessful() and san.returncode == 0
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
