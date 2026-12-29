# Changelog

All notable changes to `chrome-agent` are documented in this file.

## [1.1.0] - 2026-12-29

### Added
- **145s Sync-to-Background Non-Blocking Dispatch, `--chat-url` Continuation & `--summary-head` Layered Index**:
  - New CLI commands `dispatch`, `followup`, and `task-status` plus MCP tools `chrome_dispatch`, `chrome_followup`, and `chrome_task_status`.
  - Waits synchronously up to `wait_seconds` (default `145` seconds, max `165` seconds) for web tasks to converge; if still running, hands off cleanly to a windowless detached background worker (propagating `--home` / `CHROME_AGENT_HOME` / `--config` consistently) without disconnecting or killing the job, returning `status="running"`, `task_id`, and `chat_url`.
  - Supports `--chat-url` / MCP `chat_url` to resume an existing conversation URL (reusing a matching live tab or automatically re-opening the conversation URL if the tab was previously closed) and `--summary-head` / MCP `summary_head` for fence-aware structured outlines with verified 1-indexed `Lxx–Lyy` section line ranges.
  - Upgraded `chrome-agent-mcp` to dispatch blocking turns concurrently via a worker thread pool with locked stdout framing (supporting both newline-delimited JSON-RPC and `Content-Length` headers), keeping `ping`, `chrome_status`, `chrome_pool_status`, and `chrome_task_status` non-blocking on the same stdio connection.
  - Hardened background task inspection against dead workers, OS PID recycling (process creation timestamp check), hard deadlines, and `task_id` path traversal.
- **Fail-Closed Draft Guard (Unified Composer Selection & Multi-Composer Protection)**:
  - New CLI command `inspect-draft` and MCP tool `chrome_inspect_draft`, plus automatic draft checks across editable composers on a page (including `contenteditable=""` / `contenteditable="plaintext-only"`, `<textarea>` / `contenteditable` blocks inside temporarily hidden containers, and React controlled single-line / multi-line inputs detected via `_valueTracker` on React 18.3.1, while excluding `<input type="search">` / searchboxes, hidden `<input>` or hidden unmodified `<textarea>` fields, and unmodified static `<input>` default values) in `type --clear`, `close`, `cleanup`, `clean-pool`, `dispatch`, and `followup`.
  - Shares unified visible-composer selection between draft inspection and prompt insertion, verifies non-empty composer state after `Input.insertText`, tracks target composer clearance inside the response convergence poller (accommodating delayed server-ACK clears without premature tab closure, returning settled responses with `composer_retained: true` on single-shot tools that retain input text, and reporting `submit_failed` only when no new response appears and the composer remains unconsumed through timeout), never logs draft plaintext, and fails closed (`draft_unreadable`) whenever composer inspection fails on `followup`, `type --clear`, `close`, `cleanup`, `clean-pool`, or `dispatch` (unless `force_overwrite_draft` / `force_clear_draft` is explicitly passed).
  - Tracks multiple preserved draft tabs per profile as a list (`preserved_drafts[profile] = [...]`) so a second or third draft tab never overwrites earlier draft records, and prevents tab proliferation when persistent drafts sync across new tabs.
- **Pre-warmed Off-Screen Tab Pool**:
  - New CLI commands `prepare-pool`, `pool-status`, and `clean-pool` plus MCP tools `chrome_prepare_pool`, `chrome_pool_status`, and `chrome_clean_pool`.
  - Automatically skips live `in_use` tabs and preserves tabs holding unsent drafts.
- **Protocol & Argument Hardening**:
  - Strict boolean checks on all safety flags (`force_overwrite_draft`, `force_clear_draft`, `background`, `dry_run`, etc.), rejecting strings like `"false"` or integers.
  - JSON-RPC 2.0 resilience against `null`, scalar payloads, empty batch arrays `[]`, non-string tool names (`[]`/`{}`), deeply nested JSON structures, oversized integers, non-finite numbers (`NaN`/`Inf`), and lone UTF-16 surrogates.

### Acknowledgements
- The 145-second sync-to-background MCP handoff, pre-warmed conversation pool, and draft-safe composer patterns were inspired by [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock) (MIT License, Copyright (c) 2026 GeminiDock contributors), re-architected generically in pure Python stdlib for CDP and `chrome-agent`.

## [0.1.0] - 2026-12-21

### Added
- Initial public release by **TWilight Studio**: isolated `--user-data-dir`, Windows WinEvent off-screen parking (`-7200, 0`) with `SWP_NOACTIVATE` and `CREATE_NO_WINDOW`, macOS background launch and display-edge parking, anti-throttling switches, `127.0.0.1`-only CDP identity verification, persistent Google SSO `show`/`hide` hand-over workflow, JSON CLI, stdio MCP server, keepalive scheduler, Agent Skill, and open-source sanitization scanner.
