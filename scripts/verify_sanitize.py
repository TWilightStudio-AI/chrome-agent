#!/usr/bin/env python3
"""Open-source sanitization scanner for this repository.

Fails (exit 1) if any file -- code, tests, docs, examples, file *names* included -- contains:
  * e-mail addresses (only @example.com/.org/.net are allowed), cookies or session headers
  * private / CGNAT IP addresses (10/8, 172.16/12, 192.168/16, 100.64/10)
  * personal absolute paths (C:\\Users\\<name>, /Users/<name>, /home/<name>, any non-C: drive path)
  * API keys, tokens, private keys
  * binary files (screenshots, cookies, databases) -- none belong in this repository.

LICENSE is the single allow-listed file: its exact copyright line is verified and removed before
the remaining text is scanned like every other file.

This public repository only ships generic format rules. Personal or environment-specific terms
(names, account aliases, host names, internal tool names) are not embedded here, not even as hashes:
before publishing, point CHROME_AGENT_EXTRA_DENYLIST=<file> at a private list kept outside the
repository (plain text, one term per line, case-insensitive substring match).

    python scripts/verify_sanitize.py [--root DIR] [--json]
"""
import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", "build", "dist", ".mypy_cache"}
SKIP_SUFFIXES = {".pyc", ".pyo"}
# sha256 of the one allowed copyright line (kept as a hash so this file holds no personal name)
LICENSE_LINE_SHA256 = "eab59624db3062853db696787380bc4bb783063da0afc7a4f707a86a4e3ed601"
SALT = "chrome-agent/sanitize/v1:"

# Intentionally empty: short private words can be brute-forced from their hashes, even salted ones.
# Keep personal or environment-specific terms outside the repository (CHROME_AGENT_EXTRA_DENYLIST).
DENY_HASHES = frozenset()

PATTERNS = [
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@(?!example\.(?:com|org|net)(?![A-Za-z0-9.-]))[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*"
                         r"\.[A-Za-z]{2,}")),
    ("link-local-ip", re.compile(r"(?<![\d.])169\.254\.\d{1,3}\.\d{1,3}(?![\d.])|\bfe80::[0-9a-f:]+", re.I)),
    ("private-ip-10", re.compile(r"(?<![\d.])10\.\d{1,3}\.\d{1,3}\.\d{1,3}(?![\d.])")),
    ("private-ip-172", re.compile(r"(?<![\d.])172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}(?![\d.])")),
    ("private-ip-192", re.compile(r"(?<![\d.])192\.168\.\d{1,3}\.\d{1,3}(?![\d.])")),
    ("cgnat-ip-100", re.compile(r"(?<![\d.])100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}(?![\d.])")),
    ("windows-user-path", re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+(?![<%{$]|you\b|YOU\b|USERNAME\b|Public\b)"
                                     r"[A-Za-z0-9._-]+", re.I)),
    ("non-system-drive-path", re.compile(r"(?<![A-Za-z0-9])[D-Zd-z]:[\\/]+[A-Za-z0-9_.]")),
    ("macos-user-path", re.compile(r"/Users/(?![<$]|you\b|Shared\b)[A-Za-z0-9._-]+")),
    ("linux-home-path", re.compile(r"/home/(?![<$]|you\b|user\b)[A-Za-z0-9._-]+")),
    ("github-token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{16,}")),
    ("api-key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}|\bAIza[0-9A-Za-z_-]{20,}|\bxox[abp]-[A-Za-z0-9-]{10,}")),
    ("private-key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("cookie", re.compile(r"\b(?:SAPISID|__Secure-[13]PSID|SIDCC|HSID|SSID)\b\s*=|^\s*Cookie\s*:", re.I)),
    ("password-literal", re.compile(r"(?i)\b(?:password|passwd|pwd)\s*[:=]\s*['\"][^'\"\s]{4,}['\"]")),
]


def token_hash(token):
    return hashlib.sha256((SALT + token).encode("utf-8")).hexdigest()[:24]


