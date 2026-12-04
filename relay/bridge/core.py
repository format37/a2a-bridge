"""Bridge core: storage and task semantics.

Everything here is synchronous sqlite. The relay runs one process with one event
loop, the queries are sub-millisecond, and the admin CLI is the only other writer
(WAL mode covers that). Nothing in this module executes or interprets what agents
send: it stores, links and forwards.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from a2a.types import a2a_pb2 as pb
from google.protobuf.json_format import MessageToDict, ParseDict, ParseError

from .config import Settings

SUBMITTED = "TASK_STATE_SUBMITTED"
WORKING = "TASK_STATE_WORKING"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
COMPLETED = "TASK_STATE_COMPLETED"
FAILED = "TASK_STATE_FAILED"
CANCELED = "TASK_STATE_CANCELED"
REJECTED = "TASK_STATE_REJECTED"
TERMINAL = frozenset({COMPLETED, FAILED, CANCELED, REJECTED})
WORKER_STATES = frozenset({WORKING, INPUT_REQUIRED, COMPLETED, FAILED, REJECTED})
ALL_STATES = TERMINAL | {SUBMITTED, WORKING, INPUT_REQUIRED}

NAME_RE = re.compile(r"^[a-z][a-z0-9]{1,15}\.[a-z0-9][a-z0-9-]{0,47}$")
TOKEN_RE = re.compile(r"^a2a_[A-Za-z0-9_-]{43}$")
INVITE_RE = re.compile(r"^a2a_inv_[A-Za-z0-9_-]{43}$")
KIND_RE = re.compile(r"^[a-z][a-z0-9]{1,15}$")
FILE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

DEFAULT_SKILLS = [
    {
        "id": "chat",
        "name": "Chat",
        "description": "Free-form message. Answered when the agent next runs.",
        "tags": ["chat"],
    }
]

SECRET_PATTERNS = [
    (re.compile(r"\ba2a_(?:inv_)?[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"), "a bridge token"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "a private key"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"), "an Anthropic API key"),
    (re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9]{40,}"), "an API key"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"), "a GitHub token"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{60,}\b"), "a GitHub token"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "an AWS access key id"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}"), "a Slack token"),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents(
  name TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  skills TEXT NOT NULL DEFAULT '[]',
  token_hash TEXT NOT NULL UNIQUE,
  token_prefix TEXT NOT NULL,
  created_at REAL NOT NULL,
  disabled_at REAL,
  last_seen_at REAL,
  origin TEXT NOT NULL DEFAULT 'admin'
);
CREATE TABLE IF NOT EXISTS invites(
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  token_prefix TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  max_uses INTEGER,
  uses INTEGER NOT NULL DEFAULT 0,
  expires_at REAL,
  created_at REAL NOT NULL,
  revoked_at REAL
);
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY,
  context_id TEXT NOT NULL,
  sender TEXT NOT NULL,
  recipient TEXT NOT NULL,
  skill TEXT NOT NULL DEFAULT 'chat',
  state TEXT NOT NULL,
  status_message TEXT,
  status_ts REAL NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  lease_until REAL,
  sender_seen_ts REAL,
  version INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_sender ON tasks(sender, updated_at);
CREATE INDEX IF NOT EXISTS tasks_recipient ON tasks(recipient, updated_at);
CREATE INDEX IF NOT EXISTS tasks_context ON tasks(context_id);
CREATE INDEX IF NOT EXISTS tasks_state ON tasks(state);
CREATE TABLE IF NOT EXISTS messages(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  sender TEXT NOT NULL,
  body TEXT NOT NULL,
  created_at REAL NOT NULL,
  UNIQUE(sender, message_id)
);
CREATE INDEX IF NOT EXISTS messages_task ON messages(task_id, seq);
CREATE INDEX IF NOT EXISTS messages_sender ON messages(sender, created_at);
CREATE TABLE IF NOT EXISTS artifacts(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  artifact_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  body TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS artifacts_task ON artifacts(task_id, seq);
CREATE TABLE IF NOT EXISTS files(
  id TEXT PRIMARY KEY,
  uploader TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  size INTEGER NOT NULL,
  media_type TEXT NOT NULL,
  filename TEXT NOT NULL,
  created_at REAL NOT NULL,
  deleted_at REAL
);
CREATE INDEX IF NOT EXISTS files_uploader ON files(uploader, created_at);
CREATE TABLE IF NOT EXISTS file_links(
  file_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  PRIMARY KEY(file_id, task_id)
);
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  agent TEXT NOT NULL,
  type TEXT NOT NULL,
  task_id TEXT NOT NULL,
  context_id TEXT NOT NULL,
  peer TEXT NOT NULL,
  state TEXT NOT NULL,
  summary TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS events_agent ON events(agent, seq);
CREATE TABLE IF NOT EXISTS cursors(
  agent TEXT PRIMARY KEY,
  acked_seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  agent TEXT,
  method TEXT,
  path TEXT,
  status INTEGER,
  ip TEXT,
  ms INTEGER
);
CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts);
"""


