Conductor's MCP client and `conductor mcp serve` now use the MCP Python SDK
v2. With tracing enabled, direct MCP steps and MCP tools called through the
Claude and OpenAI providers include native MCP request spans. Existing stdio
configurations still work. The optional `claude-agent-sdk` extra now requires
version 0.2.140 or later.
