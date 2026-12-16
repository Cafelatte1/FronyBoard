"""FronyBoard MCP server — the tool surface.

Commands:
    fronyboard                                 stdio transport (local development)
    fronyboard serve [--host H] [--port P]     streamable HTTP transport (home server)
               [--public-url URL]        this server's public origin (https://board.frony.app);
               [--public-auth-url URL]   FronyAuth's public issuer — together they publish the
                                         RFC 9728 metadata that 401s on /mcp advertise
    fronyboard serve --local                   same, loopback only, no FronyAuth, no credentials

API keys are issued and revoked by FronyAuth (`fauth keygen` / `fauth revoke`,
project-auth repo) — FronyBoard delegates every bearer check to it.

Register a remote server in Claude Code:

    claude mcp add --transport http --scope user FronyBoard http://<server>:8642/mcp \
        --header "Authorization: Bearer <api key>"
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from . import auth, fauth, log, service, store, web

_LOOPBACK = ("127.0.0.1", "localhost", "::1")

# A one-line note (content / check). maxLength is a hint in the schema only: pydantic does
# not enforce it, so an overlong note reaches validation and the agent gets its message,
# which says by how much to cut (AIR-101).
Note = Annotated[str | None, Field(json_schema_extra={"maxLength": 300})]


class ProjectAliasMiddleware:
    """Agents often pass the project key as `project`. On a tool whose schema has `key`, a
    call without one gets `project` renamed to `key` before argument validation — and
    before ToolLogMiddleware, so the log line still records the project (AIR-101)."""

    _keyed: set[str] | None = None

    async def __call__(self, ctx, call_next):
        if ctx.method == "tools/call":
            params = ctx.params or {}
            args = params.get("arguments") or {}
            if "project" in args and "key" not in args:
                if ProjectAliasMiddleware._keyed is None:
                    ProjectAliasMiddleware._keyed = {
                        t.name for t in await mcp.list_tools()
                        if "key" in (t.input_schema.get("properties") or {})}
                if params.get("name") in ProjectAliasMiddleware._keyed:
                    args = dict(args)
                    args["key"] = args.pop("project")
                    ctx = dataclasses.replace(ctx, params={**params, "arguments": args})
        return await call_next(ctx)


# Clients keep only so much of the instructions (ChatGPT weighs ~512 characters, Claude Code
# cuts at 2KB), so they say what the server is for and point at help; the guide is HELP.
mcp = MCPServer(
    "fronyboard",
    middleware=[ProjectAliasMiddleware(), log.ToolLogMiddleware()],
    instructions=(
        "FronyBoard is an AI agent's task log: what is being worked on, what is done and what proved it, kept in its store, never as files in the repo. "
        "There is no planning and no dashboard. "
        "A codebase names its project key in a `## FronyBoard` section of its CLAUDE.md; without one it is not tracked. "
        "Call help first, then get_status once per project, and create_task / transition_task as the work changes state."
    ),
)

HELP = """\
# FronyBoard guide

FronyBoard is a task log whose only user is an AI agent. It records what is being worked on, what is finished and what proves it. There is no planning layer and no dashboard: goals live in other documents, and everything here is read and written through these tools. Data lives in FronyBoard's own store, not in the codebase you are working on, so never record tasks as files in the repo.

## Which project

The codebase declares its project key in a `## FronyBoard` section of its CLAUDE.md (e.g. "This project is tracked by FronyBoard (project key: DLY)"). No such declaration means the project is not FronyBoard-managed: do not ask for a key; at most, suggest registering it once. When you register a codebase (create_project), also add that `## FronyBoard` section to its CLAUDE.md. The project `description` is its one-paragraph overview.

## A session is two calls, not a conversation

Call get_status once when you start on a project: the project's description, task counts, every open task, and the last five finished ones with the check that proved each. Do not poll it again. Then create_task / transition_task as the work actually changes state. Every call is a full turn for you, so no second read unless the board itself is the subject.

## Tasks