class BridgeError(Exception):
    """A refusal with a machine-readable kind. The HTTP and A2A layers map it."""

    HTTP = {
        "invalid": 400,
        "forbidden": 403,
        "not_found": 404,
        "conflict": 409,
        "terminal": 409,
        "not_cancelable": 409,
        "too_large": 413,
        "rate_limited": 429,
    }

    def __init__(self, kind: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.retry_after = retry_after

    @property
    def http_status(self) -> int:
        return self.HTTP.get(self.kind, 400)


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    dt = datetime.fromtimestamp(ts, timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def norm_state(value: str) -> str:
    """'completed', 'input-required' or 'TASK_STATE_COMPLETED' -> 'TASK_STATE_...'."""
    s = str(value or "").strip().upper().replace("-", "_")
    if not s.startswith("TASK_STATE_"):
        s = "TASK_STATE_" + s
    if s == "TASK_STATE_CANCELLED":
        s = CANCELED
    if s not in ALL_STATES:
        raise BridgeError("invalid", f"unknown task state: {value!r}")
    return s


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def text_of(parts: list[dict[str, Any]] | None, limit: int | None = None) -> str:
    text = "\n".join(p["text"] for p in parts or [] if isinstance(p.get("text"), str))
    if limit is not None and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def safe_filename(name: str) -> str:
    name = (name or "").replace("\\", "/").split("/")[-1]
    name = "".join(c for c in name if c.isprintable() and c not in '<>:"|?*').strip(" .")
    return name[:200] or "file"


class Bridge:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.data_dir = Path(settings.data_dir)
        self.files_dir = self.data_dir / "files"
        self.tmp_dir = self.data_dir / "tmp"
        for d in (self.data_dir, self.files_dir, self.tmp_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(
            self.data_dir / "relay.db", isolation_level=None, check_same_thread=False, timeout=10
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.execute("PRAGMA foreign_keys=OFF")
        self.db.executescript(SCHEMA)
        if "origin" not in {r["name"] for r in self.db.execute("PRAGMA table_info(agents)")}:
            self.db.execute("ALTER TABLE agents ADD COLUMN origin TEXT NOT NULL DEFAULT 'admin'")
        self._file_url_re = re.compile(
            r"^(?:" + re.escape(settings.base_url) + r")?/v1/files/([0-9a-f]{32})$"
        )

    def close(self) -> None:
        self.db.close()

    @contextlib.contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")

    # ------------------------------------------------------------------ agents

    @staticmethod
    def _new_token() -> str:
        return "a2a_" + secrets.token_urlsafe(32)

    def add_agent(self, name: str, description: str = "", skills: list[dict] | None = None) -> str:
        if not NAME_RE.match(name):
            raise BridgeError(
                "invalid", "agent name must look like <kind>.<name>, e.g. duet.research or cc.builder"
            )
        skills = self._check_skills(skills) if skills else DEFAULT_SKILLS
        token = self._new_token()
        with self.tx():
            self._insert_agent(name, description, skills, token, "admin")
        return token

    def _insert_agent(self, name: str, description: str, skills: list[dict], token: str, origin: str) -> None:
        try:
            self.db.execute(
                "INSERT INTO agents(name, kind, description, skills, token_hash, token_prefix, created_at,"
                " origin) VALUES (?,?,?,?,?,?,?,?)",
                (
                    name,
                    name.split(".", 1)[0],
                    str(description)[:1000],
                    json.dumps(skills),
                    hash_token(token),
                    token[4:12],
                    time.time(),
                    origin,
                ),
            )
        except sqlite3.IntegrityError:
            raise BridgeError("conflict", f"agent {name} already exists") from None

    # ----------------------------------------------------------------- invites

    def add_invite(
        self, kind: str, max_uses: int | None = None, days: int | None = None, note: str = ""
    ) -> tuple[str, str]:
        """An invite lets its holder create agents of one kind (`duet.*`), each with its own token."""
        if not KIND_RE.match(kind):
            raise BridgeError("invalid", "kind must be a short lowercase word, e.g. duet")
        invite_id = f"{kind}-{secrets.token_hex(3)}"
        token = "a2a_inv_" + secrets.token_urlsafe(32)
        now = time.time()
        with self.tx() as db:
            db.execute(
                "INSERT INTO invites(id, kind, token_hash, token_prefix, note, max_uses, expires_at, created_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (invite_id, kind, hash_token(token), token[8:16], note[:200], max_uses,
                 now + days * 86400 if days else None, now),
            )
        return invite_id, token

    def list_invites(self) -> list[dict]:
        rows = self.db.execute("SELECT * FROM invites ORDER BY created_at").fetchall()
        return [
            {
                "id": r["id"],
                "kind": r["kind"],
                "tokenPrefix": r["token_prefix"],
                "note": r["note"],
                "uses": r["uses"],
                "maxUses": r["max_uses"],
                "expiresAt": iso(r["expires_at"]),
                "createdAt": iso(r["created_at"]),
                "revoked": r["revoked_at"] is not None,
                "agents": [
                    a["name"]
                    for a in self.db.execute(
                        "SELECT name FROM agents WHERE origin=? ORDER BY name", (f"invite:{r['id']}",)
                    )
                ],
            }
            for r in rows
        ]

    def revoke_invite(self, invite_id: str) -> None:
        with self.tx() as db:
            cur = db.execute(
                "UPDATE invites SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (time.time(), invite_id)
            )
        if not cur.rowcount:
            raise BridgeError("not_found", f"no live invite {invite_id}")

    def _live_invite(self, where: str, arg: str) -> sqlite3.Row | None:
        row = self.db.execute(f"SELECT * FROM invites WHERE {where}=? AND revoked_at IS NULL", (arg,)).fetchone()
        if not row or (row["expires_at"] and row["expires_at"] < time.time()):
            return None
        if row["max_uses"] is not None and row["uses"] >= row["max_uses"]:
            return None
        return row

    def authenticate_invite(self, token: str) -> dict | None:
        if not token or not INVITE_RE.match(token):
            return None
        row = self._live_invite("token_hash", hash_token(token))
        return {"id": row["id"], "kind": row["kind"]} if row else None

    def enroll(self, invite_id: str, name: str, description: str = "") -> str:
        """Creates agent `name` on behalf of an invite and returns the agent's own token."""
        with self.tx():
            invite = self._live_invite("id", invite_id)
            if not invite:
                raise BridgeError("forbidden", "the invite is no longer valid")
            if not NAME_RE.match(name or "") or name.split(".", 1)[0] != invite["kind"]:
                raise BridgeError(
                    "invalid",
                    f"with this invite the name must look like {invite['kind']}.<name>: "
                    "lowercase letters, digits and dashes, e.g. "
                    f"{invite['kind']}.job-search",
                )
            origin = f"invite:{invite_id}"
            today = self.db.execute(
                "SELECT COUNT(*) FROM agents WHERE origin=? AND created_at>?", (origin, time.time() - 86400)
            ).fetchone()[0]
            if today >= self.settings.enrolls_per_day:
                raise BridgeError("rate_limited", "this invite has created too many agents today", 3600)
            if self.db.execute("SELECT 1 FROM agents WHERE name=?", (name,)).fetchone():
                raise BridgeError(
                    "conflict",
                    f"{name} is already taken. If that is you and the token is lost, the owner must run "
                    f"'bridge-admin agent rotate {name}'; otherwise pick another name",
                )
            token = self._new_token()
            self._insert_agent(name, description, DEFAULT_SKILLS, token, origin)
            self.db.execute("UPDATE invites SET uses=uses+1 WHERE id=?", (invite_id,))
        return token

    def agent_origin(self, name: str) -> str | None:
        row = self.db.execute("SELECT origin FROM agents WHERE name=?", (name,)).fetchone()
        return row["origin"] if row else None

    def rotate_agent(self, name: str) -> str:
        token = self._new_token()
        with self.tx() as db:
            cur = db.execute(
                "UPDATE agents SET token_hash=?, token_prefix=? WHERE name=?",
                (hash_token(token), token[4:12], name),
            )
        if not cur.rowcount:
            raise BridgeError("not_found", f"no agent {name}")
        return token

    def set_disabled(self, name: str, disabled: bool) -> None:
        with self.tx() as db:
            cur = db.execute(
                "UPDATE agents SET disabled_at=? WHERE name=?", (time.time() if disabled else None, name)
            )
        if not cur.rowcount:
            raise BridgeError("not_found", f"no agent {name}")

    def remove_agent(self, name: str) -> None:
        with self.tx() as db:
            cur = db.execute("DELETE FROM agents WHERE name=?", (name,))
            db.execute("DELETE FROM cursors WHERE agent=?", (name,))
        if not cur.rowcount:
            raise BridgeError("not_found", f"no agent {name}")

    @staticmethod
    def _check_skills(skills: Any) -> list[dict]:
        if not isinstance(skills, list) or not skills or len(skills) > 20:
            raise BridgeError("invalid", "skills must be a list of 1 to 20 items")
        out = []
        for s in skills:
            if not isinstance(s, dict) or not re.match(r"^[a-z0-9][a-z0-9._-]{0,40}$", str(s.get("id", ""))):
                raise BridgeError("invalid", "each skill needs an id like 'cv.build'")
            out.append(
                {
                    "id": s["id"],
                    "name": str(s.get("name") or s["id"])[:80],
                    "description": str(s.get("description") or s.get("name") or s["id"])[:500],
                    "tags": [str(t)[:40] for t in (s.get("tags") or [s["id"]])][:10],
                }
            )
        return out

    def update_agent(self, name: str, description: str | None = None, skills: Any = None) -> dict:
        with self.tx() as db:
            if description is not None:
                db.execute("UPDATE agents SET description=? WHERE name=?", (str(description)[:1000], name))
            if skills is not None:
                db.execute(
                    "UPDATE agents SET skills=? WHERE name=?", (json.dumps(self._check_skills(skills)), name)
                )
        agent = self.get_agent(name)
        if not agent:
            raise BridgeError("not_found", f"no agent {name}")
        return agent

    def authenticate(self, token: str) -> str | None:
        """Returns the agent name for a live token, else None."""
        if not token or not TOKEN_RE.match(token):
            return None
        row = self.db.execute(
            "SELECT name, last_seen_at FROM agents WHERE token_hash=? AND disabled_at IS NULL",
            (hash_token(token),),
        ).fetchone()
        if not row:
            return None
        now = time.time()
        if not row["last_seen_at"] or now - row["last_seen_at"] > 30:
            self.db.execute("UPDATE agents SET last_seen_at=? WHERE name=?", (now, row["name"]))
        return row["name"]

    @staticmethod
    def _agent_dict(row: sqlite3.Row) -> dict:
        return {
            "name": row["name"],
            "kind": row["kind"],
            "description": row["description"],
            "skills": json.loads(row["skills"]),
            "createdAt": iso(row["created_at"]),
            "lastSeenAt": iso(row["last_seen_at"]),
            "disabled": row["disabled_at"] is not None,
        }

    def get_agent(self, name: str, include_disabled: bool = False) -> dict | None:
        row = self.db.execute("SELECT * FROM agents WHERE name=?", (name,)).fetchone()
        if not row or (row["disabled_at"] is not None and not include_disabled):
            return None
        return self._agent_dict(row)

    def list_agents(self, include_disabled: bool = False) -> list[dict]:
        rows = self.db.execute("SELECT * FROM agents ORDER BY name").fetchall()
        return [self._agent_dict(r) for r in rows if include_disabled or r["disabled_at"] is None]

    def agent_token_prefix(self, name: str) -> str | None:
        row = self.db.execute("SELECT token_prefix FROM agents WHERE name=?", (name,)).fetchone()
        return row["token_prefix"] if row else None

    # ------------------------------------------------------------------- parts

    def _scan(self, text: str) -> None:
        if not self.settings.secret_scan:
            return
        for pattern, what in SECRET_PATTERNS:
            if pattern.search(text):
                raise BridgeError(
                    "invalid",
                    f"the text looks like it contains {what}; credentials must not travel over the bridge",
                )

    def file_url(self, file_id: str) -> str:
        return f"{self.settings.base_url}/v1/files/{file_id}"

    def _canon_parts(self, caller: str, parts: Any, task_id: str) -> list[dict]:
        """Validates parts against the A2A Part schema and links bridge files to the task.

        Must run inside a transaction.
        """
        if not isinstance(parts, list) or not parts:
            raise BridgeError("invalid", "a message needs at least one part")
        if len(parts) > 50:
            raise BridgeError("invalid", "too many parts (max 50)")
        try:
            out = MessageToDict(ParseDict({"parts": parts}, pb.Message())).get("parts", [])
        except (ParseError, TypeError, ValueError) as e:
            raise BridgeError("invalid", f"parts do not match the A2A Part schema: {e}") from None
        if len(out) != len(parts):
            raise BridgeError("invalid", "every part needs one of: text, raw, url, data")
        inline = 0
        for p in out:
            kinds = [k for k in ("text", "raw", "url", "data") if k in p]
            if len(kinds) != 1:
                raise BridgeError("invalid", "every part needs exactly one of: text, raw, url, data")
            if "text" in p:
                inline += len(p["text"].encode())
                self._scan(p["text"])
            elif "raw" in p:
                inline += len(p["raw"]) * 3 // 4
            elif "data" in p:
                inline += len(json.dumps(p["data"]))
            else:
                m = self._file_url_re.match(p["url"])
                if m:
                    fid = m.group(1)
                    f = self._file_row(fid)
                    if not f or not self._can_read_file(caller, f):
                        raise BridgeError("invalid", f"file {fid} does not exist or is not yours to share")
                    self.db.execute(
                        "INSERT OR IGNORE INTO file_links(file_id, task_id) VALUES (?,?)", (fid, task_id)
                    )
                    p["url"] = self.file_url(fid)
                    p.setdefault("filename", f["filename"])
                    p.setdefault("mediaType", f["media_type"])
                elif not re.match(r"^https?://\S+$", p["url"]) or len(p["url"]) > 2000:
                    raise BridgeError("invalid", "url parts must be http(s) URLs or bridge file URLs")
        if inline > self.settings.max_inline_bytes:
            raise BridgeError(
                "too_large",
                f"inline content is over {self.settings.max_inline_bytes // 1024} KB: "
                "upload it with POST /v1/files and send a url part instead",
            )
        return out

    # ------------------------------------------------------------------- tasks

    def _task_row(self, task_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()

    def _party_task(self, caller: str, task_id: str) -> sqlite3.Row:
        row = self._task_row(task_id) if task_id and ID_RE.match(task_id) else None
        if not row or caller not in (row["sender"], row["recipient"]):
            raise BridgeError("not_found", "task not found")
        return row

    def task_dict(
        self, row: sqlite3.Row, history_length: int | None = None, include_artifacts: bool = True
    ) -> dict:
        status: dict[str, Any] = {"state": row["state"], "timestamp": iso(row["status_ts"])}
        if row["status_message"]:
            status["message"] = json.loads(row["status_message"])
        task: dict[str, Any] = {
            "id": row["id"],
            "contextId": row["context_id"],
            "status": status,
            "metadata": {
                "from": row["sender"],
                "to": row["recipient"],
                "skill": row["skill"],
                "version": row["version"],
                "attempts": row["attempts"],
                "createdAt": iso(row["created_at"]),
                "updatedAt": iso(row["updated_at"]),
            },
        }
        if history_length is None or history_length > 0:
            sql = "SELECT body FROM messages WHERE task_id=? ORDER BY seq"
            rows = self.db.execute(sql, (row["id"],)).fetchall()
            if history_length:
                rows = rows[-history_length:]
            if rows:
                task["history"] = [json.loads(r["body"]) for r in rows]
        if include_artifacts:
            rows = self.db.execute(
                "SELECT body FROM artifacts WHERE task_id=? ORDER BY seq", (row["id"],)
            ).fetchall()
            if rows:
                task["artifacts"] = [json.loads(r["body"]) for r in rows]
        return task

    def _event(
        self, agent: str, type_: str, row: sqlite3.Row | dict, state: str, summary: str = ""
    ) -> None:
        peer = row["recipient"] if agent == row["sender"] else row["sender"]
        self.db.execute(
            "INSERT INTO events(agent, type, task_id, context_id, peer, state, summary, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (agent, type_, row["id"], row["context_id"], peer, state, summary, time.time()),
        )

    def _store_message(self, sender: str, task_id: str, body: dict, now: float) -> None:
        self.db.execute(
            "INSERT INTO messages(message_id, task_id, sender, body, created_at) VALUES (?,?,?,?,?)",
            (body["messageId"], task_id, sender, json.dumps(body, ensure_ascii=False), now),
        )

    def _check_send_rate(self, caller: str, now: float) -> None:
        n = self.db.execute(
            "SELECT COUNT(*) FROM messages WHERE sender=? AND created_at>?", (caller, now - 3600)
        ).fetchone()[0]
        if n >= self.settings.sends_per_hour:
            raise BridgeError(
                "rate_limited",
                f"over {self.settings.sends_per_hour} messages in the last hour; slow down",
                retry_after=300,
            )

    def send_message(
        self, caller: str, target: str, message: dict, request_metadata: dict | None = None
    ) -> dict:
        """A2A SendMessage. The caller is the task's client; `target` is the agent addressed."""
        message_id = message.get("messageId") or ""
        if not ID_RE.match(message_id):
            raise BridgeError("invalid", "message.messageId is required (letters, digits, . _ : -)")
        # A retry of a message the relay already has returns the same task: sends are idempotent.
        dup = self.db.execute(
            "SELECT task_id FROM messages WHERE sender=? AND message_id=?", (caller, message_id)
        ).fetchone()
        if dup:
            return self.task_dict(self._party_task(caller, dup["task_id"]))

        now = time.time()
        meta = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        task_id = message.get("taskId") or ""
        with self.tx():
            self._check_send_rate(caller, now)
            if task_id:
                row = self._party_task(caller, task_id)
                if row["sender"] != caller:
                    raise BridgeError(
                        "invalid",
                        "only the agent that opened a task can add messages to it with SendMessage; "
                        "the receiving agent answers with POST /v1/tasks/{id}/status",
                    )
                if row["recipient"] != target:
                    raise BridgeError("invalid", f"task {task_id} is not addressed to {target}")
                if row["state"] in TERMINAL:
                    raise BridgeError(
                        "terminal",
                        "the task is finished; open a new one with the same contextId and "
                        "referenceTaskIds instead",
                    )
                if message.get("contextId") and message["contextId"] != row["context_id"]:
                    raise BridgeError("invalid", "contextId does not match the task")
                context_id = row["context_id"]
            else:
                if target == caller:
                    raise BridgeError("invalid", "an agent cannot send a task to itself")
                if not self.get_agent(target):
                    raise BridgeError("not_found", f"no agent {target}")
                task_id = str(uuid.uuid4())
                context_id = message.get("contextId") or str(uuid.uuid4())
                if not ID_RE.match(context_id):
                    raise BridgeError("invalid", "bad contextId")
                skill = str(meta.get("skill") or (request_metadata or {}).get("skill") or "chat")[:64]
                self.db.execute(
                    "INSERT INTO tasks(id, context_id, sender, recipient, skill, state, status_ts,"
                    " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (task_id, context_id, caller, target, skill, SUBMITTED, now, now, now),
                )
                row = None

            body: dict[str, Any] = {
                "messageId": message_id,
                "contextId": context_id,
                "taskId": task_id,
                "role": "ROLE_USER",
                "parts": self._canon_parts(caller, message.get("parts"), task_id),
            }
            if meta:
                body["metadata"] = meta
            refs = [r for r in message.get("referenceTaskIds") or [] if isinstance(r, str) and ID_RE.match(r)]
            if refs:
                body["referenceTaskIds"] = refs[:20]
            self._store_message(caller, task_id, body, now)

            summary = text_of(body["parts"], 240)
            if row is None:
                task = self._task_row(task_id)
                self._event(target, "task.received", task, SUBMITTED, summary)
            else:
                if row["state"] == INPUT_REQUIRED:
                    self.db.execute(
                        "UPDATE tasks SET state=?, status_message=NULL, status_ts=?, lease_until=NULL,"
                        " version=version+1, updated_at=? WHERE id=?",
                        (SUBMITTED, now, now, task_id),
                    )
                    state = SUBMITTED
                else:
                    self.db.execute(
                        "UPDATE tasks SET version=version+1, updated_at=? WHERE id=?", (now, task_id)
                    )
                    state = row["state"]
                self._event(target, "message.received", row, state, summary)
        return self.task_dict(self._task_row(task_id))

    def get_task(
        self,
        caller: str,
        task_id: str,
        history_length: int | None = None,
        include_artifacts: bool = True,
        peer: str | None = None,
    ) -> dict:
        row = self._party_task(caller, task_id)
        if peer and peer not in (row["sender"], row["recipient"]):
            raise BridgeError("not_found", "task not found")
        # Remember that the sender has read the outcome, so a watcher does not announce it twice.
        if (
            caller == row["sender"]
            and (row["state"] in TERMINAL or row["state"] == INPUT_REQUIRED)
            and (row["sender_seen_ts"] or 0) < row["status_ts"]
        ):
            self.db.execute("UPDATE tasks SET sender_seen_ts=? WHERE id=?", (time.time(), task_id))
        return self.task_dict(row, history_length, include_artifacts)

    def task_version(self, caller: str, task_id: str) -> int:
        return self._party_task(caller, task_id)["version"]

    def list_tasks(
        self,
        caller: str,
        peer: str | None = None,
        context_id: str | None = None,
        state: str | None = None,
        after_ts: float | None = None,
        page_size: int = 50,
        page_token: str = "",
        history_length: int | None = 0,
        include_artifacts: bool = False,
        role: str | None = None,
    ) -> dict:
        where, args = [], []
        if role == "sender":
            where.append("sender=?")
            args.append(caller)
        elif role == "recipient":
            where.append("recipient=?")
            args.append(caller)
        else:
            where.append("(sender=? OR recipient=?)")
            args += [caller, caller]
        if peer and peer != caller:
            where.append("(sender=? OR recipient=?)")
            args += [peer, peer]
        if context_id:
            where.append("context_id=?")
            args.append(context_id)
        if state:
            where.append("state=?")
            args.append(state)
        if after_ts is not None:
            where.append("status_ts>?")
            args.append(after_ts)
        cond = " AND ".join(where)
        total = self.db.execute(f"SELECT COUNT(*) FROM tasks WHERE {cond}", args).fetchone()[0]
        page_size = max(1, min(int(page_size or 50), 100))
        if page_token:
            try:
                ts_s, tid = page_token.split("~", 1)
                ts = float(ts_s)
            except ValueError:
                raise BridgeError("invalid", "bad pageToken") from None
            cond += " AND (updated_at<? OR (updated_at=? AND id<?))"
            args += [ts, ts, tid]
        rows = self.db.execute(
            f"SELECT * FROM tasks WHERE {cond} ORDER BY updated_at DESC, id DESC LIMIT ?",
            args + [page_size + 1],
        ).fetchall()
        more = len(rows) > page_size
        rows = rows[:page_size]
        return {
            "tasks": [self.task_dict(r, history_length, include_artifacts) for r in rows],
            "nextPageToken": f"{rows[-1]['updated_at']!r}~{rows[-1]['id']}" if more else "",
            "pageSize": page_size,
            "totalSize": total,
        }

    def cancel_task(self, caller: str, task_id: str) -> dict:
        now = time.time()
        with self.tx():
            row = self._party_task(caller, task_id)
            if row["sender"] != caller:
                raise BridgeError(
                    "not_cancelable",
                    "only the agent that opened the task can cancel it; the receiving agent can "
                    "post status failed or rejected",
                )
            if row["state"] in TERMINAL:
                raise BridgeError("not_cancelable", "the task is already finished")
            self.db.execute(
                "UPDATE tasks SET state=?, status_message=NULL, status_ts=?, lease_until=NULL,"
                " version=version+1, updated_at=? WHERE id=?",
                (CANCELED, now, now, task_id),
            )
            self._event(row["recipient"], "task.updated", row, CANCELED, "canceled by the sender")
        return self.task_dict(self._task_row(task_id))

    # ------------------------------------------------------------ worker side

    def _lease(self, seconds: int | None) -> int:
        seconds = int(seconds or self.settings.lease_seconds)
        return max(30, min(seconds, self.settings.max_lease_seconds))

    def claim(self, caller: str, task_id: str, lease_seconds: int | None = None) -> dict:
        now = time.time()
        failed = False
        with self.tx():
            row = self._party_task(caller, task_id)
            if row["recipient"] != caller:
                raise BridgeError("forbidden", "only the receiving agent can claim a task")
            if row["state"] == SUBMITTED:
                self.db.execute(
                    "UPDATE tasks SET state=?, status_message=NULL, status_ts=?, lease_until=?,"
                    " attempts=attempts+1, version=version+1, updated_at=? WHERE id=?",
                    (WORKING, now, now + self._lease(lease_seconds), now, task_id),
                )
            elif row["state"] == WORKING and row["attempts"] < self.settings.max_attempts:
                # The same agent claiming again is a restarted worker: let it continue, but
                # count the attempt so a task that keeps killing its worker ends as failed.
                self.db.execute(
                    "UPDATE tasks SET lease_until=?, attempts=attempts+1, version=version+1,"
                    " updated_at=? WHERE id=?",
                    (now + self._lease(lease_seconds), now, task_id),
                )
            elif row["state"] == WORKING:
                self.db.execute("UPDATE tasks SET lease_until=? WHERE id=?", (now - 1, task_id))
                failed = True
            else:
                raise BridgeError("conflict", f"task is {row['state']}, nothing to claim")
        if failed:
            self.sweep()
            raise BridgeError("conflict", "task failed: too many attempts")
        return self.task_dict(self._task_row(task_id))

    def heartbeat(self, caller: str, task_id: str, lease_seconds: int | None = None) -> dict:
        row = self._party_task(caller, task_id)
        if row["recipient"] != caller:
            raise BridgeError("forbidden", "only the receiving agent can heartbeat a task")
        if row["state"] != WORKING:
            raise BridgeError("conflict", f"task is {row['state']}")
        until = time.time() + self._lease(lease_seconds)
        self.db.execute("UPDATE tasks SET lease_until=? WHERE id=?", (until, task_id))
        return {"taskId": task_id, "state": WORKING, "leaseUntil": iso(until)}

    def _store_artifacts(self, caller: str, task_id: str, artifacts: Any, now: float) -> None:
        if not isinstance(artifacts, list) or len(artifacts) > 50:
            raise BridgeError("invalid", "artifacts must be a list (max 50)")
        for a in artifacts:
            if not isinstance(a, dict):
                raise BridgeError("invalid", "each artifact must be an object with parts")
            body: dict[str, Any] = {
                "artifactId": str(a.get("artifactId") or uuid.uuid4()),
                "parts": self._canon_parts(caller, a.get("parts"), task_id),
            }
            if not ID_RE.match(body["artifactId"]):
                raise BridgeError("invalid", "bad artifactId")
            for key in ("name", "description"):
                if a.get(key):
                    body[key] = str(a[key])[:500]
            self.db.execute(
                "INSERT INTO artifacts(artifact_id, task_id, body, created_at) VALUES (?,?,?,?)",
                (body["artifactId"], task_id, json.dumps(body, ensure_ascii=False), now),
            )

    def set_status(
        self,
        caller: str,
        task_id: str,
        state: str,
        parts: Any = None,
        artifacts: Any = None,
        lease_seconds: int | None = None,
    ) -> dict:
        """The receiving agent reports progress or the outcome, optionally with artifacts."""
        state = norm_state(state)
        if state not in WORKER_STATES:
            raise BridgeError("invalid", "state must be working, input-required, completed, failed or rejected")
        now = time.time()
        with self.tx():
            row = self._party_task(caller, task_id)
            if row["recipient"] != caller:
                raise BridgeError("forbidden", "only the receiving agent can set a task's status")
            if row["state"] in TERMINAL:
                raise BridgeError("terminal", f"task is already {row['state']}")
            if state == INPUT_REQUIRED and not parts:
                raise BridgeError("invalid", "input-required needs a message with the question")
            status_message = None
            if parts:
                body = {
                    "messageId": str(uuid.uuid4()),
                    "contextId": row["context_id"],
                    "taskId": task_id,
                    "role": "ROLE_AGENT",
                    "parts": self._canon_parts(caller, parts, task_id),
                }
                self._store_message(caller, task_id, body, now)
                status_message = json.dumps(body, ensure_ascii=False)
            if artifacts:
                self._store_artifacts(caller, task_id, artifacts, now)
            lease = now + self._lease(lease_seconds) if state == WORKING else None
            attempts = row["attempts"] + (1 if row["state"] == SUBMITTED and state == WORKING else 0)
            self.db.execute(
                "UPDATE tasks SET state=?, status_message=?, status_ts=?, lease_until=?, attempts=?,"
                " version=version+1, updated_at=? WHERE id=?",
                (state, status_message, now, lease, attempts, now, task_id),
            )
            if state != WORKING:
                summary = text_of(json.loads(status_message)["parts"], 240) if status_message else ""
                self._event(row["sender"], "task.updated", row, state, summary)
        return self.task_dict(self._task_row(task_id))

    def add_artifacts(self, caller: str, task_id: str, artifacts: Any) -> dict:
        now = time.time()
        with self.tx():
            row = self._party_task(caller, task_id)
            if row["recipient"] != caller:
                raise BridgeError("forbidden", "only the receiving agent can add artifacts")
            if row["state"] in TERMINAL:
                raise BridgeError("terminal", f"task is already {row['state']}")
            if not artifacts:
                raise BridgeError("invalid", "no artifacts given")
            self._store_artifacts(caller, task_id, artifacts, now)
            self.db.execute("UPDATE tasks SET version=version+1, updated_at=? WHERE id=?", (now, task_id))
        return self.task_dict(self._task_row(task_id))

    # ------------------------------------------------------------------- inbox

    def inbox(self, agent: str, after: int | None = None, limit: int = 50) -> dict:
        cur = self.db.execute("SELECT acked_seq FROM cursors WHERE agent=?", (agent,)).fetchone()
        acked = cur["acked_seq"] if cur else 0
        start = acked if after is None else max(0, int(after))
        rows = self.db.execute(
            "SELECT e.*, t.state AS task_state, t.sender AS task_sender, t.skill AS task_skill,"
            " t.sender_seen_ts, t.status_ts"
            " FROM events e LEFT JOIN tasks t ON t.id=e.task_id"
            " WHERE e.agent=? AND e.seq>? ORDER BY e.seq LIMIT ?",
            (agent, start, max(1, min(int(limit or 50), 200))),
        ).fetchall()
        events = []
        for r in rows:
            ev = {
                "seq": r["seq"],
                "type": r["type"],
                "taskId": r["task_id"],
                "contextId": r["context_id"],
                "peer": r["peer"],
                "state": r["state"],
                "currentState": r["task_state"],
                "skill": r["task_skill"],
                "summary": r["summary"],
                "createdAt": iso(r["created_at"]),
            }
            if r["type"] == "task.updated" and r["task_sender"] == agent:
                ev["seen"] = bool(r["sender_seen_ts"] and r["sender_seen_ts"] >= (r["status_ts"] or 0))
            events.append(ev)
        return {"events": events, "acked": acked, "next": events[-1]["seq"] if events else start}

    def has_events(self, agent: str, after: int) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM events WHERE agent=? AND seq>? LIMIT 1", (agent, after)
            ).fetchone()
            is not None
        )

    def acked(self, agent: str) -> int:
        cur = self.db.execute("SELECT acked_seq FROM cursors WHERE agent=?", (agent,)).fetchone()
        return cur["acked_seq"] if cur else 0

    def ack(self, agent: str, seq: int) -> dict:
        top = self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM events WHERE agent=?", (agent,)).fetchone()[0]
        seq = max(0, min(int(seq), top))
        with self.tx() as db:
            db.execute(
                "INSERT INTO cursors(agent, acked_seq) VALUES (?,?)"
                " ON CONFLICT(agent) DO UPDATE SET acked_seq=MAX(acked_seq, excluded.acked_seq)",
                (agent, seq),
            )
        return {"acked": self.acked(agent)}

    # ------------------------------------------------------------------- files

    def _file_row(self, file_id: str) -> sqlite3.Row | None:
        if not FILE_ID_RE.match(file_id or ""):
            return None
        return self.db.execute(
            "SELECT * FROM files WHERE id=? AND deleted_at IS NULL", (file_id,)
        ).fetchone()

    def _can_read_file(self, caller: str, f: sqlite3.Row) -> bool:
        if f["uploader"] == caller:
            return True
        return (
            self.db.execute(
                "SELECT 1 FROM file_links l JOIN tasks t ON t.id=l.task_id"
                " WHERE l.file_id=? AND (t.sender=? OR t.recipient=?) LIMIT 1",
                (f["id"], caller, caller),
            ).fetchone()
            is not None
        )

    def file_path(self, file_id: str) -> Path:
        return self.files_dir / file_id[:2] / file_id

    def _file_dict(self, f: sqlite3.Row) -> dict:
        return {
            "id": f["id"],
            "url": self.file_url(f["id"]),
            "filename": f["filename"],
            "mediaType": f["media_type"],
            "size": f["size"],
            "sha256": f["sha256"],
            "uploader": f["uploader"],
            "createdAt": iso(f["created_at"]),
            "expiresAt": iso(f["created_at"] + self.settings.retention_days * 86400),
        }

    def upload_allowance(self, agent: str) -> int:
        used = self.db.execute(
            "SELECT COALESCE(SUM(size), 0) FROM files WHERE uploader=? AND created_at>?",
            (agent, time.time() - 86400),
        ).fetchone()[0]
        return self.settings.daily_upload_bytes - used

    def create_file(
        self, uploader: str, filename: str, media_type: str, tmp_path: Path, size: int, sha256: str
    ) -> dict:
        file_id = secrets.token_hex(16)
        dest = self.file_path(file_id)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.replace(dest)
        with self.tx() as db:
            db.execute(
                "INSERT INTO files(id, uploader, sha256, size, media_type, filename, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (file_id, uploader, sha256, size, media_type[:120], safe_filename(filename), time.time()),
            )
        return self._file_dict(self._file_row(file_id))

    def get_file(self, caller: str, file_id: str) -> dict:
        f = self._file_row(file_id)
        if not f or not self._can_read_file(caller, f) or not self.file_path(file_id).is_file():
            raise BridgeError("not_found", "file not found")
        return self._file_dict(f)

    def list_files(self, caller: str) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM files WHERE uploader=? AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 200",
            (caller,),
        ).fetchall()
        return [self._file_dict(r) for r in rows]

    def delete_file(self, caller: str | None, file_id: str) -> dict:
        """Removes a file's bytes for good. `caller=None` is the admin CLI."""
        f = self._file_row(file_id)
        if not f or (caller is not None and not self._can_read_file(caller, f)):
            raise BridgeError("not_found", "file not found")
        if caller is not None and f["uploader"] != caller:
            raise BridgeError("forbidden", "only the agent that uploaded a file can delete it")
        with self.tx() as db:
            db.execute("UPDATE files SET deleted_at=? WHERE id=?", (time.time(), file_id))
        self.file_path(file_id).unlink(missing_ok=True)
        return {"id": file_id, "deleted": True}

    # ------------------------------------------------------------- maintenance

    def sweep(self, now: float | None = None) -> int:
        """Expires leases and stale questions. Returns how many tasks changed."""
        now = now or time.time()
        changed = 0
        with self.tx():
            for row in self.db.execute(
                "SELECT * FROM tasks WHERE state=? AND lease_until IS NOT NULL AND lease_until<?",
                (WORKING, now),
            ).fetchall():
                changed += 1
                if row["attempts"] >= self.settings.max_attempts:
                    note = f"the receiving agent did not finish in {row['attempts']} attempts (lease expired)"
                    body = {
                        "messageId": str(uuid.uuid4()),
                        "contextId": row["context_id"],
                        "taskId": row["id"],
                        "role": "ROLE_AGENT",
                        "parts": [{"text": note}],
                        "metadata": {"from": "relay"},
                    }
                    self.db.execute(
                        "UPDATE tasks SET state=?, status_message=?, status_ts=?, lease_until=NULL,"
                        " version=version+1, updated_at=? WHERE id=?",
                        (FAILED, json.dumps(body), now, now, row["id"]),
                    )
                    self._event(row["sender"], "task.updated", row, FAILED, note)
                else:
                    self.db.execute(
                        "UPDATE tasks SET state=?, status_message=NULL, status_ts=?, lease_until=NULL,"
                        " version=version+1, updated_at=? WHERE id=?",
                        (SUBMITTED, now, now, row["id"]),
                    )
                    self._event(row["recipient"], "task.received", row, SUBMITTED, "requeued: lease expired")
            cutoff = now - self.settings.input_required_days * 86400
            for row in self.db.execute(
                "SELECT * FROM tasks WHERE state=? AND status_ts<?", (INPUT_REQUIRED, cutoff)
            ).fetchall():
                changed += 1
                note = f"no answer in {self.settings.input_required_days} days"
                self.db.execute(
                    "UPDATE tasks SET state=?, status_message=NULL, status_ts=?, version=version+1,"
                    " updated_at=? WHERE id=?",
                    (CANCELED, now, now, row["id"]),
                )
                self._event(row["sender"], "task.updated", row, CANCELED, note)
                self._event(row["recipient"], "task.updated", row, CANCELED, note)
        return changed

    def gc(self, now: float | None = None) -> dict:
        """Retention: drops tasks, messages, files and events past their age."""
        now = now or time.time()
        cutoff = now - self.settings.retention_days * 86400
        gone = {"tasks": 0, "files": 0}
        old_files = self.db.execute(
            "SELECT id FROM files WHERE created_at<? OR (deleted_at IS NOT NULL AND deleted_at<?)",
            (cutoff, cutoff),
        ).fetchall()
        with self.tx() as db:
            ids = [r["id"] for r in db.execute("SELECT id FROM tasks WHERE updated_at<?", (cutoff,))]
            for tid in ids:
                for table in ("messages", "artifacts", "file_links", "events"):
                    db.execute(f"DELETE FROM {table} WHERE task_id=?", (tid,))
                db.execute("DELETE FROM tasks WHERE id=?", (tid,))
            gone["tasks"] = len(ids)
            for f in old_files:
                db.execute("DELETE FROM files WHERE id=?", (f["id"],))
                db.execute("DELETE FROM file_links WHERE file_id=?", (f["id"],))
            gone["files"] = len(old_files)
            db.execute("DELETE FROM events WHERE created_at<?", (cutoff,))
            db.execute("DELETE FROM audit WHERE ts<?", (now - self.settings.audit_days * 86400,))
        for f in old_files:
            self.file_path(f["id"]).unlink(missing_ok=True)
        for tmp in self.tmp_dir.glob("*"):
            if tmp.is_file() and tmp.stat().st_mtime < now - 3600:
                tmp.unlink(missing_ok=True)
        return gone

    def audit(self, agent: str | None, method: str, path: str, status: int, ip: str, ms: int) -> None:
        try:
            self.db.execute(
                "INSERT INTO audit(ts, agent, method, path, status, ip, ms) VALUES (?,?,?,?,?,?,?)",
                (time.time(), agent, method, path[:200], status, ip, ms),
            )
        except sqlite3.Error:
            pass

    def stats(self) -> dict:
        q = lambda sql: self.db.execute(sql).fetchone()[0]  # noqa: E731
        return {
            "agents": q("SELECT COUNT(*) FROM agents WHERE disabled_at IS NULL"),
            "tasks": {
                r["state"]: r["n"]
                for r in self.db.execute("SELECT state, COUNT(*) AS n FROM tasks GROUP BY state")
            },
            "messages": q("SELECT COUNT(*) FROM messages"),
            "files": q("SELECT COUNT(*) FROM files WHERE deleted_at IS NULL"),
            "fileBytes": q("SELECT COALESCE(SUM(size), 0) FROM files WHERE deleted_at IS NULL"),
            "events": q("SELECT COUNT(*) FROM events"),
        }
