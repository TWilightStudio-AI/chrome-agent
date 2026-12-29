"""Draft Guard, Pre-warmed Tab Pool, and 145s sync-to-background task dispatch.

Implements three agentic browser capabilities on top of ChromeAgent:
  1. Draft Guard: inspects editable composers before overwriting or closing tabs; never logs
     draft plaintext; tracks multiple preserved draft tabs per profile as a list (never clobbering
     earlier draft records).
  2. Pre-warmed Tab Pool: prepare-pool / pool-status / clean-pool with per-port atomic locking,
     skipping live in-use tabs and tabs holding unsent drafts.
  3. 145s Sync-to-Background Non-Blocking Dispatch & Followup: waits synchronously up to
     wait_seconds (default 145s); if the web task is still converging, hands off cleanly to a
     windowless background worker returning status="running" + task_id, queryable via task-status
     with dead-worker, PID-reuse and hard-deadline protection.
"""
from contextlib import contextmanager
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from . import platform_win
from .config import ChromeAgentError, validate_profile

IS_WINDOWS = sys.platform == "win32"
DEFAULT_POOL_TTL = 1800
MAX_POOL_COUNT = 10
DEFAULT_WAIT_SECONDS = 145.0
MAX_WAIT_SECONDS = 165.0
DEFAULT_TASK_TIMEOUT = 420.0
MAX_TASK_TIMEOUT = 7200.0
MISSING_PID_GRACE_SEC = 15.0
TASK_TTL_SECONDS = 86400.0

TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{3,63}$")
PLAIN_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\.(?:md|txt|json)$")
MAX_JSON_DEPTH = 64

OUTLINE_TITLE_RE = re.compile(
    r"(Executive\s+Summary|Outline|Section\s+Index|重點大綱|章節索引|結構化.*大綱|大綱與.*索引|分層.*大綱)",
    re.IGNORECASE,
)
LINE_RANGE_PAIR_RE = re.compile(r"\bL(\d+)\s*[–—\-~～]\s*L?(\d+)\b")
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
AUTO_INDEX_HEADING = "### Section Line Index (Auto-Verified)"
SUMMARY_HEAD_PROMPT_PREFIX = (
    "[Structured Output Instruction] Start your response with a concise "
    "'## Executive Summary & Outline' section summarizing the key conclusions, "
    "followed by the complete unabridged response.\n\n"
)


# --------------------------------------------------------------------------- strict validation
def has_lone_surrogate(text):
    return isinstance(text, str) and any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def clean_utf8(text):
    if not isinstance(text, str):
        return text
    return text.encode("utf-8", errors="replace").decode("utf-8")


def sanitize_for_json(obj, _depth=0):
    """Recursively replace lone UTF-16 surrogates so UTF-8 encoding never raises."""
    if _depth > MAX_JSON_DEPTH:
        return "<max-depth-exceeded>"
    if isinstance(obj, str):
        return clean_utf8(obj) if has_lone_surrogate(obj) else obj
    if isinstance(obj, list):
        return [sanitize_for_json(x, _depth + 1) for x in obj]
    if isinstance(obj, tuple):
        return [sanitize_for_json(x, _depth + 1) for x in obj]
    if isinstance(obj, dict):
        return {(clean_utf8(k) if isinstance(k, str) and has_lone_surrogate(k) else k): sanitize_for_json(v, _depth + 1)
                for k, v in obj.items()}
    return obj


# --------------------------------------------------------------------------- --summary-head layered index
def _has_closing_fence(lines, start_idx, fence_char, fence_len):
    for j in range(start_idx + 1, len(lines)):
        m = FENCE_RE.match(lines[j])
        if m:
            tok = m.group(1)
            if tok[0] == fence_char and len(tok) >= fence_len:
                return True
    return False


def scan_markdown_sections(lines):
    """Fence-aware Markdown section scanner returning 1-indexed start_line, end_line and Lxx-Lyy range."""
    total = max(1, len(lines))
    headings = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    ignore_titles = {AUTO_INDEX_HEADING.lstrip("# ").strip(), "章節行號索引（系統自動校驗）"}

    for idx0, raw_line in enumerate(lines):
        m_fence = FENCE_RE.match(raw_line)
        if m_fence:
            tok = m_fence.group(1)
            if not in_fence:
                if _has_closing_fence(lines, idx0, tok[0], len(tok)):
                    in_fence = True
                    fence_char = tok[0]
                    fence_len = len(tok)
            elif tok[0] == fence_char and len(tok) >= fence_len:
                in_fence = False
            continue
        if in_fence:
            continue
        m_h = HEADING_RE.match(raw_line)
        if m_h:
            title = m_h.group(2).strip()
            if title in ignore_titles:
                continue
            headings.append({"level": len(m_h.group(1)), "title": title, "start_line": idx0 + 1})

    for i, item in enumerate(headings):
        end_ln = (headings[i + 1]["start_line"] - 1) if (i + 1 < len(headings)) else total
        if end_ln < item["start_line"]:
            end_ln = item["start_line"]
        item["end_line"] = end_ln
        item["range"] = "L%d–L%d" % (item["start_line"], end_ln)
    return headings


def inspect_and_enrich_summary_head(md_text, inject_if_missing=True):
    """Verify or inject a structured outline + exact Lxx-Lyy section line-number index without altering body chars."""
    norm = (md_text or "").replace("\r\n", "\n")
    had_trailing_nl = norm.endswith("\n")
    body = norm[:-1] if had_trailing_nl else norm
    orig_lines = body.split("\n") if (body or had_trailing_nl) else [""]
    sections = scan_markdown_sections(orig_lines)

    outline_sec = next((s for s in sections if s["start_line"] <= 40 and OUTLINE_TITLE_RE.search(s["title"])), None)
    summary_head_present = outline_sec is not None

    inspect_end = outline_sec["end_line"] if outline_sec else min(len(orig_lines), 80)
    head_text = "\n".join(orig_lines[:inspect_end])
    found_pairs = {(int(a), int(b)) for a, b in LINE_RANGE_PAIR_RE.findall(head_text)}
    body_sections = [s for s in sections if s is not outline_sec]
    if found_pairs and body_sections:
        exact_match = all((s["start_line"], s["end_line"]) in found_pairs for s in body_sections)
    elif found_pairs and sections:
        exact_match = all((s["start_line"], s["end_line"]) in found_pairs for s in sections)
    else:
        exact_match = False

    line_index_injected = False
    final_lines = list(orig_lines)
    if inject_if_missing and not exact_match:
        if summary_head_present and outline_sec is not None:
            ins_at = outline_sec["end_line"]
            need_leading_blank = ins_at > 0 and bool(orig_lines[ins_at - 1].strip())
            k_shift = (1 if need_leading_blank else 0) + 2 + len(sections) + 1
            total_after = len(orig_lines) + k_shift
            bullets = []
            for i, s in enumerate(sections):
                st_after = s["start_line"] if s["start_line"] <= ins_at else (s["start_line"] + k_shift)
                if i + 1 < len(sections):
                    nxt_orig = sections[i + 1]["start_line"]
                    nxt_after = nxt_orig if nxt_orig <= ins_at else (nxt_orig + k_shift)
                    ed_after = max(st_after, nxt_after - 1)
                else:
                    ed_after = max(st_after, total_after)
                bullets.append("- **%s** (`L%d–L%d`)" % (s["title"], st_after, ed_after))
            block = []
            if need_leading_blank:
                block.append("")
            block.extend([AUTO_INDEX_HEADING, ""])
            block.extend(bullets)
            block.append("")
            final_lines = orig_lines[:ins_at] + block + orig_lines[ins_at:]
            line_index_injected = True
        else:
            bullet_count = max(1, len(sections))
            k_shift = 4 + bullet_count + 3
            total_after = len(orig_lines) + k_shift
            bullets = []
            if sections:
                for i, s in enumerate(sections):
                    st_after = s["start_line"] + k_shift
                    ed_after = (sections[i + 1]["start_line"] + k_shift - 1) if (i + 1 < len(sections)) else total_after
                    bullets.append("- **%s** (`L%d–L%d`)" % (s["title"], st_after, ed_after))
            else:
                st_after = k_shift + 1
                bullets.append("- **Full Response Body** (`L%d–L%d`)" % (st_after, total_after))
            header_block = [
                "## Executive Summary & Section Index",
                "",
                "> Layered-reading index: verified 1-indexed line ranges (`StartLine–EndLine`); full unabridged text follows.",
                "",
                *bullets,
                "",
                "---",
                "",
            ]
            final_lines = header_block + orig_lines
            line_index_injected = True

    final_sections = scan_markdown_sections(final_lines)
    final_outline = next(
        (s for s in final_sections if s["start_line"] <= 40 and OUTLINE_TITLE_RE.search(s["title"])),
        final_sections[0] if final_sections else None,
    )
    if not final_sections:
        final_sections = [{
            "level": 2, "title": "Full Response Body",
            "start_line": 1, "end_line": max(1, len(final_lines)),
            "range": "L1–L%d" % max(1, len(final_lines)),
        }]
    outline_range = final_outline["range"] if final_outline else ("L1–L%d" % min(len(final_lines), 40))
    if not line_index_injected and not had_trailing_nl:
        final_text = "\n".join(final_lines)
    else:
        final_text = "\n".join(final_lines) + ("\n" if (had_trailing_nl or line_index_injected) else "")
    return final_text, {
        "summary_head": True,
        "summary_head_present": summary_head_present,
        "line_index_exact_before": exact_match,
        "line_index_injected": line_index_injected,
        "outline_range": outline_range,
        "total_lines": len(final_lines),
        "section_index": final_sections,
    }


