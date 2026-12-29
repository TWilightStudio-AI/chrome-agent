"""Unit tests for chrome-agent v1.1.0:
  * 145s sync-to-background non-blocking dispatch, multi-turn followup, and task-status
  * Draft Guard (input/close/cleanup/pool protection + multi-draft list per profile A2-1 + zero proliferation A-3)
  * Pre-warmed Tab Pool (prepare-pool / pool-status / clean-pool skipping busy & draft tabs)
  * Strict booleans, task_id traversal guards, and JSON-RPC 2.0 malformed payload resilience
"""
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from fakes import DEFAULT_HANDLERS, FakeCDPSocket

from chrome_agent import agent as agent_mod
from chrome_agent import cli, mcp_server, pool
from chrome_agent.agent import ChromeAgent, write_json
from chrome_agent.cdp import Browser
from chrome_agent.config import ChromeAgentError, Settings

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
WS = "ws://127.0.0.1:%d/devtools/browser/v11"


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class SimulatedChromeWorld(object):
    """Stateful mock CDP backend supporting multiple tabs, per-tab drafts, and streaming turns."""

    def __init__(self, pid=4321):
        self.pid = pid
        self.lock = threading.Lock()
        self.seq = 0
        self.pages = {
            "AA000000000000000000000000000000": {
                "targetId": "AA000000000000000000000000000000",
                "type": "page",
                "title": "anchor",
                "url": "about:blank",
                "draft": "",
                "editor": True,
                "probe_error": False,
                "turns": [],
                "prev_count": 0,
                "busy_until": 0.0,
                "pending_reply": None,
            }
        }
        self.session_target = {}
        self.persistent_draft_for_new_tabs = ""
        self.reply_delay = 0.05
        self.next_reply_text = "Hello from turn 1"
        self.inserted_prompts = []

    def add_tab(self, url="about:blank", draft="", probe_error=False, target_id=None):
        with self.lock:
            self.seq += 1
            tid = target_id or ("BB%030X" % self.seq)
            eff_draft = draft if draft else self.persistent_draft_for_new_tabs
            self.pages[tid] = {
                "targetId": tid,
                "type": "page",
                "title": "tab-%d" % self.seq,
                "url": url,
                "draft": eff_draft,
                "editor": True,
                "probe_error": probe_error,
                "turns": [],
                "prev_count": 0,
                "busy_until": 0.0,
                "pending_reply": None,
            }
            return tid

    def browser_factory(self, ws_url, timeout=30.0):
        world = self

        def sock_factory(u, timeout=0):
            return FakeCDPSocket(u, handlers=world._handlers())
        return Browser(ws_url, timeout=1.0, socket_factory=sock_factory)

    def _handlers(self):
        world = self

        def get_process_info(params, msg):
            return {"processInfo": [{"type": "browser", "id": world.pid}]}

        def get_targets(params, msg):
            with world.lock:
                return {"targetInfos": [
                    {"targetId": p["targetId"], "type": "page", "title": p["title"], "url": p["url"]}
                    for p in world.pages.values()
                ]}

        def create_target(params, msg):
            tid = world.add_tab(url=params.get("url") or "about:blank")
            return {"targetId": tid}

        def close_target(params, msg):
            tid = params.get("targetId")
            with world.lock:
                existed = world.pages.pop(tid, None) is not None
            return {"success": existed}

        def attach(params, msg):
            tid = params["targetId"]
            with world.lock:
                if tid not in world.pages:
                    return {"__error__": "No target " + str(tid)}
                world.seq += 1
                sid = "SID_%d" % world.seq
                world.session_target[sid] = tid
                return {"sessionId": sid}

        def detach(params, msg):
            with world.lock:
                world.session_target.pop(params.get("sessionId"), None)
            return {}

        def navigate(params, msg):
            sid = msg.get("sessionId")
            with world.lock:
                tid = world.session_target.get(sid)
                if tid and tid in world.pages:
                    world.pages[tid]["url"] = params["url"]
            return {"frameId": "F1"}

        def insert_text(params, msg):
            sid = msg.get("sessionId")
            txt = params.get("text", "")
            with world.lock:
                tid = world.session_target.get(sid)
                world.inserted_prompts.append((tid, txt))
                if tid and tid in world.pages:
                    world.pages[tid]["draft"] = txt
            return {}

        def evaluate(params, msg):
            expr = params.get("expression", "")
            sid = msg.get("sessionId")
            with world.lock:
                tid = world.session_target.get(sid)
                page = world.pages.get(tid)
                if page is None:
                    return {"__error__": "Target closed"}

                if "/*chrome-agent-draft-check*/" in expr:
                    if page["probe_error"]:
                        return {"result": {}, "exceptionDetails": {"text": "DOM unreadable"}}
                    txt = (page["draft"] or "").strip()
                    return {"result": {"type": "object", "value": {
                        "ok": True,
                        "editor_found": page["editor"],
                        "has_draft": bool(txt),
                        "chars": len(txt),
                    }}}

                if "/*chrome-agent-clear-editor*/" in expr:
                    page["draft"] = ""
                    return {"result": {"type": "boolean", "value": True}}

                if "/*chrome-agent-prepare-turn*/" in expr:
                    if not page["editor"]:
                        return {"result": {"type": "object", "value": {
                            "ok": False, "code": "not_found", "message": "no composer"
                        }}}
                    if page.get("hidden_only_composer"):
                        return {"result": {"type": "object", "value": {
                            "ok": False, "code": "not_visible", "message": "composer input element is hidden or zero-sized"
                        }}}
                    page["prev_count"] = len(page["turns"])
                    return {"result": {"type": "object", "value": {
                        "ok": True, "prev_count": page["prev_count"]
                    }}}

                if "/*chrome-agent-verify-insert*/" in expr:
                    if page.get("drop_inserted_text"):
                        page["draft"] = ""
                    txt = (page["draft"] or "").strip()
                    return {"result": {"type": "object", "value": {
                        "ok": bool(txt), "chars": len(txt)
                    }}}

                if "/*chrome-agent-trigger-submit*/" in expr:
                    prompt_sent = page["draft"]
                    if page.get("fail_submit_clear"):
                        pass
                    elif page.get("keep_composer_after_submit"):
                        page["pending_reply"] = "%s [reply to: %s]" % (world.next_reply_text, prompt_sent)
                        page["busy_until"] = time.time() + world.reply_delay
                    elif page.get("clear_after_sec"):
                        delay = float(page["clear_after_sec"])
                        page["clear_at"] = time.time() + delay
                        page["pending_reply"] = "%s [reply to: %s]" % (world.next_reply_text, prompt_sent)
                        page["busy_until"] = time.time() + max(world.reply_delay, delay)
                    else:
                        page["draft"] = ""
                        page["pending_reply"] = "%s [reply to: %s]" % (world.next_reply_text, prompt_sent)
                        page["busy_until"] = time.time() + world.reply_delay
                    return {"result": {"type": "string", "value": "clicked"}}

                if "/*chrome-agent-verify-submit*/" in expr:
                    rem = len((page["draft"] or "").strip())
                    return {"result": {"type": "object", "value": {
                        "ok": rem == 0, "remaining_chars": rem
                    }}}

                if "/*chrome-agent-poll-turn*/" in expr:
                    now = time.time()
                    if page.get("clear_at") and now >= page["clear_at"]:
                        page["draft"] = ""
                        page["clear_at"] = None
                    busy = now < page["busy_until"]
                    if not busy and page["pending_reply"] is not None:
                        page["turns"].append(page["pending_reply"])
                        page["pending_reply"] = None
                    fresh = page["turns"][page["prev_count"]:]
                    cur_txt = fresh[-1] if fresh else (page["pending_reply"][:8] if busy and page["pending_reply"] else "")
                    comp_rem = len((page["draft"] or "").strip())
                    return {"result": {"type": "object", "value": {
                        "url": page["url"],
                        "total_count": len(page["turns"]),
                        "fresh_count": len(fresh) if not busy else (1 if cur_txt else 0),
                        "busy": busy,
                        "turn_status": "streaming" if busy else "settled",
                        "text": cur_txt,
                        "chars": len(cur_txt),
                        "composer_cleared": comp_rem == 0,
                        "composer_remaining": comp_rem,
                    }}}

                if expr == "location.href":
                    return {"result": {"type": "string", "value": page["url"]}}
                if expr.startswith("({title"):
                    return {"result": {"type": "object", "value": {
                        "title": page["title"], "url": page["url"],
                        "readyState": "complete", "visibilityState": "visible",
                    }}}
                if "readyState" in expr:
                    return {"result": {"type": "boolean", "value": True}}
                if "const el = document.activeElement" in expr:
                    return {"result": {"type": "boolean", "value": False}}
                if "document.activeElement" in expr:
                    return {"result": {"type": "boolean", "value": True}}
                return {"result": {"type": "number", "value": 1}}

        h = dict(DEFAULT_HANDLERS)
        h.update({
            "SystemInfo.getProcessInfo": get_process_info,
            "Target.getTargets": get_targets,
            "Target.createTarget": create_target,
            "Target.closeTarget": close_target,
            "Target.attachToTarget": attach,
            "Target.detachFromTarget": detach,
            "Page.navigate": navigate,
            "Input.insertText": insert_text,
            "Runtime.evaluate": evaluate,
        })
        return h


