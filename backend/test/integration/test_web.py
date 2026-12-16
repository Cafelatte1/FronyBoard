"""The /api/server probe — the only HTTP route beside /mcp (AIR-102)."""

import json

from starlette.applications import Starlette

from fronyboard import server, web
from conftest import asgi_request, bootstrap


def _get(path):
    app = Starlette(routes=web.api_routes())
    status, _, raw = asgi_request(app, "GET", path, scheme="http")
    return status, json.loads(raw) if raw else None


def _bearer(token):
    return [(b"authorization", f"Bearer {token}".encode())]


def test_server_info():
    bootstrap()
    status, body = _get("/api/server")
    assert status == 200
    assert body["version"]
    assert body["started_at"]
    assert body["projects"] == 1
    assert body["auth"] == "fauth"
    assert "open_periods" not in body and "api_keys" not in body
    assert isinstance(body["timezone"]["offset_minutes"], int)
    assert body["timezone"]["name"] is None or body["timezone"]["name"].isascii()


def test_server_timezone_honours_fronyboard_tz(monkeypatch):
    monkeypatch.setenv("FRONYBOARD_TZ", "Asia/Seoul")
    assert web._timezone() == {"name": "KST", "offset_minutes": 540}
    monkeypatch.setenv("FRONYBOARD_TZ", "Not/AZone")
    assert isinstance(web._timezone()["offset_minutes"], int)  # falls back, no crash


def test_only_the_server_probe_is_left_under_api():
    paths = [r.path for r in web.api_routes()]
    assert paths == ["/api/server"]


def test_server_probe_is_bearer_protected_on_the_full_stack(fake_fauth):
    """Deploy verification and configure_mcp_settings.ps1 prove a key against this route."""
    fake_fauth.keys["pc1"] = "frony_pc1"
    stack = server.build_app("0.0.0.0")
    assert asgi_request(stack, "GET", "/api/server")[0] == 401
    assert asgi_request(stack, "GET", "/api/server", headers=_bearer("bogus"))[0] == 401
    status, _, body = asgi_request(stack, "GET", "/api/server", headers=_bearer("frony_pc1"))
    assert status == 200 and json.loads(body)["auth"] == "fauth"
    # the retired dashboard routes are gone, not merely hidden behind auth
    assert asgi_request(stack, "POST", "/api/login", headers=_bearer("frony_pc1"))[0] == 404
    assert asgi_request(stack, "GET", "/api/keys", headers=_bearer("frony_pc1"))[0] == 404
    assert asgi_request(stack, "GET", "/", headers=_bearer("frony_pc1"))[0] == 404


def test_server_probe_answers_without_a_key_in_local_mode(monkeypatch):
    monkeypatch.setattr(web, "LOCAL_MODE", web.LOCAL_MODE)   # build_app sets it; restore after
    stack = server.build_app("127.0.0.1", local=True)
    status, _, body = asgi_request(stack, "GET", "/api/server",
                                   headers=[(b"host", b"127.0.0.1:8642")])
    assert status == 200 and json.loads(body)["auth"] == "local"
