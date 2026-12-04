import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "relay"))
sys.path.insert(0, str(ROOT / "client"))

from bridge.app import create_app  # noqa: E402
from bridge.config import Settings  # noqa: E402

BASE = "http://testserver"


class Peer:
    """One agent's view of the relay: a token plus small helpers."""

    def __init__(self, client: TestClient, name: str, token: str):
        self.c, self.name, self.token = client, name, token
        self.h = {"Authorization": f"Bearer {token}"}
        self._n = 0

    def rpc(self, target: str, method: str, params: dict, version: str | None = "1.0"):
        self._n += 1
        headers = dict(self.h)
        if version:
            headers["A2A-Version"] = version
        r = self.c.post(
            f"/agents/{target}/rpc",
            json={"jsonrpc": "2.0", "id": self._n, "method": method, "params": params},
            headers=headers,
        )
        assert r.status_code == 200, r.text
        return r.json()

    def send(self, to: str, text: str = "hi", **message):
        self._n += 1
        msg = {"messageId": f"{self.name}-{self._n}", "role": "ROLE_USER", "parts": [{"text": text}], **message}
        return self.rpc(to, "SendMessage", {"message": msg})

    def get(self, path: str, **kw):
        return self.c.get(path, headers=self.h, **kw)

    def post(self, path: str, json=None, **kw):
        return self.c.post(path, headers=self.h, json=json if json is not None else {}, **kw)

    def upload(self, data: bytes, filename: str = "a.txt", ctype: str = "text/plain"):
        return self.c.post(
            "/v1/files", params={"filename": filename}, content=data, headers={**self.h, "Content-Type": ctype}
        )


@pytest.fixture(autouse=True)
def _no_real_config(tmp_path, monkeypatch):
    """Tests never see the tokens, invites or relay address of the machine they run on."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in [v for v in os.environ if v.startswith("A2A_")]:
        monkeypatch.delenv(var)


@pytest.fixture
def settings(tmp_path):
    return Settings(base_url=BASE, data_dir=tmp_path, sends_per_hour=50)


@pytest.fixture
def app(settings):
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture
def bridge(app):
    return app.state.bridge


@pytest.fixture
def duet(client, bridge):
    return Peer(client, "duet.alpha", bridge.add_agent("duet.alpha", "a duet channel"))


@pytest.fixture
def cc(client, bridge):
    skills = [{"id": "cv.build", "name": "Build CV", "description": "brief in, PDF out"}, {"id": "chat"}]
    return Peer(client, "cc.beta", bridge.add_agent("cc.beta", "a cc session", skills))


@pytest.fixture
def other(client, bridge):
    return Peer(client, "cc.gamma", bridge.add_agent("cc.gamma"))
