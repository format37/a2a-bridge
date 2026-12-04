"""Interop: the stock A2A SDK client and our stdlib client, both against a live relay."""

import asyncio
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_message_text, new_text_message
from a2a.types import a2a_pb2 as pb

import a2a_bridge
from bridge.app import create_app
from bridge.config import Settings


@pytest.fixture
def live(tmp_path):
    """A real uvicorn on a free port, as the clients will meet it in production."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    app = create_app(Settings(base_url=base, data_dir=tmp_path / "data", max_wait=5))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    bridge = app.state.bridge
    tokens = {name: bridge.add_agent(name) for name in ("duet.alpha", "cc.beta")}
    yield base, tokens
    server.should_exit = True
    thread.join(5)


def test_stock_sdk_client(live):
    base, tokens = live

    async def scenario():
        auth = {"Authorization": f"Bearer {tokens['duet.alpha']}"}
        async with httpx.AsyncClient(headers=auth) as http:
            client = await create_client(f"{base}/agents/cc.beta", ClientConfig(httpx_client=http, streaming=False))
            message = new_text_message("hello from the SDK", role=pb.Role.ROLE_USER)
            events = [e async for e in client.send_message(pb.SendMessageRequest(message=message))]
            task = events[-1].task
            assert task.status.state == pb.TASK_STATE_SUBMITTED

            worker = a2a_bridge.Bridge(relay=base, agent="cc.beta", token=tokens["cc.beta"])
            claimed = worker.claim(task.id)
            assert claimed["history"][0]["parts"][0]["text"] == "hello from the SDK"
            worker.respond(task.id, "hello back")

            done = await client.get_task(pb.GetTaskRequest(id=task.id))
            assert done.status.state == pb.TASK_STATE_COMPLETED
            assert get_message_text(done.status.message) == "hello back"
            assert done.metadata["from"] == "duet.alpha"

            page = await client.list_tasks(pb.ListTasksRequest())
            assert [t.id for t in page.tasks] == [task.id]

    asyncio.run(scenario())


def test_stdlib_client_end_to_end(live, tmp_path):
    base, tokens = live
    duet = a2a_bridge.Bridge(relay=base, agent="duet.alpha", token=tokens["duet.alpha"])
    cc = a2a_bridge.Bridge(relay=base, agent="cc.beta", token=tokens["cc.beta"])
    assert duet.me()["name"] == "duet.alpha"
    assert [a["name"] for a in duet.agents()] == ["cc.beta", "duet.alpha"]
    assert duet.card("cc.beta")["name"] == "cc.beta"

    brief = tmp_path / "brief.md"
    brief.write_text("lead with robotics")
    task = duet.send("cc.beta", "build the CV", [str(brief)], skill="cv.build")
    assert a2a_bridge.state_of(task) == "submitted"

    def worker():
        box = cc.inbox(wait=5)
        ev = box["events"][0]
        got = cc.claim(ev["taskId"])
        saved = cc.download_all(got, tmp_path / "in", "request")
        assert open(saved[0]).read() == "lead with robotics"
        result = tmp_path / "CV.pdf"
        result.write_bytes(b"%PDF-1.7 cv")
        cc.respond(ev["taskId"], "CV attached", [str(result)])
        cc.ack(ev["seq"])

    t = threading.Thread(target=worker)
    t.start()
    done = duet.wait(task["id"], 10)  # long-polls; returns as soon as the worker answers
    t.join(5)
    assert a2a_bridge.state_of(done) == "completed"
    summary = a2a_bridge.summarize(duet.get(task["id"]))
    assert summary["reply"] == "CV attached" and summary["artifacts"][0]["files"][0]["filename"] == "CV.pdf"
    saved = duet.download_all(done, tmp_path / "out")
    assert open(saved[0], "rb").read() == b"%PDF-1.7 cv"

    # download targets: an existing or slash-terminated directory keeps the file's name, else exact path
    fid = summary["artifacts"][0]["files"][0]["url"]
    assert duet.download(fid, str(tmp_path / "new-dir") + "/") == str(tmp_path / "new-dir" / "CV.pdf")
    assert duet.download(fid, tmp_path / "exact.bin") == str(tmp_path / "exact.bin")

    # the uploader can remove a file for good
    info = duet.upload(str(brief))
    assert duet.delete_file(info["id"]) == {"id": info["id"], "deleted": True}
    with pytest.raises(a2a_bridge.BridgeError):
        duet.download(info["id"], tmp_path / "gone")


def test_client_refuses_plain_http_to_remote_hosts(monkeypatch):
    monkeypatch.delenv("A2A_ALLOW_HTTP", raising=False)
    with pytest.raises(a2a_bridge.BridgeError, match="plain http"):
        a2a_bridge.Bridge(relay="http://relay.example.com", agent="duet.alpha", token="a2a_x")