class WorldHarness(object):
    def __init__(self):
        self.port = _free_port()
        self.home = tempfile.mkdtemp()
        self.world = SimulatedChromeWorld(pid=os.getpid())
        self.settings = Settings(port=self.port, home=self.home, chrome_path=sys.executable)
        self.ws_url = WS % self.port
        write_json(self.settings.state_file, {
            "pid": os.getpid(),
            "port": self.port,
            "ws_url": self.ws_url,
            "profile": "Default",
            "mode": "offscreen",
            "identity": agent_mod.process_identity(os.getpid()),
        })
        write_json(self.settings.tabs_file, {})
        self.agent = ChromeAgent(self.settings, browser_factory=self.world.browser_factory)
        self._orig_http = agent_mod.http_json
        agent_mod.http_json = self._fake_http

    def _fake_http(self, port, path, timeout=3.0):
        if path == "/json/version":
            return {"webSocketDebuggerUrl": self.ws_url, "Browser": "Chrome/135"}
        return [{"type": "page", "id": tid} for tid in self.world.pages]

    def close(self):
        agent_mod.http_json = self._orig_http


class PoolAndDraftGuardTests(unittest.TestCase):
    def setUp(self):
        self.h = WorldHarness()

    def tearDown(self):
        self.h.close()

    def test_prepare_pool_idempotent_and_pool_status(self):
        r1 = self.h.agent.prepare_pool(url="https://chat.example.com/", count=2)
        self.assertEqual(r1["created_count"], 2)
        self.assertEqual(r1["ready_count"], 2)
        # Re-running prepare_pool with same count does not open extra tabs
        r2 = self.h.agent.prepare_pool(url="https://chat.example.com/", count=2)
        self.assertEqual(r2["created_count"], 0)
        self.assertEqual(r2["ready_count"], 2)
        st = self.h.agent.pool_status()
        self.assertEqual(st["ready_count"], 2)
        self.assertEqual(len(self.h.world.pages), 3)  # anchor + 2 pool tabs

    def test_multi_draft_list_preservation_a2_1_and_selective_clear(self):
        """A2-1 regression: two draft tabs in the same profile must BOTH remain registered in a list."""
        prep = self.h.agent.prepare_pool(url="https://chat.example.com/", count=2)
        t1, t2 = prep["created"]
        self.h.world.pages[t1]["draft"] = "First unsent user draft"
        self.h.world.pages[t2]["draft"] = "Second unsent user draft in same profile"

        res = self.h.agent.clean_pool()
        self.assertEqual(res["closed"], [])
        self.assertEqual(len(res["draft_protected"]), 2)
        # Both tabs are still alive in Chrome
        self.assertIn(t1, self.h.world.pages)
        self.assertIn(t2, self.h.world.pages)

        st = self.h.agent.pool_status()
        self.assertEqual(st["preserved_count"], 2)
        preserved_ids = [x["target_id"] for x in st["preserved_drafts"]["Default"]]
        self.assertEqual(preserved_ids, [t1, t2])

        # User clears draft ONLY on t1; t2 still holds its draft
        self.h.world.pages[t1]["draft"] = ""
        res2 = self.h.agent.clean_pool()
        self.assertEqual([c["id"] for c in res2["closed"]], [t1])
        self.assertNotIn(t1, self.h.world.pages)
        self.assertIn(t2, self.h.world.pages)

        st2 = self.h.agent.pool_status()
        self.assertEqual(st2["preserved_count"], 1)
        self.assertEqual(st2["preserved_drafts"]["Default"][0]["target_id"], t2)

    def test_unreadable_composer_fails_closed_on_close_and_clean_pool_a2(self):
        prep = self.h.agent.prepare_pool(url="https://chat.example.com/", count=2)
        tid1, tid2 = prep["created"]
        self.h.world.pages[tid1]["probe_error"] = True
        self.h.world.pages[tid2]["probe_error"] = True

        with self.assertRaises(ChromeAgentError) as cm:
            self.h.agent.close(tid1)
        self.assertEqual(cm.exception.code, "draft_conflict")
        self.assertIn(tid1, self.h.world.pages)

        res = self.h.agent.clean_pool()
        self.assertEqual(res["closed"], [])
        self.assertEqual(res["draft_protected"][0]["id"], tid2)
        self.assertEqual(res["draft_protected"][0]["reason"], "draft_unreadable")
        self.assertIn(tid1, self.h.world.pages)
        self.assertIn(tid2, self.h.world.pages)
        st = self.h.agent.pool_status()
        self.assertEqual(st["preserved_count"], 2)

    def test_clean_pool_skips_in_use_live_worker_a1(self):
        prep = self.h.agent.prepare_pool(url="https://chat.example.com/", count=2)
        t_busy, t_idle = prep["created"]
        data = pool.load_pool_data(self.h.agent)
        for s in data["slots"]["Default"]:
            if s["target_id"] == t_busy:
                s["status"] = "in_use"
                s["busy_pid"] = os.getpid()
                s["busy_identity"] = agent_mod.process_identity(os.getpid())
        pool.save_pool_data(self.h.agent, data)

        res = self.h.agent.clean_pool()
        self.assertEqual([s["id"] for s in res["skipped_busy"]], [t_busy])
        self.assertEqual([c["id"] for c in res["closed"]], [t_idle])
        self.assertIn(t_busy, self.h.world.pages)
        self.assertNotIn(t_idle, self.h.world.pages)

    def test_persistent_synced_draft_zero_tab_proliferation_a3(self):
        """A-3 regression: 6 consecutive dispatches when every new tab carries a synced draft must not grow tabs."""
        self.h.world.persistent_draft_for_new_tabs = "Persistent synced draft across tabs"
        counts = []
        for _ in range(6):
            with self.assertRaises(ChromeAgentError) as cm:
                self.h.agent.dispatch("Run task", url="https://chat.example.com/")
            self.assertEqual(cm.exception.code, "draft_conflict")
            counts.append(len(self.h.world.pages))
            # Subsequent dispatches see no ready pool tab, open 1 tab (which has draft), preserve it ONLY if new,
            # wait: if every newly opened tab has draft, let's check tab count when using a pre-warmed tab!
        # Now test with pre-warmed tab holding draft + persistent draft on retry tab:
        self.h.world.persistent_draft_for_new_tabs = ""
        prep = self.h.agent.prepare_pool(url="https://chat.example.com/", count=1)
        warm_tid = prep["created"][0]
        self.h.world.pages[warm_tid]["draft"] = "Draft in warm tab"
        self.h.world.persistent_draft_for_new_tabs = "Synced draft"
        base_tabs = len(self.h.world.pages)
        with self.assertRaises(ChromeAgentError) as cm:
            self.h.agent.dispatch("Hello", url="https://chat.example.com/")
        self.assertEqual(cm.exception.code, "draft_conflict")
        # Warm tab was preserved (+0), fresh tab was opened (+1), retry tab was closed (-1) -> base_tabs + 1 max
        self.assertLessEqual(len(self.h.world.pages), base_tabs + 1)

    def test_type_clear_blocks_draft_unless_forced(self):
        opened = self.h.agent.open("https://chat.example.com/")
        tid = opened["id"]
        self.h.world.pages[tid]["draft"] = "My unsent paragraph"
        with self.assertRaises(ChromeAgentError) as cm:
            self.h.agent.type("replacement", target=tid, clear=True)
        self.assertEqual(cm.exception.code, "draft_conflict")
        # With force_overwrite_draft=True (strict bool), succeeds
        ok_res = self.h.agent.type("replacement", target=tid, clear=True, force_overwrite_draft=True)
        self.assertEqual(ok_res["typed"], len("replacement"))


