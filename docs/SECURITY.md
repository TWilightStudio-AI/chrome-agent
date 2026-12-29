# Security / 安全

chrome-agent gives an AI agent a real browser. Treat it like giving someone your keyboard: the rules below are enforced in code, not only described.

## Threat model

| Risk | Mitigation |
|---|---|
| Other machines reaching the DevTools port | CDP is only addressed at `127.0.0.1`; config `host` values other than `127.0.0.1` are refused; `extra_args` cannot override `--remote-debugging-address`, `--remote-debugging-port`, `--remote-debugging-pipe`, `--remote-allow-origins` or `--user-data-dir`. In headless mode `--remote-debugging-address=127.0.0.1` is passed explicitly. `doctor` and `start` report the actual listening addresses (`loopback_only`: true / false / null when the sockets could not be read — null is never treated as a pass). DevTools HTTP requests never follow redirects. |
| Driving or killing the user's everyday Chrome | A dedicated user-data-dir is required: paths inside the everyday Chrome/Chromium profile folders are refused (`unsafe_config`). Every command verifies the recorded PID and DevTools socket id; mismatch -> `not_ours`. `stop` terminates only our own PID (same executable image and creation time). |
| Closing tabs the agent did not open | Tab ownership registry; `close`/`cleanup` ignore foreign tabs unless `force` is set. |
| Dangerous URLs | Only `http://`, `https://` and `about:blank`; `javascript:`, `file:`, `data:`, `chrome://`, `view-source:` and control characters are refused. |
| Script injection through selectors | Selectors and text are embedded as JSON string literals, never spliced into JavaScript source. |
| Command injection | No `shell=True`, no `os.system`; profile names are validated (`[A-Za-z0-9 _.-]`, no path separators); subprocess arguments are passed as lists. Scheduled-task XML is escaped; Windows arguments are quoted with `CommandLineToArgvW` rules (tested). |
| Arbitrary JavaScript | `eval` is a feature for agents; disable it with `"allow_eval": false` in the config when the agent should only click/type/read. Results are capped at 200 000 characters. |
| Screenshots overwriting files | Only `.png/.jpg/.jpeg`; existing files are not overwritten unless `overwrite` is set. Through MCP the path must be a plain file name and is saved in `<home>/shots`. |
| Typing secrets | `type` refuses `input[type=password]` and `autocomplete=one-time-code` fields (`secret_field`). `eval` can still read the page, so disable it with `allow_eval: false` if that matters. |
| Focus stealing / surprise windows | See ARCHITECTURE.md §1: `CREATE_NO_WINDOW`, `SW_SHOWNOACTIVATE`, off-screen guard with `SWP_NOACTIVATE`, no focus APIs. |
| Leaking private data into the repository | `scripts/verify_sanitize.py` blocks e-mails, private/CGNAT IPs, personal paths, tokens, cookies, binary files using generic format rules; it runs in `scripts/test_all.py`. No private word list (plain or hashed) is embedded in the repository; before publishing, set `CHROME_AGENT_EXTRA_DENYLIST` to a private term file kept outside the repository to also check your own names, host names and aliases. |

## Human hand-over rule

chrome-agent never solves security challenges. When a page shows **2-step verification, a one-time code prompt, a CAPTCHA, an "are you a robot" check, a passkey/security-key prompt or a suspicious-sign-in warning**, the agent must stop, report the tab id and URL, and let a human finish it with `chrome-agent show`, then `chrome-agent hide`. `show` (MCP `chrome_show`) is the only operation that puts a window on-screen, and agents are told to call it only when the user asked or agreed. The skill file and the MCP server instructions state this rule.

## Passwords and credentials

chrome-agent **does not store or type passwords** (typing into password / one-time-code fields is refused in code) and ships no credential-storage code. If your workflow needs credentials, keep them in your own password manager and connect it through an external *credential helper* you control:

- a separate program that the human (or a trusted orchestrator) runs, which receives the tab id and the origin, asks the user for approval, and fills the field via its own CDP connection or the OS autofill;
- chrome-agent's only part is telling you which tab and origin need sign-in;
- never pass secrets as CLI arguments (they end up in process lists and shell history) and never put them in `config.json`.

## Persistent sign-in

Signing in once by hand leaves cookies in that profile, and the agent can then act as that account, including through *Continue with Google*. Use dedicated or low-privilege accounts where you can, keep separate accounts in separate profiles, approve new OAuth consent screens yourself, and sign out (or delete the profile) to revoke access. Any process running as your user that can reach the loopback DevTools port or read the user-data-dir can use those sessions.

## Data on disk

`~/.chrome-agent/` (or `CHROME_AGENT_HOME`) holds the isolated user-data-dir (cookies and sessions of the agent browser — protect it like a browser profile), state JSON, health JSON and screenshots. On POSIX the home, state, shots and user-data folders are created with mode `0700` and state files with `0600`. Nothing is sent anywhere by chrome-agent itself.

## Reporting a vulnerability

Please open a private security advisory on the project's repository rather than a public issue.
