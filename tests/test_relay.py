"""Relay behaviour over HTTP: A2A JSON-RPC, the worker API, the inbox, files, security."""

import threading
import time

from bridge.app import create_app
from bridge.config import Settings
from bridge.core import COMPLETED, FAILED, INPUT_REQUIRED, SUBMITTED, WORKING
from fastapi.testclient import TestClient

TOKEN_SHAPE = "a2a_" + "x" * 43


def task_of(res):
    assert "error" not in res, res
    return res["result"]["task"]


# ---------------------------------------------------------------- security


def test_everything_but_healthz_needs_a_token(client):
    assert client.get("/healthz").json() == {"ok": True}
    paths = ("/v1/me", "/v1/agents", "/v1/inbox", "/agents/cc.beta/.well-known/agent-card.json", "/nope", "/docs")
    for path in paths:
        r = client.get(path)
        assert r.status_code == 401, path
        assert r.json() == {"error": "unauthorized"}
    assert client.post("/agents/cc.beta/rpc", json={}).status_code == 401
    assert client.get("/v1/me", headers={"Authorization": f"Bearer {TOKEN_SHAPE}"}).status_code == 401


def test_no_schema_or_docs_even_with_a_token(duet):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert duet.get(path).status_code == 404


def test_lockout_after_repeated_bad_tokens(client, duet, settings):
    for _ in range(settings.auth_fail_limit):
        assert client.get("/v1/me", headers={"Authorization": "Bearer nope"}).status_code == 401
    r = client.get("/v1/me", headers=duet.h)  # even a good token waits out the lockout from that address
    assert r.status_code == 429 and r.json()["error"] == "locked_out"
    assert int(r.headers["retry-after"]) > 0


def test_disabled_and_rotated_tokens_stop_working(client, bridge, duet):
    assert duet.get("/v1/me").status_code == 200
    new = bridge.rotate_agent("duet.alpha")
    assert duet.get("/v1/me").status_code == 401
    assert client.get("/v1/me", headers={"Authorization": f"Bearer {new}"}).status_code == 200
    bridge.set_disabled("duet.alpha", True)
    assert client.get("/v1/me", headers={"Authorization": f"Bearer {new}"}).status_code == 401


def test_tokens_are_stored_hashed(bridge, duet):
    dump = "\n".join(str(tuple(r)) for r in bridge.db.execute("SELECT * FROM agents"))
    assert duet.token not in dump


def test_body_limits(client, duet, cc, settings):
    big = "x" * (settings.max_json_bytes + 10)
    r = duet.c.post("/agents/cc.beta/rpc", content=big, headers={**duet.h, "Content-Type": "application/json"})
    assert r.status_code == 413
    res = duet.send("cc.beta", "y" * (settings.max_inline_bytes + 1))
    assert res["error"]["code"] == -32602 and "upload" in res["error"]["message"]


def test_post_without_a_body_is_fine_but_unsized_json_is_not(duet, cc):
    tid = task_of(duet.send("cc.beta"))["id"]
    assert cc.c.post(f"/v1/tasks/{tid}/claim", headers=cc.h).status_code == 200  # e.g. curl -X POST

    def chunks():
        yield b'{"seq": 1}'

    r = cc.c.post("/v1/inbox/ack", content=chunks(), headers={**cc.h, "Content-Type": "application/json"})
    assert r.status_code == 411


def test_request_rate_limit(tmp_path):
    app = create_app(Settings(base_url="http://testserver", data_dir=tmp_path / "rl", requests_per_minute=5))
    token = app.state.bridge.add_agent("duet.fast")
    with TestClient(app) as c:
        codes = [c.get("/v1/me", headers={"Authorization": f"Bearer {token}"}).status_code for _ in range(7)]
    assert codes == [200] * 5 + [429] * 2


def test_secrets_are_refused(duet, cc):
    res = duet.send("cc.beta", f"use this: {TOKEN_SHAPE}")
    assert "credentials" in res["error"]["message"]
    res = duet.send("cc.beta", "-----BEGIN OPENSSH PRIVATE KEY-----\nabc")
    assert "private key" in res["error"]["message"]


