"""FronyBoard web layer — the one HTTP route beside /mcp.

`GET /api/server` is the version / health probe: deploy verification and
`scripts/configure_mcp_settings.ps1` call it with the same bearer key as MCP to prove
the key and read the running version. There is no dashboard and no other `/api` route
(AIR-102); every record is read and written through the MCP tools.
"""

from __future__ import annotations

import datetime
import zoneinfo

import os
from importlib.metadata import PackageNotFoundError, version as pkg_version

from starlette.responses import JSONResponse
from starlette.routing import Route

from . import store

_started_at = store.now()  # module import happens at process start — close enough for uptime

# Set by server.serve(local=True): no FronyAuth, no credentials, loopback only.
LOCAL_MODE = False


def _timezone() -> dict:
    """The zone this server is serving from, for display conversion of the naive-UTC
    timestamps. FRONYBOARD_TZ (an IANA name) wins; otherwise the process-local offset.
    `name` is only reported when it is a short ASCII abbreviation (KST, CET…) —
    Windows hands back localized long names, which are useless as a label."""
    tz = None
    override = os.environ.get("FRONYBOARD_TZ")
    if override:
        try:
            tz = zoneinfo.ZoneInfo(override)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            tz = None
    local = datetime.datetime.now(tz).astimezone(tz)
    offset = local.utcoffset() or datetime.timedelta(0)
    name = local.tzname() or ""
    if not (name.isascii() and 2 <= len(name) <= 5):
        name = None
    return {"name": name, "offset_minutes": int(offset.total_seconds() // 60)}


async def _server(request):
    return JSONResponse(_server_info())


def _server_info() -> dict:
    try:
        ver = pkg_version("fronyboard")
    except PackageNotFoundError:
        ver = "dev"
    return {
        "version": ver,
        "started_at": str(_started_at),
        "data_root": str(store.data_root()),
        "projects": len(store.project_keys()),
        "auth": "local" if LOCAL_MODE else "fauth",
        "timezone": _timezone(),
    }


def api_routes() -> list[Route]:
    return [Route("/api/server", _server)]


def attach(app) -> None:
    """Add the /api/server probe to the MCP Starlette app."""
    app.router.routes.extend(api_routes())
