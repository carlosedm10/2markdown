"""The desktop server is loopback only: who may reach it, and from which page."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from twomarkdown.server import host
from twomarkdown.server.app import app

_REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def api() -> TestClient:
    return TestClient(app, base_url="http://localhost")


@pytest.fixture
def picker_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(host, "pick_paths", lambda kind: calls.append(kind) or [])
    return calls


@pytest.mark.parametrize(
    "header",
    ["localhost", "localhost:5180", "127.0.0.1:8765", "[::1]", "[::1]:8765"],
)
def test_loopback_host_is_accepted(api: TestClient, header: str) -> None:
    assert api.get("/api/presets", headers={"host": header}).status_code == 200


@pytest.mark.parametrize(
    "header",
    ["evil.example", "evil.example:8765", "192.168.1.20:8765", "localhost.evil.io", ""],
)
def test_foreign_host_is_refused(api: TestClient, header: str) -> None:
    assert api.get("/api/presets", headers={"host": header}).status_code == 400


@pytest.mark.parametrize(
    "origin",
    [None, "http://localhost:5173", "http://127.0.0.1:5180", "http://[::1]:5173"],
)
def test_state_change_from_a_local_page_is_accepted(
    api: TestClient, picker_calls: list[str], origin: str | None
) -> None:
    headers = {"origin": origin} if origin else {}
    resp = api.post("/api/pick-paths", json={"kind": "file"}, headers=headers)
    assert resp.status_code == 200
    assert picker_calls == ["file"]


@pytest.mark.parametrize(
    "origin", ["https://evil.example", "http://localhost.evil.io", "null"]
)
def test_state_change_from_a_foreign_page_is_refused(
    api: TestClient, picker_calls: list[str], origin: str
) -> None:
    resp = api.post(
        "/api/pick-paths", json={"kind": "file"}, headers={"origin": origin}
    )
    assert resp.status_code == 403
    assert picker_calls == []


@pytest.mark.parametrize(
    "headers",
    [
        {"host": "evil.example"},
        {"host": "localhost", "origin": "https://evil.example"},
    ],
)
def test_foreign_websocket_is_refused(
    api: TestClient, headers: dict[str, str]
) -> None:
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with api.websocket_connect("/api/jobs/nope/events", headers=headers) as ws:
            ws.receive_text()
    assert excinfo.value.code == 1008


def test_local_websocket_reaches_the_route(api: TestClient) -> None:
    """4404 is the route's own "unknown job": the guard let it through."""
    headers = {"host": "127.0.0.1:8765", "origin": "http://localhost:5173"}
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with api.websocket_connect("/api/jobs/nope/events", headers=headers) as ws:
            ws.receive_text()
    assert excinfo.value.code == 4404


def test_vite_listens_on_loopback_only() -> None:
    config = _REPO / "app" / "vite.config.ts"
    if not config.is_file():
        pytest.skip("app/ is not available here")
    assert re.search(r'host:\s*"127\.0\.0\.1"', config.read_text(encoding="utf-8"))
    makefile = (_REPO / "Makefile").read_text(encoding="utf-8")
    assert not re.search(r"(vite|run dev)\b.*--host", makefile)