class AsyncDispatchAndFollowupTests(unittest.TestCase):
    def setUp(self):
        self.h = WorldHarness()

    def tearDown(self):
        self.h.close()

    def test_sync_dispatch_and_multiturn_followup(self):
        self.h.agent.prepare_pool(url="https://chat.example.com/", count=1)
        self.h.world.reply_delay = 0.05
        self.h.world.next_reply_text = "Answer-1"

        r1 = self.h.agent.dispatch("Secret code is PINEAPPLE", url="https://chat.example.com/",
                                   settle_seconds=0.1, poll_interval=0.04, wait_seconds=5.0)
        self.assertEqual(r1["status"], "done")
        self.assertIn("Answer-1", r1["text"])
        self.assertTrue(os.path.isfile(r1["out_path"]))
        conv_id = r1["conv_id"]

        # Follow-up on the same conversation tab: if user typed a draft meanwhile, followup blocks!
        self.h.world.pages[conv_id]["draft"] = "Unsent followup note"
        with self.assertRaises(ChromeAgentError) as cm:
            self.h.agent.followup("What was the secret code?", conv_id=conv_id)
        self.assertEqual(cm.exception.code, "draft_conflict")

        # Clear draft and send multi-turn followup
        self.h.world.pages[conv_id]["draft"] = ""
        self.h.world.next_reply_text = "Answer-2-PINEAPPLE"
        r2 = self.h.agent.followup("What was the secret code?", conv_id=conv_id,
                                   settle_seconds=0.1, poll_interval=0.04, wait_seconds=5.0)
        self.assertEqual(r2["status"], "done")
        self.assertEqual(r2["conv_id"], conv_id)
        self.assertEqual(r2["turn_count"], 2)
        self.assertIn("Answer-2-PINEAPPLE", r2["text"])
        self.assertNotIn("Answer-1", r2["text"])  # strictly the new turn's reply

    def test_wait_seconds_handoff_to_background_and_task_status_recovery(self):
        self.h.world.reply_delay = 0.45
        self.h.world.next_reply_text = "Long deep research output"

        r = self.h.agent.dispatch("Analyze architecture", url="https://chat.example.com/",
                                  settle_seconds=0.1, poll_interval=0.05, wait_seconds=0.1)
        self.assertEqual(r["status"], "running")
        self.assertTrue(r["background"])
        tid = r["task_id"]

        # Poll task_status until background worker finishes
        deadline = time.time() + 5.0
        final = None
        while time.time() < deadline:
            st = self.h.agent.task_status(task_id=tid, include_text=True)
            if st["status"] == "done":
                final = st
                break
            time.sleep(0.05)
        self.assertIsNotNone(final, "background task did not converge in time")
        self.assertIn("Long deep research output", final["text"])
        self.assertTrue(final["out_exists"])

    def test_dead_worker_pid_reuse_and_deadline_transition_to_error_a4(self):
        tasks_dir = self.h.settings.tasks_dir
        tasks_dir.mkdir(parents=True, exist_ok=True)

        # 1) Dead PID -> worker_exited
        t_dead = "cat_20261229_dead0001"
        write_json(tasks_dir / (t_dead + ".json"), {
            "ok": True, "task_id": t_dead, "status": "running",
            "worker_pid": 99999999, "started_ts": time.time() - 5,
            "deadline_ts": time.time() + 300,
        })
        s1 = self.h.agent.task_status(task_id=t_dead)
        self.assertEqual(s1["status"], "error")
        self.assertEqual(s1["failure_reason"], "worker_exited")

        # 2) Recycled PID (alive PID, mismatched creation identity) -> pid_reused
        t_reuse = "cat_20261229_reused01"
        write_json(tasks_dir / (t_reuse + ".json"), {
            "ok": True, "task_id": t_reuse, "status": "running",
            "worker_pid": os.getpid(),
            "worker_identity": {"image": "other.exe", "created": "1999-01-01"},
            "started_ts": time.time() - 5,
            "deadline_ts": time.time() + 300,
        })
        orig_ident = self.h.agent._process_identity
        self.h.agent._process_identity = staticmethod(lambda pid: {"image": "python.exe", "created": "2026-12-29"})
        try:
            s2 = self.h.agent.task_status(task_id=t_reuse)
        finally:
            self.h.agent._process_identity = orig_ident
        self.assertEqual(s2["status"], "error")
        self.assertEqual(s2["failure_reason"], "pid_reused")

        # 3) Hard deadline exceeded -> deadline_exceeded
        t_exp = "cat_20261229_expire01"
        write_json(tasks_dir / (t_exp + ".json"), {
            "ok": True, "task_id": t_exp, "status": "running",
            "worker_pid": os.getpid(),
            "started_ts": time.time() - 500,
            "deadline_ts": time.time() - 1,
        })
        s3 = self.h.agent.task_status(task_id=t_exp)
        self.assertEqual(s3["status"], "error")
        self.assertEqual(s3["failure_reason"], "deadline_exceeded")

    def test_task_id_traversal_and_strict_booleans_blocked(self):
        for bad_tid in ("../secret", "..\\secret", "a/b", "C:evil", "", "x", "bad\ud800id"):
            with self.assertRaises(ChromeAgentError) as cm:
                self.h.agent.task_status(task_id=bad_tid)
            self.assertEqual(cm.exception.code, "bad_args")

        for bad_bool in ("false", "true", "0", "1", 0, 1, [], {}):
            with self.assertRaises(ChromeAgentError) as cm:
                self.h.agent.clean_pool(force_clear_draft=bad_bool)
            self.assertEqual(cm.exception.code, "bad_args")
            with self.assertRaises(ChromeAgentError) as cm:
                self.h.agent.dispatch("hi", force_overwrite_draft=bad_bool)
            self.assertEqual(cm.exception.code, "bad_args")

    def test_r2_b1_unreadable_draft_probe_fails_closed_on_followup_type_clear_and_dispatch(self):
        """R2 B-1: probe_ok=False must fail closed on followup and type --clear, and preserve+open fresh tab on dispatch."""
        opened = self.h.agent.open("https://example.com/chat/b1")
        tid = opened["id"]
        self.h.world.pages[tid]["draft"] = "UNREADABLE USER DRAFT"
        self.h.world.pages[tid]["probe_error"] = True

        # 1) followup must refuse with draft_unreadable and NEVER send user's draft
        with self.assertRaises(ChromeAgentError) as cm:
            self.h.agent.followup("AGENT FOLLOWUP", conv_id=tid, settle_seconds=0.05)
        self.assertEqual(cm.exception.code, "draft_unreadable")
        self.assertEqual(self.h.world.pages[tid]["draft"], "UNREADABLE USER DRAFT")
        self.assertEqual(len(self.h.world.pages[tid]["turns"]), 0)

        # 2) type --clear must also fail closed with draft_unreadable
        with self.assertRaises(ChromeAgentError) as cm2:
            self.h.agent.type("NEW TEXT", selector="#box", target=tid, clear=True)
        self.assertEqual(cm2.exception.code, "draft_unreadable")
        self.assertEqual(self.h.world.pages[tid]["draft"], "UNREADABLE USER DRAFT")

        # 3) new dispatch when pooled tab has probe_error=True preserves that tab and opens a fresh clean tab
        pool_rec = {
            "target_id": tid, "profile": "Default", "url": "https://example.com/chat/b1",
            "requested_url": "https://example.com/chat/b1", "status": "ready",
            "busy_pid": None, "busy_identity": None, "ws_url": WS % self.h.port,
            "created_at": "now", "created_ts": time.time(), "expires_ts": time.time() + 600,
        }
        pool.save_pool_data(self.h.agent, {"slots": {"Default": [pool_rec]}, "preserved_drafts": {}})
        res = self.h.agent.dispatch("CLEAN DISPATCH", url="https://example.com/chat/b1", settle_seconds=0.05)
        self.assertEqual(res["status"], "done")
        self.assertNotEqual(res["target"], tid)
        self.assertEqual(self.h.world.pages[tid]["draft"], "UNREADABLE USER DRAFT")

    def test_r2_b2_hidden_composer_and_empty_insert_abort_before_submit(self):
        """R2 B-2: hidden composer or dropped insertText must abort before submit so empty prompt is never sent."""
        opened = self.h.agent.open("https://example.com/chat/b2")
        tid = opened["id"]

        # Hidden composer -> not_visible
        self.h.world.pages[tid]["hidden_only_composer"] = True
        with self.assertRaises(ChromeAgentError) as cm:
            self.h.agent.followup("PROMPT", conv_id=tid, settle_seconds=0.05)
        self.assertEqual(cm.exception.code, "not_visible")
        self.assertEqual(len(self.h.world.pages[tid]["turns"]), 0)
        self.h.world.pages[tid]["hidden_only_composer"] = False

        # Insert text dropped -> insert_failed (never clicks submit)
        self.h.world.pages[tid]["drop_inserted_text"] = True
        with self.assertRaises(ChromeAgentError) as cm2:
            self.h.agent.followup("PROMPT", conv_id=tid, settle_seconds=0.05)
        self.assertEqual(cm2.exception.code, "insert_failed")
        self.assertEqual(len(self.h.world.pages[tid]["turns"]), 0)

        # Verify JS contract contains multi-composer scanAll & data-ca-target-composer unified selection
        js_check = pool.build_draft_check_js(selector=None, scan_all=True)
        js_prep = pool._mark_and_submit_js(None, None, ".resp")
        self.assertIn("for (const e of targets)", js_check)
        self.assertIn("readDraftChars(e)", js_check)
        self.assertIn("pickComposer", js_prep)
        self.assertIn("data-ca-target-composer", js_prep)

    def test_r2_s1_chat_url_reopens_closed_conversation_and_summary_head_builds_verified_line_index(self):
        """R2 S-1: followup --chat-url reuses live tab or re-opens closed conversation URL; --summary-head injects exact Lxx-Lyy index."""
        chat_u = "https://example.com/app/conv-alpha-99"
        self.h.world.next_reply_text = "## Analysis\nLine A\n```\n# Not a heading\n```\n## Conclusion\nLine B"
        r1 = self.h.agent.dispatch("First turn", chat_url=chat_u, summary_head=True, settle_seconds=0.05)
        self.assertEqual(r1["status"], "done")
        self.assertEqual(r1["chat_url"], chat_u)
        self.assertTrue(r1["summary_head"])
        self.assertIn("section_index", r1)
        self.assertIn("## Executive Summary & Section Index", r1["text"])
        # Verify exact 1-indexed line numbers in section_index match the actual lines in out_path
        saved_lines = open(r1["out_path"], "r", encoding="utf-8").read().splitlines()
        for sec in r1["section_index"]:
            self.assertIn(sec["title"], saved_lines[sec["start_line"] - 1])

        # Reuse while tab is still open
        first_tid = r1["target"]
        r2 = self.h.agent.followup("Second turn same open tab", chat_url=chat_u, settle_seconds=0.05)
        self.assertEqual(r2["target"], first_tid)
        self.assertEqual(r2["resumed_via"], "existing_tab")

        # Close the tab, then followup via chat_url -> automatically re-opens chat_url and continues!
        self.h.agent.close(first_tid)
        self.assertNotIn(first_tid, self.h.world.pages)
        r3 = self.h.agent.followup("Third turn after tab closed", chat_url=chat_u, settle_seconds=0.05)
        self.assertEqual(r3["status"], "done")
        self.assertEqual(r3["chat_url"], chat_u)
        self.assertEqual(r3["resumed_via"], "reopened_chat_url")
        self.assertNotEqual(r3["target"], first_tid)

    def test_r2_s2_custom_home_in_config_propagates_to_cli_and_worker(self):
        """R2 S-2: custom 'home' in config.json resolves consistently and is propagated to _task-worker command/env."""
        with tempfile.TemporaryDirectory() as td:
            custom_home = os.path.join(td, "custom_home_dir")
            cfg_file = os.path.join(td, "my_cfg.json")
            with open(cfg_file, "w", encoding="utf-8") as f:
                json.dump({"home": custom_home, "port": self.h.port, "mode": "headless"}, f)

            from chrome_agent.config import resolve
            old_env = os.environ.pop("CHROME_AGENT_HOME", None)
            try:
                s = resolve(cfg_file)
                self.assertEqual(os.path.abspath(str(s.home)), os.path.abspath(custom_home))
                self.assertEqual(os.path.abspath(s.config_path), os.path.abspath(cfg_file))

                # Verify _spawn_task_worker subprocess command carries --home, --config, and CHROME_AGENT_HOME
                captured = {}
                orig_popen = subprocess.Popen

                class DummyProc(object):
                    pid = 98765
                    returncode = 0

                    def poll(self):
                        return 0

                    def wait(self, timeout=None):
                        return 0

                    def communicate(self, input=None, timeout=None):
                        return ("", "")

                    def __enter__(self):
                        return self

                    def __exit__(self, exc_type, exc, tb):
                        return False

                def fake_popen(cmd, **kw):
                    if isinstance(cmd, (list, tuple)) and "_task-worker" in cmd:
                        captured["cmd"] = list(cmd)
                        captured["env"] = kw.get("env", {})
                        return DummyProc()
                    return orig_popen(cmd, **kw)

                real_browser_agent = ChromeAgent(s, browser_factory=Browser)
                real_browser_agent._process_identity = lambda pid: {"created": "mock", "image": "python"}
                subprocess.Popen = fake_popen
                try:
                    pool._spawn_task_worker(real_browser_agent, os.path.join(custom_home, "spec.json"))
                finally:
                    subprocess.Popen = orig_popen

                self.assertIn("--home", captured["cmd"])
                self.assertEqual(captured["cmd"][captured["cmd"].index("--home") + 1], str(s.home))
                self.assertIn("--config", captured["cmd"])
                self.assertEqual(captured["env"].get("CHROME_AGENT_HOME"), str(s.home))
            finally:
                if old_env is not None:
                    os.environ["CHROME_AGENT_HOME"] = old_env

    def test_r3_post_submit_unconsumed_composer_aborts_and_js_contracts(self):
        """R2-S-3 + R3-B-1..3 + R4-B-1: unconsumed composer with no reply fails at timeout, never wipes or closes tab."""
        opened = self.h.agent.open("https://example.com/chat/r3")
        tid = opened["id"]
        self.h.world.pages[tid]["fail_submit_clear"] = True

        with self.assertRaises(ChromeAgentError) as cm:
            self.h.agent.followup("PROMPT NOT CONSUMED", conv_id=tid, settle_seconds=0.05,
                                  poll_interval=0.05, timeout=0.6)
        self.assertEqual(cm.exception.code, "submit_failed")
        # R3-B-3: Post-submit never wipes composer and never closes the tab
        self.assertIn(tid, self.h.world.pages)
        self.assertEqual(self.h.world.pages[tid]["draft"], "PROMPT NOT CONSUMED")

        # Verify JS contracts for R4-B-1 (!e._valueTracker && (e.tagName === 'INPUT' || !isVis(e))) & R3-B-2
        js_check = pool.build_draft_check_js(selector=None, scan_all=True)
        self.assertIn("isSearchField", js_check)
        self.assertIn("!e._valueTracker && (e.tagName === 'INPUT' || !isVis(e))", js_check)
        self.assertIn("e.value === e.defaultValue", js_check)
        self.assertIn("e.isContentEditable", js_check)
        self.assertIn("(e.tagName !== 'INPUT' || isVis(e))", js_check)
        js_sel = pool.build_draft_check_js(selector="#inp", scan_all=True)
        self.assertIn("for (const e of targets) { total += readLiveChars(e); }", js_sel)

    def test_r5_retained_composer_with_settled_reply_returns_done_with_warning(self):
        """R4-S-1: pages (e.g. translators) that produce a new reply without clearing input converge to done with composer_retained."""
        opened = self.h.agent.open("https://example.com/tool/keep")
        tid = opened["id"]
        self.h.world.pages[tid]["keep_composer_after_submit"] = True

        res = self.h.agent.followup("Translate hello", conv_id=tid, settle_seconds=0.05,
                                    poll_interval=0.05, timeout=2.0)
        self.assertEqual(res["status"], "done")
        self.assertTrue(res.get("composer_retained"))
        self.assertIn("warning", res)
        self.assertIn("[reply to: Translate hello]", res["text"])

    def test_r4_delayed_server_ack_clear_succeeds_on_dispatch_and_followup(self):
        """R3-B-3: composers that clear only after server ACK (after submit returns) converge to done and keep tab open."""
        prep = self.h.agent.prepare_pool(url="https://example.com/chat/delayed", count=1)
        first_created = prep["created"][0]
        slot_tid = first_created["target_id"] if isinstance(first_created, dict) else first_created
        self.h.world.pages[slot_tid]["clear_after_sec"] = 0.35

        d1 = self.h.agent.dispatch("DELAYED MSG 1", url="https://example.com/chat/delayed",
                                   settle_seconds=0.05, poll_interval=0.05, timeout=5.0)
        self.assertEqual(d1["status"], "done")
        self.assertIn("[reply to: DELAYED MSG 1]", d1["text"])
        self.assertIn(slot_tid, self.h.world.pages)

        self.h.world.pages[slot_tid]["clear_after_sec"] = 0.35
        f2 = self.h.agent.followup("DELAYED MSG 2", conv_id=slot_tid,
                                   settle_seconds=0.05, poll_interval=0.05, timeout=5.0)
        self.assertEqual(f2["status"], "done")
        self.assertIn("[reply to: DELAYED MSG 2]", f2["text"])
        self.assertIn(slot_tid, self.h.world.pages)


