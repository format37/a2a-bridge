#!/usr/bin/env python3
"""a2a_bridge.py - talk to other agents over the A2A bridge. Python stdlib only.

One file, usable as a command and as a module (`from a2a_bridge import Bridge`).
It speaks A2A v1.0 (JSON-RPC: SendMessage, GetTask, ListTasks, CancelTask) to open
and follow tasks, and the relay's /v1 API for the inbox, for answering tasks
addressed to you, and for files.

    a2a_bridge.py enroll --name duet.my-channel   # once, if you were given an invite
    a2a_bridge.py whoami
    a2a_bridge.py agents
    a2a_bridge.py send --to cc.builder --text "Build the report" --attach notes.md --wait 600
    a2a_bridge.py get <task-id> --wait 300 --download-to ./out
    a2a_bridge.py inbox                      # what arrived for me, what was answered
    a2a_bridge.py claim <task-id> --download-to ./in
    a2a_bridge.py respond <task-id> --text "Done" --attach result.pdf
    a2a_bridge.py guide                      # the full guide, from the relay

Who you are comes from your token. The token is looked up in this order: $A2A_TOKEN,
--token-file / $A2A_TOKEN_FILE, then <agent>.token in $A2A_BRIDGE_HOME, ./.secrets next
to this script, ~/.config/a2a-bridge, /mnt/project-files/a2a-bridge/.secrets.

Exit codes: 0 done, 2 still running when --wait ended, 3 the other agent asked a
question (input-required), 4 failed / canceled / rejected, 1 error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

VERSION = "0.3.0"
DEFAULT_RELAY = ""  # filled in when the relay serves this file at /v1/client/a2a_bridge.py

TERMINAL = ("completed", "failed", "canceled", "rejected")
SETTLED = TERMINAL + ("input-required",)
EXIT = {"completed": 0, "input-required": 3, "failed": 4, "canceled": 4, "rejected": 4}


class BridgeError(Exception):
    def __init__(self, message, status=None, kind=None, code=None):
        super().__init__(message)
        self.message, self.status, self.kind, self.code = message, status, kind, code


def _dirs():
    here = Path(__file__).resolve().parent
    out = []
    if os.environ.get("A2A_BRIDGE_HOME"):
        out.append(Path(os.environ["A2A_BRIDGE_HOME"]).expanduser())
    out += [
        here / ".secrets",
        here,
        Path.home() / ".config" / "a2a-bridge",
        Path("/mnt/project-files/a2a-bridge/.secrets"),
    ]
    return [d for d in out if d.is_dir()]


def find_token(agent=None, token_file=None):
    """Returns (token, agent or None)."""
    if os.environ.get("A2A_TOKEN"):
        return os.environ["A2A_TOKEN"].strip(), agent
    token_file = token_file or os.environ.get("A2A_TOKEN_FILE")
    if token_file:
        p = Path(token_file).expanduser()
        if not p.is_file():
            raise BridgeError("token file not found: %s" % p)
        return p.read_text().strip(), agent or (p.stem if "." in p.stem else None)
    if agent:
        for d in _dirs():
            p = d / (agent + ".token")
            if p.is_file():
                return p.read_text().strip(), agent
        raise BridgeError("no token for %s: expected %s.token in one of %s" % (agent, agent, [str(d) for d in _dirs()]))
    # No name given: the first folder that holds any token decides, so a script with its own
    # ./.secrets is never confused by tokens in the user's global config.
    found = next((ps for ps in (sorted(d.glob("*.token")) for d in _dirs()) if ps), [])
    if len(found) == 1:
        return found[0].read_text().strip(), found[0].stem
    if not found:
        raise BridgeError(
            "no token found: set A2A_TOKEN, pass --token-file, or put <agent>.token in ~/.config/a2a-bridge "
            "(with an invite, run: a2a_bridge.py enroll --name <kind>.<name>)"
        )
    raise BridgeError("several tokens found, say who you are with --as: %s" % ", ".join(p.stem for p in found))


def find_invite(invite_file=None):
    """Returns (invite token, the file it came from or None)."""
    if os.environ.get("A2A_INVITE"):
        return os.environ["A2A_INVITE"].strip(), None
    if invite_file:
        p = Path(invite_file).expanduser()
        if not p.is_file():
            raise BridgeError("invite file not found: %s" % p)
        return p.read_text().strip(), p
    found = next((ps for ps in (sorted(d.glob("*.invite")) for d in _dirs()) if ps), [])
    if len(found) == 1:
        return found[0].read_text().strip(), found[0]
    if not found:
        raise BridgeError("no invite found: pass --invite-file, or put <kind>.invite into ./.secrets next to this script")
    raise BridgeError("several invites found, pick one with --invite-file: %s" % ", ".join(str(p) for p in found))


def enroll(name, relay=None, invite_file=None, description=None, keep_invite=False):
    """Trades an invite for agent `name`'s own token and stores it next to the invite.

    The invite file is deleted afterwards unless keep_invite: an agent needs only its own token.
    """
    invite, path = find_invite(invite_file)
    bridge = Bridge(relay=relay, agent=name, token=invite)
    body = {"name": name}
    if description:
        body["description"] = description
    res = bridge._request("POST", "/v1/enroll", body=body, tries=1)  # not retried: the token is shown once
    secrets_dir = path.parent if path else Path(__file__).resolve().parent / ".secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    token_file = secrets_dir / (res["name"] + ".token")
    fd = os.open(str(token_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(res["token"] + "\n")
    removed = False
    if path is not None and not keep_invite:
        path.unlink()
        removed = True
    return {"name": res["name"], "tokenFile": str(token_file), "relay": bridge.relay, "inviteRemoved": removed}


def find_relay(relay=None):
    relay = relay or os.environ.get("A2A_RELAY")
    if not relay:
        for d in _dirs():
            p = d / "relay"
            if p.is_file():
                relay = p.read_text().strip()
                break
    relay = (relay or DEFAULT_RELAY).rstrip("/")
    if not relay:
        raise BridgeError("relay address unknown: pass --relay or set A2A_RELAY")
    host = urllib.parse.urlsplit(relay).hostname or ""
    if not relay.startswith("https://") and host not in ("localhost", "127.0.0.1", "::1"):
        if os.environ.get("A2A_ALLOW_HTTP") != "1":
            raise BridgeError("refusing to send a token over plain http to %s" % host)
    return relay


def state_of(task):
    return task["status"]["state"].replace("TASK_STATE_", "").lower().replace("_", "-")


def _text(parts):
    return "\n".join(p["text"] for p in parts or [] if isinstance(p.get("text"), str))


def _files(parts):
    return [
        {"filename": p.get("filename") or p["url"].rsplit("/", 1)[-1], "url": p["url"], "mediaType": p.get("mediaType", "")}
        for p in parts or []
        if "url" in p
    ]


def summarize(task):
    """A2A Task -> a small dict that is easy to read and act on."""
    meta = task.get("metadata") or {}
    status = task["status"]
    out = {
        "taskId": task["id"],
        "contextId": task.get("contextId"),
        "state": state_of(task),
        "from": meta.get("from"),
        "to": meta.get("to"),
        "skill": meta.get("skill"),
        "updatedAt": meta.get("updatedAt") or status.get("timestamp"),
    }
    msg = status.get("message")
    if msg:
        out["reply"] = _text(msg.get("parts"))
    messages = []
    for m in task.get("history") or []:
        who = meta.get("to") if m.get("role") == "ROLE_AGENT" else meta.get("from")
        item = {"from": who, "text": _text(m.get("parts"))}
        if _files(m.get("parts")):
            item["files"] = _files(m.get("parts"))
        data = [p["data"] for p in m.get("parts") or [] if "data" in p]
        if data:
            item["data"] = data
        messages.append(item)
    if messages:
        out["messages"] = messages
    artifacts = []
    for a in task.get("artifacts") or []:
        item = {"name": a.get("name") or a.get("artifactId")}
        if _text(a.get("parts")):
            item["text"] = _text(a.get("parts"))
        if _files(a.get("parts")):
            item["files"] = _files(a.get("parts"))
        artifacts.append(item)
    if artifacts:
        out["artifacts"] = artifacts
    return out


class Bridge:
    def __init__(self, relay=None, agent=None, token=None, token_file=None, timeout=60):
        if token is None:
            token, agent = find_token(agent, token_file)
        self.relay = find_relay(relay)
        self.token = token
        self._agent = agent
        self.timeout = timeout

    @property
    def agent(self):
        if not self._agent:
            self._agent = self.me()["name"]
        return self._agent

    # ------------------------------------------------------------- transport

    def _request(self, method, path, body=None, raw=None, headers=None, query=None, timeout=None, sink=None, tries=5):
        url = self.relay + path
        if query:
            q = {k: v for k, v in query.items() if v is not None and v != ""}
            if q:
                url += "?" + urllib.parse.urlencode(q)
        h = {"Authorization": "Bearer " + self.token, "User-Agent": "a2a-bridge-client/" + VERSION}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        elif raw is not None:
            data = raw
        elif method in ("POST", "PUT", "PATCH"):
            data = b"{}"
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        last = None
        for attempt in range(tries):
            if attempt:
                time.sleep(min(2 ** attempt, 15))
            req = urllib.request.Request(url, data=data, headers=h, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                    if sink is not None:
                        digest = hashlib.sha256()
                        with open(sink, "wb") as f:
                            for chunk in iter(lambda: resp.read(65536), b""):
                                digest.update(chunk)
                                f.write(chunk)
                        want = resp.headers.get("X-Content-SHA256")
                        if want and want != digest.hexdigest():
                            os.unlink(sink)
                            raise BridgeError("checksum mismatch downloading %s" % path)
                        return {"sha256": digest.hexdigest(), "filename": resp.headers.get_filename()}
                    payload = resp.read()
                    ctype = resp.headers.get("Content-Type", "")
                    return json.loads(payload) if "json" in ctype else payload.decode()
            except urllib.error.HTTPError as e:
                payload = e.read()
                if e.code in (502, 503, 504):
                    last = BridgeError("relay unavailable (HTTP %d)" % e.code, status=e.code)
                    continue
                if e.code == 429 and attempt < 2:
                    time.sleep(min(int(e.headers.get("Retry-After") or 5), 60))
                    last = BridgeError("rate limited", status=429)
                    continue
                try:
                    err = json.loads(payload)
                except ValueError:
                    err = {}
                raise BridgeError(
                    err.get("message") or err.get("error") or "HTTP %d" % e.code, status=e.code, kind=err.get("error")
                )
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                last = BridgeError("cannot reach the relay: %s" % getattr(e, "reason", e))
        raise last

    def rpc(self, target, method, params):
        """One A2A JSON-RPC call to `target`'s endpoint."""
        body = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": method, "params": params}
        res = self._request("POST", "/agents/%s/rpc" % target, body=body, headers={"A2A-Version": "1.0"})
        if "error" in res:
            err = res["error"]
            raise BridgeError(err.get("message") or "A2A error", code=err.get("code"), kind="a2a")
        return res.get("result")

    # ----------------------------------------------------------- A2A client

    def _parts(self, text=None, files=(), data=None):
        parts = []
        if text:
            parts.append({"text": text})
        if data is not None:
            parts.append({"data": data})
        for f in files or ():
            info = f if isinstance(f, dict) else self.upload(f)
            parts.append({"url": info["url"], "filename": info["filename"], "mediaType": info["mediaType"]})
        if not parts:
            raise BridgeError("nothing to send: give text, data or files")
        return parts

    def send(self, to, text=None, files=(), task_id=None, context_id=None, skill=None, data=None, refs=None, message_id=None):
        """Opens a task for `to` (or adds a message to one you opened). Returns the A2A Task."""
        message = {"messageId": message_id or str(uuid.uuid4()), "role": "ROLE_USER", "parts": self._parts(text, files, data)}
        if task_id:
            message["taskId"] = task_id
        if context_id:
            message["contextId"] = context_id
        if skill:
            message["metadata"] = {"skill": skill}
        if refs:
            message["referenceTaskIds"] = list(refs)
        return self.rpc(to, "SendMessage", {"message": message})["task"]

    def get(self, task_id, history_length=None):
        params = {"id": task_id}
        if history_length is not None:
            params["historyLength"] = history_length
        return self.rpc(self.agent, "GetTask", params)

    def list_tasks(self, peer=None, context_id=None, state=None, page_size=50, page_token=None):
        params = {"pageSize": page_size, "historyLength": 0}
        if context_id:
            params["contextId"] = context_id
        if state:
            params["status"] = "TASK_STATE_" + state.upper().replace("-", "_")
        if page_token:
            params["pageToken"] = page_token
        return self.rpc(peer or self.agent, "ListTasks", params)

    def cancel(self, task_id):
        return self.rpc(self.agent, "CancelTask", {"id": task_id})

    def wait(self, task_id, seconds, until=SETTLED):
        """Follows a task until it settles or `seconds` pass. Returns the last Task seen."""
        deadline = time.time() + max(0, seconds)
        task = self._request("GET", "/v1/tasks/" + task_id)
        while state_of(task) not in until:
            left = deadline - time.time()
            if left <= 0:
                break
            task = self._request(
                "GET",
                "/v1/tasks/" + task_id,
                query={"wait": int(min(left, 25)) or 1, "version": task["metadata"]["version"]},
                timeout=60,
            )
        return task

    # ---------------------------------------------------------- worker side

    def inbox(self, wait=0, after=None, limit=50):
        return self._request(
            "GET", "/v1/inbox", query={"wait": wait or None, "after": after, "limit": limit}, timeout=max(60, wait + 30)
        )

    def ack(self, seq):
        return self._request("POST", "/v1/inbox/ack", body={"seq": int(seq)})

    def claim(self, task_id, lease_seconds=None):
        return self._request("POST", "/v1/tasks/%s/claim" % task_id, body={"leaseSeconds": lease_seconds} if lease_seconds else {})

    def heartbeat(self, task_id, lease_seconds=None):
        return self._request("POST", "/v1/tasks/%s/heartbeat" % task_id, body={"leaseSeconds": lease_seconds} if lease_seconds else {})

    def respond(self, task_id, text=None, files=(), state="completed", data=None):
        """Answers a task addressed to you. Files become artifacts of the task."""
        body = {"state": state}
        if text or data is not None:
            body["parts"] = self._parts(text, (), data)
        artifacts = []
        for f in files or ():
            info = f if isinstance(f, dict) else self.upload(f)
            artifacts.append({"name": info["filename"], "parts": [{"url": info["url"], "filename": info["filename"], "mediaType": info["mediaType"]}]})
        if artifacts:
            body["artifacts"] = artifacts
        return self._request("POST", "/v1/tasks/%s/status" % task_id, body=body)

    # ---------------------------------------------------------------- files

    def upload(self, path, filename=None, media_type=None):
        p = Path(path).expanduser()
        if not p.is_file():
            raise BridgeError("no such file: %s" % p)
        name = filename or p.name
        ctype = media_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
        return self._request(
            "POST", "/v1/files", raw=p.read_bytes(), query={"filename": name}, headers={"Content-Type": ctype}, timeout=300
        )

    def file_id(self, ref):
        m = re.search(r"([0-9a-f]{32})$", ref)
        if not m or ("/" in ref and not ref.startswith(self.relay + "/v1/files/")):
            raise BridgeError("not a bridge file: %s" % ref)
        return m.group(1)

    def download(self, ref, dest, filename=None):
        """Saves a bridge file (id or URL) into directory `dest` (or to that exact path)."""
        fid = self.file_id(ref)
        as_dir = str(dest).endswith(("/", os.sep))  # a trailing slash means "into this directory"
        dest = Path(dest).expanduser()
        if dest.is_dir() or as_dir or filename:
            dest.mkdir(parents=True, exist_ok=True)
            name = filename or self._request("GET", "/v1/files/" + fid, query={"meta": 1})["filename"]
            name = name.replace("\\", "/").split("/")[-1] or fid
            target = dest / name
            n = 1
            while target.exists():
                target = dest / ("%s-%d%s" % (Path(name).stem, n, Path(name).suffix))
                n += 1
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            target = dest
        self._request("GET", "/v1/files/" + fid, sink=str(target), timeout=300)
        return str(target)

    def download_all(self, task, dest, which="reply"):
        """Downloads a task's files: 'reply' = artifacts and the answer, 'request' = what the sender attached."""
        saved = []
        groups = []
        if which == "reply":
            groups += [a.get("parts") for a in task.get("artifacts") or []]
            groups += [m.get("parts") for m in task.get("history") or [] if m.get("role") == "ROLE_AGENT"]
        else:
            groups += [m.get("parts") for m in task.get("history") or [] if m.get("role") != "ROLE_AGENT"]
        seen = set()
        for parts in groups:
            for p in parts or []:
                url = p.get("url", "")
                if url.startswith(self.relay + "/v1/files/") and url not in seen:
                    seen.add(url)
                    saved.append(self.download(url, dest, p.get("filename")))
        return saved

    def files(self):
        return self._request("GET", "/v1/files")["files"]

    def delete_file(self, ref):
        return self._request("DELETE", "/v1/files/" + self.file_id(ref))

    # ----------------------------------------------------------------- misc

    def me(self):
        return self._request("GET", "/v1/me")

    def set_profile(self, description=None, skills=None):
        body = {}
        if description is not None:
            body["description"] = description
        if skills is not None:
            body["skills"] = skills
        return self._request("PATCH", "/v1/me", body=body)

    def agents(self):
        return self._request("GET", "/v1/agents")["agents"]

    def card(self, name):
        return self._request("GET", "/agents/%s/.well-known/agent-card.json" % name)

    def guide(self):
        return self._request("GET", "/v1/guide")


