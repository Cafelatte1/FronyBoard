# FronyBoard

[![Cafelatte1/FronyBoard MCP server](https://glama.ai/mcp/servers/Cafelatte1/FronyBoard/badges/score.svg)](https://glama.ai/mcp/servers/Cafelatte1/FronyBoard)

An MCP server that gives AI agents (Claude Code and friends) a first-class task
tracker. Agents are its only users: there is no web dashboard and no planning layer
(roadmaps, milestones, retrospectives); goals live in other documents, and FronyBoard
keeps the record of what was worked on, what was finished and what proved it.

Where Jira is an issue tracker for humans behind a web UI, FronyBoard replaces each
part with something an agent can use natively:

| Jira | FronyBoard |
|---|---|
| Database | One SQLite file in a dedicated data directory |
| Records | JSON documents (project, quarter) |
| API | MCP tools |
| Workflow engine | Schema + rule validation, run as a gate before every write |
| State transition | An MCP tool call (`transition_task`) |

The schema and operating rules were extracted from a real product's management system
(31 tasks shipped through it), then generalized.

## Install

Requires [uv](https://docs.astral.sh/uv/). One line registers FronyBoard in Claude Code;
`uvx` fetches the package from PyPI on first use and caches it:

```powershell
claude mcp add FronyBoard -- uvx fronyboard
```

Any MCP client that can launch a stdio command works the same way — the command is
`uvx fronyboard`. It is also listed in the
[MCP Registry](https://registry.modelcontextprotocol.io) as `io.github.Cafelatte1/fronyboard`.
From a clone, point at the checkout instead (this needs `git`):

```powershell
git clone https://github.com/Cafelatte1/fronyboard
claude mcp add FronyBoard -- uv run --directory <path-to-clone>\backend fronyboard
```

This is the local (stdio) mode: the client starts the server as a child process and
talks to it over a pipe. No HTTP, no network, no credentials — `web.py` and
`fauth.py` are never called. Data is written to `%LOCALAPPDATA%\Frony\FronyBoard\data`
(`~/.Frony/FronyBoard/data` where `LOCALAPPDATA` is unset); set `AIRA_DATA_DIR` to
relocate it. Logs (JSON Lines, one line per MCP tool call plus server events) go to
the sibling `logs` folder — `FRONYBOARD_LOG_DIR` overrides.

To share one FronyBoard between several clients or machines, or to use it from the
Claude and ChatGPT apps, run it as an HTTP server instead — see
[Self-hosting](#self-hosting).

## Project setup

Connecting the MCP server gives every session the tools and the general workflow
(delivered as server instructions). What it cannot know is **which FronyBoard project
a codebase belongs to** — declare that in the codebase itself by adding this section
to its `CLAUDE.md` (create the file if the project has none):

```markdown
## FronyBoard

This project is tracked by FronyBoard (project key: DLY).
Manage tasks through the FronyBoard MCP tools, following the FronyBoard server instructions.
```

Replace `DLY` with the project's key (register one first with `create_project`).
The section is also the opt-in signal: a codebase without it is treated as not
FronyBoard-managed.

## Model

```
fronyboard.db
├── projects   one row per project (key e.g. DLY): name, description, repo, status
└── periods    one row per quarter label (e.g. 2026Q3): its tasks ({KEY}-001, ...)
```

A project is its own record plus one record per quarter it has tasks in. Both are JSON
documents; the schema and the rules that guard it are in
`backend/src/fronyboard/validation.py`.

- **The project `description` is its overview** — one paragraph in the user's language.
  There is no roadmap any more (AIR-102).
- **A period is a label, not a plan.** `create_task` files a task under the current
  quarter (in `FRONYBOARD_TZ`, else the server's zone) unless `period` names another
  quarter (`YYYYQn`), whose record is created on first use. Nothing opens or closes a
  period, and no write is refused because of one.
- **Task ids are a project-global sequence** (`DLY-042`) — they keep counting across
  periods and are never reused. They are the only link between FronyBoard and a codebase:
  use them in branch names (`feat/DLY-042/short-desc`) and record the branch on the task.
- **A task is a title** (v0.33.0, AIR-086) plus status, tags, `depends_on`, branch and two
  one-line notes of at most 300 characters each. Agents read titles and status; the 25-line
  body nobody read, and the month/week slots that only existed to schedule it, are gone.
  Time is `meta.completed_at`.
- **The two notes answer different questions at different moments** (v0.38.0, AIR-090).
  `content` is written at create time and says **why** the task exists — the pressure behind
  it, or the scope deliberately left out. The approach chosen is not part of it (AIR-092):
  agents wrote it here and again in the commit, so it lives in the commit only. `check` is required by
  `transition_task(status="done")` and says **what proves it done** — the command and its
  output, or an observable a reader can go and see. One free note asked before the work can
  only restate the plan: in a 12-session benchmark every task an agent wrote paraphrased its
  own title, because the note was fixed at create time and `update_task` was never called.
  Reopening a task drops its `check`; nothing is proven any more.
- **Statuses** — tasks: `todo | in_progress | done | blocked | cancelled`;
  projects: `active | paused | archived`.
- **`cancelled` is the soft delete** — there is no hard delete. Cancelling requires a
  reason, keeps the record (and its id) forever, and hides the task from queries by
  default (`list_tasks` takes `include_cancelled`). `blocked` = may resume,
  `cancelled` = will not happen; transitioning a cancelled task restores it.
- **`get_status` is the whole resume** — the project's description, task counts, every
  open task, and `recent_done`: the five most recently finished tasks with their `content`,
  their `check` and when they completed. What is already built is what a cold session
  needs most, and nobody makes a second call to find it (AIR-090). It is still a record
  of claims: the board says what an agent reported, the code is the evidence.
- **`summarize_work` looks back** — finished tasks in a quarter or a date range, counted
  per project, tag and week, with their titles. A task counts when it is `done` and its
  `completed_at` (else `updated_at`) falls in the window; archived projects are included.
- **`depends_on`** on a task lists the earlier tasks it builds on (other projects allowed).
  It points backwards only — there is no forward index, because storing one direction and
  deriving the other read as inverted often enough to be worth dropping (v0.36.0, AIR-089).
  The field was `follows` until v0.37.0; the boot migration renames it. It is a pointer,
  not a lock: `list_tasks` and `get_status` flag the entries not yet done as `waiting_on`,
  and nothing is ever blocked.
- **Timestamps** (`meta.created_at` / `updated_at` / `started_at` / `completed_at`) are
  stamped by the server in naive UTC — `started_at` on the first `in_progress` transition,
  `completed_at` on `done` (and removed again if the task leaves `done`). Agents never
  write them.
- **Older stores keep their planning data.** Roadmap years (overviews, milestones) and
  period retrospectives written before AIR-102 stay in the database untouched; nothing
  reads them any more, and a store written by an older version loads and works as is.

## Tools

| Area | Tools |
|---|---|
| Projects | `create_project`, `update_project`, `list_projects`, `get_status`, `validate` |
| Tasks | `create_task`, `update_task`, `transition_task` |
| Queries | `list_tasks`, `get_task`, `search_tasks`, `summarize_work`, `recent_activity` |
| Guide | `help` — the full usage guide as Markdown; the server instructions point to it |

`update_task` and `transition_task` derive the project from the task id prefix
(`DLY-042` → `DLY`), so their `key` parameter is optional.

Typical flow:

```
create_project
→ create_task in_progress, branch feat/{id}/… (filed under the current quarter)
→ ... → transition_task done, with check
→ summarize_work (what was finished this quarter)
```

Every mutation is validated before anything is written; invalid changes are rejected
with the full error list. Writes are serialized per project, so concurrent clients
cannot collide on ids or lose updates.

## Self-hosting

The same package also runs as an always-on HTTP server, `fronyboard serve`: MCP over
streamable HTTP at `/mcp`, so several clients share one board.

**On one computer.** `--local` listens on `127.0.0.1:8642` with no credentials, and every
MCP client on that computer (Claude Code, Codex CLI, Claude Desktop) can use it:

```powershell
uvx fronyboard serve --local
claude mcp add --transport http FronyBoard http://127.0.0.1:8642/mcp
```

**Across machines, or from the Claude and ChatGPT apps.** Without `--local` the server
listens on every interface (`--host` and `--port` change that) and every request must
carry a bearer token. FronyBoard does not judge tokens itself; it asks an auth service
you run:

- `FRONY_AUTH_URL`: the service's base URL. FronyBoard posts `{"token": "…"}` to its
  `/introspect`, and an answer of `{"active": true, "caller": "<name>"}` lets the
  request in.
- `FRONY_SERVICE_KEY`: FronyBoard's own key for that service, sent as
  `Authorization: Bearer …`.

When the auth service cannot be reached, requests get 503, never 401. The Claude and
ChatGPT apps connect from the vendor's servers, so they also need a public HTTPS address
for FronyBoard and an OAuth authorization server whose tokens that introspection
accepts. Start the server with `--public-url` and `--public-auth-url` (or
`FRONYBOARD_PUBLIC_URL` and `FRONYBOARD_PUBLIC_AUTH_URL`) and it publishes its OAuth
resource metadata at `/.well-known/oauth-protected-resource/mcp`. Otherwise keep the
server off the open internet: a private network such as a
[Tailscale](https://tailscale.com/) tailnet is the simplest way to reach it from other
machines.

## Development

```powershell
uv run --directory backend pytest
```

The package lives in `backend/src/fronyboard/` — `store.py` (SQLite, data root),
`validation.py` (schema gate), `service.py` (operations), `auth.py` (bearer
middleware) + `fauth.py` (token introspection client), `log.py`, `web.py` (the `/api/server`
version probe), `server.py` (MCP tool surface + CLI).

[docs/](docs/) holds the author's own setup as a worked example: a Windows home server,
its clients and the hosted apps ([self-hosting](docs/self-hosting.md)) and its day-2
runbook ([operations](docs/operations.md)).
