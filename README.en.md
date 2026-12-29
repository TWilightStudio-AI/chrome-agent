English | [繁體中文](README.zh-TW.md)

# chrome-agent

## Why & Highlights ／ 推廣重點

> **Let your AI agent use the real Chrome without taking over your screen.**<br>
> **讓 AI agent 用正版 Chrome 做事，而且不搶你的畫面。**

Agent browsers pop up windows, steal focus, stall in the background, or end up touching your everyday profile.<br>
一般 agent 瀏覽器會跳視窗、搶焦點、背景分頁卡住，甚至動到你日常的瀏覽器資料。

- **Persistent Sign-In & Zero-Password Google SSO**: sign in to Google once per isolated profile (`chrome-agent show`, sign in yourself, `chrome-agent hide`); afterwards sites that offer *Continue with Google* can be signed into with one click, no password to type, for as long as the session stays valid<br>**常駐多帳號登入態＆零密碼 Google SSO 工作流**：每個隔離 Profile 只需用 `chrome-agent show` 登入一次 Google，再 `hide` 收回背景；之後支援 Continue with Google 的網站皆可免填帳密一鍵登入，登入態有效期間長期保持
- **145s Sync-to-Background Non-Blocking Dispatch, `--chat-url` & `--summary-head` (v1.1)**: `dispatch` and `followup` wait up to 145 s synchronously, then hand off cleanly to a windowless background worker (`status="running"` + `task_id`) without dropping long MCP calls; `--chat-url` resumes a conversation URL even after its tab was closed, `--summary-head` prepends a verified `Lxx–Lyy` section index, and `task-status` / `ping` stay non-blocking on the same stdio pipe<br>**145 秒同步自動轉背景非阻塞派發、`--chat-url` 原串續聊＆`--summary-head` 分層大綱索引（v1.1）**：`dispatch`／`followup` 預設同步等待 145 秒，超時不斷線優雅轉背景回傳 `status="running"`＋`task_id`；支援 `--chat-url`（分頁關閉後亦可重開原對話續聊）與 `--summary-head` 精確行號章節索引
- **Fail-Closed Draft Guard & Pre-warmed Tab Pool (v1.1)**: scans editable composers on a tab (including `contenteditable=""` / `plaintext-only`, `<textarea>` / `contenteditable` blocks inside temporarily hidden containers, and React controlled single-line / multi-line inputs detected via React's internal `_valueTracker` — verified on React 18.3.1, where prefilled React single-line inputs fail safe by refusing overwrite; non-React search boxes, hidden `<input>` or hidden unmodified `<textarea>` fields, and unmodified static `<input>` default values are ignored) before clearing, submitting, or closing — refusing by default when unsent user text is present or the composer cannot be inspected (unless `--force-overwrite-draft` / `--force-clear-draft` is passed), and tracking multiple preserved draft tabs per profile as a list; `prepare-pool` / `pool-status` / `clean-pool` keep standby off-screen tabs ready while skipping busy and draft-holding tabs<br>**Fail-Closed Draft Guard 草稿防撞＆預熱待命分頁池（v1.1）**：輸入清空、送出或關分頁前掃描頁面上所有對話／可編輯輸入區（支援暫時隱藏區塊內之多行草稿，並透過 React `_valueTracker` 識別受控單行／多行輸入框——已於 React 18.3.1 實測，預填之 React 單行欄偏安全拒覆蓋；非 React 之搜尋框、隱藏單行 `<input>`、隱藏未改動 `<textarea>` 與未修改之靜態單行預設值則自動放行），有未送出草稿或輸入框不可讀時預設拒絕覆蓋與關閉（多草稿頁以清單完整登記）；`prepare-pool`／`pool-status`／`clean-pool` 預熱待命分頁並自動跳過忙碌與有草稿分頁
- **Official Chrome in an isolated profile, parked off-screen**<br>官方 Chrome、獨立設定檔、停在螢幕外
- **JSON CLI, MCP server and Agent Skill on one core**<br>JSON CLI、MCP Server、Agent Skill 共用一套核心
- **CDP bound to 127.0.0.1 only; closes only what it opened**<br>CDP 只綁 127.0.0.1，只關自己開的東西
- **Python standard library only**<br>只用 Python 標準函式庫

## Quickstart

```bash
git clone https://github.com/TWilightStudio-AI/chrome-agent.git
cd chrome-agent
pip install .
chrome-agent start                       # real Chrome, parked off-screen
chrome-agent open https://example.com
chrome-agent eval "document.title"       # one line of JSON back
chrome-agent stop
```

Python 3.10+ and Google Chrome. Every command and option is documented below.

---

## Full documentation

**Let AI agents drive the real Google Chrome — fully isolated, off-screen without stealing focus, never throttled in the background, bound to 127.0.0.1 only.**
One core, three front doors: a **JSON CLI**, an **MCP server** and a drop-in **Agent Skill**. Works with Claude Code, Codex, Cursor, Antigravity, Orca or your own agent. Pure Python standard library — **zero third-party dependencies**.


---

## Why

Typical agent browsers (headless Playwright/Puppeteer, Electron wrappers) keep hitting the same four walls in real work: sites flag them as automation, windows keep popping up and stealing your keyboard focus, background tabs get throttled until they stall, and memory keeps growing. chrome-agent is built around those four problems:

| Problem | What chrome-agent does |
|---|---|
| Flagged as automation | Runs the **official Google Chrome** installed on your machine (real window, real GPU pipeline), not a headless shell |
| Focus stealing / pop-ups | Windows: windows are parked off-screen at **(-7200, 0)** with `SetWindowPos` + `SWP_NOACTIVATE`; every process chrome-agent starts gets `CREATE_NO_WINDOW` (`0x08000000`) and `SW_SHOWNOACTIVATE`; an **off-screen guard** moves new windows *at creation time*, before they are ever painted. macOS: background launch with `open -g`, an Aqua-session `LaunchAgent`, and parking past the right edge of every display |
| Background throttling | The three anti-throttling switches `--disable-backgrounding-occluded-windows`, `--disable-renderer-backgrounding`, `--disable-background-timer-throttling`, plus CDP focus emulation: off-screen tabs keep `visibilityState === "visible"`, timers and `requestAnimationFrame` keep running |
| Memory | One Chrome, many profiles; closing a tab frees it. Measured on Windows 11 / Chrome 159 with one blank tab: about **570–690 MB** idle (sum of the working sets of 11–13 processes, shared memory included; several runs); about 960 MB with three tabs |
| Safety | CDP is reachable on **`127.0.0.1` only**, and every command first proves that the browser on the port is the one chrome-agent started — your everyday Chrome is never touched |

**Full isolation**: a dedicated `--user-data-dir` (default `~/.chrome-agent/user-data`) holding as many Chrome profiles as you like (`Default`, `Profile 1..N`, one per account), completely separate from your daily browser's settings, cookies and extensions.

---

## Install

Requirements: Python **3.10+** and Google Chrome (Windows / macOS; on Linux use headless or normal windows).

```bash
pip install .            # from the repository root; installs chrome-agent, chrome-agent-mcp, chrome-agent-keepalive
chrome-agent doctor      # checks Chrome, the state folder and the 127.0.0.1 boundary
```

Without installing: `python -m chrome_agent ...` with `src` on `PYTHONPATH`.

---

## 30-second tour (CLI)

Every command prints **exactly one JSON line**: `{"ok": true, "command": ..., "result": {...}}` or `{"ok": false, "error": {"code": ..., "message": ...}}`. Exit codes: 0 success, 1 operation failed, 2 bad arguments or configuration.

```bash
chrome-agent start                                   # launch off-screen (default port 9222, 127.0.0.1 only)
chrome-agent open https://example.com                # new tab -> returns its id
chrome-agent eval "document.title"                   # run JS, get the JSON value back (promises awaited)
chrome-agent click "button[type=submit]"             # real mouse click on a CSS selector
chrome-agent type "hello" --selector "#q" --submit   # type text and press Enter
chrome-agent eval "document.body.innerText" --frame inner   # evaluate inside an iframe
chrome-agent shot --path page.png --full-page        # screenshot
chrome-agent tabs                                    # list tabs (owned=true: opened by chrome-agent)
chrome-agent show --target <tab-id>                  # put that window on-screen for a human
chrome-agent hide                                    # park all windows off-screen again
chrome-agent close <tab-id>                          # closes only tabs chrome-agent opened (Draft Guard protected)
chrome-agent cleanup --max-age 60                    # close own stale tabs (skips busy & draft-holding tabs)
chrome-agent prepare-pool --url https://example.com --count 2   # pre-warm standby off-screen tabs
chrome-agent pool-status                             # inspect standby tabs & preserved draft lists
chrome-agent clean-pool                              # close idle pool tabs (skips in-use & draft tabs)
chrome-agent dispatch "Summarize this" --url https://example.com --summary-head --wait-seconds 145
chrome-agent followup "Go deeper on point 2" --conv-id <tab-id>
chrome-agent followup "Continue after tab closed" --chat-url https://example.com/chat/123
chrome-agent task-status <task-id>                   # poll a task that handed off to background
chrome-agent stop                                    # clean shutdown (only the browser chrome-agent started)
```

Global options (before or after the command): `--port` (default 9222), `--profile` (e.g. `"Profile 2"` or an alias from the config), `--config`, `--home`, `--user-data-dir`, `--mode offscreen|headless`.

> If your everyday Chrome also has remote debugging on 9222, chrome-agent **refuses** to touch it (error code `not_ours`). Use a dedicated port such as `--port 19222`.

### Multiple profiles (one per account)

```bash
chrome-agent open https://example.com --profile "Profile 2"
```

One isolated folder can hold several Chrome profiles. With `--profile`, chrome-agent hands the request to the running Chrome while the off-screen guard is armed, so the new window appears directly off-screen. Aliases live in `config.json`, e.g. `"work": {"directory": "Profile 1"}`.

---

## Persistent sign-in and Google SSO without passwords

Each profile of the isolated user-data-dir keeps its own cookies on disk. You sign in by hand once; the agent reuses that session.

```bash
chrome-agent start
chrome-agent open https://accounts.google.com --profile "Profile 2"   # returns the tab id
chrome-agent show --target <tab-id>     # the window moves onto your screen
#   -> you sign in yourself (password, 2-step verification, CAPTCHA)
chrome-agent hide                       # back off-screen; the sign-in stays in Profile 2
```

Later, the agent does it alone:

```bash
chrome-agent open https://app.example.com/login --profile "Profile 2"
chrome-agent click "<selector of the Continue with Google button>" --target <tab-id>
```

The button leads to Google in one of two ways:

- **Same tab**: the tab goes to `accounts.google.com` and comes back. Read it with `chrome-agent info --target <tab-id>`; click your account if a chooser appears.
- **Popup window** (`window.open`): `click` lists it in `new_tabs` (`tabs` shows its `opener`), and the new window is parked off-screen. Act on it with `--target <popup-id>`. When it closes itself, carry on with the original tab, which stays the default target.

What to expect:

- You type a password only during that first sign-in, or in a later hand-over. The same `show` / sign in / `hide` steps work for sites without Google sign-in.
- Sessions last as long as the site and Google allow. When one expires, or a consent, 2-step or CAPTCHA screen appears, a human takes over again. chrome-agent never solves these, and the keepalive only keeps Chrome running; it does not check whether you are still signed in.
- Approving a site's consent screen grants it access to your Google account: the agent should ask you first.
- `show` is the only command that puts a window on-screen, and it does not request keyboard focus; if the window is behind others, pick it from the taskbar or Dock. Headless mode has no window, so `show` and `hide` need the default off-screen mode.
- A popup that a page opens more than about a second after the click is not caught; `chrome-agent hide` parks every window.

---

## MCP server

```bash
chrome-agent-mcp --port 9222
```

Standard concurrent stdio JSON-RPC 2.0 (newline-delimited and `Content-Length` framed) with `initialize`, `tools/list`, `tools/call` and `ping`; no MCP framework required. 24 tools: `chrome_status`, `chrome_start`, `chrome_stop`, `chrome_open`, `chrome_navigate`, `chrome_tabs`, `chrome_info`, `chrome_frames`, `chrome_eval`, `chrome_click`, `chrome_type`, `chrome_inspect_draft`, `chrome_screenshot` (returns the image), `chrome_show`, `chrome_hide`, `chrome_close`, `chrome_cleanup`, `chrome_prepare_pool`, `chrome_pool_status`, `chrome_clean_pool`, `chrome_dispatch`, `chrome_followup`, `chrome_task_status`, `chrome_doctor`.

While a `chrome_dispatch` or `chrome_followup` call waits up to `wait_seconds` (default `145` s, max `165` s — handing off gracefully to the background as `status="running"` + `task_id` before 3-minute MCP client timeouts), concurrent `ping`, `chrome_status`, `chrome_pool_status` and `chrome_task_status` requests on the same stdio connection return immediately without blocking.

Client configuration examples are in [`mcp/`](./mcp/README.md) for Claude Desktop, Claude Code, Cursor, Antigravity and Codex. Claude Code, for example:

```bash
claude mcp add chrome-agent -- chrome-agent-mcp --port 9222
```

## Agent Skill

Copy the [`skills/chrome-agent/`](./skills/chrome-agent/SKILL.md) folder into your agent's skills directory (e.g. `~/.claude/skills/`, `~/.agents/skills/`, or a project's `.claude/skills/`). The skill covers start-up, profiles, CLI and MCP usage and the **hand-over rule: on 2-step verification, CAPTCHAs or "are you a robot" checks, stop and let a human take over**.

