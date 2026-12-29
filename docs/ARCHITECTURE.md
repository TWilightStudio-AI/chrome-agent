# Architecture / 架構

```
                 ┌──────────── chrome-agent (CLI) ─────────────┐
 agent ── shell ─┤                                              │
 agent ── MCP ───┤  chrome-agent-mcp (stdio JSON-RPC 2.0)       ├──► agent.py ──► cdp.py ──► wsclient.py ──► 127.0.0.1:<port>
 agent ── skill ─┘  skills/chrome-agent/SKILL.md (how to call)  │       │                                       Google Chrome
                                                                │       ├─ offscreen.py   (Windows guard, foreground watch)
                                                                │       ├─ platform_win.py (CREATE_NO_WINDOW, Task Scheduler)
                                                                │       ├─ platform_mac.py (LaunchAgent, edge parking)
                                                                │       └─ keepalive.py    (health JSON, stale-tab cleanup)
```

| Module | Role |
|---|---|
| `config.py` | defaults, config file / env / flag precedence, validation, the loopback boundary |
| `wsclient.py` | ~150-line RFC 6455 client: loopback `ws://` only, masked frames, ping/pong, fragments, no `Origin` header |
| `agent.py` `show` / `click` | `show` is the only path to the on-screen point; `click` arms the guard and parks new popup windows |
| `cdp.py` | browser-level socket with flattened target sessions; tabs, iframes, eval, mouse/keyboard, screenshots |
| `agent.py` | start/stop/status, identity checks, tab ownership registry, URL and path rules, doctor |
| `offscreen.py` | WinEvent off-screen guard, foreground watch and hand-back (Windows; no-op elsewhere) |
| `platform_win.py` | windowless process creation, process identity, hidden scheduled task XML, argument quoting |
| `platform_mac.py` | Aqua LaunchAgent plist, display bounds, edge-parking point, background launch |
| `keepalive.py` | one pass: start if down, optional stale-tab cleanup, write `health-<port>.json` |
| `cli.py` / `mcp_server.py` | the two programmatic front doors, same operations |

## 1. Off-screen without stealing focus (Windows)

1. **Launch**: Chrome is started with `CREATE_NO_WINDOW` (no console) and `STARTUPINFO.wShowWindow = SW_SHOWNOACTIVATE` (first window is not activated), plus `--window-position=-7200,0`.
2. **Guard**: right after `CreateProcess`, an out-of-context WinEvent hook (`EVENT_OBJECT_CREATE`, `EVENT_OBJECT_SHOW`, `EVENT_OBJECT_LOCATIONCHANGE`) watches *only our browser PID*. Any new top-level `Chrome_WidgetWin_1` window is moved at creation time with
   `SetWindowPos(hwnd, NULL, -7200, 0, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER)` —
   no activation, no z-order change. Windows owned by adopted windows (translate / download / permission bubbles, which Chrome clamps onto the visible display even when their anchor is off-screen) are moved too. Pre-existing windows, minimized windows and other processes' windows are never touched.
3. **CDP docking**: every tab's window is also set with `Browser.setWindowBounds` to the off-screen point, and new tabs are created with `Target.createTarget {newWindow: true, background: true, left, top}`.
4. **Foreground watch**: the foreground window is recorded before each launch/open. If our browser ever took it, it is handed back to the original window (only that case; a window the user chose meanwhile is respected). Results are reported as `foreground_before`, `foreground_after`, `foreground_unchanged` (Windows only; on other platforms these fields are `null`, never a claimed pass).
5. **No focus APIs**: nothing calls `Page.bringToFront`, `Target.activateTarget` or `SetForegroundWindow` to raise Chrome.

Why `(-7200, 0)` and not minimized: a minimized window is "occluded", so Chrome throttles it; an off-screen *normal* window keeps rendering. `-7200` is beyond any realistic monitor arrangement to the left.