- One task per branch-sized piece of work; trivial fixes need none. Create it yourself when you start such work, before the first edit; there is no one to ask. `period` is a quarter label (YYYYQn): it defaults to the current quarter, and any other quarter is created on first use.
- Work that starts now can be created already in_progress with its branch in one call (create_task with `status='in_progress'` and `branch='feat/{id}/short-desc'`; the server fills in the id); otherwise move it to in_progress with transition_task when work starts. The branch name (`feat/DLY-042/short-desc`) carries the id, the only link between FronyBoard and the codebase. Move the task to done when the work is merged. If you cannot observe the merge, ask the user first.
- A task carries two one-line notes of at most 300 characters, written at different moments and answering different questions. `content`, at create time: **why** this task exists: the pressure that made it necessary, or the scope you deliberately left out. The approach you choose is decided during the work and belongs in the commit, not here. `check`, required when you finish it: **what proves it done**: the command you ran and what it printed, or the observable a reader can go and see. Do not restate the title in either.
- `depends_on` lists the earlier tasks this one builds on (other projects allowed). It points backwards only, and it is a pointer, not a lock: nothing is ever blocked.

## Looking back

summarize_work answers "what was done this quarter / this month": finished tasks counted per project, tag and week; with `key`, also their titles. Follow up with search_tasks or get_task for the detail of any one of them.

## What the board is worth

The board records what agents claim, not what is true: a title and a `done` are a report, and the code is the only evidence. Read the board to see what remains and what was decided, then confirm against the code before you build on a finished task; that is what `check` is for. Ids and timestamps are issued by the server; never invent them. Nothing is ever hard-deleted: transition_task to cancelled drops a task, update_project(status='archived') retires a project.

## Language

Task titles, `content` and `check` are English. The project description is written in the language the user speaks with you.

## Tools

| Tool | When |
|---|---|
| `get_status` | First, once per session on a project: the whole resume |
| `create_task` | A piece of work starts, or the user asks to add one |
| `transition_task` | Work starts, finishes (with `check`), stalls (blocked) or is dropped (cancelled, with `reason`) |
| `update_task` | A task's title, note, branch, tags or `depends_on` change, never its status |
| `get_task` | You know the id and need the whole record |
| `list_tasks` | One project's finished, cancelled or tagged tasks, or one quarter's; the newest 5 unless `limit` is given |
| `search_tasks` | A word from a task, across every project, optionally narrowed by quarter or tag |
| `summarize_work` | What was finished in a quarter or date range, per project, tag and week |
| `recent_activity` | What changed recently and who did it |
| `list_projects` | Which projects exist, with a summary of each; `include_details` adds description, repo and timestamps |
| `create_project` | Register a codebase, once |
| `update_project` | Rename, re-describe, pause or archive a project |
| `validate` | Only after the store was edited outside these tools |
| `help` | This guide |

## When a call is refused