---

## Keepalive (optional)

Keep the agent Chrome ready after logon, restart it if it dies, close stale tabs it opened, and write `~/.chrome-agent/state/health-<port>.json`:

```bash
python scripts/install_keepalive.py install --interval 5 --dry-run   # show what would be registered
python scripts/install_keepalive.py install --interval 5
python scripts/install_keepalive.py uninstall
```

- **Windows**: a hidden Task Scheduler task (at logon + every N minutes, interactive session, least privilege) runs `pythonw.exe scripts/hiddenrun.pyw`, which starts the keepalive with `CREATE_NO_WINDOW` — **no console flash**, even when Windows Terminal is the default terminal.
- **macOS**: a per-user `LaunchAgent` with `LimitLoadToSessionType=Aqua`, running inside the logged-in graphical session.

---

## Safety boundary (summary — see [docs/SECURITY.md](./docs/SECURITY.md))

- CDP only on `127.0.0.1`; any other configured host is refused; `extra_args` may not override `--remote-debugging-*` or `--user-data-dir`.
- Every command compares the recorded PID and DevTools socket id with what the browser reports and refuses on mismatch — it cannot drive or kill your daily Chrome by mistake.
- Only our own PID is ever stopped; only tabs chrome-agent opened are closed (others need an explicit `--force`).
- URLs are limited to `http(s)://` and `about:blank` (`javascript:`, `file:`, `chrome://` are refused).
- Windows are put on-screen only by the explicit `show` command.
- **No passwords are stored or typed** (typing into password / one-time-code fields is refused in code); the everyday Chrome profile folder is refused as a user-data-dir; plug in your own credential helper if you need one (interface described in SECURITY.md).

## Architecture

See [docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md): off-screen parking and the guard, anti-throttling switches, multi-profile constraints and how they are solved, identity verification.

## Tests

```bash
python scripts/test_all.py            # offline: syntax, unit tests (mock CDP, CLI/MCP contracts, platform parameters), sanitization scan
python scripts/smoke_test.py          # real Chrome end-to-end (temporary profile, port 19222, foreground sampling, zero leftovers)
python scripts/verify_sanitize.py     # open-source sanitization scan
```

## Acknowledgements

The v1.1 145-second sync-to-background MCP handoff, pre-warmed conversation tab pool, and draft-safe composer patterns were inspired by [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock) (MIT License, Copyright (c) 2026 GeminiDock contributors), re-architected generically in pure Python standard library for Chrome DevTools Protocol. See [CHANGELOG.md](./CHANGELOG.md).

## License

MIT — Copyright (c) 2026 TWilight Studio. See [LICENSE](./LICENSE).