Why `CREATE_NO_WINDOW` everywhere: when Windows Terminal is the default terminal, any console program a scheduled task starts opens a visible terminal window — even `powershell -WindowStyle Hidden`. The keepalive task therefore runs `pythonw.exe hiddenrun.pyw ...`; `hiddenrun.pyw` starts the real command with `CREATE_NO_WINDOW`, and every descendant inherits the windowless console.

## 2. macOS

- **Background launch**: `open -g -n -a "Google Chrome.app" --args ...` — `-g` keeps the app in the background, `-n` starts an instance bound to our own user-data-dir.
- **LaunchAgent**: the keepalive runs as a per-user LaunchAgent with `LimitLoadToSessionType=Aqua`, so Chrome has a real window-server connection (not headless) inside the logged-in session.
- **Edge parking**: macOS refuses far-negative coordinates, so windows go just past the right edge of the right-most display (CoreGraphics `CGGetActiveDisplayList`), via `Browser.setWindowBounds` — CDP only, no Accessibility permission needed.

## 3. Anti-throttling

| Switch | Effect |
|---|---|
| `--disable-backgrounding-occluded-windows` | an off-screen / covered window is not treated as hidden |
| `--disable-renderer-backgrounding` | renderer processes keep normal priority |
| `--disable-background-timer-throttling` | `setTimeout` / `setInterval` are not clamped to 1 Hz |

Plus `Emulation.setFocusEmulationEnabled(true)` on every attached tab, so pages that check `document.hasFocus()` behave as in the foreground. The smoke test asserts `document.visibilityState === "visible"` on an off-screen tab.

## 4. Multiple profiles

Chrome runs **one browser process per user-data-dir**; profiles (`Default`, `Profile 1..N`) live inside it. CDP's `Target.createTarget` opens tabs in the most recently used profile only, so a tab for a *specific* profile is opened by handing a command line (`--user-data-dir=<same> --profile-directory=<name> --new-window <url>`) to the running Chrome, which forwards it and exits. On Windows the off-screen guard is armed during the hand-off; on macOS the hand-off passes the parking point (`--window-position`) and the window is parked through CDP right after it appears. The new tab is identified by diffing the target list, and the hand-off process is killed if it does not exit within 5 s. Limits:

- `headless` mode serves the start-up profile only — use another `--port` (and user-data-dir) for another profile.
- Two different user-data-dirs = two browsers = two ports. Profiles inside one user-data-dir share one port.

## 5. Identity and ownership

`start` records `{pid, port, ws_url, identity}` in `~/.chrome-agent/state/browser-<port>.json`. Every later command:

1. reads `/json/version` on `127.0.0.1:<port>` — the `webSocketDebuggerUrl` contains a random id that changes on every Chrome start; it must equal the recorded one;
2. opens the CDP socket and asks `SystemInfo.getProcessInfo` for the browser PID; it must equal the recorded PID.

Anything else on the port (for example your everyday Chrome with debugging enabled) fails with `not_ours` before a single page is touched. `stop` closes via `Browser.close`, waits, and only if our own PID (same image and creation time) is still alive terminates exactly that process tree.

Tabs opened by chrome-agent are recorded in `tabs-<port>.json`; `close` and `cleanup` only act on those unless `force` is given. The `about:blank` tab created by `start` is deliberately *not* recorded: it keeps the browser alive (Chrome exits when its last tab closes), and `cleanup` never closes the last remaining tab.

## 6. Error model

All errors carry a stable code: `bad_args`, `bad_config`, `unsafe_host`, `unsafe_config`, `not_running`, `not_ours`, `port_in_use`, `profile_in_use`, `chrome_not_found`, `start_timeout`, `not_found`, `not_owned`, `js_error`, `too_large`, `timeout`, `cdp_error`, `navigation_failed`, `exists`, `disabled`, `secret_field`, `unsupported`, `browser_gone`, `protocol`, `unexpected`.
