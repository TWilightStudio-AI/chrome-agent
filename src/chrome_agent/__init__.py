"""chrome-agent: drive a real, isolated, off-screen Google Chrome from AI agents.

Three front doors share one core:
  * ``chrome-agent``      JSON command line (``chrome_agent.cli``)
  * ``chrome-agent-mcp``  stdio MCP server (``chrome_agent.mcp_server``)
  * ``skills/chrome-agent/SKILL.md``  drop-in agent skill
"""

__version__ = "1.1.0"
__all__ = ["__version__"]