Every mutation is validated before anything is written. A refused call stores nothing and says what was wrong: fix the fields it names and call again.
"""


@mcp.tool(structured_output=False)
def help() -> str:
    """Use it for questions about FronyBoard itself — what it is for, which tool to call when,
    and how a session works with it — and read it once before your first other call in a
    conversation. Returns the whole guide as Markdown text.

    To read or change what is recorded, call the working tools directly: get_status,
    create_task, transition_task, list_tasks, search_tasks.
    """
    return HELP


@mcp.tool()
def create_project(key: str, name: str | None = None, description: str | None = None,
                   repo: str | None = None) -> dict:
    """Use it when the user wants a codebase tracked here (register a project, set up a board).

    Register a new project — once per codebase.

    `key` is the task-id prefix (2-5 uppercase letters, e.g. DLY); `description` is the
    project's one-paragraph overview, in the user's language; `repo` is where its code lives
    (owner/name or a URL). Status starts as active, and the project takes tasks at once.
    """
    return service.create_project(key, name, description, repo)


@mcp.tool()
def update_project(key: str, name: str | None = None, description: str | None = None,
                   repo: str | None = None, status: str | None = None) -> dict:
    """Use it when the user renames, re-describes, pauses or archives a project.

    Update a project's own fields — pass at least one of name, description, repo, status.
    The key (and with it the task id prefix) never changes, and nothing here touches the
    tasks. `name` and `description` follow create_project's language rule.

    `status`: active | paused | archived. paused is only a label; archived hides the
    project from list_projects and refuses every other mutation until it is set back to
    active. Archived is as far as removal goes — there is no hard delete.
    """
    return service.update_project(key, name, description, repo, status)


@mcp.tool()
def list_projects(include_archived: bool = False, include_details: bool = False) -> dict:
    """Use it when the user asks which projects are tracked (project list, which boards exist).

    List every project (key, name, status) — how to find out which keys exist. Archived
    ones are left out unless `include_archived` is set; `include_details` adds each
    project's description, repo and timestamps (`meta`) and the server's data root.

    Each entry carries a `summary`: task counts by status and `last_activity` (the newest
    task update). No task detail: get_status for one project's resume, list_tasks for its
    tasks, summarize_work for finished work over a period of time.
    """
    return service.list_projects(include_archived, include_details)


@mcp.tool()
def create_task(key: str, title: str, period: str | None = None, content: Note = None,
                tags: list[str] | None = None, depends_on: list[str] | None = None,
                status: str = "todo", branch: str | None = None) -> dict:
    """Use it when you start a piece of work or the user asks to add one (add a task, new to-do).

    Create a task — one branch-sized unit of work. Returns its id (project-global, never
    reused), period and status.

    `period` is a quarter label, YYYYQn; it defaults to the current quarter, and any other
    well-formed quarter is accepted as is.

    `title` is a short English imperative that says the whole thing ("Add multi-select
    status filter").

    `content` is optional: one line, at most 300 characters, English, answering **why this
    task exists** — the pressure behind it or the scope deliberately left out. Not the
    approach (that goes in the commit), not the proof (that is `check`, at transition_task),
    not the title again. A longer text is rejected, not cut.

    `status` is todo (default) or in_progress: to start the work in the same call, pass
    in_progress with the `branch` name, writing `{id}` where the new id goes
    (`feat/{id}/short-desc`).

    `tags` are free-form labels (up to 8, 24 characters each, no commas); reuse the
    project's existing wording.

    `depends_on` lists the earlier task ids this one builds on (other projects allowed). It
    points backwards only and is a pointer, not a lock: nothing is blocked.
    """
    return service.create_task(key, period, title, content, tags, depends_on, status, branch)


@mcp.tool()
def update_task(task_id: str, title: str | None = None, content: Note = None,
                branch: str | None = None, tags: list[str] | None = None,
                depends_on: list[str] | None = None, check: Note = None,
                key: str | None = None) -> dict:
    """Use it when a task's title, note, branch, tags or links change (edit a task).

    Update a task's fields — everything except status, which is transition_task.
    `branch` records the working branch name; `content` replaces the one-line note
    (same rule as create_task: one line, at most 300 characters). `check` corrects the
    proof recorded at completion and is only accepted on a task that is already done.

    `tags` replaces the whole label list — pass the tags the task should end up with,
    not just the new ones. `depends_on` likewise replaces the whole predecessor list.

    Omitted fields are left as they are. To remove an optional field pass an empty value:
    `content=""`, `branch=""`, `tags=[]`, `depends_on=[]`, `check=""` (title cannot be removed).
    The answer lists the fields that changed in `updated`.

    `task_id` is the full id including the project prefix, e.g. DLY-042 — the project
    is derived from that prefix, so `key` may be omitted (if given it must match).
    """
    return service.update_task(service.resolve_key(key, task_id), task_id,
                               title, content, branch, tags, depends_on, check)


@mcp.tool()
def transition_task(task_id: str, status: str, branch: str | None = None,
                    reason: str | None = None, check: Note = None,
                    key: str | None = None) -> dict:
    """Use it when work starts, finishes, stalls or is dropped (start, finish, block or cancel a task).

    Move a task to todo | in_progress | done | blocked | cancelled — the only tool that
    changes status. `task_id` is the full id (DLY-042); `key` may be omitted (if given it
    must match the prefix). Pass the branch name when work starts; the server stamps
    started_at and completed_at.

    `done` requires `check`: one line, at most 300 characters, saying **what proves the work
    done** — the command you ran and what it printed ("uv run pytest -q: 96 passed"), or an
    observable a reader can go and see. Not a restatement of the title. Reopening a task
    drops it.

    `cancelled` is the soft delete and requires `reason`; use blocked for work that may
    resume. Moving a cancelled task to any other status restores it.
    """
    return service.transition_task(service.resolve_key(key, task_id), task_id,
                                   status, branch, reason, check)


@mcp.tool()
def list_tasks(key: str, period: str | None = None, status: str | None = None,
               include_cancelled: bool = False, tags: list[str] | None = None,
               updated_since: str | None = None, limit: int = 5) -> dict:
    """Use it when the user asks for finished, cancelled or tagged work, or a past quarter's (done work, tasks by tag).

    List one project's tasks, optionally narrowed by period, status, tags or recency.
    get_status already lists the open ones; use this for done or cancelled tasks, one
    quarter's tasks, or a tag cut. get_task when you know the id, search_tasks for text across
    projects.

    `period` is YYYYQn (every period when omitted), `status` is one of
    todo | in_progress | done | blocked | cancelled. `tags` narrows to the tasks carrying
    *all* of the given labels; pass one tag to match on it alone, and call again per tag
    when you want the union. `updated_since` keeps tasks touched after a duration ("24h",
    "7d") or ISO timestamp. A row carries `waiting_on` (the ids from its `depends_on` not yet
    done) only when there are any. Cancelled tasks are excluded unless `include_cancelled`
    is set or `status` is 'cancelled'.

    Rows come newest update first, without timestamps except a done row's `completed_at`.
    `limit` (default 5) caps the rows while `count` reports the total and `truncated` says
    whether more matched.
    """
    return service.list_tasks(key, period, status, include_cancelled, tags, updated_since, limit)


@mcp.tool()
def get_status(key: str) -> dict:
    """Use it first when you start on a project, and when the user asks where it stands (progress, what's left, what's in progress).

    The resume: everything an agent needs to pick a project up cold, in one call. The
    project's key, name, `description` (its one-paragraph overview), repo and status;
    `task_counts` by status across every period; `open_tasks` — every todo / blocked /
    in_progress task with its title, tags, branch, one-line content and `waiting_on`; and
    `recent_done` — the five most recently finished tasks, newest first, each with its
    content, its `check` and when it completed.

    `recent_done` is what the project already has, in the words of whoever built it, and
    `check` is what they said proves it. Both are claims: confirm against the code before
    building on one. Older finished work and cancelled tasks are list_tasks; finished work
    over a quarter or date range is summarize_work.

    Call it once at the start of a session; there is nothing to poll for afterwards.
    """
    return service.get_status(key)


@mcp.tool()
def get_task(task_id: str) -> dict:
    """Use it when you know a task id and need the whole record (task details).

    Read one task in full by id (DLY-042) — the project comes from the prefix, so no key
    is needed. Returns the record with its period. Use this instead of list_tasks whenever
    you already know the id; search_tasks when you only know a word from it. The record also
    carries `waiting_on` when it applies.
    """
    return service.get_task(task_id)


@mcp.tool()
def search_tasks(query: str, key: str | None = None, status: str | None = None,
                 include_cancelled: bool = False, limit: int = 20, period: str | None = None,
                 tag: str | None = None) -> dict:
    """Use it when the user remembers a word from a task but not its id or project (find a task).

    Find tasks by text across all projects: case-insensitive substring over project key,
    task id, title and content (not branch or tags); a matching project key returns all of
    its tasks. Cancelled tasks only with `include_cancelled` (or `status='cancelled'`).

    `key` narrows to one project, `period` (YYYYQn) to the tasks filed under that quarter,
    `tag` to the tasks carrying exactly that tag. Hits are compact, ordered by project, then
    in_progress -> blocked -> todo -> done -> cancelled, then id; `match` says which field
    hit; a task's one-line `content` is included when it has one. `limit` (default 20) caps
    the hits while `count` still reports the total. Follow up with get_task for the full
    record.
    """
    return service.search_tasks(query, key, status, include_cancelled, limit, period, tag)


@mcp.tool()
def summarize_work(period: str | None = None, since: str | None = None,
                   until: str | None = None, key: str | None = None, tag: str | None = None,
                   titles: bool | None = None) -> dict:
    """Use it when the user asks what was done this quarter or this month, how much work went into each project, or for a work summary or statistics.

    Counts finished work in a time window. The window is the quarter `period` (YYYYQn), or
    the ISO dates `since` / `until` (until is exclusive; since alone runs to today), or the
    current quarter when nothing is given; pass period or since/until, not both. A task
    counts when it is done and finished inside the window. `key` narrows to one project,
    `tag` to tasks carrying exactly that tag. Archived projects are included when they have
    work in the window.

    Returns `window` {from, to}, `total_done`, `by_project` sorted by most done first, each
    with key, name, done, created (tasks opened in the window), by_tag and, when `titles` is
    on, `tasks` [{id, title, completed}] newest first (at most 100 per project, then
    `truncated` says how many more), plus overall `by_tag` and `by_week` [{week_start
    (Monday), done}] for the weeks with finished work.

    `titles` is on by default only with `key`: across every project the counts come alone,
    so call again with `key` for one project's titles (or titles=true to force them).

    For the detail of a task, call get_task with its id, or search_tasks for a word.
    """
    return service.summarize_work(period, since, until, key, tag, titles)


@mcp.tool()
def recent_activity(key: str | None = None, since: str | None = None, limit: int = 50,
                    writes_only: bool = True) -> dict:
    """Use it when the user asks what changed recently or who did it.

    What changed recently and who did it: the tool calls recorded in tools.jsonl,
    newest first — `ts`, `tool`, `caller` (key:<name> / oauth:… / stdio / local),
    `project`, `task` and `args` (argument names; prose fields appear as `<name>_len`);
    `ok: false` marks a rejected call. This is the mutation history; task records
    themselves keep only timestamps.

    `since` is a duration ("24h" default, "7d", "90m") or an ISO timestamp; `key` narrows
    to one project; `limit` caps the rows (default 50) while `count` reports the total.
    Read-only calls are dropped unless `writes_only=False`.
    """
    return service.recent_activity(key, since, limit, writes_only)


@mcp.tool()
def validate(key: str) -> dict:
    """Use it only after the store was edited outside these tools (check the data).

    Check a project's stored data against the FronyBoard schema and rules, returning
    errors and warnings.

    Rarely needed on its own — every mutation runs this same gate and refuses to write when
    it fails. Use it after the store was edited outside these tools.
    """
    return service.validate(key)


def build_app(host: str, public_url: str | None = None, public_auth_url: str | None = None,
              local: bool = False):
    """The ASGI stack `serve` runs: MCP and the /api/server probe behind bearer auth delegated
    to FronyAuth.

    OAuth itself lives in FronyAuth (AIR-056). Every Frony service has its own host since
    the Cloudflare Tunnel move (board.frony.app / auth.frony.app), so this server publishes
    its own RFC 9728 resource metadata at /.well-known/oauth-protected-resource/mcp:
    `public_url` is this service's origin, `public_auth_url` FronyAuth's public issuer.
    A 401 on /mcp points at that document, so hosted clients find their way to the login.
    `local` is the single-user mode: loopback only, no FronyAuth, no credentials (AIR-083).
    """
    if local and host not in _LOOPBACK:
        raise SystemExit(f"--local serves the loopback interface only; --host {host!r} is not allowed")
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.middleware.gzip import GZipMiddleware

    resource_metadata_url = None
    metadata_routes = []
    if public_url:
        if not public_auth_url:
            raise SystemExit("--public-url needs --public-auth-url (FronyAuth's public issuer)")
        from mcp.server.auth.routes import build_resource_metadata_url, create_protected_resource_routes
        from mcp.server.auth.settings import AuthSettings
        # AuthSettings keeps a path-less URL slash-free (a bare AnyHttpUrl appends "/"); RFC 8414
        # clients compare the issuer string exactly, and FronyAuth publishes it the same way.
        urls = AuthSettings(issuer_url=public_auth_url.rstrip("/"),
                            resource_server_url=f"{public_url.rstrip('/')}/mcp")
        resource_metadata_url = str(build_resource_metadata_url(urls.resource_server_url))
        metadata_routes = create_protected_resource_routes(
            urls.resource_server_url, [urls.issuer_url], resource_name="FronyBoard")
    if local:
        # Nothing authenticates here, so a rebound browser page could otherwise reach
        # this server — keep the host check on and pin it to the loopback names.
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*"])
    else:
        # Host-header (DNS rebinding) checks are disabled: clients reach the server
        # under varying names (Tailscale name, LAN IP), and every request already
        # requires a bearer key that a rebound browser page cannot attach.
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    app = mcp.streamable_http_app(transport_security=security)
    # The metadata route is open by design (RFC 9728 discovery happens before any credential)
    # and sits outside the protected prefixes.
    app.router.routes.extend(metadata_routes)
    web.LOCAL_MODE = local
    web.attach(app)
    # gzip sits inside auth so /mcp streams are untouched (minimum_size keeps them out).
    if local:
        return auth.LocalCallerMiddleware(GZipMiddleware(app, minimum_size=2048))
    return auth.with_mcp_cors(
        auth.BearerAuthMiddleware(GZipMiddleware(app, minimum_size=2048),
                                  protected=("/mcp", "/api"),
                                  resource_metadata_url=resource_metadata_url))


def serve(host: str, port: int, public_url: str | None = None, public_auth_url: str | None = None,
          local: bool = False) -> None:
    """Run the streamable HTTP server (see `build_app`)."""
    import uvicorn

    stack = build_app(host, public_url, public_auth_url, local=local)
    _boot("http", host=f"{host}:{port}", public_url=public_url,
          fauth=None if local else fauth.base_url(), local=local)
    try:
        uvicorn.run(stack, host=host, port=port, log_config=None)
    finally:
        log.event("INFO", "boot", "shutdown", mode="http")


def _boot(mode: str, **fields) -> None:
    from importlib.metadata import PackageNotFoundError, version

    try:
        ver = version("fronyboard")
    except PackageNotFoundError:
        ver = "dev"
    log.event("INFO", "boot", "start", mode=mode, version=ver, data=str(store.data_root()),
              logs=str(log.log_dir()), tz=os.environ.get("FRONYBOARD_TZ"), **fields)


def _strip_legacy() -> None:
    """Drop the fields the task model no longer has; silent when there was nothing to drop."""
    report = store.strip_legacy()
    if any(report.values()):
        log.event("INFO", "boot", "strip_legacy", **report)


def main() -> None:
    parser = argparse.ArgumentParser(prog="fronyboard", description="FronyBoard MCP server")
    sub = parser.add_subparsers(dest="command")
    serve_p = sub.add_parser("serve", help="run the HTTP server (shared server, or --local for one machine)")
    serve_p.add_argument("--host", default=None)
    serve_p.add_argument("--port", type=int, default=8642)
    serve_p.add_argument("--local", action="store_true",
                         help="single-user mode: bind to 127.0.0.1, no FronyAuth, no credentials")
    serve_p.add_argument("--public-url", default=os.environ.get("FRONYBOARD_PUBLIC_URL") or None,
                         help="this server's public HTTPS origin, e.g. https://board.frony.app "
                              "(enables OAuth for hosted MCP clients); default: FRONYBOARD_PUBLIC_URL")
    serve_p.add_argument("--public-auth-url", default=os.environ.get("FRONYBOARD_PUBLIC_AUTH_URL") or None,
                         help="public URL of FronyAuth, the OAuth issuer (required with --public-url); "
                              "default: FRONYBOARD_PUBLIC_AUTH_URL")
    mig_p = sub.add_parser("migrate", help="copy the pre-v0.25 YAML tree into fronyboard.db (once)")
    mig_p.add_argument("--source", default=None, help="projects/ folder; default <data root>/projects")
    mig_p.add_argument("--dry-run", action="store_true", help="list what would be copied, write nothing")
    args = parser.parse_args()

    if args.command == "migrate":
        from pathlib import Path
        report = store.migrate_yaml(Path(args.source) if args.source else None, dry_run=args.dry_run)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return

    if args.command == "serve":
        log.setup()
        _strip_legacy()
        host = args.host or ("127.0.0.1" if args.local else "0.0.0.0")
        serve(host, args.port, args.public_url, args.public_auth_url, local=args.local)
    else:
        log.setup(stderr=True)  # stdout is the MCP channel — never a log sink
        _strip_legacy()
        _boot("stdio")
        try:
            mcp.run()
        finally:
            log.event("INFO", "boot", "shutdown", mode="stdio")


if __name__ == "__main__":
    main()
