"""Shared fixtures and helpers for the FronyBoard test suite."""

import json
from types import SimpleNamespace
from urllib.parse import urlencode

import anyio
import pytest

from fronyboard import fauth, service, store


@pytest.fixture(autouse=True)
def data_root(tmp_path, monkeypatch):
    monkeypatch.setenv("AIRA_DATA_DIR", str(tmp_path))
    fauth.clear_cache()  # verdicts must not leak across tests
    return tmp_path


@pytest.fixture(autouse=True)
def quarter(monkeypatch):
    """Pin the current quarter (create_task's and summarize_work's default), so no test
    depends on today's date."""
    monkeypatch.setattr(service, "current_period", lambda: "2026Q3")


@pytest.fixture
def fake_fauth(monkeypatch):
    """Stand-in for the FronyAuth server: patches the fauth client's verify with an
    in-memory registry so no HTTP happens. Matches the contract in project-auth's
    docs/introspection.md. `state.down = True` simulates an outage;
    `state.keys[name] = token` plants an API key, `state.oauth[token] = caller` an OAuth
    verdict."""
    state = SimpleNamespace(keys={}, oauth={}, down=False)

    async def verify(token):
        if state.down:
            raise fauth.Unavailable("fauth is down")
        if not token:
            return None
        for name, key in state.keys.items():
            if key == token:
                return f"key:{name}"
        return state.oauth.get(token)

    monkeypatch.setattr(fauth, "verify", verify)
    return state


def bootstrap(key="DLY"):
    """Create a project with an empty 2026Q3 period record."""
    service.create_project(key, name="Dailying")
    state = store.load_state(key)
    state.periods["2026Q3"] = store.PeriodState(data={"tasks": []})
    store.save_period(state, "2026Q3")
    return key


def asgi_request(app, method, path, query="", headers=None, json_body=None, form=None,
                 scheme="https"):
    """Drive an ASGI app through one http request; return (status, headers, body)."""
    events = []
    hdrs = list(headers or [])
    if json_body is not None:
        payload = json.dumps(json_body).encode()
        hdrs.append((b"content-type", b"application/json"))
    elif form is not None:
        payload = urlencode(form).encode()
        hdrs.append((b"content-type", b"application/x-www-form-urlencoded"))
    else:
        payload = b""
    hdrs.append((b"content-length", str(len(payload)).encode()))

    async def send(event):
        events.append(event)

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode(),
             "query_string": query.encode(), "scheme": scheme, "headers": hdrs,
             "server": ("test", 443 if scheme == "https" else 80), "client": ("test", 1),
             "root_path": ""}
    anyio.run(lambda: app(scope, receive, send))
    start = next(e for e in events if e["type"] == "http.response.start")
    out_headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    body = b"".join(e.get("body", b"") for e in events if e["type"] == "http.response.body")
    return start["status"], out_headers, body