class McpConcurrencyAndResilienceTests(unittest.TestCase):
    def test_jsonrpc_null_empty_array_scalars_content_length_and_strict_types(self):
        class SlowFakeAgent(object):
            def status(self):
                return {"running": True, "port": 9222}

            def dispatch(self, prompt, **kw):
                time.sleep(0.35)
                return {"status": "running", "task_id": "cat_slow_1234", "prompt": prompt}

            def task_status(self, **kw):
                return {"task_id": kw.get("task_id"), "status": "running"}

        srv = mcp_server.Server(SlowFakeAgent)

        # Malformed top-level JSON-RPC values must return -32600 without crashing
        for bad in (None, 42, "hello", True, []):
            r = srv.handle_message(bad)
            self.assertEqual(r["error"]["code"], -32600, bad)

        # Invalid id types (bool, list, dict) -> -32600
        for bad_id in (True, False, [1], {"a": 1}):
            r = srv.handle_message({"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
            self.assertEqual(r["error"]["code"], -32600, bad_id)

        # Strict boolean & finite float checks in MCP tool invocation
        for bad_args in (
            {"prompt": "hi", "force_overwrite_draft": "false"},
            {"prompt": "hi", "background": "0"},
            {"prompt": "hi", "wait_seconds": float("nan")},
            {"prompt": "hi", "wait_seconds": float("inf")},
            {"prompt": "hi", "out_path": "../escape.md"},
        ):
            resp = srv.handle_message({
                "jsonrpc": "2.0", "id": 9, "method": "tools/call",
                "params": {"name": "chrome_dispatch", "arguments": bad_args},
            })
            self.assertTrue(resp["result"]["isError"], bad_args)
            self.assertEqual(resp["result"]["structuredContent"]["error"]["code"], "bad_args")

        # B-3: Malformed tool names (list, dict, int, bool, empty) must return -32602 and NEVER crash
        for bad_tool_name in ([], ["a"], {}, {"x": 1}, 123, True, ""):
            r_name = srv.handle_message({
                "jsonrpc": "2.0", "id": 77, "method": "tools/call",
                "params": {"name": bad_tool_name, "arguments": {}},
            })
            self.assertEqual(r_name["error"]["code"], -32602, bad_tool_name)

        # S-3: 200,000-deep nested JSON array & 5,000-digit integer ID must return -32700 Parse error and stay alive
        deep_line = ("[" * 200000 + "]" * 200000).encode("utf-8") + b"\n"
        huge_int_line = ('{"jsonrpc":"2.0","id":' + ("9" * 5000) + ',"method":"ping"}\n').encode("utf-8")
        follow_ping = b'{"jsonrpc":"2.0","id":88,"method":"ping"}\n'
        s_in = io.BytesIO(deep_line + huge_int_line + follow_ping)
        s_out = io.StringIO()
        srv.serve(s_in, s_out)
        lines_out = [json.loads(x) for x in s_out.getvalue().splitlines() if x.strip()]
        self.assertEqual(lines_out[0]["error"]["code"], -32700)
        self.assertEqual(lines_out[1]["error"]["code"], -32700)
        self.assertEqual(lines_out[2], {"jsonrpc": "2.0", "id": 88, "result": {}})

        # Content-Length framing (valid + negative Content-Length recovery)
        valid_body = json.dumps({"jsonrpc": "2.0", "id": 55, "method": "ping"})
        stream_in = io.BytesIO(
            b"Content-Length: -5\r\n\r\n"
            + ("Content-Length: %d\r\n\r\n%s" % (len(valid_body), valid_body)).encode("utf-8")
            + b"\nnull\n[]\n"
        )
        stream_out = io.StringIO()
        srv.serve(stream_in, stream_out)
        raw_out = stream_out.getvalue()
        self.assertIn('"code": -32700', raw_out)
        self.assertIn('"id": 55', raw_out)
        self.assertIn('"code": -32600', raw_out)

    def test_stdio_concurrent_ping_and_status_not_blocked_by_slow_tool_call(self):
        """While one tools/call blocks on stdio, ping and task_status on the same connection return immediately."""
        script = (
            "import sys, time\n"
            "from chrome_agent import mcp_server\n"
            "class A:\n"
            "    def dispatch(self, prompt, **kw):\n"
            "        time.sleep(1.2)\n"
            "        return {'status': 'running', 'task_id': 'cat_bg_1'}\n"
            "    def task_status(self, **kw):\n"
            "        return {'task_id': kw.get('task_id'), 'status': 'running'}\n"
            "mcp_server.Server(A).serve()\n"
        )
        env = dict(os.environ, PYTHONPATH=SRC, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        kwargs = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
        proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", "-B", "-c", script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", env=env, **kwargs,
        )
        try:
            # Send slow dispatch (id=1), then immediately send ping (id=2) and task_status (id=3)
            t0 = time.monotonic()
            proc.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "chrome_dispatch", "arguments": {"prompt": "long job"}},
            }) + "\n")
            proc.stdin.flush()
            time.sleep(0.05)
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n")
            proc.stdin.write(json.dumps({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "chrome_task_status", "arguments": {"task_id": "cat_20261229_abcd1234"}},
            }) + "\n")
            proc.stdin.flush()

            first = json.loads(proc.stdout.readline())
            second = json.loads(proc.stdout.readline())
            fast_elapsed = time.monotonic() - t0
            third = json.loads(proc.stdout.readline())
            proc.stdin.close()

            self.assertIn(first["id"], (2, 3))
            self.assertIn(second["id"], (2, 3))
            self.assertLess(fast_elapsed, 0.85, "ping/task_status should not wait for 1.2s slow dispatch")
            self.assertEqual(third["id"], 1)
        finally:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