# ------------------------------------------------------------------- cards


def test_agent_card(duet, cc):
    card = duet.get("/agents/cc.beta/.well-known/agent-card.json").json()
    assert card["name"] == "cc.beta"
    assert card["supportedInterfaces"] == [
        {"url": "http://testserver/agents/cc.beta/rpc", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
    ]
    assert [s["id"] for s in card["skills"]] == ["cv.build", "chat"]
    assert card["capabilities"]["streaming"] is False
    assert "bearer" in card["securitySchemes"]
    assert duet.get("/agents/cc.nobody/.well-known/agent-card.json").status_code == 404


def test_directory_and_profile(duet, cc):
    names = [a["name"] for a in duet.get("/v1/agents").json()["agents"]]
    assert names == ["cc.beta", "duet.alpha"]
    r = duet.c.patch("/v1/me", headers=duet.h, json={"description": "job search", "skills": [{"id": "jobs.scan"}]})
    assert r.status_code == 200 and r.json()["skills"][0]["id"] == "jobs.scan"
    assert duet.get("/v1/me").json()["description"] == "job search"


# --------------------------------------------------------------- A2A flow


def test_send_get_and_scoping(duet, cc, other):
    task = task_of(duet.send("cc.beta", "build it", metadata={"skill": "cv.build"}))
    assert task["status"]["state"] == SUBMITTED
    assert task["metadata"]["from"] == "duet.alpha" and task["metadata"]["to"] == "cc.beta"
    assert task["metadata"]["skill"] == "cv.build"
    assert task["history"][0]["parts"] == [{"text": "build it"}]
    assert task["history"][0]["role"] == "ROLE_USER"

    for peer, endpoint in ((duet, "cc.beta"), (duet, "duet.alpha"), (cc, "cc.beta")):
        got = peer.rpc(endpoint, "GetTask", {"id": task["id"]})["result"]
        assert got["id"] == task["id"]
    # a third agent cannot see it, and neither can a party asking the wrong endpoint
    assert other.rpc("cc.beta", "GetTask", {"id": task["id"]})["error"]["code"] == -32001
    assert duet.rpc("cc.gamma", "GetTask", {"id": task["id"]})["error"]["code"] == -32001
    assert other.get(f"/v1/tasks/{task['id']}").status_code == 404
    assert other.post(f"/v1/tasks/{task['id']}/claim").status_code == 404


def test_sender_identity_comes_from_the_token(duet, cc):
    task = task_of(duet.send("cc.beta", "hi", role="ROLE_AGENT", metadata={"from": "cc.gamma"}))
    assert task["metadata"]["from"] == "duet.alpha"
    assert task["history"][0]["role"] == "ROLE_USER"


def test_send_is_idempotent_by_message_id(duet, cc):
    msg = {"messageId": "same-1", "role": "ROLE_USER", "parts": [{"text": "once"}]}
    a = task_of(duet.rpc("cc.beta", "SendMessage", {"message": msg}))
    b = task_of(duet.rpc("cc.beta", "SendMessage", {"message": msg}))
    assert a["id"] == b["id"] and len(b["history"]) == 1
    assert len(cc.get("/v1/inbox").json()["events"]) == 1


def test_bad_sends(duet, cc):
    assert duet.send("duet.alpha")["error"]["code"] == -32602  # to itself
    body = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage"}
    body["params"] = {"message": {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": "x"}]}}
    r = duet.c.post("/agents/cc.nobody/rpc", json=body, headers={**duet.h, "A2A-Version": "1.0"})
    assert r.status_code == 404
    empty = {"message": {"messageId": "m9", "role": "ROLE_USER", "parts": []}}
    assert duet.rpc("cc.beta", "SendMessage", empty)["error"]
    assert duet.rpc("cc.beta", "Nope", {})["error"]["code"] == -32601
    # the 1.0 binding needs its version header
    res = duet.rpc("cc.beta", "GetTask", {"id": "x"}, version=None)
    assert res["error"]["code"] == -32009


def test_full_conversation_with_question(duet, cc):
    task = task_of(duet.send("cc.beta", "CV for ACME"))
    tid = task["id"]
    ev = cc.get("/v1/inbox").json()["events"]
    assert [(e["type"], e["peer"], e["summary"]) for e in ev] == [("task.received", "duet.alpha", "CV for ACME")]

    claimed = cc.post(f"/v1/tasks/{tid}/claim").json()
    assert claimed["status"]["state"] == WORKING and claimed["metadata"]["attempts"] == 1
    assert duet.post(f"/v1/tasks/{tid}/claim").status_code == 403  # the sender cannot work its own task

    q = cc.post(f"/v1/tasks/{tid}/status", {"state": "input-required", "text": "Which project first?"}).json()
    assert q["status"]["state"] == INPUT_REQUIRED
    assert q["status"]["message"]["role"] == "ROLE_AGENT"

    upd = duet.get("/v1/inbox").json()["events"]
    assert [(e["type"], e["state"], e["seen"]) for e in upd] == [("task.updated", INPUT_REQUIRED, False)]
    duet.rpc("cc.beta", "GetTask", {"id": tid})
    assert duet.get("/v1/inbox").json()["events"][0]["seen"] is True

    again = task_of(duet.send("cc.beta", "Robotics", taskId=tid))
    assert again["id"] == tid and again["status"]["state"] == SUBMITTED
    assert [e["type"] for e in cc.get("/v1/inbox").json()["events"]] == ["task.received", "message.received"]

    cc.post(f"/v1/tasks/{tid}/claim")
    done = cc.post(
        f"/v1/tasks/{tid}/status",
        {"state": "completed", "text": "Here", "artifacts": [{"name": "notes", "parts": [{"text": "v1"}]}]},
    ).json()
    assert done["status"]["state"] == COMPLETED
    final = duet.rpc("cc.beta", "GetTask", {"id": tid})["result"]
    texts = [m["parts"][0]["text"] for m in final["history"]]
    assert texts == ["CV for ACME", "Which project first?", "Robotics", "Here"]
    assert final["artifacts"][0]["name"] == "notes"
    last = duet.rpc("cc.beta", "GetTask", {"id": tid, "historyLength": 1})["result"]
    assert last["history"][0]["parts"][0]["text"] == "Here"
    assert "history" not in duet.rpc("cc.beta", "GetTask", {"id": tid, "historyLength": 0})["result"]

    # finished means finished
    assert duet.send("cc.beta", "more", taskId=tid)["error"]["code"] == -32004
    assert cc.post(f"/v1/tasks/{tid}/status", {"state": "failed"}).status_code == 409
    assert duet.rpc("cc.beta", "CancelTask", {"id": tid})["error"]["code"] == -32002


def test_only_the_opener_adds_messages_and_cancels(duet, cc):
    tid = task_of(duet.send("cc.beta"))["id"]
    assert cc.send("duet.alpha", "sneaky", taskId=tid)["error"]["code"] == -32602
    assert cc.rpc("cc.beta", "CancelTask", {"id": tid})["error"]["code"] == -32002
    canceled = duet.rpc("cc.beta", "CancelTask", {"id": tid})["result"]
    assert canceled["status"]["state"] == "TASK_STATE_CANCELED"
    assert cc.get("/v1/inbox").json()["events"][-1]["state"] == "TASK_STATE_CANCELED"
    assert cc.post(f"/v1/tasks/{tid}/claim").status_code == 409


def test_list_tasks(duet, cc, other):
    ids = [task_of(duet.send("cc.beta", f"t{i}", contextId="ctx-1"))["id"] for i in range(3)]
    task_of(duet.send("cc.gamma", "elsewhere"))
    task_of(other.send("cc.beta", "not yours"))

    page = duet.rpc("cc.beta", "ListTasks", {})["result"]
    assert page["totalSize"] == 3 and {t["id"] for t in page["tasks"]} == set(ids)
    assert "history" not in page["tasks"][0]
    assert duet.rpc("duet.alpha", "ListTasks", {})["result"]["totalSize"] == 4  # own endpoint: all of mine
    assert cc.rpc("cc.beta", "ListTasks", {})["result"]["totalSize"] == 4  # 3 from duet + 1 from gamma

    first = duet.rpc("cc.beta", "ListTasks", {"pageSize": 2})["result"]
    rest = duet.rpc("cc.beta", "ListTasks", {"pageSize": 2, "pageToken": first["nextPageToken"]})["result"]
    assert len(first["tasks"]) == 2 and len(rest["tasks"]) == 1 and rest["nextPageToken"] == ""
    assert {t["id"] for t in first["tasks"] + rest["tasks"]} == set(ids)

    cc.post(f"/v1/tasks/{ids[0]}/status", {"state": "completed", "text": "ok"})
    done = duet.rpc("cc.beta", "ListTasks", {"status": "TASK_STATE_COMPLETED", "contextId": "ctx-1"})["result"]
    assert [t["id"] for t in done["tasks"]] == [ids[0]]


# ------------------------------------------------------------------- inbox


def test_inbox_cursor_and_ack(duet, cc):
    for i in range(3):
        duet.send("cc.beta", f"m{i}")
    box = cc.get("/v1/inbox").json()
    assert [e["seq"] for e in box["events"]] == [1, 2, 3] and box["acked"] == 0
    assert cc.post("/v1/inbox/ack", {"seq": 2}).json() == {"acked": 2}
    assert [e["seq"] for e in cc.get("/v1/inbox").json()["events"]] == [3]
    assert cc.post("/v1/inbox/ack", {"seq": 1}).json() == {"acked": 2}  # never moves back
    assert cc.post("/v1/inbox/ack", {"seq": 999}).json() == {"acked": 3}  # nor past what exists
    assert len(cc.get("/v1/inbox", params={"after": 0}).json()["events"]) == 3  # re-read is always possible
    assert duet.get("/v1/inbox").json()["events"] == []  # each agent has its own


def test_inbox_long_poll_wakes_on_a_new_task(duet, cc):
    got = {}

    def poll():
        t0 = time.monotonic()
        got["box"] = cc.get("/v1/inbox", params={"wait": 10}).json()
        got["took"] = time.monotonic() - t0

    th = threading.Thread(target=poll)
    th.start()
    time.sleep(0.4)
    duet.send("cc.beta", "wake up")
    th.join(8)
    assert got["box"]["events"][0]["summary"] == "wake up"
    assert got["took"] < 5


def test_task_long_poll_wakes_on_status(duet, cc):
    task = task_of(duet.send("cc.beta"))
    got = {}

    def poll():
        params = {"wait": 10, "version": task["metadata"]["version"]}
        got["task"] = duet.get(f"/v1/tasks/{task['id']}", params=params).json()

    th = threading.Thread(target=poll)
    th.start()
    time.sleep(0.4)
    cc.post(f"/v1/tasks/{task['id']}/status", {"state": "completed", "text": "done"})
    th.join(8)
    assert got["task"]["status"]["state"] == COMPLETED


# ------------------------------------------------------------------ leases


def test_lease_expiry_requeues_then_fails(bridge, duet, cc, settings):
    tid = task_of(duet.send("cc.beta"))["id"]
    for attempt in range(1, settings.max_attempts + 1):
        assert cc.post(f"/v1/tasks/{tid}/claim", {"leaseSeconds": 30}).json()["metadata"]["attempts"] == attempt
        assert bridge.sweep(time.time() + 10) == 0  # lease still valid
        assert cc.post(f"/v1/tasks/{tid}/heartbeat").status_code == 200
        assert bridge.sweep(time.time() + 4000) == 1
    task = duet.get(f"/v1/tasks/{tid}").json()
    assert task["status"]["state"] == FAILED and "lease expired" in task["status"]["message"]["parts"][0]["text"]
    assert [e["type"] for e in cc.get("/v1/inbox").json()["events"]] == ["task.received"] * settings.max_attempts
    assert duet.get("/v1/inbox").json()["events"][-1]["state"] == FAILED


def test_reclaim_counts_attempts(duet, cc, settings):
    tid = task_of(duet.send("cc.beta"))["id"]
    for _ in range(settings.max_attempts):
        assert cc.post(f"/v1/tasks/{tid}/claim").status_code == 200
    assert cc.post(f"/v1/tasks/{tid}/claim").status_code == 409
    assert duet.get(f"/v1/tasks/{tid}").json()["status"]["state"] == FAILED


def test_unanswered_question_is_canceled(bridge, duet, cc, settings):
    tid = task_of(duet.send("cc.beta"))["id"]
    cc.post(f"/v1/tasks/{tid}/status", {"state": "input-required", "text": "?"})
    assert bridge.sweep(time.time() + 86400) == 0
    assert bridge.sweep(time.time() + (settings.input_required_days + 1) * 86400) == 1
    assert duet.get(f"/v1/tasks/{tid}").json()["status"]["state"] == "TASK_STATE_CANCELED"


# ------------------------------------------------------------------- files


def test_file_roundtrip_and_access(duet, cc, other):
    up = duet.upload(b"%PDF-1.7 hello", "../../etc/brief v1.pdf", "application/pdf").json()
    assert up["filename"] == "brief v1.pdf" and up["size"] == 14 and up["mediaType"] == "application/pdf"
    fid, url = up["id"], up["url"]
    assert url == f"http://testserver/v1/files/{fid}"

    assert duet.get(f"/v1/files/{fid}").content == b"%PDF-1.7 hello"
    assert cc.get(f"/v1/files/{fid}").status_code == 404  # not shared yet
    assert cc.send("duet.alpha", "steal", parts=[{"url": url}])["error"]  # cannot link what you cannot read

    task = task_of(duet.send("cc.beta", parts=[{"text": "see file"}, {"url": url}]))
    part = task["history"][0]["parts"][1]
    assert part == {"url": url, "filename": "brief v1.pdf", "mediaType": "application/pdf"}

    r = cc.get(f"/v1/files/{fid}")
    assert r.content == b"%PDF-1.7 hello"
    assert r.headers["x-content-sha256"] == up["sha256"]
    assert r.headers["content-disposition"].startswith("attachment")
    assert cc.get(f"/v1/files/{fid}", params={"meta": 1}).json()["filename"] == "brief v1.pdf"
    assert other.get(f"/v1/files/{fid}").status_code == 404

    # the worker returns a file as an artifact; the sender can then read it
    out = cc.upload(b"result", "cv.pdf", "application/pdf").json()
    assert duet.get(f"/v1/files/{out['id']}").status_code == 404
    artifact = {"name": "cv.pdf", "parts": [{"url": out["url"]}]}
    cc.post(f"/v1/tasks/{task['id']}/status", {"state": "completed", "text": "done", "artifacts": [artifact]})
    assert duet.get(f"/v1/files/{out['id']}").content == b"result"


def test_file_delete(bridge, duet, cc):
    up = duet.upload(b"token-ish", "secret.txt").json()
    task_of(duet.send("cc.beta", parts=[{"url": up["url"]}]))
    assert cc.c.delete(f"/v1/files/{up['id']}", headers=cc.h).status_code == 403  # readers cannot delete
    assert [f["id"] for f in duet.get("/v1/files").json()["files"]] == [up["id"]]
    assert duet.c.delete(f"/v1/files/{up['id']}", headers=duet.h).json() == {"id": up["id"], "deleted": True}
    assert not bridge.file_path(up["id"]).exists()
    for peer in (duet, cc):
        assert peer.get(f"/v1/files/{up['id']}").status_code == 404
    assert duet.get("/v1/files").json()["files"] == []
    assert duet.c.delete(f"/v1/files/{up['id']}", headers=duet.h).status_code == 404


def test_file_limits(tmp_path):
    cfg = Settings(base_url="http://testserver", data_dir=tmp_path / "f", max_file_bytes=100, daily_upload_bytes=150)
    app = create_app(cfg)
    h = {"Authorization": f"Bearer {app.state.bridge.add_agent('duet.small')}"}
    with TestClient(app) as c:

        def up(n):
            return c.post("/v1/files", params={"filename": "a.bin"}, content=b"x" * n, headers=h).status_code

        assert up(101) == 413
        assert up(0) == 400
        assert up(100) == 200
        assert up(60) == 413  # over what is left of the daily quota
        assert up(50) == 200
        assert up(1) == 429
    assert list((tmp_path / "f" / "tmp").iterdir()) == []


def test_retention(bridge, duet, cc, settings):
    up = duet.upload(b"old").json()
    tid = task_of(duet.send("cc.beta", parts=[{"url": up["url"]}]))["id"]
    assert bridge.gc(time.time() + (settings.retention_days - 1) * 86400) == {"tasks": 0, "files": 0}
    assert bridge.gc(time.time() + (settings.retention_days + 1) * 86400) == {"tasks": 1, "files": 1}
    assert duet.get(f"/v1/tasks/{tid}").status_code == 404
    assert not bridge.file_path(up["id"]).exists()
    assert cc.get("/v1/inbox", params={"after": 0}).json()["events"] == []


def test_send_rate_limit(duet, cc, settings):
    for i in range(settings.sends_per_hour):
        task_of(duet.send("cc.beta", f"n{i}"))
    body = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage"}
    body["params"] = {"message": {"messageId": "over", "role": "ROLE_USER", "parts": [{"text": "x"}]}}
    r = duet.c.post("/agents/cc.beta/rpc", json=body, headers={**duet.h, "A2A-Version": "1.0"})
    assert r.status_code == 429 and "retry-after" in r.headers


def test_self_service_docs(duet):
    src = duet.get("/v1/client/a2a_bridge.py").text
    assert 'DEFAULT_RELAY = "http://testserver"' in src
    compile(src, "a2a_bridge.py", "exec")
    guide = duet.get("/v1/guide").text
    assert "duet.alpha" in guide and "http://testserver" in guide


# ----------------------------------------------------------------- invites


def enroll(client, invite, name, **extra):
    return client.post("/v1/enroll", json={"name": name, **extra}, headers={"Authorization": f"Bearer {invite}"})


def test_invite_enrolls_agents_with_their_own_tokens(client, bridge, cc):
    invite_id, invite = bridge.add_invite("duet")
    r = enroll(client, invite, "duet.research", description="reads papers")
    assert r.status_code == 201
    body = r.json()
    assert body["name"] == "duet.research" and body["rpcUrl"].endswith("/agents/duet.research/rpc")
    token = body["token"]
    me = client.get("/v1/me", headers={"Authorization": f"Bearer {token}"}).json()
    assert me["name"] == "duet.research" and me["description"] == "reads papers"
    assert bridge.agent_origin("duet.research") == f"invite:{invite_id}"

    # the same invite serves the next channel; each gets a different token
    other = enroll(client, invite, "duet.travel").json()["token"]
    assert other != token and other != invite
    inv = bridge.list_invites()[0]
    assert inv["uses"] == 2 and inv["agents"] == ["duet.research", "duet.travel"]

    # a new agent works like any other
    peer = {"Authorization": f"Bearer {token}", "A2A-Version": "1.0"}
    msg = {"message": {"messageId": "e1", "role": "ROLE_USER", "parts": [{"text": "hello"}]}}
    res = client.post("/agents/cc.beta/rpc", json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": msg}, headers=peer)
    assert res.json()["result"]["task"]["metadata"]["from"] == "duet.research"


def test_invite_is_limited_to_its_kind_and_to_free_names(client, bridge, duet, cc):
    _, invite = bridge.add_invite("duet")
    assert enroll(client, invite, "cc.sneaky").status_code == 400  # another kind
    assert enroll(client, invite, "Duet Research").status_code == 400  # not a valid name
    assert enroll(client, invite, "duet.alpha").status_code == 409  # taken: no takeover
    assert duet.get("/v1/me").status_code == 200  # and the owner of the name is untouched
    assert enroll(client, invite, "duet.new", bogus=1).status_code == 400


def test_invite_token_opens_nothing_else(client, bridge, duet, cc):
    _, invite = bridge.add_invite("duet")
    h = {"Authorization": f"Bearer {invite}"}
    assert client.get("/v1/client/a2a_bridge.py", headers=h).status_code == 200  # bootstrap
    for path in ("/v1/me", "/v1/agents", "/v1/inbox", "/v1/guide", "/v1/files", "/agents/duet.alpha/.well-known/agent-card.json"):
        assert client.get(path, headers=h).status_code == 403, path
    assert client.post("/agents/duet.alpha/rpc", json={}, headers=h).status_code == 403
    # an agent token is not an invite
    assert duet.post("/v1/enroll", {"name": "duet.clone"}).status_code == 403
    # and an invite travelling in a message is refused like any credential
    assert "credentials" in duet.send("cc.beta", f"join with {invite}")["error"]["message"]


def test_invite_revocation_expiry_and_caps(client, bridge, tmp_path):
    invite_id, invite = bridge.add_invite("duet")
    assert enroll(client, invite, "duet.one").status_code == 201
    bridge.revoke_invite(invite_id)
    assert enroll(client, invite, "duet.two").status_code == 401
    one = bridge.get_agent("duet.one")
    assert one and not one["disabled"]  # agents it created keep working

    _, single = bridge.add_invite("duet", max_uses=1)
    assert enroll(client, single, "duet.three").status_code == 201
    assert enroll(client, single, "duet.four").status_code == 401

    expired_id, expired = bridge.add_invite("duet", days=1)
    bridge.db.execute("UPDATE invites SET expires_at=? WHERE id=?", (time.time() - 1, expired_id))
    assert enroll(client, expired, "duet.five").status_code == 401

    app = create_app(Settings(base_url="http://testserver", data_dir=tmp_path / "cap", enrolls_per_day=2))
    _, capped = app.state.bridge.add_invite("duet")
    with TestClient(app) as c:
        codes = [enroll(c, capped, f"duet.n{i}").status_code for i in range(3)]
    assert codes == [201, 201, 429]


def test_bad_invites_count_towards_lockout(client, settings):
    for _ in range(settings.auth_fail_limit):
        assert enroll(client, "a2a_inv_" + "x" * 43, "duet.x").status_code == 401
    assert enroll(client, "a2a_inv_" + "x" * 43, "duet.x").status_code == 429


def test_invite_at_the_wrong_door_is_told_how_to_join(client, bridge, settings, duet):
    """A channel that was handed only the invite file guesses at paths: it must learn the way in."""
    invite_id, invite = bridge.add_invite("duet")
    h = {"Authorization": f"Bearer {invite}"}
    for method, path in (("GET", "/v1/join"), ("POST", "/v1/redeem"), ("GET", "/v1/enroll"), ("GET", "/v1/agents")):
        r = client.request(method, path, headers=h)
        assert r.status_code == 403 and r.json()["error"] == "invite_only", (method, path)
        hint = r.json()["message"]
        assert "/v1/enroll" in hint and "/v1/client/a2a_bridge.py" in hint and "duet.<your-name>" in hint
        assert invite not in hint
    # guessing with a real invite does not lock its holder out
    for _ in range(settings.auth_fail_limit + 2):
        client.get("/v1/join", headers=h)
    assert enroll(client, invite, "duet.patient").status_code == 201
    # anything that is not a live invite still gets the bare 401, with no hint to learn from
    for bad in ("a2a_inv_" + "x" * 43, "a2a_" + "x" * 43, ""):
        r = client.get("/v1/join", headers={"Authorization": f"Bearer {bad}"})
        assert r.status_code == 401 and r.json() == {"error": "unauthorized"}
    bridge.revoke_invite(invite_id)
    assert client.get("/v1/join", headers=h).json() == {"error": "unauthorized"}