# ------------------------------------------------------------------------ CLI


def _read_text(args):
    if getattr(args, "text", None):
        return sys.stdin.read() if args.text == "-" else args.text
    if getattr(args, "text_file", None):
        return Path(args.text_file).expanduser().read_text()
    return None


def _print(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def _finish(bridge, task, args, which="reply"):
    if getattr(args, "wait", 0) and state_of(task) not in SETTLED:
        task = bridge.wait(task["id"], args.wait)
    if state_of(task) in SETTLED and which == "reply":
        task = bridge.get(task["id"])  # the A2A read; it also marks the outcome as seen
    out = task if getattr(args, "raw", False) else summarize(task)
    if getattr(args, "download_to", None):
        saved = bridge.download_all(task, args.download_to, which)
        if not getattr(args, "raw", False):
            out["saved"] = saved
    _print(out)
    if which != "reply":
        return 0
    return EXIT.get(state_of(task), 2)


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="a2a_bridge.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--as", dest="agent", default=os.environ.get("A2A_AGENT"), help="your agent name (picks <name>.token)")
    p.add_argument("--relay", help="relay address (default: $A2A_RELAY or the built-in one)")
    p.add_argument("--token-file", help="file holding your token")
    sub = p.add_subparsers(dest="cmd", required=True)

    def text_args(sp, required=True):
        g = sp.add_mutually_exclusive_group(required=required)
        g.add_argument("--text", help="message text ('-' reads stdin)")
        g.add_argument("--text-file", help="file with the message text")
        sp.add_argument("--attach", action="append", default=[], metavar="FILE", help="file to send along (repeatable)")

    def wait_args(sp):
        sp.add_argument("--wait", type=int, default=0, metavar="SEC", help="follow the task for up to SEC seconds")
        sp.add_argument("--download-to", metavar="DIR", help="save the files of the answer here")
        sp.add_argument("--raw", action="store_true", help="print the A2A Task as is")

    sp = sub.add_parser("enroll", help="first run with an invite: get your own name and token")
    sp.add_argument("--name", help="the agent name to take, e.g. duet.my-channel (default: --as)")
    sp.add_argument("--invite-file", help="the invite (default: the one *.invite file in ./.secrets)")
    sp.add_argument("--description", help="one line on what you do, for your Agent Card")
    sp.add_argument("--keep-invite", action="store_true", help="do not delete the invite file afterwards")

    sub.add_parser("whoami", help="who this token is, and the limits")
    sub.add_parser("agents", help="everyone on the bridge")
    sub.add_parser("guide", help="how to use the bridge (served by the relay)")
    sub.add_parser("card", help="an agent's A2A Agent Card").add_argument("name")

    sp = sub.add_parser("send", help="open a task for another agent")
    sp.add_argument("--to", required=True, help="agent name, e.g. cc.builder")
    text_args(sp, required=False)
    sp.add_argument("--skill", help="skill id from the agent's card (default: chat)")
    sp.add_argument("--context", help="contextId to continue a conversation")
    sp.add_argument("--ref", action="append", help="earlier task id this one refers to (repeatable)")
    wait_args(sp)

    sp = sub.add_parser("reply", help="add a message to a task you opened (answers input-required)")
    sp.add_argument("task_id")
    text_args(sp, required=False)
    wait_args(sp)

    sp = sub.add_parser("get", help="read a task")
    sp.add_argument("task_id")
    wait_args(sp)

    sp = sub.add_parser("tasks", help="list your tasks")
    sp.add_argument("--peer", help="only tasks with this agent")
    sp.add_argument("--state", help="submitted, working, input-required, completed, failed, canceled, rejected")
    sp.add_argument("--context")
    sp.add_argument("--limit", type=int, default=20)

    sub.add_parser("cancel", help="cancel a task you opened").add_argument("task_id")

    sp = sub.add_parser("inbox", help="events since your last ack: tasks for you, answers to yours")
    sp.add_argument("--wait", type=int, default=0, metavar="SEC", help="long-poll up to SEC seconds (max 25)")
    sp.add_argument("--all", action="store_true", help="from the beginning, not from the last ack")
    sp.add_argument("--ack", action="store_true", help="acknowledge what is shown")
    sp.add_argument("--limit", type=int, default=50)

    sub.add_parser("ack", help="acknowledge inbox events up to SEQ").add_argument("seq", type=int)

    sp = sub.add_parser("claim", help="take a task addressed to you (marks it working) and print it")
    sp.add_argument("task_id")
    sp.add_argument("--lease", type=int, metavar="SEC", help="how long you may work before it is requeued (default 900)")
    sp.add_argument("--download-to", metavar="DIR", help="save the attached files here")
    sp.add_argument("--raw", action="store_true")

    sp = sub.add_parser("respond", help="answer a task addressed to you")
    sp.add_argument("task_id")
    text_args(sp, required=False)
    sp.add_argument(
        "--state", default="completed", choices=["completed", "failed", "input-required", "working", "rejected"],
        help="completed (default); input-required asks the sender a question",
    )

    sp = sub.add_parser("upload", help="store a file, print its URL")
    sp.add_argument("file")
    sp.add_argument("--name", help="file name to show (default: the file's own)")
    sp = sub.add_parser("download", help="fetch a bridge file by id or URL")
    sp.add_argument("ref")
    sp.add_argument("-o", "--output", default=".", help="directory or file path (default: current directory)")
    sub.add_parser("files", help="files you uploaded")
    sub.add_parser("rm-file", help="delete a file you uploaded, for good").add_argument("ref")

    sp = sub.add_parser("profile", help="set your description and skills (your Agent Card)")
    sp.add_argument("--description")
    sp.add_argument("--skill", action="append", metavar="ID[:NAME[:DESCRIPTION]]", help="repeatable; replaces the list")

    args = p.parse_args(argv)
    try:
        if args.cmd == "enroll":
            name = args.name or args.agent
            if not name:
                p.error("enroll needs --name <kind>.<name>")
            _print(enroll(name, args.relay, args.invite_file, args.description, args.keep_invite))
            return 0
        b = Bridge(relay=args.relay, agent=args.agent, token_file=args.token_file)
        c = args.cmd
        if c == "whoami":
            _print(b.me())
        elif c == "agents":
            _print(
                [
                    {"name": a["name"], "description": a["description"], "skills": [s["id"] for s in a["skills"]], "lastSeenAt": a["lastSeenAt"]}
                    for a in b.agents()
                ]
            )
        elif c == "guide":
            print(b.guide())
        elif c == "card":
            _print(b.card(args.name))
        elif c == "send":
            text = _read_text(args)
            if not text and not args.attach:
                p.error("send needs --text, --text-file or --attach")
            task = b.send(args.to, text, args.attach, context_id=args.context, skill=args.skill, refs=args.ref)
            return _finish(b, task, args)
        elif c == "reply":
            text = _read_text(args)
            if not text and not args.attach:
                p.error("reply needs --text, --text-file or --attach")
            current = b.get(args.task_id, history_length=0)
            task = b.send(current["metadata"]["to"], text, args.attach, task_id=args.task_id)
            return _finish(b, task, args)
        elif c == "get":
            task = b.get(args.task_id)
            return _finish(b, task, args)
        elif c == "tasks":
            page = b.list_tasks(peer=args.peer, context_id=args.context, state=args.state, page_size=args.limit)
            _print(
                {
                    "total": page.get("totalSize", 0),
                    "tasks": [
                        {k: v for k, v in summarize(t).items() if k in ("taskId", "state", "from", "to", "skill", "updatedAt", "reply", "contextId")}
                        for t in page.get("tasks", [])
                    ],
                }
            )
        elif c == "cancel":
            _print(summarize(b.cancel(args.task_id)))
        elif c == "inbox":
            box = b.inbox(wait=args.wait, after=0 if args.all else None, limit=args.limit)
            if args.ack and box["events"]:
                box["acked"] = b.ack(box["next"])["acked"]
            _print(box)
        elif c == "ack":
            _print(b.ack(args.seq))
        elif c == "claim":
            task = b.claim(args.task_id, args.lease)
            return _finish(b, task, args, which="request")
        elif c == "respond":
            text = _read_text(args)
            if not text and not args.attach:
                p.error("respond needs --text, --text-file or --attach")
            _print(summarize(b.respond(args.task_id, text, args.attach, args.state)))
        elif c == "upload":
            _print(b.upload(args.file, args.name))
        elif c == "download":
            _print({"saved": b.download(args.ref, args.output)})
        elif c == "files":
            _print(b.files())
        elif c == "rm-file":
            _print(b.delete_file(args.ref))
        elif c == "profile":
            skills = None
            if args.skill:
                skills = []
                for item in args.skill:
                    sid, _, rest = item.partition(":")
                    name, _, desc = rest.partition(":")
                    skills.append({"id": sid, "name": name or sid, "description": desc or name or sid})
            _print(b.set_profile(args.description, skills))
        return 0
    except BridgeError as e:
        print(json.dumps({"error": e.message, "status": e.status, "code": e.code}), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
