# FronyBoard

An MCP server that gives AI agents (Claude Code and friends) a first-class task
tracker: projects and their tasks, filed under quarter labels, in one SQLite file; a
schema + rule validation gate before every write; a check that proves each finished
task; and work summaries per project, tag and week. Agents are its only users: there is
no dashboard and no planning layer.

<!-- mcp-name: io.github.Cafelatte1/fronyboard -->

## Install

Requires [uv](https://docs.astral.sh/uv/).

```
claude mcp add FronyBoard -- uvx fronyboard
```

Any MCP client that can launch a stdio command works the same way: the command is
`uvx fronyboard`. Data is written to `%LOCALAPPDATA%\Frony\FronyBoard\data`
(`~/.Frony/FronyBoard/data` where `LOCALAPPDATA` is unset); set `AIRA_DATA_DIR` to
relocate it.

Full documentation, the data model, the 14 tools and the shared-server mode live in
the repository: https://github.com/Cafelatte1/FronyBoard
