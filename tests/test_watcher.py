"""The watcher: Claude Code sessions joining by themselves, and a headless (fake) claude answering."""

import json
import os
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

import a2a_bridge
from bridge.config import Settings
from bridge.core import Bridge as Store
from test_interop import live  # noqa: F401  (fixture: a real uvicorn)

ROOT = Path(__file__).resolve().parents[1]
WATCHER = ROOT / "watcher" / "a2a_watcher.py"
SESSION = "11111111-2222-3333-4444-555555555555"

FAKE_CLAUDE = """\
#!/usr/bin/env python3
# Stands in for `claude -p`: records how it was called and answers with a fixed line.
import json, os, sys
prompt = sys.stdin.read()
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"args": args, "cwd": os.getcwd(), "agent": os.environ.get("A2A_AGENT"),
                        "task": os.environ.get("A2A_TASK_ID"), "prompt": prompt}) + "\\n")
sid = args[args.index("--session-id") + 1] if "--session-id" in args else "forked-0000"
print(json.dumps({"result": "pong from " + os.environ["A2A_AGENT"], "session_id": sid, "is_error": False}))
"""


@pytest.fixture
def box(live, tmp_path, monkeypatch):  # noqa: F811
    """A machine with a watcher config, a cc invite and a Claude Code home holding one session."""
    base, tokens = live
    store = Store(Settings(base_url=base, data_dir=tmp_path / "data"))
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "cc.invite").write_text(store.add_invite("cc")[1] + "\n")
    project = tmp_path / "My Project"
    project.mkdir()
    claude_home = tmp_path / "claude-home"
    transcript = claude_home / "projects" / "-tmp-my-project" / f"{SESSION}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps({"type": "custom-title", "customTitle": "old title", "sessionId": SESSION}) + "\n"
        + json.dumps({"type": "user", "cwd": str(project), "message": {"content": 'mentions "custom-title" only'}}) + "\n"
        + json.dumps({"type": "custom-title", "customTitle": "CV Builder (v2)", "sessionId": SESSION}) + "\n"
    )
    fake = tmp_path / "claude"
    fake.write_text(FAKE_CLAUDE)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    (cfg / "watcher.json").write_text(json.dumps({
        "relay": base, "state_dir": str(tmp_path / "state"), "claude": str(fake), "rescan_sec": 0.3,
    }))
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith(("A2A_", "CLAUDE"))},
        "CLAUDE_CONFIG_DIR": str(claude_home),
        "CLAUDE_CODE_SESSION_ID": SESSION,
        "FAKE_LOG": str(tmp_path / "fake.log"),
    }

    def watcher(*args, cwd=tmp_path, **extra):
        return subprocess.run(
            [sys.executable, str(WATCHER), "--config", str(cfg / "watcher.json"), *args],
            capture_output=True, text=True, cwd=cwd, env={**env, **extra}, timeout=60,
        )

    ns = type("Box", (), {})()
    ns.base, ns.tokens, ns.store, ns.cfg, ns.project, ns.env, ns.run, ns.tmp = base, tokens, store, cfg, project, env, watcher, tmp_path
    yield ns
    store.close()


def test_a_session_joins_under_its_own_name(box):
    r = box.run("--join", "--description", "builds CVs")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["name"] == "cc.cv-builder-v2" and out["new"] is True  # the latest session title, as a name
    assert out["workdir"] == str(box.project) and out["session"] == SESSION
    assert out["cli"].endswith("a2a_bridge.py --as cc.cv-builder-v2")
    token_file = box.cfg / "cc.cv-builder-v2.token"
    assert oct(token_file.stat().st_mode)[-3:] == "600"
    assert (box.cfg / "cc.invite").is_file()  # kept for the next session
    reg = json.loads((box.cfg / "agents.d" / "cc.cv-builder-v2.json").read_text())
    assert reg["workdir"] == str(box.project) and reg["seed_session"] == SESSION

    me = a2a_bridge.Bridge(relay=box.base, agent="cc.cv-builder-v2", token_file=str(token_file))
    assert me.me()["description"] == "builds CVs"
    assert box.store.agent_origin("cc.cv-builder-v2").startswith("invite:cc-")
    assert box.run("--whoami").stdout.strip() == "cc.cv-builder-v2"

    # joining again keeps the identity (same token) and only refreshes the registration
    token = token_file.read_text()
    again = json.loads(box.run("--join").stdout)
    assert again["name"] == "cc.cv-builder-v2" and again["new"] is False and token_file.read_text() == token


