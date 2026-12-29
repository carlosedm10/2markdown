"""The web client's `pickPaths` must send what `POST /api/pick-paths` reads.

Runs the real `app/src/api/client.ts` under bun with a recording `fetch`, then
replays the request it made against the real FastAPI app.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from twomarkdown.server import host
from twomarkdown.server.app import app

_CLIENT_TS = Path(__file__).resolve().parents[1] / "app" / "src" / "api" / "client.ts"

pytestmark = pytest.mark.skipif(
    shutil.which("bun") is None or not _CLIENT_TS.is_file(),
    reason="needs bun and app/",
)


def _run_client(script: str) -> dict:
    code = f"""
    const calls = [];
    globalThis.fetch = async (url, init) => {{
      const {{ method, body, headers }} = init;
      calls.push({{ url, method, body, headers }});
      return globalThis.respond();
    }};
    const {{ realClient }} = await import({json.dumps(str(_CLIENT_TS))});
    {script}
    """
    done = subprocess.run(
        ["bun", "-e", code], capture_output=True, text=True, timeout=60, check=True
    )
    return json.loads(done.stdout)


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_request_reaches_the_picker(kind: str, monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        host, "pick_paths", lambda k: calls.append(k) or [f"/picked/{k}"]
    )
    sent = _run_client(
        f"""
        globalThis.respond = () => new Response('{{"paths": []}}');
        await realClient.pickPaths("{kind}");
        console.log(JSON.stringify(calls[0]));
        """
    )

    resp = TestClient(app, base_url="http://localhost").request(
        sent["method"], sent["url"], content=sent.get("body"), headers=sent["headers"]
    )

    assert resp.status_code == 200
    assert resp.json() == {"paths": [f"/picked/{kind}"]}
    assert calls == [kind]


def test_a_server_error_is_not_reported_as_cancel() -> None:
    result = _run_client(
        """
        globalThis.respond = () => new Response("boom", { status: 500 });
        try {
          await realClient.pickPaths("file");
          console.log(JSON.stringify({ threw: false }));
        } catch (e) {
          console.log(JSON.stringify({ threw: true }));
        }
        """
    )
    assert result == {"threw": True}
