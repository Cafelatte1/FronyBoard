# CLAUDE.md
FronyBoard: a task-log MCP server whose only user is an AI agent, published to PyPI, the MCP Registry and Glama. Task data is not in this repo: it lives in the server's data root (`%LOCALAPPDATA%\Frony\FronyBoard\data`, moved with `AIRA_DATA_DIR`).
Stack: `backend/`, a Python uv project (MCP server over stdio or streamable HTTP, SQLite store).
## Commands
- Test: `uv run --directory backend pytest`
- Servers: `uv run --directory backend fronyboard` (stdio); `… fronyboard serve` (HTTP, needs FronyAuth); `… fronyboard serve --local` (loopback, no auth)
- Deploy: release tags only, pushing to main changes nothing. Push `vX.Y.Z` (publish.yml releases it to PyPI, the MCP Registry and GitHub), then run `scripts\deploy.ps1 -Tag vX.Y.Z` on the home server (Task Scheduler "FronyBoard Server", port 8642; address in HomeServerInfo)
## Rules
- No dashboard and no planning (yearly goals, milestones, period close, retrospectives): people stopped watching the board and keep goals in their own documents, so add neither back without the owner asking (AIR-102)
- `docs/` holds only what the code cannot answer, the home-server runbook (`self-hosting.md`, `operations.md`); docs that described the code were deleted — do not write new ones
- Authentication is not documented here: FronyAuth (project-auth) is its single owner
## FronyBoard
This project is tracked by FronyBoard (project key: AIR); manage tasks through its MCP tools. Tags: `backend` / `infra` / `docs`, plus `design` or `test`.