def candidates(text):
    """Every spelling a deny-listed word could take: whole tokens (with '-' and '.' normalised to
    '_'), their parts, and adjacent word pairs (for names written with a space or a dash)."""
    low = text.lower()
    words = re.findall(r"[a-z0-9]+", low)
    out = set(words)
    for token in re.findall(r"[a-z0-9_.\-]+", low):
        token = token.strip("._-")
        if token:
            out.add(token)
            out.add(re.sub(r"[.\-]", "_", token))
            out.update(p for p in token.split("_") if p)
    for a, b in zip(words, words[1:]):
        out.add(a + "_" + b)
        out.add(a + b)
    return out


def denied_tokens(text):
    return {c for c in candidates(text) if token_hash(c) in DENY_HASHES}


def load_extra():
    path = os.environ.get("CHROME_AGENT_EXTRA_DENYLIST")
    if not path:
        return []
    with open(path, "r", encoding="utf-8-sig") as f:
        return [line.strip().lower() for line in f if line.strip() and not line.startswith("#")]


def mask(token):
    """Never echo a secret into CI logs: keep two characters, star the rest."""
    return token[:2] + "*" * max(0, len(token) - 2) if token else token


def scan(root=ROOT):
    root = Path(root).resolve()
    extra = load_extra()
    findings = []
    scanned = 0
    license_ok = None
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            full = Path(dirpath) / name
            if full.suffix in SKIP_SUFFIXES:
                continue
            rel = full.relative_to(root).as_posix()
            scanned += 1
            for tok in denied_tokens(rel):
                findings.append({"file": rel, "line": 0, "rule": "denied-name-in-path", "match": mask(tok)})
            for term in extra:
                if term in rel.lower():
                    findings.append({"file": rel, "line": 0, "rule": "denied-name-in-path", "match": mask(term)})
            data = full.read_bytes()
            if b"\x00" in data:
                findings.append({"file": rel, "line": 0, "rule": "binary-file", "match": ""})
                continue
            text = data.decode("utf-8", "replace")
            if rel == "LICENSE":
                lines = text.splitlines()
                allowed = [ln for ln in lines if ln.startswith("Copyright (c) 2026 ")
                           and hashlib.sha256(ln.strip().encode("utf-8")).hexdigest() == LICENSE_LINE_SHA256]
                license_ok = len(allowed) == 1 and text.startswith("MIT License")
                text = "\n".join("" if ln in allowed else ln for ln in lines)
            for lineno, line in enumerate(text.splitlines(), 1):
                for rule, rx in PATTERNS:
                    m = rx.search(line)
                    if m:
                        findings.append({"file": rel, "line": lineno, "rule": rule, "match": mask(m.group(0)[:60])})
                for tok in denied_tokens(line):
                    findings.append({"file": rel, "line": lineno, "rule": "denied-name", "match": mask(tok)})
                low = line.lower()
                for term in extra:
                    if term in low:
                        findings.append({"file": rel, "line": lineno, "rule": "extra-denylist",
                                         "match": mask(term)})
    if license_ok is not True:
        findings.append({"file": "LICENSE", "line": 0, "rule": "license-check",
                         "match": "MIT LICENSE with exactly one approved copyright line is required"})
    return {"root_name": root.name, "scanned_files": scanned, "extra_terms": len(extra),
            "license_copyright_verified": license_ok is True, "findings": findings}


def main(argv=None):
    ap = argparse.ArgumentParser(description="scan the repository for private data")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    report = scan(a.root)
    if a.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("Scanned %d files (extra deny terms: %d). LICENSE copyright verified: %s. Findings: %d"
              % (report["scanned_files"], report["extra_terms"], report["license_copyright_verified"],
                 len(report["findings"])))
        for f in report["findings"]:
            print("  [HIT] %s:%s (%s): %s" % (f["file"], f["line"], f["rule"], f["match"]))
    return 1 if report["findings"] else 0


if __name__ == "__main__":
    sys.exit(main())
