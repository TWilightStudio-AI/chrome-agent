---
name: chrome-agent
description: Drive a real, isolated Google Chrome that stays off-screen and never steals focus. Use when a task needs a real browser - open pages, read text, click, type, take screenshots, work inside iframes, or keep several signed-in profiles apart - through the chrome-agent JSON CLI or its MCP server. Keeps sign-ins per profile for password-free Continue with Google. Stops and hands over to a human on 2-step verification, CAPTCHAs or "are you a robot" checks.
---

# chrome-agent

A dedicated Chrome (its own user-data-dir, never the user's everyday browser) that lives off-screen at (-7200, 0) on Windows or past the right display edge on macOS. CDP is bound to 127.0.0.1. Every command prints one JSON object.

## Setup (once)

```bash
pip install .                   # from the chrome-agent repository (or the published package)
chrome-agent doctor             # all checks ok ("port free" fails if your own Chrome already uses 9222: use --port 19222)
```

If the MCP server is configured (tools named `chrome_*`), prefer the tools; otherwise use the CLI. Both do the same things.

## Workflow

1. `chrome-agent status` - if `running` is false: `chrome-agent start`.
2. `chrome-agent open <url>` - note the returned `id` (tab id). Later commands default to the newest tab chrome-agent opened (if none, the first tab); pass `--target <id>` (a unique prefix is enough) when you have several.
3. Read before acting: `chrome-agent eval "document.title"`, `chrome-agent eval "document.body.innerText.slice(0, 4000)"`, or `chrome-agent shot --path page.png` and look at the image.
4. Act: `chrome-agent click "<css selector>"`, `chrome-agent type "text" --selector "<css>" [--submit] [--clear]`, `chrome-agent navigate <url>`.
5. Inside an iframe: add `--frame <iframe name or url part>`; list them with `chrome-agent frames`.
6. Finish: `chrome-agent close <id>` for each tab you opened. Run `chrome-agent cleanup` to close leftovers. Stop the browser (`chrome-agent stop`) only if you started it for this task and nobody else needs it.

Result shape: `{"ok": true, "command": "...", "result": {...}}`; on failure `{"ok": false, "error": {"code": "...", "message": "..."}}`. Act on `error.code`:

| code | meaning / what to do |
|---|---|
| `not_running` | run `chrome-agent start` |
| `not_ours` / `port_in_use` | another browser owns the port (often the user's own Chrome) - never fight it; use `--port 19222` |
| `not_found` | selector / tab / frame not found - re-read the page |
| `not_owned` | the tab was not opened by chrome-agent - leave it alone unless the user asked |
| `js_error`, `timeout` | fix the expression or wait and retry once |
| `secret_field` | a password / one-time-code field: stop and hand over to the human |
| `unsafe_config` | the user-data-dir points at the everyday Chrome profile - use the default isolated folder |
| `bad_args` | check the command line |

## Profiles (several accounts side by side)

`--profile "Profile 2"` (or an alias from `~/.chrome-agent/config.json`, e.g. `work`) opens the tab in that Chrome profile of the same isolated user-data-dir. Each profile keeps its own cookies and sign-ins. Example config:

```json
{"port": 9222, "profiles": {"work": {"directory": "Profile 1"}, "research": {"directory": "Profile 2"}}}
```

## Signing in (persistent sessions, Google SSO)

Each profile keeps its cookies, so reuse sessions instead of asking for passwords.

1. Open the site with the right `--profile`. Already signed in? Just work.
2. It offers *Continue with Google*: `click` that button. Same-tab redirect: check `info`, pick the intended account. Popup: take its id from `new_tabs` (or `tabs`, field `opener`) and use `--target <popup-id>`; after it closes, continue on the original tab. Ask the user before approving a consent screen.
3. A human is needed (first Google sign-in, expired session, password, 2-step, CAPTCHA): tell the user, and with their agreement run `chrome-agent show --target <id>`. Wait until they say they are done, then `chrome-agent hide`. Do not type or read what they enter.

## MCP tools

`chrome_status`, `chrome_start {url?}`, `chrome_stop {force?}`, `chrome_open {url, profile?}`, `chrome_navigate {url, target?}`, `chrome_tabs`, `chrome_info {target?}`, `chrome_frames {target?}`, `chrome_eval {expression, target?, frame?}`, `chrome_click {selector, target?, frame?}`, `chrome_type {text, selector?, target?, frame?, submit?, clear?, force_overwrite_draft?}`, `chrome_inspect_draft {target?, selector?, frame?}`, `chrome_screenshot {path? (plain file name), target?, full_page?, overwrite?}`, `chrome_show {target?}`, `chrome_hide {target?}`, `chrome_close {target, force?, force_clear_draft?}`, `chrome_cleanup {max_age_minutes?, dry_run?, force_clear_draft?}`, `chrome_prepare_pool {url?, count?, profile?, ttl_seconds?}`, `chrome_pool_status {profile?}`, `chrome_clean_pool {profile?, expired_only?, dry_run?, force_clear_draft?}`, `chrome_dispatch {prompt, url?, chat_url?, profile?, wait_seconds?, timeout?, background?, out_path?, summary_head?, force_overwrite_draft?}`, `chrome_followup {prompt, target?/conv_id?/chat_url?, wait_seconds?, timeout?, background?, out_path?, summary_head?, force_overwrite_draft?}`, `chrome_task_status {task_id?, list_all?, include_text?}`, `chrome_doctor`.

## Rules (must follow)

- **Hand over to a human, do not solve**: 2-step verification, one-time codes, CAPTCHAs, "are you a robot" / "I'm not a robot" checks, passkey or security-key prompts, "unusual sign-in" warnings. Stop, report the tab id and URL, and wait for the user.
- **Never type passwords or secrets** with `type` or `eval`, and never put them on the command line. Sign-in with credentials is the user's (or their own credential helper's) job.
- Bring a window on-screen only with `show` and only when the user asked or agreed; run `hide` afterwards. Do not focus it, do not touch the user's own Chrome. Never use port 9222 if `not_ours` was reported for it.
- Close the tabs you opened; do not close tabs you did not open (`owned: false`) unless the user asked.
- Do not download or upload files, buy anything, post publicly or change account settings without explicit user approval.
- Keep `eval` read-mostly; prefer `click`/`type` for actions so pages see real input events.
