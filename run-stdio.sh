#!/bin/sh
# Launcher for the FamilyWall MCP server: loads the env file, then execs the server.
set -a
. "$HOME/.config/familywall-mcp/env"
set +a
exec uv run --project "$HOME/Developer/familywall-mcp" familywall-mcp serve