def strict_bool(value, name, default=False):
    """Accept only a real bool or None; strings such as 'false' or ints are rejected."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ChromeAgentError("argument %r must be a boolean (true or false), got %s"
                           % (name, type(value).__name__), "bad_args")


def strict_number(value, name, default, minimum=0.0, maximum=None):
    if value is None:
        return float(default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ChromeAgentError("argument %r must be a finite number" % name, "bad_args")
    fval = float(value)
    if not math.isfinite(fval) or fval < minimum or (maximum is not None and fval > maximum):
        bound = ">= %s" % minimum if maximum is None else "between %s and %s" % (minimum, maximum)
        raise ChromeAgentError("argument %r must be %s" % (name, bound), "bad_args")
    return fval


def strict_optional_str(value, name):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ChromeAgentError("argument %r must be a string" % name, "bad_args")
    if has_lone_surrogate(value):
        raise ChromeAgentError("argument %r contains an invalid UTF-16 surrogate" % name, "bad_args")
    s = value.strip()
    return s if s else None


def validate_task_id(task_id):
    if not isinstance(task_id, str) or has_lone_surrogate(task_id):
        raise ChromeAgentError("task_id must be a valid string", "bad_args")
    tid = task_id.strip()
    if not TASK_ID_RE.fullmatch(tid) or ".." in tid:
        raise ChromeAgentError("invalid task_id %r" % task_id, "bad_args")
    return tid


def make_task_id():
    return "cat_%s_%s" % (time.strftime("%Y%m%d_%H%M%S"), uuid.uuid4().hex[:8])


# --------------------------------------------------------------------------- locking & pool storage
@contextmanager
def file_lock(lock_path, alive_fn, timeout_s=15.0, stale_s=120.0):
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                payload = json.dumps({"pid": os.getpid(), "ts": time.time()}).encode("utf-8")
                os.write(fd, payload)
            finally:
                os.close(fd)
            break
        except FileExistsError:
            stale = False
            try:
                raw = json.loads(lock_path.read_text(encoding="utf-8"))
                holder_pid = int(raw.get("pid") or 0)
                ts = float(raw.get("ts") or 0)
                stale = (holder_pid > 0 and not alive_fn(holder_pid)) or (time.time() - ts > stale_s)
            except (OSError, ValueError, TypeError):
                try:
                    stale = (time.time() - lock_path.stat().st_mtime) > 5.0
                except OSError:
                    stale = True
            if stale:
                try:
                    lock_path.unlink()
                except OSError:
                    pass
                continue
            if time.monotonic() - t0 >= timeout_s:
                raise ChromeAgentError("timed out waiting for pool lock %s" % lock_path.name, "timeout")
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            if lock_path.is_file():
                raw = json.loads(lock_path.read_text(encoding="utf-8"))
                if int(raw.get("pid") or 0) in (0, os.getpid()):
                    lock_path.unlink()
        except OSError:
            pass
        except ValueError:
            try:
                lock_path.unlink()
            except OSError:
                pass


def _normalize_preserved(raw_preserved):
    """Ensure preserved_drafts maps each profile to a list of records (multi-draft safe)."""
    if not isinstance(raw_preserved, dict):
        return {}
    out = {}
    for prof, val in raw_preserved.items():
        if isinstance(val, dict):
            entries = [val]
        elif isinstance(val, list):
            entries = [x for x in val if isinstance(x, dict) and x.get("target_id")]
        else:
            entries = []
        dedup = []
        seen = set()
        for item in entries:
            tid = str(item.get("target_id") or "")
            if tid and tid not in seen:
                seen.add(tid)
                dedup.append(dict(item))
        if dedup:
            out[str(prof)] = dedup
    return out


def _normalize_slots(raw_slots):
    if not isinstance(raw_slots, dict):
        return {}
    out = {}
    for prof, val in raw_slots.items():
        if isinstance(val, dict):
            entries = [val]
        elif isinstance(val, list):
            entries = [x for x in val if isinstance(x, dict) and x.get("target_id")]
        else:
            entries = []
        dedup = []
        seen = set()
        for item in entries:
            tid = str(item.get("target_id") or "")
            if tid and tid not in seen:
                seen.add(tid)
                dedup.append(dict(item))
        if dedup:
            out[str(prof)] = dedup
    return out


def load_pool_data(agent):
    raw = agent._read_json(agent.s.pool_file, {})
    if not isinstance(raw, dict):
        raw = {}
    return {
        "schema": 1,
        "updated_at": raw.get("updated_at") or agent._now_iso(),
        "ttl_seconds": int(raw.get("ttl_seconds") or DEFAULT_POOL_TTL),
        "slots": _normalize_slots(raw.get("slots")),
        "preserved_drafts": _normalize_preserved(raw.get("preserved_drafts")),
    }


def save_pool_data(agent, data):
    payload = {
        "schema": 1,
        "updated_at": agent._now_iso(),
        "ttl_seconds": int(data.get("ttl_seconds") or DEFAULT_POOL_TTL),
        "slots": _normalize_slots(data.get("slots")),
        "preserved_drafts": _normalize_preserved(data.get("preserved_drafts")),
    }
    agent._write_json(agent.s.pool_file, payload)
    return payload


def slot_busy_live(agent, slot_rec):
    if slot_rec.get("status") != "in_use":
        return False
    bpid = int(slot_rec.get("busy_pid") or 0)
    if not bpid or not agent._process_alive(bpid):
        return False
    expected_ident = slot_rec.get("busy_identity")
    if expected_ident and expected_ident.get("created"):
        cur_ident = agent._process_identity(bpid)
        if cur_ident.get("created") and cur_ident != expected_ident:
            return False
    return True


def target_is_in_use_by_live_worker(agent, target_id):
    pool = load_pool_data(agent)
    for entries in pool["slots"].values():
        for rec in entries:
            if rec.get("target_id") == target_id and slot_busy_live(agent, rec):
                return True
    tasks_dir = agent.s.tasks_dir
    if tasks_dir.is_dir():
        for fp in tasks_dir.glob("*.json"):
            if fp.name.endswith(".spec.json"):
                continue
            tmeta = agent._read_json(fp, {})
            if isinstance(tmeta, dict) and tmeta.get("target") == target_id and tmeta.get("status") == "running":
                wpid = int(tmeta.get("worker_pid") or 0)
                if wpid > 0 and agent._process_alive(wpid):
                    ident = tmeta.get("worker_identity")
                    if not (ident and ident.get("created") and agent._process_identity(wpid) != ident):
                        return True
    return False


# --------------------------------------------------------------------------- Draft Guard JS & helpers
_COMPOSER_HELPERS_JS = (
    " const isSecret = e => !!e && (((e.type || '').toLowerCase() === 'password') || e.autocomplete === 'one-time-code');"
    " const isSearchField = e => {"
    "   if (!e) return false;"
    "   const tp = (e.type || '').toLowerCase();"
    "   if (tp === 'search' || tp === 'hidden') return true;"
    "   const role = (e.getAttribute && (e.getAttribute('role') || '')).toLowerCase();"
    "   if (role === 'searchbox') return true;"
    "   if (e.tagName === 'INPUT' && e.closest && e.closest('[role=\"search\"], form[role=\"search\"], search')) return true;"
    "   return false;"
    " };"
    " const isVis = e => {"
    "   if (!e || !e.isConnected) return false;"
    "   if (e.closest && e.closest('[hidden], [aria-hidden=\"true\"]')) return false;"
    "   const st = window.getComputedStyle ? window.getComputedStyle(e) : null;"
    "   if (st && (st.display === 'none' || st.visibility === 'hidden')) return false;"
    "   const r = e.getBoundingClientRect();"
    "   return r.width > 0 && r.height > 0;"
    " };"
    " const collectContentEditables = () => {"
    "   const out = [];"
    "   for (const e of document.querySelectorAll('[contenteditable]')) {"
    "     if (!e.isContentEditable) continue;"
    "     if (e.parentElement && e.parentElement.isContentEditable) continue;"
    "     out.push(e);"
    "   }"
    "   return out;"
    " };"
    " const collectCands = () => {"
    "   const ce = collectContentEditables();"
    "   const raw = ["
    "     ...document.querySelectorAll('[data-test-id=\"prompt-input\"], [data-testid=\"prompt-input\"], [data-testid*=\"prompt-textarea\"]'),"
    "     ...ce.filter(e => e.closest && e.closest('rich-textarea')),"
    "     ...document.querySelectorAll('textarea:not([readonly]):not([disabled])'),"
    "     ...ce,"
    "     ...document.querySelectorAll('[role=\"textbox\"]:not([aria-readonly=\"true\"]):not([aria-disabled=\"true\"])'),"
    "     ...document.querySelectorAll('input[type=\"text\"]:not([readonly]):not([disabled]), input:not([type]):not([readonly]):not([disabled])')"
    "   ];"
    "   const seen = new Set();"
    "   const out = [];"
    "   for (const e of raw) {"
    "     if (e && !seen.has(e) && !isSearchField(e)) { seen.add(e); out.push(e); }"
    "   }"
    "   return out;"
    " };"
    " const readLiveChars = e => {"
    "   if (!e || isSecret(e)) return 0;"
    "   if (e.classList && e.classList.contains('ql-blank')) return 0;"
    "   let raw = '';"
    "   if ('value' in e && typeof e.value === 'string') { raw = e.value; }"
    "   else if (e.classList && e.classList.contains('ql-editor')) { raw = [...e.children].map(x => x.textContent || '').join('\\n'); }"
    "   else { raw = e.textContent || e.innerText || ''; }"
    "   const cleaned = String(raw || '').replace(/[\\u200b\\u200c\\u200d\\ufeff]/g, '').trim();"
    "   const ph = String(e.getAttribute('data-placeholder') || e.getAttribute('aria-placeholder')"
    "     || e.getAttribute('placeholder') || '').trim();"
    "   if (!cleaned || (ph && cleaned === ph)) return 0;"
    "   return cleaned.length;"
    " };"
    " const readDraftChars = e => {"
    "   if (!e || isSecret(e)) return 0;"
    "   if (!e._valueTracker && (e.tagName === 'INPUT' || !isVis(e)) && 'value' in e && typeof e.value === 'string'"
    "       && 'defaultValue' in e && typeof e.defaultValue === 'string') {"
    "     if (e.value === e.defaultValue) return 0;"
    "   }"
    "   return readLiveChars(e);"
    " };"
    " const findSendBtn = (subSel, refEl) => {"
    "   if (subSel) {"
    "     const b = document.querySelector(subSel);"
    "     return (b && !b.disabled) ? b : null;"
    "   }"
    "   const btns = [...document.querySelectorAll('[data-testid=\"send-button\"], [data-test-id=\"send-button\"],"
    " button[type=\"submit\"], button[aria-label*=\"Send\"], button[aria-label*=\"傳送\"]')].filter(b => isVis(b) && !b.disabled);"
    "   if (!btns.length) return null;"
    "   if (refEl) {"
    "     if (refEl.form) { const fb = btns.find(b => b.form === refEl.form); if (fb) return fb; }"
    "     let cur = refEl.parentElement;"
    "     while (cur && cur !== document.body) {"
    "       const near = btns.find(b => cur.contains(b));"
    "       if (near) return near;"
    "       cur = cur.parentElement;"
    "     }"
    "   }"
    "   return btns[0];"
    " };"
    " const scoreComposer = (e, btn) => {"
    "   let s = 0;"
    "   if (e.matches && e.matches('[data-test-id=\"prompt-input\"], [data-testid=\"prompt-input\"], [data-testid*=\"prompt\"]')) s += 120;"
    "   if (e.closest && e.closest('rich-textarea')) s += 100;"
    "   const meta = ((e.id || '') + ' ' + (e.name || '') + ' ' + (e.getAttribute('placeholder') || '') + ' '"
    "     + (e.getAttribute('aria-label') || '') + ' ' + (typeof e.className === 'string' ? e.className : ''));"
    "   if (/\\b(prompt|chat|message|composer|ask|reply|main)\\b|訊息|輸入|提問|對話/i.test(meta)) s += 50;"
    "   if (e.tagName === 'TEXTAREA' || e.isContentEditable) s += 25;"
    "   if (btn) {"
    "     if (e.form && btn.form === e.form) s += 40;"
    "     else if (btn.parentElement && btn.parentElement === e.parentElement) s += 15;"
    "   }"
    "   return s;"
    " };"
    " const pickComposer = (sel, subSel) => {"
    "   if (sel) {"
    "     const matches = [...document.querySelectorAll(sel)];"
    "     if (!matches.length) return {el: null, matches: [], code: 'not_found'};"
    "     const sec = matches.find(isSecret);"
    "     if (sec) return {el: sec, matches, secret: true, code: 'secret_field'};"
    "     const vis = matches.find(isVis);"
    "     if (!vis) return {el: null, matches, hidden_only: true, code: 'not_visible'};"
    "     return {el: vis, matches, code: 'ok'};"
    "   }"
    "   const all = collectCands().filter(e => !isSecret(e));"
    "   if (!all.length) return {el: null, matches: [], code: 'not_found'};"
    "   const visList = all.filter(isVis);"
    "   if (!visList.length) return {el: null, matches: all, hidden_only: true, code: 'not_visible'};"
    "   const btn = findSendBtn(subSel || null, null);"
    "   let best = visList[0];"
    "   let bestScore = scoreComposer(best, btn);"
    "   for (let i = 1; i < visList.length; i++) {"
    "     const sc = scoreComposer(visList[i], btn);"
    "     if (sc > bestScore) { best = visList[i]; bestScore = sc; }"
    "   }"
    "   return {el: best, matches: visList, code: 'ok'};"
    " };"
)


def build_draft_check_js(selector=None, scan_all=True, include_active=False):
    sel_json = json.dumps(selector) if selector else "null"
    scan_json = "true" if scan_all else "false"
    act_json = "true" if include_active else "false"
    return (
        "/*chrome-agent-draft-check*/ (() => {"
        + _COMPOSER_HELPERS_JS +
        " const sel = %s;"
        " const scanAll = %s;"
        " const incAct = %s;"
        " if (sel) {"
        "   const matches = [...document.querySelectorAll(sel)];"
        "   if (!matches.length) return {ok: true, editor_found: false, has_draft: false, chars: 0};"
        "   if (matches.some(isSecret)) return {ok: true, editor_found: true, secret: true, has_draft: false, chars: 0};"
        "   const visMatches = matches.filter(isVis);"
        "   const pool = visMatches.length ? visMatches : matches;"
        "   const targets = scanAll ? matches : [pool[0]];"
        "   let total = 0;"
        "   for (const e of targets) { total += readLiveChars(e); }"
        "   return {ok: true, editor_found: true, has_draft: total > 0, chars: total};"
        " }"
        " if (incAct && document.activeElement && isSecret(document.activeElement)) {"
        "   return {ok: true, editor_found: true, secret: true, has_draft: false, chars: 0};"
        " }"
        " const visCands = collectCands().filter(e => !isSecret(e) && (e.tagName !== 'INPUT' || isVis(e)));"
        " const ae = (incAct && document.activeElement && document.activeElement !== document.body"
        "   && document.activeElement !== document.documentElement) ? document.activeElement : null;"
        " if (ae && !isSecret(ae) && !isSearchField(ae) && isVis(ae) && ('value' in ae || ae.isContentEditable)) {"
        "   if (!visCands.includes(ae)) visCands.unshift(ae);"
        " }"
        " if (!visCands.length) return {ok: true, editor_found: false, has_draft: false, chars: 0};"
        " const targets = scanAll ? visCands : [pickComposer(null, null).el || visCands[0]];"
        " let total = 0;"
        " for (const e of targets) {"
        "   total += (ae && e === ae) ? readLiveChars(e) : readDraftChars(e);"
        " }"
        " return {ok: true, editor_found: true, has_draft: total > 0, chars: total};"
        "})()"
    ) % (sel_json, scan_json, act_json)


def inspect_page_draft(page, selector=None, frame=None, scan_all=True, include_active=False):
    """Read-only composer draft check on an attached Page; never returns plaintext."""
    try:
        val = page.evaluate(build_draft_check_js(selector, scan_all=scan_all, include_active=include_active),
                            frame=frame, timeout=8.0)
    except ChromeAgentError:
        return {"probe_ok": False, "editor_found": False, "has_draft": False, "draft_chars": 0}
    if isinstance(val, str) and val.strip().startswith("{"):
        try:
            val = json.loads(val)
        except ValueError:
            return {"probe_ok": False, "editor_found": False, "has_draft": False, "draft_chars": 0}
    if not isinstance(val, dict) or val.get("ok") is not True:
        return {"probe_ok": False, "editor_found": False, "has_draft": False, "draft_chars": 0}
    chars = int(val.get("chars") or 0)
    has_draft = bool(val.get("has_draft") and chars > 0)
    return {
        "probe_ok": True,
        "editor_found": bool(val.get("editor_found")),
        "secret": bool(val.get("secret")),
        "has_draft": has_draft,
        "draft_chars": chars if has_draft else 0,
    }


def is_blank_or_error_url(url):
    u = (url or "").strip().lower()
    return (not u) or u.startswith(("about:blank", "chrome-error://"))


def inspect_target_draft(browser, target_id, url="", selector=None, frame=None):
    """Attach read-only to target_id, check for unsent draft, and detach cleanly."""
    if is_blank_or_error_url(url) and not selector:
        return {"probe_ok": True, "editor_found": False, "has_draft": False, "draft_chars": 0}
    page = None
    try:
        page = browser.attach(target_id, emulate_focus=False)
        return inspect_page_draft(page, selector=selector, frame=frame)
    except ChromeAgentError:
        return {"probe_ok": False, "editor_found": False, "has_draft": False, "draft_chars": 0}
    finally:
        if page is not None:
            page.detach()


def register_preserved_draft(agent, profile, target_id, draft_chars, reason="has_draft",
                             url="", persistent_draft=False, ws_url=None):
    """Record a preserved draft tab in preserved_drafts[profile] as a list (never overwrites other tabs)."""
    profile = profile or (agent.state() or {}).get("profile", agent.s.profile)
    ws_url = ws_url if ws_url is not None else (agent.state() or {}).get("ws_url")
    rec = {
        "profile": profile,
        "target_id": target_id,
        "url": url,
        "draft_chars": int(draft_chars),
        "persistent_draft": bool(persistent_draft),
        "reason": reason,
        "ws_url": ws_url,
        "preserved_at": agent._now_iso(),
        "preserved_ts": time.time(),
    }
    with file_lock(agent.s.pool_lock_file, agent._process_alive):
        pool = load_pool_data(agent)
        if profile in pool["slots"]:
            pool["slots"][profile] = [s for s in pool["slots"][profile] if s.get("target_id") != target_id]
            if not pool["slots"][profile]:
                pool["slots"].pop(profile, None)
        existing = list(pool["preserved_drafts"].get(profile) or [])
        updated = False
        for i, item in enumerate(existing):
            if item.get("target_id") == target_id:
                existing[i] = rec
                updated = True
                break
        if not updated:
            existing.append(rec)
        pool["preserved_drafts"][profile] = existing
        save_pool_data(agent, pool)
    return rec


# --------------------------------------------------------------------------- Pre-warmed Tab Pool
def pool_status(agent, profile=None):
    prof_filter = agent.s.resolve_profile(profile) if profile else None
    pool = load_pool_data(agent)
    live_ids = None
    st = agent.state()
    if st:
        try:
            with agent.connect() as browser:
                live_ids = {t["targetId"] for t in browser.targets()}
        except ChromeAgentError:
            live_ids = None

    slots_out = {}
    ready_count = 0
    in_use_count = 0
    now = time.time()
    for prof, entries in pool["slots"].items():
        if prof_filter and prof != prof_filter:
            continue
        enriched = []
        for rec in entries:
            item = dict(rec)
            tid = item.get("target_id")
            if live_ids is not None:
                item["live"] = tid in live_ids
            busy = slot_busy_live(agent, item)
            exp = float(item.get("expires_ts") or 0)
            if busy:
                item["effective_status"] = "in_use"
                in_use_count += 1
            elif exp > 0 and now >= exp:
                item["effective_status"] = "expired"
            else:
                item["effective_status"] = "ready"
                if live_ids is None or item.get("live"):
                    ready_count += 1
            enriched.append(item)
        if enriched:
            slots_out[prof] = enriched

    preserved_out = {}
    preserved_count = 0
    for prof, entries in pool["preserved_drafts"].items():
        if prof_filter and prof != prof_filter:
            continue
        enriched_p = []
        for rec in entries:
            item = dict(rec)
            if live_ids is not None:
                item["live"] = item.get("target_id") in live_ids
            enriched_p.append(item)
            preserved_count += 1
        if enriched_p:
            preserved_out[prof] = enriched_p

    return {
        "schema": pool["schema"],
        "updated_at": pool["updated_at"],
        "ttl_seconds": pool["ttl_seconds"],
        "ready_count": ready_count,
        "in_use_count": in_use_count,
        "preserved_count": preserved_count,
        "slots": slots_out,
        "preserved_drafts": preserved_out,
    }


def clean_pool(agent, profile=None, expired_only=False, dry_run=False, force_clear_draft=False):
    expired_only = strict_bool(expired_only, "expired_only", False)
    dry_run = strict_bool(dry_run, "dry_run", False)
    force_clear_draft = strict_bool(force_clear_draft, "force_clear_draft", False)
    prof_filter = agent.s.resolve_profile(profile) if profile else None
    now = time.time()

    closed = []
    skipped_busy = []
    draft_protected = []
    forgotten = []

    with agent.connect() as browser:
        ws_url = (agent.state() or {}).get("ws_url")
        pages = {p["targetId"]: p for p in browser.targets()}
        total_open = len(pages)

        with file_lock(agent.s.pool_lock_file, agent._process_alive):
            pool = load_pool_data(agent)
            tabs = agent._tabs()

            # 1) Sweep preserved_drafts: drop gone tabs; close tabs whose drafts were cleared by the user
            for prof in list(pool["preserved_drafts"].keys()):
                if prof_filter and prof != prof_filter:
                    continue
                kept_preserved = []
                for prec in pool["preserved_drafts"][prof]:
                    ptid = prec.get("target_id")
                    if prec.get("ws_url") and prec.get("ws_url") != ws_url:
                        forgotten.append(ptid)
                        continue
                    if ptid not in pages:
                        forgotten.append(ptid)
                        tabs.pop(ptid, None)
                        continue
                    if target_is_in_use_by_live_worker(agent, ptid):
                        kept_preserved.append(prec)
                        continue
                    live_url = pages[ptid].get("url", "")
                    probe = inspect_target_draft(browser, ptid, url=live_url)
                    if probe["probe_ok"] and not probe["has_draft"] and ptid in tabs and total_open > 1:
                        if not dry_run:
                            browser.close_target(ptid)
                            tabs.pop(ptid, None)
                        total_open -= 1
                        closed.append({"id": ptid, "profile": prof, "reason": "preserved_draft_cleared"})
                    else:
                        if probe["probe_ok"] and probe["has_draft"]:
                            prec = dict(prec, draft_chars=probe["draft_chars"])
                        kept_preserved.append(prec)
                if kept_preserved:
                    pool["preserved_drafts"][prof] = kept_preserved
                else:
                    pool["preserved_drafts"].pop(prof, None)

            # 2) Sweep pool slots
            for prof in list(pool["slots"].keys()):
                if prof_filter and prof != prof_filter:
                    continue
                kept_slots = []
                for srec in pool["slots"][prof]:
                    tid = srec.get("target_id")
                    if srec.get("ws_url") and srec.get("ws_url") != ws_url:
                        forgotten.append(tid)
                        continue
                    if tid not in pages:
                        forgotten.append(tid)
                        tabs.pop(tid, None)
                        continue
                    if slot_busy_live(agent, srec) or target_is_in_use_by_live_worker(agent, tid):
                        skipped_busy.append({"id": tid, "profile": prof, "busy_pid": srec.get("busy_pid")})
                        kept_slots.append(srec)
                        continue
                    dead_worker = srec.get("status") == "in_use"
                    exp_ts = float(srec.get("expires_ts") or 0)
                    is_expired = (exp_ts > 0 and now >= exp_ts) or dead_worker
                    if expired_only and not is_expired:
                        kept_slots.append(srec)
                        continue
                    if total_open <= 1:
                        kept_slots.append(srec)
                        continue

                    live_url = pages[tid].get("url", "")
                    probe = inspect_target_draft(browser, tid, url=live_url)
                    if (probe["has_draft"] or not probe["probe_ok"]) and not force_clear_draft:
                        why = "has_draft" if probe["has_draft"] else "draft_unreadable"
                        prec = {
                            "profile": prof,
                            "target_id": tid,
                            "url": live_url,
                            "draft_chars": probe["draft_chars"],
                            "persistent_draft": False,
                            "reason": why,
                            "ws_url": ws_url,
                            "preserved_at": agent._now_iso(),
                            "preserved_ts": now,
                        }
                        if not dry_run:
                            existing_p = list(pool["preserved_drafts"].get(prof) or [])
                            if not any(x.get("target_id") == tid for x in existing_p):
                                existing_p.append(prec)
                            pool["preserved_drafts"][prof] = existing_p
                        draft_protected.append({"id": tid, "profile": prof, "reason": why,
                                                "draft_chars": probe["draft_chars"]})
                        continue

                    if not dry_run:
                        browser.close_target(tid)
                        tabs.pop(tid, None)
                    total_open -= 1
                    closed.append({"id": tid, "profile": prof,
                                   "reason": "dead_worker" if dead_worker else ("ttl_expired" if is_expired else "clean_pool")})

                if kept_slots:
                    pool["slots"][prof] = kept_slots
                else:
                    pool["slots"].pop(prof, None)

            if not dry_run:
                save_pool_data(agent, pool)
                agent._save_tabs(tabs)

    return {
        "dry_run": dry_run,
        "expired_only": expired_only,
        "closed": closed,
        "skipped_busy": skipped_busy,
        "draft_protected": draft_protected,
        "forgotten": forgotten,
    }


def prepare_pool(agent, url="about:blank", count=1, profile=None, ttl_seconds=DEFAULT_POOL_TTL):
    agent._check_url(url)
    count_num = int(strict_number(count, "count", 1, minimum=1, maximum=MAX_POOL_COUNT))
    ttl_num = int(strict_number(ttl_seconds, "ttl_seconds", DEFAULT_POOL_TTL, minimum=10, maximum=86400))
    resolved_prof = agent.s.resolve_profile(profile) if profile else (agent.state() or {}).get("profile", agent.s.profile)
    validate_profile(resolved_prof)

    # First reap expired or dead clean slots without touching ready healthy slots
    clean_pool(agent, profile=resolved_prof, expired_only=True, dry_run=False, force_clear_draft=False)

    with agent.connect() as browser:
        ws_url = (agent.state() or {}).get("ws_url")
        live_pages = {p["targetId"]: p for p in browser.targets()}

    with file_lock(agent.s.pool_lock_file, agent._process_alive):
        pool = load_pool_data(agent)
        existing = [s for s in pool["slots"].get(resolved_prof, [])
                    if s.get("target_id") in live_pages and s.get("ws_url") == ws_url]
        ready_matching = [s for s in existing
                          if not slot_busy_live(agent, s) and (s.get("requested_url") or s.get("url")) == url]
        need = max(0, count_num - len(ready_matching))

    created = []
    for _ in range(need):
        opened = agent.open(url, profile=resolved_prof)
        tid = opened["id"]
        now = time.time()
        rec = {
            "target_id": tid,
            "profile": resolved_prof,
            "url": opened.get("url") or url,
            "requested_url": url,
            "status": "ready",
            "busy_pid": None,
            "busy_identity": None,
            "ws_url": ws_url,
            "created_at": agent._now_iso(),
            "created_ts": now,
            "expires_ts": now + ttl_num,
        }
        with file_lock(agent.s.pool_lock_file, agent._process_alive):
            pool = load_pool_data(agent)
            pool["ttl_seconds"] = ttl_num
            cur_list = list(pool["slots"].get(resolved_prof) or [])
            cur_list.append(rec)
            pool["slots"][resolved_prof] = cur_list
            save_pool_data(agent, pool)
        created.append(rec)

    st = pool_status(agent, profile=resolved_prof)
    return {
        "profile": resolved_prof,
        "url": url,
        "requested_count": count_num,
        "created_count": len(created),
        "created": [c["target_id"] for c in created],
        "ready_count": st["ready_count"],
        "preserved_count": st["preserved_count"],
    }


def claim_ready_pool_tab(agent, profile, url=None):
    """Atomically claim one ready pre-warmed tab for profile (matching url if given).
    If a candidate tab holds an unsent draft or unreadable composer, preserves & registers it
    in preserved_drafts[profile] and continues looking.
    """
    clean_pool(agent, profile=profile, expired_only=True, dry_run=False, force_clear_draft=False)
    while True:
        candidate = None
        with agent.connect() as browser:
            ws_url = (agent.state() or {}).get("ws_url")
            live_pages = {p["targetId"]: p for p in browser.targets()}
            with file_lock(agent.s.pool_lock_file, agent._process_alive):
                pool = load_pool_data(agent)
                entries = list(pool["slots"].get(profile) or [])
                kept = []
                for rec in entries:
                    tid = rec.get("target_id")
                    if rec.get("ws_url") != ws_url or tid not in live_pages:
                        continue
                    if candidate is None and not slot_busy_live(agent, rec):
                        req_u = rec.get("requested_url") or rec.get("url") or "about:blank"
                        if url is None or req_u == url or req_u == "about:blank":
                            rec = dict(rec)
                            rec["status"] = "in_use"
                            rec["busy_pid"] = os.getpid()
                            rec["busy_identity"] = agent._process_identity(os.getpid())
                            rec["claimed_at"] = agent._now_iso()
                            candidate = rec
                    kept.append(rec)
                if kept:
                    pool["slots"][profile] = kept
                else:
                    pool["slots"].pop(profile, None)
                save_pool_data(agent, pool)

            if candidate is None:
                return None, None

            tid = candidate["target_id"]
            live_url = live_pages[tid].get("url", "")
            probe = inspect_target_draft(browser, tid, url=live_url)
            if probe["has_draft"] or (not probe["probe_ok"] and not is_blank_or_error_url(live_url)):
                why = "prewarmed_has_draft" if probe["has_draft"] else "prewarmed_draft_unreadable"
                register_preserved_draft(
                    agent, profile, tid, probe["draft_chars"],
                    reason=why, url=live_url, persistent_draft=False, ws_url=ws_url,
                )
                return None, {
                    "draft_protected": True,
                    "draft_guard_triggered": True,
                    "draft_guard_action": "opened_fresh_slot",
                    "draft_chars": probe["draft_chars"],
                    "preserved_target": tid,
                }

            if url and url != "about:blank" and live_url != url:
                page = browser.attach(tid)
                try:
                    page.navigate(url)
                finally:
                    page.detach()
            return tid, None


def release_pool_slot_claim(agent, profile, target_id, consume=True):
    with file_lock(agent.s.pool_lock_file, agent._process_alive):
        pool = load_pool_data(agent)
        if profile in pool["slots"]:
            if consume:
                pool["slots"][profile] = [s for s in pool["slots"][profile] if s.get("target_id") != target_id]
            else:
                updated = []
                for s in pool["slots"][profile]:
                    if s.get("target_id") == target_id:
                        s = dict(s, status="ready", busy_pid=None, busy_identity=None)
                    updated.append(s)
                pool["slots"][profile] = updated
            if not pool["slots"][profile]:
                pool["slots"].pop(profile, None)
            save_pool_data(agent, pool)


# --------------------------------------------------------------------------- 145s Async Dispatch / Followup
def _mark_and_submit_js(input_selector, submit_selector, response_selector):
    return (
        "/*chrome-agent-prepare-turn*/ (() => {"
        + _COMPOSER_HELPERS_JS +
        " const respSel = %s;"
        " const inSel = %s;"
        " const subSel = %s;"
        " const resps = [...document.querySelectorAll(respSel)];"
        " resps.forEach(el => el.setAttribute('data-ca-prev', '1'));"
        " [...document.querySelectorAll('[data-ca-target-composer]')].forEach(el => el.removeAttribute('data-ca-target-composer'));"
        " const picked = pickComposer(inSel, subSel);"
        " if (picked.secret) {"
        "   return {ok: false, code: 'secret_field', message: 'refusing to type into a password / one-time-code field'};"
        " }"
        " if (!picked.el) {"
        "   const msg = picked.hidden_only ? 'composer input element is hidden or zero-sized' : 'composer input element not found';"
        "   return {ok: false, code: picked.code || 'not_found', message: msg};"
        " }"
        " const ed = picked.el;"
        " ed.setAttribute('data-ca-target-composer', '1');"
        " ed.scrollIntoView({block: 'center'});"
        " ed.focus();"
        " if (ed.isContentEditable && window.getSelection) {"
        "   try {"
        "     const sel = window.getSelection();"
        "     const range = document.createRange();"
        "     range.selectNodeContents(ed);"
        "     range.collapse(false);"
        "     sel.removeAllRanges();"
        "     sel.addRange(range);"
        "   } catch (_) {}"
        " }"
        " const focused = (document.activeElement === ed || (ed.contains && ed.contains(document.activeElement)));"
        " if (!focused) {"
        "   return {ok: false, code: 'not_focusable', message: 'composer input element could not be focused'};"
        " }"
        " return {ok: true, prev_count: resps.length, sub_sel: subSel};"
        "})()"
    ) % (json.dumps(response_selector), json.dumps(input_selector), json.dumps(submit_selector))


def _clear_focused_editor_js(input_selector, marked_only=False):
    return (
        "/*chrome-agent-clear-editor*/ (() => {"
        + _COMPOSER_HELPERS_JS +
        " const inSel = %s;"
        " const markedOnly = %s;"
        " const marked = document.querySelector('[data-ca-target-composer=\"1\"]');"
        " let targets = [];"
        " if (markedOnly && marked) {"
        "   targets = [marked];"
        " } else if (inSel) {"
        "   targets = [...document.querySelectorAll(inSel)].filter(isVis);"
        "   if (marked && !targets.includes(marked)) targets.push(marked);"
        " } else {"
        "   targets = collectCands().filter(e => !isSecret(e) && isVis(e));"
        "   if (marked && !targets.includes(marked)) targets.push(marked);"
        " }"
        " if (!targets.length) return false;"
        " for (const ed of targets) {"
        "   if (isSecret(ed)) continue;"
        "   if ('value' in ed && typeof ed.value === 'string') {"
        "     const proto = ed.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement && window.HTMLTextAreaElement.prototype"
        "       : window.HTMLInputElement && window.HTMLInputElement.prototype;"
        "     const desc = proto ? Object.getOwnPropertyDescriptor(proto, 'value') : null;"
        "     if (desc && desc.set) { desc.set.call(ed, ''); } else { ed.value = ''; }"
        "     ed.dispatchEvent(new Event('input', {bubbles: true}));"
        "   } else {"
        "     ed.textContent = '';"
        "     ed.dispatchEvent(new Event('input', {bubbles: true}));"
        "   }"
        " }"
        " if (marked) {"
        "   marked.focus();"
        "   if (marked.isContentEditable && window.getSelection) {"
        "     try {"
        "       const sel = window.getSelection();"
        "       const range = document.createRange();"
        "       range.selectNodeContents(marked);"
        "       range.collapse(false);"
        "       sel.removeAllRanges();"
        "       sel.addRange(range);"
        "     } catch (_) {}"
        "   }"
        " }"
        " return targets.every(ed => readLiveChars(ed) === 0);"
        "})()"
    ) % (json.dumps(input_selector), "true" if marked_only else "false")


def _verify_composer_inserted_js():
    return (
        "/*chrome-agent-verify-insert*/ (() => {"
        + _COMPOSER_HELPERS_JS +
        " const ed = document.querySelector('[data-ca-target-composer=\"1\"]');"
        " if (!ed) return {ok: false, chars: 0};"
        " const n = readLiveChars(ed);"
        " return {ok: n > 0, chars: n};"
        "})()"
    )


def _trigger_submit_js(submit_selector):
    return (
        "/*chrome-agent-trigger-submit*/ (() => {"
        + _COMPOSER_HELPERS_JS +
        " const sel = %s;"
        " const ed = document.querySelector('[data-ca-target-composer=\"1\"]');"
        " const btn = findSendBtn(sel, ed);"
        " if (btn && !btn.disabled) { btn.click(); return 'clicked'; }"
        " return 'enter';"
        "})()"
    ) % json.dumps(submit_selector)


def _verify_composer_submitted_js():
    return (
        "/*chrome-agent-verify-submit*/ (() => {"
        + _COMPOSER_HELPERS_JS +
        " const ed = document.querySelector('[data-ca-target-composer=\"1\"]');"
        " if (!ed || !ed.isConnected) return {ok: true, remaining_chars: 0};"
        " const rem = readLiveChars(ed);"
        " return {ok: rem === 0, remaining_chars: rem};"
        "})()"
    )


def _poll_turn_state_js(response_selector, stop_selector):
    return (
        "/*chrome-agent-poll-turn*/ (() => {"
        + _COMPOSER_HELPERS_JS +
        " const respSel = %s;"
        " const stopSel = %s;"
        " const all = [...document.querySelectorAll(respSel)];"
        " const fresh = all.filter(el => !el.hasAttribute('data-ca-prev'));"
        " const last = fresh.length ? fresh[fresh.length - 1] : null;"
        " const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };"
        " let busy = false;"
        " if (stopSel) {"
        "   busy = [...document.querySelectorAll(stopSel)].some(vis);"
        " } else {"
        "   busy = [...document.querySelectorAll('button,[role=\"button\"]')].some(e => {"
        "     if (!vis(e) || e.closest('nav, aside')) return false;"
        "     const lab = (e.getAttribute('aria-label') || '') + '|' + (e.innerText || '');"
        "     return /\\bStop\\b|停止生成|停止回覆/i.test(lab);"
        "   });"
        " }"
        " const turnStatus = last ? String(last.getAttribute('data-turn-status') || '').toLowerCase() : '';"
        " if (['streaming', 'generating', 'pending', 'thinking', 'in_progress', 'running', 'busy'].includes(turnStatus)) {"
        "   busy = true;"
        " }"
        " let compRem = 0;"
        " try {"
        "   const markedEd = document.querySelector('[data-ca-target-composer=\"1\"]');"
        "   compRem = (markedEd && markedEd.isConnected) ? readLiveChars(markedEd) : 0;"
        " } catch (_) { compRem = 0; }"
        " const text = last ? String(last.innerText || last.textContent || '').trim() : '';"
        " return {url: location.href, total_count: all.length, fresh_count: fresh.length,"
        "         busy: busy, turn_status: turnStatus, text: text, chars: text.length,"
        "         composer_cleared: compRem === 0, composer_remaining: compRem};"
        "})()"
    ) % (json.dumps(response_selector), json.dumps(stop_selector))


def validate_confined_out_name(out_path):
    if out_path is None:
        return None
    if not isinstance(out_path, str) or has_lone_surrogate(out_path):
        raise ChromeAgentError("out_path must be a plain file name (.md/.txt/.json)", "bad_args")
    name = Path(out_path).name
    if name != out_path or not PLAIN_FILE_RE.fullmatch(name):
        raise ChromeAgentError("out_path in MCP must be a plain file name ending in .md, .txt or .json", "bad_args")
    return name


def _resolve_output_path(settings, out_path, task_id, confine=False):
    out_dir = settings.home / "outputs"
    if out_path and confine:
        dst = out_dir / validate_confined_out_name(out_path)
    elif out_path:
        if not isinstance(out_path, str) or not out_path.strip() or has_lone_surrogate(out_path):
            raise ChromeAgentError("out_path must be a non-empty string path", "bad_args")
        dst = Path(out_path).expanduser().resolve()
    else:
        dst = out_dir / ("%s.md" % task_id)
    dst.parent.mkdir(parents=True, exist_ok=True)
    return dst


def _cleanup_old_tasks(tasks_dir):
    if not tasks_dir.is_dir():
        return
    cutoff = time.time() - TASK_TTL_SECONDS
    for item in tasks_dir.iterdir():
        try:
            if item.is_file() and item.stat().st_mtime < cutoff:
                item.unlink()
        except OSError:
            pass


def converge_turn_worker(agent, spec_path):
    """Poll the target tab until the response stabilizes or timeout is reached; write task JSON + out_path."""
    spec_path = Path(spec_path)
    spec = agent._read_json(spec_path, {})
    if not spec:
        return 2
    task_id = spec["task_id"]
    task_file = Path(spec["task_file"])
    target_id = spec["target"]
    profile = spec["profile"]
    out_path = Path(spec["out_path"])
    response_selector = spec["response_selector"]
    stop_selector = spec.get("stop_selector")
    settle_seconds = float(spec.get("settle_seconds", 1.0))
    poll_interval = float(spec.get("poll_interval", 0.25))
    timeout_s = float(spec.get("timeout", DEFAULT_TASK_TIMEOUT))
    started_ts = float(spec.get("started_ts") or time.time())
    summary_head = bool(spec.get("summary_head", False))

    my_pid = os.getpid()
    my_ident = agent._process_identity(my_pid)
    rec = agent._read_json(task_file, {})
    rec.update({
        "worker_pid": my_pid,
        "worker_identity": my_ident,
        "status": "running",
        "updated_at": agent._now_iso(),
    })
    agent._write_json(task_file, sanitize_for_json(rec))

    last_text = ""
    stable_since = None
    final_url = rec.get("url") or ""
    turn_count = 0
    ever_composer_cleared = bool(spec.get("initial_composer_cleared", False))
    error_code = None
    error_msg = None

    try:
        deadline = started_ts + timeout_s
        while time.time() < deadline:
            with agent.connect() as browser:
                page = browser.attach(target_id)
                try:
                    snap = page.evaluate(_poll_turn_state_js(response_selector, stop_selector), timeout=10.0)
                finally:
                    page.detach()

            if isinstance(snap, dict):
                final_url = snap.get("url") or final_url
                turn_count = int(snap.get("total_count") or 0)
                fresh_count = int(snap.get("fresh_count") or 0)
                busy = bool(snap.get("busy"))
                cur_text = str(snap.get("text") or "")
                if bool(snap.get("composer_cleared", True)):
                    ever_composer_cleared = True

                if fresh_count > 0 and not busy and cur_text:
                    if cur_text == last_text:
                        if stable_since is None:
                            stable_since = time.monotonic()
                        retained_grace = 0.0 if ever_composer_cleared else min(1.5, max(0.25, timeout_s * 0.3))
                        if (time.monotonic() - stable_since) >= (settle_seconds + retained_grace):
                            out_path.parent.mkdir(parents=True, exist_ok=True)
                            clean_body = clean_utf8(cur_text)
                            summary_meta = {}
                            if summary_head:
                                enriched_body, summary_meta = inspect_and_enrich_summary_head(clean_body)
                                clean_body = enriched_body.rstrip("\n")
                            out_path.write_text(clean_body + "\n", encoding="utf-8")
                            done_rec = agent._read_json(task_file, {})
                            done_rec.update({
                                "ok": True,
                                "status": "done",
                                "worker_pid": my_pid,
                                "worker_identity": my_ident,
                                "url": final_url,
                                "chat_url": final_url,
                                "turn_count": turn_count,
                                "chars": len(clean_body),
                                "text": clean_body,
                                "out_path": str(out_path),
                                "elapsed_seconds": round(max(0.0, time.time() - started_ts), 2),
                                "updated_at": agent._now_iso(),
                                "finished_at": agent._now_iso(),
                            })
                            if not ever_composer_cleared:
                                done_rec["composer_retained"] = True
                                done_rec["warning"] = (
                                    "response converged while target composer retained input text"
                                )
                            if summary_meta:
                                done_rec.update(summary_meta)
                            agent._write_json(task_file, sanitize_for_json(done_rec))
                            return 0
                    else:
                        last_text = cur_text
                        stable_since = time.monotonic()
                        prog_rec = agent._read_json(task_file, {})
                        if prog_rec.get("status") == "running":
                            prog_rec.update({
                                "url": final_url,
                                "streamed_chars": len(cur_text),
                                "elapsed_seconds": round(max(0.0, time.time() - started_ts), 2),
                                "updated_at": agent._now_iso(),
                            })
                            agent._write_json(task_file, sanitize_for_json(prog_rec))
                else:
                    last_text = cur_text
                    stable_since = None

            rem = deadline - time.time()
            if rem <= 0:
                break
            time.sleep(min(poll_interval, rem))

        if not ever_composer_cleared:
            error_code = "submit_failed"
            error_msg = (
                "target composer still contained unsubmitted text after %.1fs "
                "(page may have multiple inputs; pass --input-selector / --submit-selector)" % timeout_s
            )
        else:
            error_code = "timeout"
            error_msg = "response did not converge within %.1fs" % timeout_s
    except ChromeAgentError as exc:
        error_code = exc.code
        error_msg = str(exc)
    except Exception as exc:
        error_code = "unexpected"
        error_msg = "%s: %s" % (type(exc).__name__, exc)
    finally:
        release_pool_slot_claim(agent, profile, target_id, consume=True)
        try:
            spec_path.unlink()
        except OSError:
            pass

    err_rec = agent._read_json(task_file, {})
    if err_rec.get("status") != "done":
        if last_text:
            partial_path = out_path.with_suffix(".partial.md")
            try:
                partial_path.write_text(clean_utf8(last_text) + "\n", encoding="utf-8")
                err_rec["partial_out_path"] = str(partial_path)
                err_rec["partial_chars"] = len(last_text)
            except OSError:
                pass
        err_rec.update({
            "ok": False,
            "status": "error",
            "worker_pid": my_pid,
            "worker_identity": my_ident,
            "url": final_url,
            "error": {"code": error_code or "error", "message": error_msg or "task failed"},
            "elapsed_seconds": round(max(0.0, time.time() - started_ts), 2),
            "updated_at": agent._now_iso(),
            "finished_at": agent._now_iso(),
        })
        agent._write_json(task_file, sanitize_for_json(err_rec))
    return 1


def _spawn_task_worker(agent, spec_path):
    """Spawn a windowless detached worker process, or an in-process daemon thread under mock CDP tests."""
    from .cdp import Browser
    if agent.browser_factory is not Browser:
        th = threading.Thread(target=converge_turn_worker, args=(agent, str(spec_path)), daemon=True)
        th.start()
        pid = os.getpid()
        return pid, agent._process_identity(pid), th

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["CHROME_AGENT_HOME"] = str(agent.s.home)
    src_root = str(Path(__file__).resolve().parents[1])
    cur_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src_root if not cur_pp else (src_root + os.pathsep + cur_pp)

    cmd = [
        sys.executable, "-X", "utf8", "-B", "-m", "chrome_agent.cli",
        "--home", str(agent.s.home),
        "--port", str(agent.s.port),
        "--user-data-dir", str(agent.s.user_data_dir),
        "--mode", agent.s.mode,
    ]
    if getattr(agent.s, "config_path", None):
        cmd.extend(["--config", str(agent.s.config_path)])
    cmd.extend(["_task-worker", str(spec_path)])
    kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  close_fds=True, env=env)
    if IS_WINDOWS:
        kwargs.update(platform_win.hidden_popen_kwargs())
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    return proc.pid, agent._process_identity(proc.pid), proc


def _norm_chat_url(u):
    return (u or "").strip().rstrip("/")


def _find_matching_chat_tab(agent, browser, chat_url, resolved_prof):
    want = _norm_chat_url(chat_url)
    if not want:
        return None
    tabs_meta = agent._tabs()
    started_prof = (agent.state() or {}).get("profile", agent.s.profile)
    for p in browser.targets():
        tid = p["targetId"]
        if _norm_chat_url(p.get("url")) != want:
            continue
        if target_is_in_use_by_live_worker(agent, tid):
            continue
        tab_prof = (tabs_meta.get(tid) or {}).get("profile") or started_prof
        if tab_prof == resolved_prof:
            return tid
    return None


def _submit_and_schedule(agent, *, is_followup, prompt, url=None, chat_url=None, target=None, conv_id=None,
                         profile=None, input_selector=None, submit_selector=None, response_selector=None,
                         stop_selector=None, settle_seconds=0.4, poll_interval=0.2, timeout=DEFAULT_TASK_TIMEOUT,
                         wait_seconds=DEFAULT_WAIT_SECONDS, background=False, out_path=None,
                         summary_head=False, force_overwrite_draft=False, confine_out=False):
    if not isinstance(prompt, str) or not prompt.strip() or has_lone_surrogate(prompt):
        raise ChromeAgentError("prompt must be a non-empty UTF-8 string", "bad_args")
    input_selector = strict_optional_str(input_selector, "input_selector")
    submit_selector = strict_optional_str(submit_selector, "submit_selector")
    response_selector = strict_optional_str(response_selector, "response_selector") or (
        "[data-test-id=\"model-response\"], model-response, [data-message-author-role=\"assistant\"],"
        " .assistant-response, [data-ca-response]"
    )
    stop_selector = strict_optional_str(stop_selector, "stop_selector")
    url = strict_optional_str(url, "url")
    chat_url = strict_optional_str(chat_url, "chat_url")
    target_arg = strict_optional_str(target, "target")
    conv_arg = strict_optional_str(conv_id, "conv_id")
    if target_arg and conv_arg and target_arg != conv_arg:
        raise ChromeAgentError("pass either target or conv_id, not two different ids", "bad_args")
    chosen_target = target_arg or conv_arg

    background = strict_bool(background, "background", False)
    summary_head = strict_bool(summary_head, "summary_head", False)
    force_overwrite_draft = strict_bool(force_overwrite_draft, "force_overwrite_draft", False)
    wait_s = strict_number(wait_seconds, "wait_seconds", DEFAULT_WAIT_SECONDS, minimum=0.0, maximum=MAX_WAIT_SECONDS)
    timeout_s = strict_number(timeout, "timeout", DEFAULT_TASK_TIMEOUT, minimum=0.5, maximum=MAX_TASK_TIMEOUT)
    settle_s = strict_number(settle_seconds, "settle_seconds", 0.4, minimum=0.0, maximum=30.0)
    poll_s = strict_number(poll_interval, "poll_interval", 0.2, minimum=0.02, maximum=10.0)

    if chat_url is not None:
        agent._check_url(chat_url)
        if chat_url.lower() == "about:blank":
            raise ChromeAgentError("chat_url must be an http(s):// conversation URL, not about:blank", "bad_args")
        if chosen_target:
            raise ChromeAgentError("pass either chat_url or target/conv_id, not both", "bad_args")
        if url is not None and _norm_chat_url(url) != _norm_chat_url(chat_url):
            raise ChromeAgentError("pass either url or chat_url, not two different URLs", "bad_args")

    if is_followup and not chosen_target and not chat_url:
        raise ChromeAgentError("followup requires target, conv_id, or chat_url", "bad_args")
    if not is_followup and chosen_target and url:
        raise ChromeAgentError("dispatch opens or claims a tab; omit target or use followup", "bad_args")
    if url is not None:
        agent._check_url(url)

    resolved_prof = agent.s.resolve_profile(profile) if profile else (agent.state() or {}).get("profile", agent.s.profile)
    validate_profile(resolved_prof)

    tasks_dir = agent.s.tasks_dir
    tasks_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_old_tasks(tasks_dir)
    task_id = make_task_id()
    dst_out = _resolve_output_path(agent.s, out_path, task_id, confine=confine_out)

    draft_meta = {
        "draft_protected": False,
        "draft_guard_triggered": False,
        "draft_guard_action": "none",
        "draft_chars": 0,
    }

    target_id = None
    resumed_via = None
    reopened_chat_tid = None
    opened_fresh_for_dispatch = False
    pin_existing_conversation = bool(is_followup or chosen_target or chat_url)

    if chosen_target:
        with agent.connect() as browser:
            target_id = agent.resolve_target(browser, chosen_target)
    elif chat_url:
        with agent.connect() as browser:
            existing_tid = _find_matching_chat_tab(agent, browser, chat_url, resolved_prof)
        if existing_tid:
            target_id = existing_tid
            resumed_via = "existing_tab"
        else:
            opened = agent.open(chat_url, profile=resolved_prof)
            target_id = opened["id"]
            reopened_chat_tid = target_id
            resumed_via = "reopened_chat_url"
    else:
        claimed_tid, pre_draft_meta = claim_ready_pool_tab(agent, resolved_prof, url=url)
        if pre_draft_meta:
            draft_meta = pre_draft_meta
        if claimed_tid:
            target_id = claimed_tid
        else:
            opened = agent.open(url or "about:blank", profile=resolved_prof)
            target_id = opened["id"]
            opened_fresh_for_dispatch = True

    prompt_to_send = (SUMMARY_HEAD_PROMPT_PREFIX + prompt) if summary_head else prompt

    # Attach, enforce fail-closed Draft Guard (B-1, B-2, R2-B-1, R2-S-2, R2-S-3, R3-B-1..3), insert, verify, and submit
    retry_opened_tid = None
    submit_triggered = False
    initial_composer_cleared = False
    try:
        with agent.connect() as browser:
            ws_url = (agent.state() or {}).get("ws_url")
            pages_map = {p["targetId"]: p for p in browser.targets()}
            live_url = (pages_map.get(target_id) or {}).get("url", chat_url or url or "")
            page = browser.attach(target_id)
            try:
                probe = inspect_page_draft(page, selector=input_selector, scan_all=True)
                if probe.get("secret"):
                    raise ChromeAgentError("refusing to type into a password / one-time-code field", "secret_field")

                need_force_clear = False
                if probe["has_draft"] or not probe["probe_ok"]:
                    is_unreadable = not probe["probe_ok"]
                    if force_overwrite_draft:
                        need_force_clear = True
                        draft_meta = {
                            "draft_protected": False,
                            "draft_guard_triggered": True,
                            "draft_guard_action": "force_cleared",
                            "draft_chars": 0 if is_unreadable else probe["draft_chars"],
                        }
                    elif pin_existing_conversation:
                        why = "draft_unreadable_on_followup" if is_unreadable else "blocked_on_followup"
                        register_preserved_draft(
                            agent, resolved_prof, target_id, probe["draft_chars"],
                            reason=why, url=live_url, persistent_draft=False, ws_url=ws_url,
                        )
                        reopened_chat_tid = None  # keep preserved draft tab intact
                        if is_unreadable:
                            raise ChromeAgentError(
                                "composer draft check failed on target tab %s; Draft Guard failed closed and "
                                "refused to submit so any unsent draft is protected" % target_id,
                                "draft_unreadable",
                            )
                        raise ChromeAgentError(
                            "unsent draft (%d chars) exists on target tab %s; Draft Guard refused to overwrite "
                            "(pass force_overwrite_draft to overwrite)" % (probe["draft_chars"], target_id),
                            "draft_conflict",
                        )
                    elif opened_fresh_for_dispatch:
                        # Brand-new tab opened by this dispatch call already has a draft / unreadable composer:
                        # close ONLY this newly opened tab immediately so failed dispatches never accumulate tabs.
                        page.detach()
                        page = None
                        browser.close_target(target_id)
                        tabs = agent._tabs()
                        tabs.pop(target_id, None)
                        agent._save_tabs(tabs)
                        opened_fresh_for_dispatch = False
                        if is_unreadable:
                            raise ChromeAgentError(
                                "composer draft check failed on newly opened tab; Draft Guard failed closed "
                                "and closed the extra tab",
                                "draft_unreadable",
                            )
                        raise ChromeAgentError(
                            "newly opened tab already contains an unsent draft (%d chars); Draft Guard closed "
                            "the extra tab rather than overwriting it" % probe["draft_chars"],
                            "draft_conflict",
                        )
                    else:
                        # Pre-warmed pool tab held a draft / unreadable composer: preserve it and open ONE fresh tab
                        page.detach()
                        page = None
                        why = "draft_unreadable" if is_unreadable else "has_draft"
                        register_preserved_draft(
                            agent, resolved_prof, target_id, probe["draft_chars"],
                            reason=why, url=live_url, persistent_draft=False, ws_url=ws_url,
                        )
                        fresh = agent.open(url or "about:blank", profile=resolved_prof)
                        retry_opened_tid = fresh["id"]
                        target_id = retry_opened_tid
                        page = browser.attach(target_id)
                        probe2 = inspect_page_draft(page, selector=input_selector, scan_all=True)
                        if probe2["has_draft"] or not probe2["probe_ok"]:
                            page.detach()
                            page = None
                            browser.close_target(retry_opened_tid)
                            tabs = agent._tabs()
                            tabs.pop(retry_opened_tid, None)
                            agent._save_tabs(tabs)
                            retry_opened_tid = None
                            if not probe2["probe_ok"]:
                                raise ChromeAgentError(
                                    "composer draft check failed on fresh tab; Draft Guard failed closed and "
                                    "preserved the original tab",
                                    "draft_unreadable",
                                )
                            raise ChromeAgentError(
                                "fresh tab also contains an unsent draft (%d chars); Draft Guard closed the "
                                "extra retry tab and preserved the original draft tab" % probe2["draft_chars"],
                                "draft_conflict",
                            )
                        draft_meta = {
                            "draft_protected": True,
                            "draft_guard_triggered": True,
                            "draft_guard_action": "opened_fresh_slot",
                            "draft_chars": probe["draft_chars"],
                        }

                prep = page.evaluate(_mark_and_submit_js(input_selector, submit_selector, response_selector),
                                     timeout=10.0)
                if not isinstance(prep, dict) or not prep.get("ok"):
                    code = (prep or {}).get("code", "not_found") if isinstance(prep, dict) else "js_error"
                    msg = (prep or {}).get("message", "could not prepare composer") if isinstance(prep, dict) else "composer error"
                    raise ChromeAgentError(msg, code)

                if need_force_clear:
                    cleared = page.evaluate(_clear_focused_editor_js(input_selector, marked_only=False), timeout=5.0)
                    if cleared is not True:
                        raise ChromeAgentError(
                            "could not verify composer was cleared before overwrite; aborting submit",
                            "draft_unreadable",
                        )

                page.send("Input.insertText", {"text": prompt_to_send})
                ver = page.evaluate(_verify_composer_inserted_js(), timeout=5.0)
                if not isinstance(ver, dict) or not ver.get("ok"):
                    raise ChromeAgentError(
                        "composer remained empty after text insertion; refusing to submit an empty prompt",
                        "insert_failed",
                    )

                submit_triggered = True
                how = page.evaluate(_trigger_submit_js(submit_selector), timeout=10.0)
                if how != "clicked":
                    page.key("Enter", "Enter", 13, text="\r")

                # R3-B-3: Never fail early, wipe composer, or close tab after submit has been triggered;
                # hand off to converge_turn_worker so slow server-ACK composer clears converge naturally.
                try:
                    sub_ver = page.evaluate(_verify_composer_submitted_js(), timeout=5.0)
                    initial_composer_cleared = bool(isinstance(sub_ver, dict) and sub_ver.get("ok"))
                except ChromeAgentError:
                    initial_composer_cleared = False

                try:
                    cur_url = page.evaluate("location.href", timeout=5.0) or live_url
                except ChromeAgentError:
                    cur_url = live_url
            finally:
                if page is not None:
                    page.detach()
    except Exception:
        if not submit_triggered:
            extra_to_close = [retry_opened_tid, reopened_chat_tid]
            if opened_fresh_for_dispatch:
                extra_to_close.append(target_id)
            for extra_tid in extra_to_close:
                if extra_tid:
                    try:
                        with agent.connect() as browser:
                            browser.close_target(extra_tid)
                        tabs = agent._tabs()
                        tabs.pop(extra_tid, None)
                        agent._save_tabs(tabs)
                    except Exception:
                        pass
        release_pool_slot_claim(agent, resolved_prof, target_id, consume=False)
        raise

    started_ts = time.time()
    deadline_ts = started_ts + timeout_s + 30.0
    task_file = tasks_dir / ("%s.json" % task_id)
    spec_file = tasks_dir / ("%s.spec.json" % task_id)

    task_record = {
        "ok": True,
        "task_id": task_id,
        "kind": "followup" if is_followup else "dispatch",
        "status": "running",
        "target": target_id,
        "conv_id": target_id,
        "profile": resolved_prof,
        "url": cur_url,
        "chat_url": cur_url,
        "summary_head": summary_head,
        "out_path": str(dst_out),
        "started_at": agent._now_iso(),
        "started_ts": started_ts,
        "deadline_ts": deadline_ts,
        "timeout": timeout_s,
        "draft_guard": draft_meta,
    }
    if resumed_via:
        task_record["resumed_via"] = resumed_via
    agent._write_json(task_file, sanitize_for_json(task_record))

    spec_record = {
        "task_id": task_id,
        "task_file": str(task_file),
        "target": target_id,
        "profile": resolved_prof,
        "out_path": str(dst_out),
        "response_selector": response_selector,
        "stop_selector": stop_selector,
        "settle_seconds": settle_s,
        "poll_interval": poll_s,
        "timeout": timeout_s,
        "started_ts": started_ts,
        "summary_head": summary_head,
        "initial_composer_cleared": initial_composer_cleared,
    }
    agent._write_json(spec_file, sanitize_for_json(spec_record))

    wpid, wident, handle = _spawn_task_worker(agent, spec_file)
    if not isinstance(handle, threading.Thread):
        cur_rec = agent._read_json(task_file, {})
        if cur_rec.get("status") == "running" and not cur_rec.get("worker_pid"):
            cur_rec["worker_pid"] = wpid
            cur_rec["worker_identity"] = wident
            agent._write_json(task_file, sanitize_for_json(cur_rec))

    effective_wait = 0.0 if background else wait_s
    wait_deadline = time.monotonic() + effective_wait
    while time.monotonic() < wait_deadline:
        snap = agent._read_json(task_file, {})
        if snap.get("status") in ("done", "error"):
            break
        if isinstance(handle, threading.Thread):
            handle.join(timeout=min(0.05, max(0.0, wait_deadline - time.monotonic())))
            if not handle.is_alive():
                break
        else:
            if handle.poll() is not None:
                break
            time.sleep(min(0.05, max(0.0, wait_deadline - time.monotonic())))

    final_snap = inspect_task_record(agent, task_file, include_text=True)
    if final_snap.get("status") == "done":
        return final_snap
    if final_snap.get("status") == "error":
        err = final_snap.get("error") or {}
        raise ChromeAgentError(err.get("message") or "task failed", err.get("code") or "error")

    running_res = {
        "ok": True,
        "status": "running",
        "background": True,
        "task_id": task_id,
        "target": target_id,
        "conv_id": target_id,
        "profile": resolved_prof,
        "url": final_snap.get("url") or cur_url,
        "chat_url": final_snap.get("url") or cur_url,
        "summary_head": summary_head,
        "out_path": str(dst_out),
        "elapsed_seconds": round(max(0.0, time.time() - started_ts), 2),
        "draft_guard": draft_meta,
    }
    if resumed_via:
        running_res["resumed_via"] = resumed_via
    return running_res


def dispatch_task(agent, prompt, **kwargs):
    return _submit_and_schedule(agent, is_followup=False, prompt=prompt, **kwargs)


def followup_task(agent, prompt, **kwargs):
    return _submit_and_schedule(agent, is_followup=True, prompt=prompt, **kwargs)


def inspect_task_record(agent, task_file, include_text=False):
    meta = agent._read_json(task_file, {})
    if not isinstance(meta, dict) or not meta:
        return {}
    status_val = meta.get("status")
    now = time.time()
    started_ts = float(meta.get("started_ts") or now)
    deadline_ts = float(meta.get("deadline_ts") or (started_ts + DEFAULT_TASK_TIMEOUT + 30.0))
    wpid = int(meta.get("worker_pid") or 0)
    wident = meta.get("worker_identity") or {}

    if status_val == "running":
        alive = wpid > 0 and agent._process_alive(wpid)
        pid_reused = False
        if alive and wident.get("created"):
            cur_ident = agent._process_identity(wpid)
            if cur_ident.get("created") and cur_ident != wident:
                pid_reused = True
        missing_pid_expired = (wpid <= 0) and ((now - started_ts) > MISSING_PID_GRACE_SEC)
        past_deadline = now >= deadline_ts

        if (wpid > 0 and not alive) or pid_reused or missing_pid_expired or past_deadline:
            time.sleep(0.02)
            refreshed = agent._read_json(task_file, {})
            if isinstance(refreshed, dict) and refreshed:
                meta = refreshed
                status_val = meta.get("status")
            if status_val == "running":
                if past_deadline:
                    reason = "deadline_exceeded"
                    msg = "background task exceeded its hard deadline"
                elif pid_reused:
                    reason = "pid_reused"
                    msg = "background worker PID was recycled by the OS"
                elif missing_pid_expired:
                    reason = "worker_never_started"
                    msg = "background worker did not register a PID in time"
                else:
                    reason = "worker_exited"
                    msg = "background worker exited before writing a result"
                meta.update({
                    "ok": False,
                    "status": "error",
                    "failure_reason": reason,
                    "error": {"code": "timeout" if past_deadline else "worker_exited", "message": msg},
                    "elapsed_seconds": round(max(0.0, now - started_ts), 2),
                    "updated_at": agent._now_iso(),
                    "finished_at": agent._now_iso(),
                })
                agent._write_json(task_file, sanitize_for_json(meta))
                if meta.get("profile") and meta.get("target"):
                    release_pool_slot_claim(agent, meta["profile"], meta["target"], consume=True)
        else:
            meta["elapsed_seconds"] = round(max(0.0, now - started_ts), 2)

    out_p = meta.get("out_path")
    if out_p:
        op = Path(out_p)
        meta["out_exists"] = op.is_file()
        if not include_text:
            meta = dict(meta)
            meta.pop("text", None)
        elif "text" not in meta and op.is_file():
            meta["text"] = op.read_text(encoding="utf-8", errors="replace").rstrip("\n")
    return meta


def task_status(agent, task_id=None, list_all=False, include_text=False):
    list_all = strict_bool(list_all, "list_all", False)
    include_text = strict_bool(include_text, "include_text", False)
    tasks_dir = agent.s.tasks_dir

    if task_id is not None and not list_all:
        tid = validate_task_id(task_id)
        task_file = tasks_dir / ("%s.json" % tid)
        if not task_file.is_file():
            raise ChromeAgentError("task %r not found" % tid, "not_found")
        return inspect_task_record(agent, task_file, include_text=include_text)

    items = []
    if tasks_dir.is_dir():
        files = sorted(
            (p for p in tasks_dir.glob("*.json") if not p.name.endswith(".spec.json")),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for fp in files[:50]:
            rec = inspect_task_record(agent, fp, include_text=False)
            if rec and rec.get("task_id"):
                items.append({
                    "task_id": rec.get("task_id"),
                    "kind": rec.get("kind"),
                    "status": rec.get("status"),
                    "ok": rec.get("ok"),
                    "target": rec.get("target"),
                    "conv_id": rec.get("conv_id"),
                    "profile": rec.get("profile"),
                    "url": rec.get("url"),
                    "chat_url": rec.get("chat_url") or rec.get("url"),
                    "chars": rec.get("chars"),
                    "out_path": rec.get("out_path"),
                    "elapsed_seconds": rec.get("elapsed_seconds"),
                    "updated_at": rec.get("updated_at") or rec.get("started_at"),
                    "error": rec.get("error"),
                })
    return {
        "count": len(items),
        "running_count": sum(1 for x in items if x.get("status") == "running"),
        "tasks": items,
    }
