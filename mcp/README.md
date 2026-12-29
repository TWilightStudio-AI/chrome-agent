# MCP setup / MCP 設定

`chrome-agent-mcp` is a stdio MCP server (JSON-RPC 2.0, one JSON message per line). It needs no MCP SDK.
`chrome-agent-mcp` 是 stdio MCP Server（JSON-RPC 2.0，逐行 JSON），不需要任何 MCP 套件。

Options: `--port` (default 9222, always on 127.0.0.1), `--profile`, `--config`, `--mode offscreen|headless`.
If your everyday Chrome already uses 9222 for debugging, pick another port such as `19222`.

| Client | Where | Example |
|---|---|---|
| Claude Desktop | `claude_desktop_config.json` (Settings → Developer → Edit Config) | [examples/claude_desktop_config.json](examples/claude_desktop_config.json) |
| Claude Code | `claude mcp add chrome-agent -- chrome-agent-mcp --port 9222`, or a project `.mcp.json` | [examples/claude_code.mcp.json](examples/claude_code.mcp.json) |
| Cursor | `~/.cursor/mcp.json` or the project's `.cursor/mcp.json` | [examples/cursor.mcp.json](examples/cursor.mcp.json) |
| Antigravity | Agent panel → MCP Servers → Manage → View raw config (`mcp_config.json`) | [examples/antigravity.mcp_config.json](examples/antigravity.mcp_config.json) |
| Codex | `~/.codex/config.toml` | [examples/codex.config.toml](examples/codex.config.toml) |
| Any client, without `pip install` | run the module from a checkout | [examples/python_module.mcp.json](examples/python_module.mcp.json) |

On Windows, if the client cannot find `chrome-agent-mcp`, use the full path of the script that pip installed (for example `%APPDATA%\Python\Python312\Scripts\chrome-agent-mcp.exe`) or the `python -m chrome_agent.mcp_server` form.

Quick manual test / 手動測試:

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"t","version":"0"}}}' '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' | chrome-agent-mcp
```