def test_join_names_and_refusals(box):
    # no session known: the name comes from the folder the command runs in
    plain = {"CLAUDE_CODE_SESSION_ID": ""}
    folder = box.tmp / "Data_Pipeline"
    folder.mkdir()
    out = json.loads(box.run("--join", cwd=folder, **plain).stdout)
    assert out["name"] == "cc.data-pipeline" and out["session"] is None and out["workdir"] == str(folder)
    assert box.run("--whoami", cwd=folder, **plain).stdout.strip() == "cc.data-pipeline"
    # a name of one's own choice, with or without the prefix
    assert json.loads(box.run("--join", "reviewer", cwd=folder, **plain).stdout)["name"] == "cc.reviewer"
    assert box.run("--join", "duet.fake", cwd=folder, **plain).returncode == 1  # only cc.* this way
    assert box.run("--join", "Bad Name", cwd=folder, **plain).returncode == 1
    # a name that lives on another machine cannot be taken over
    r = box.run("--join", "cc.beta", cwd=folder, **plain)
    assert r.returncode == 1 and "already taken" in r.stderr and not (box.cfg / "cc.beta.token").exists()
    # a headless bridge run is already somebody
    r = box.run("--join", cwd=folder, A2A_TASK_ID="t1", A2A_AGENT="cc.reviewer")
    assert r.returncode == 1 and "already are cc.reviewer" in r.stderr
    # a name whose token the relay dropped is enrolled again
    box.store.remove_agent("cc.reviewer")
    out = json.loads(box.run("--join", "cc.reviewer", cwd=folder, **plain).stdout)
    assert out["new"] is True
    assert a2a_bridge.Bridge(relay=box.base, agent="cc.reviewer", token_file=str(box.cfg / "cc.reviewer.token")).me()
    # leaving stops the answering, nothing else
    assert box.run("--leave", "cc.reviewer").returncode == 0
    assert not (box.cfg / "agents.d" / "cc.reviewer.json").exists() and (box.cfg / "cc.reviewer.token").exists()
    assert box.run("--leave", "cc.reviewer").returncode == 1


def test_joined_session_is_picked_up_and_answers(box):
    """The watcher is already running; a session joins; another agent writes to it and is answered."""
    daemon = subprocess.Popen(
        [sys.executable, str(WATCHER), "--config", str(box.cfg / "watcher.json")],
        env=box.env, cwd=box.tmp, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    try:
        time.sleep(0.8)  # running with nobody to watch yet
        assert daemon.poll() is None
        assert box.run("--join").returncode == 0
        duet = a2a_bridge.Bridge(relay=box.base, agent="duet.alpha", token=box.tokens["duet.alpha"])
        task = duet.wait(duet.send("cc.cv-builder-v2", "ping")["id"], 30)
        assert a2a_bridge.state_of(task) == "completed"
        assert task["status"]["message"]["parts"][0]["text"] == "pong from cc.cv-builder-v2"

        call = json.loads((box.tmp / "fake.log").read_text().splitlines()[0])
        args = call["args"]
        assert call["cwd"] == str(box.project) and call["agent"] == "cc.cv-builder-v2"
        assert args[args.index("--resume") + 1] == SESSION and "--fork-session" in args  # a copy of the session
        assert "<message from=\"duet.alpha\">\nping" in call["prompt"]
        assert "headless copy" in args[args.index("--append-system-prompt") + 1]

        # the next message continues the copy; joining again makes a new copy
        duet.wait(duet.send("cc.cv-builder-v2", "ping 2")["id"], 30)
        assert box.run("--join").returncode == 0
        time.sleep(1.5)
        duet.wait(duet.send("cc.cv-builder-v2", "ping 3")["id"], 30)
        calls = [json.loads(line)["args"] for line in (box.tmp / "fake.log").read_text().splitlines()]
        assert calls[1][calls[1].index("--resume") + 1] == "forked-0000" and "--fork-session" not in calls[1]
        assert calls[2][calls[2].index("--resume") + 1] == SESSION and "--fork-session" in calls[2]

        # an answer to a task the session itself opened is left to the session
        me = a2a_bridge.Bridge(relay=box.base, agent="cc.cv-builder-v2", token_file=str(box.cfg / "cc.cv-builder-v2.token"))
        asked = me.send("cc.beta", "a question of my own")
        beta = a2a_bridge.Bridge(relay=box.base, agent="cc.beta", token=box.tokens["cc.beta"])
        beta.claim(asked["id"])
        beta.respond(asked["id"], "an answer")
        time.sleep(1.5)
        assert len((box.tmp / "fake.log").read_text().splitlines()) == 3

        # leaving: the watcher stops answering for it
        assert box.run("--leave", "cc.cv-builder-v2").returncode == 0
        deadline = time.time() + 15
        log = ""
        while time.time() < deadline and "left, no longer watching" not in log:
            log += daemon.stderr.readline()
        assert "left, no longer watching" in log
    finally:
        daemon.terminate()
        daemon.wait(10)
