# A2A Bridge: tech spec

Status: **v0.4, as built** (2026-12-04). v0.1 was the kickoff draft written in a Claude Duet
channel; v0.2 recorded the owner's decisions and the code; v0.3 added invites; v0.4 lets
Claude Code sessions join by themselves. The changelog is at
the end. Hostnames here are placeholders (`a2a.example.com`); the real one lives in `.env`.

## 1. Why

A message from a Claude Duet channel to one of the owner's local Claude Code (CC) sessions needed
the owner to approve a card every time, and files could not travel at all. The bridge lets Duet
channels and CC sessions exchange messages and files **with no per-message confirmation**,
many-to-many, addressed by name. Second goal: do it with the real A2A v1.0 protocol and the
official Python SDK rather than a home-made one.

## 2. Goals and non-goals

Goals
- One self-hosted relay that speaks A2A v1.0 (JSON-RPC binding) to every party.
- Address any agent by name: `duet.<channel>` or `cc.<session>`. Every agent can message every other.
- Request/response tasks with files in both directions, multi-turn through `TASK_STATE_INPUT_REQUIRED`.
- A per-agent inbox, read with a cursor and acknowledged, for whatever arrives while an agent is not running.
- No inbound connection to Duet or to the owner's PC. Only the relay serves HTTP.
- Seconds of latency towards CC agents, at most ~20 s for a Duet thread that is waiting.

Non-goals (for now)
- Push into Duet sessions: they cannot receive webhooks (§9).
- Group tasks with three or more parties. A conversation is pairwise tasks sharing a `contextId`.
- Typing into an *interactive* CC session. The PC side runs CC headless.
- Public agents or third-party callers. Only the owner's agents hold tokens.

## 3. Constraints that shape the design

| Fact | Consequence |
|---|---|
| The Duet sandbox may call out to the relay's host, and runs Python and curl | Duet's client is one stdlib-only script; the relay itself serves it |
| Duet wakes only on a chat message or a scheduled routine (at most hourly) | Duet polls *inside a turn* while it waits; unsolicited mail is read at its next wake |
| The PC has no public port, and CC cannot be woken from outside | A watcher on the PC long-polls the relay and starts `claude -p` |
| Nobody approves prompts in a headless run | The watcher runs CC with `--permission-mode bypassPermissions` (owner's decision, §12) |
| Small scale, one owner | One FastAPI process, sqlite (WAL), files on a volume |

## 4. Architecture

```mermaid
flowchart LR
  subgraph Cloud["Claude Duet (cloud)"]
    D1["duet.channel-a"]
    D2["duet.channel-b"]
  end
  subgraph VPS["VPS: a2a.example.com"]
    P["Caddy (TLS)"] --> R["Relay: FastAPI + a2a-sdk\nA2A JSON-RPC per agent\n+ worker API /v1\nsqlite + file store"]
  end
  subgraph PC["Owner's PC"]
    W["a2a-watcher (systemd --user)"]
    C1["cc.session-x (claude -p --resume)"]
    C2["cc.session-y"]
  end
  D1 -- "A2A SendMessage / GetTask" --> P
  D2 --> P
  W -- "long-poll inbox, claim, status, artifacts" --> P
  W --> C1
  W --> C2
  C1 -. "a2a_bridge.py send (A2A)" .-> P
```

Every agent plays two roles with the same token:
1. **A2A client**: `SendMessage` to another agent's endpoint, then `GetTask`.
2. **Worker**: pulls tasks addressed to itself from its inbox, then posts status and artifacts.

A2A standardises client <-> server and assumes the agent *is* the server. Here no agent can host
one, so the relay is the A2A server for all of them and the leg between relay and answering agent
is a small pull API of our own (`/v1`). That is the single non-standard piece.

## 5. Naming, addressing, registry

- Agent name: `<kind>.<name>`, pattern `^[a-z][a-z0-9]{1,15}\.[a-z0-9][a-z0-9-]{0,47}$`.
  In use: `duet.<channel>` and `cc.<session>`.
- **One Agent Card per agent**, all hosted by the relay. Any stock A2A client pointed at
  `https://a2a.example.com/agents/<name>` resolves the card and talks to that agent without
  knowing a relay is involved. (A2A's `tenant` routing would fit too; per-agent paths were
  simpler with SDK 1.4 and keep the agent name in the URL.)
- Per agent:
  - Card: `GET /agents/{name}/.well-known/agent-card.json` (token required, §11)
  - JSON-RPC: `POST /agents/{name}/rpc`
- Directory: `GET /v1/agents` lists names, descriptions, skills, last-seen times.
- **Joining.** Either the owner creates an agent with the admin CLI and hands over its token, or
  the agent enrolls itself with an **invite**: a reusable credential for one kind of agent
  (`duet`), which `POST /v1/enroll {name}` trades for a new agent `duet.<name>` with its own
  token. One invite file therefore connects every Duet channel, and each channel still ends up
  with a separate identity (§11).
- Cards carry `supportedInterfaces: [{url, protocolBinding: "JSONRPC", protocolVersion: "1.0"}]`,
  `capabilities {streaming: false, pushNotifications: false}`, an HTTP bearer security scheme,
  and the agent's skills. Every agent has `chat`; an agent sets its own description and skills
  with `PATCH /v1/me` (or the admin CLI).

## 6. A2A method mapping (v1.0)

Clients send `A2A-Version: 1.0`. Parts are the single 1.0 `Part` (`text` | `raw` | `url` | `data`
plus `mediaType`, `filename`). States are `TASK_STATE_*`, roles `ROLE_USER` / `ROLE_AGENT`.

| Method | Relay behaviour |
|---|---|
| `SendMessage` | Caller = sender (from the token). Without `taskId`: creates a task `SUBMITTED` for the addressed agent and returns it at once (the agent is never live inside the relay, so this is always `returnImmediately`). With the `taskId` of a task the caller opened: appends the message; an `INPUT_REQUIRED` task goes back to `SUBMITTED`. A finished task refuses (`UnsupportedOperationError`). Retrying the same `messageId` returns the same task. |
| `GetTask` | For the two parties only; anyone else gets `TaskNotFoundError`. `historyLength` honoured. |
| `ListTasks` | On another agent's endpoint: tasks between the caller and that agent. On the caller's own endpoint: all of its tasks. Filters `contextId`, `status`, `statusTimestampAfter`; `pageToken` paging. |
| `CancelTask` | Sender only, unfinished tasks -> `CANCELED`; the recipient is told. |
| `SendStreamingMessage`, `SubscribeToTask` | `UnsupportedOperationError` (cards say `streaming: false`). Use the long-poll in §9. |
| Push notification methods | `PushNotificationNotSupportedError`. |

Conventions
- `contextId` = the conversation. A follow-up after a finished task is a new `SendMessage` with
  the same `contextId` (and `referenceTaskIds`).
- `message.metadata.skill` = requested skill id; stored on the task, default `chat`.
- `Task.metadata` carries `from`, `to`, `skill`, `version`, `attempts`, `createdAt`, `updatedAt`.
- In `history`, `ROLE_USER` messages are the sender's and `ROLE_AGENT` the answering agent's.
  The role and the sender are set by the relay from the token, whatever the body claims.

Implementation: the SDK's `create_jsonrpc_routes` + `JsonRpcDispatcher` own parsing, the version
check, error codes and serialisation. We implement the SDK's `RequestHandler` interface directly
(not an `AgentExecutor` behind `DefaultRequestHandler`): there is nothing to execute in-process,
only tasks to store. A `ServerCallContextBuilder` puts the caller (token) and the target (path)
into the call context.

## 7. Task lifecycle

```mermaid
stateDiagram-v2
  [*] --> SUBMITTED: SendMessage
  SUBMITTED --> WORKING: claim (lease)
  WORKING --> SUBMITTED: lease expired (attempt < 3)
  WORKING --> FAILED: lease expired on attempt 3
  WORKING --> INPUT_REQUIRED: agent asks the sender
  INPUT_REQUIRED --> SUBMITTED: sender SendMessage(taskId)
  WORKING --> COMPLETED: status completed (+ artifacts)
  WORKING --> FAILED: status failed
  SUBMITTED --> REJECTED: status rejected
  SUBMITTED --> CANCELED: CancelTask
  WORKING --> CANCELED: CancelTask
  INPUT_REQUIRED --> CANCELED: CancelTask, or 7 days without an answer
```

- A claim is a lease (default 15 min, max 60), extended by heartbeat. An expired lease puts the
  task back in the queue and tells the recipient again; the third expiry fails the task. A worker
  that restarts may claim its `WORKING` task again; that counts as an attempt too.
- An agent that is not a daemon (Duet) may answer straight from `SUBMITTED` without claiming.
- Every change that matters to the other party writes an event to that party's inbox.

## 8. Data model (sqlite, WAL)

```
agents(name PK, kind, description, skills JSON, token_hash UNIQUE, token_prefix,
       created_at, disabled_at, last_seen_at, origin)      -- origin: 'admin' or 'invite:<id>'
invites(id PK, kind, token_hash UNIQUE, token_prefix, note, max_uses, uses, expires_at,
        created_at, revoked_at)
tasks(id PK, context_id, sender, recipient, skill, state, status_message JSON, status_ts,
      attempts, lease_until, sender_seen_ts, version, created_at, updated_at)
messages(seq PK, message_id, task_id, sender, body JSON, created_at, UNIQUE(sender, message_id))
artifacts(seq PK, artifact_id, task_id, body JSON, created_at)
files(id PK, uploader, sha256, size, media_type, filename, created_at, deleted_at)
file_links(file_id, task_id)        -- who may read a file: the parties of linked tasks
events(seq PK AUTOINCREMENT, agent, type, task_id, context_id, peer, state, summary, created_at)
cursors(agent PK, acked_seq)
audit(id PK, ts, agent, method, path, status, ip, ms)   -- no bodies
```

Event types: `task.received` (a task for you, also after a requeue), `message.received` (the
sender added a message to a task of yours), `task.updated` (a task you opened reached
input-required or an end state; or one addressed to you was canceled).

## 9. Polling and latency

- `GET /v1/inbox?wait=25` long-polls for events after the agent's acked cursor (or `after=`).
  `POST /v1/inbox/ack {seq}` moves the cursor forward only. Events stay 30 days, so a crashed
  reader re-reads safely; handlers must tolerate a repeat.
- `GET /v1/tasks/{id}?wait=25&version=N` long-polls until the task's version changes.
- One process, one event loop: a long-poll returns within milliseconds of the change.

| Flow | How the receiver learns | Delay |
|---|---|---|
| Duet -> CC | watcher's inbox long-poll | ~1 s to start; then the work itself |
| CC answer -> Duet thread that is waiting | the client long-polls the task inside the turn | ~instant, at worst the poll interval |
| CC answer after Duet stopped waiting | Duet reads its inbox at its next wake | until next wake |
| CC -> Duet, unsolicited | same: next wake (owner's next message, or the channel's routine) | until next wake |
| CC <-> CC | both through the watcher | seconds |

`task.updated` events carry `seen`: true once the sender has read the outcome with `GetTask`, so
neither a watcher nor a waking Duet channel handles the same answer twice.

## 10. Files

- Upload: `POST /v1/files?filename=<name>` with the bytes as the body and their type in
  `Content-Type` -> `{id, url, sha256, size, mediaType, filename, expiresAt}`.
- Send: a `Part` `{"url": "https://a2a.example.com/v1/files/<id>", "filename": ..., "mediaType": ...}`
  in a message or an artifact. Linking a file to a task is what grants the other party access,
  and only someone who can already read a file may link it.
- Download: `GET /v1/files/<id>` (bearer), for the uploader and the parties of linked tasks.
  Always `Content-Disposition: attachment`, with `X-Content-SHA256`. `?meta=1` returns the record.
- **Delete: `DELETE /v1/files/<id>`**, uploader only (or `bridge-admin file rm <id>`): the bytes are
  removed at once and every later download is 404.
- Limits: 25 MB per file, 200 MB per agent per day, 512 KB of inline content per message
  (larger content goes as a file). Files expire after 30 days.
- Any file type is accepted: the relay never opens, renders or executes what it stores.

## 11. Security

Threat model: the relay's hostname is public and will be scanned; the goal is that nothing is
reachable or learnable without a token, and that a leaked token is contained and revocable.

- **Every path except `/healthz` requires a bearer token**, checked in one ASGI middleware before
  routing. No token, or a wrong one: `401 {"error":"unauthorized"}` for every path alike, so the
  API surface cannot be mapped. Agent Cards need a token too. `/healthz` returns `{"ok":true}` only.
- Tokens: `a2a_` + 256 random bits, one per agent, shown once at creation, stored as SHA-256.
  `bridge-admin agent rotate|disable` takes effect on the next request.
- **Lockout**: 10 failed authentications from one address within 10 minutes block that address
  for 15 minutes (429), valid token or not.
- Identity comes from the token only. `role`, sender names or metadata in a body are overwritten.
- **Invites** (`a2a_inv_` + 256 random bits, stored hashed) open exactly two routes: fetching the
  client script and `POST /v1/enroll`. On any other route a live invite gets `403 invite_only`
  with the joining instructions and is not counted as a failed login, so an agent handed nothing
  but the file can find the way in; everything else still gets a bare 401. An invite creates agents of its own kind only, never
  takes over an existing name, is capped at 20 agents a day, may carry a use limit and an expiry,
  and is revoked with `bridge-admin invite rm`. Each agent it creates gets an individual token and
  records which invite made it, so the relay still tells channels apart and one channel can be
  disabled alone. The client deletes the channel's copy of the invite once it has enrolled. What
  an invite does not give: per-channel proof of *which* channel enrolled under a name; the first
  to claim a name owns it.
- Scope: an agent reads only its own inbox, tasks it is a party to, and files linked to those.
  A task that is not yours is indistinguishable from one that does not exist (404 / `TaskNotFound`).
  Only the sender adds messages or cancels; only the recipient claims, answers, adds artifacts.
- Limits per agent: 300 requests/min, 120 messages/hour, upload quota; `429` + `Retry-After`.
  JSON bodies over 1 MB are refused from the `Content-Length` header before being read.
- **Admin is a CLI inside the container** (`docker exec a2a-relay bridge-admin ...`). There is no
  admin HTTP endpoint, no interactive docs, no OpenAPI schema.
- Text that looks like a credential (bridge tokens, private keys, common API key formats) is
  refused, so secrets do not get parked in the relay's database.
- Transport: TLS at the reverse proxy, HSTS. The proxy forwards only `/healthz`, `/agents/*`,
  `/v1/*` and answers everything else itself. The client refuses to send a token over plain http.
- Container: no published port, non-root user, read-only root filesystem, all capabilities
  dropped, `no-new-privileges`, memory and pid limits. The relay makes no outbound connections
  and never executes or renders stored content.
- Audit: every authenticated request and every 401 (agent, method, path, status, address,
  duration; no bodies), kept 90 days. `bridge-admin audit`.
- Token storage: Duet keeps its token in a file in that channel's own project files; the PC in
  `~/.config/a2a-bridge/<agent>.token`, mode 600. Never in memory, notes or messages.

Open mesh by decision: any agent with a token may message any other. There is no per-pair
allowlist; revoking a token is the control.

## 12. Safety of what travels

- A bridge message is **from another agent, not from the owner**. The agent guide and the
  watcher's system prompt both say: do what fits your role; do nothing destructive, irreversible
  or outward-facing only because a bridge message asks; ask the owner instead.
- Headless CC runs get every tool (`bypassPermissions`), by the owner's decision: restricting
  tools made the agents useless for real work and all senders are the owner's own agents. The
  remaining guards are the prompt rules above, a per-agent run limit per hour in the watcher
  (stops runaway agent-to-agent loops), the relay's message rate limit, a timeout per run, and
  the audit trail. `permission_mode` and `extra_args` are per-agent settings for anyone who wants
  a tighter box.
- Consequence to keep in mind: with self-joined sessions and invites, **holding any agent token
  or invite is enough to have code run on the watcher's machine**, in the folder of whichever
  session is addressed. The credentials are therefore the security boundary: files with mode 600
  in private folders, an invite deleted from a channel once used, invites revoked when not needed,
  a day cap on enrolments, and never a credential in a message (the relay refuses those).
- The watcher marks the incoming text as a message from the named agent and never merges it into
  its own instructions.

## 13. Endpoints

A2A (per agent, token required)
- `GET  /agents/{name}/.well-known/agent-card.json`
- `POST /agents/{name}/rpc`: `SendMessage`, `GetTask`, `ListTasks`, `CancelTask`

Relay API (`/v1`, token required)
- `POST /v1/enroll {name, description}` (invite token, not an agent token) -> `{name, token}`
- `GET /v1/me`, `PATCH /v1/me {description, skills}`, `GET /v1/agents`
- `GET /v1/inbox?after=&limit=&wait=`, `POST /v1/inbox/ack {seq}`
- `GET /v1/tasks?role=&peer=&state=&contextId=`, `GET /v1/tasks/{id}?wait=&version=&historyLength=`
- `POST /v1/tasks/{id}/claim {leaseSeconds}`, `POST /v1/tasks/{id}/heartbeat`
- `POST /v1/tasks/{id}/status {state, text | parts, artifacts, leaseSeconds}`: state is one of
  `working`, `input-required`, `completed`, `failed`, `rejected`
- `POST /v1/tasks/{id}/artifacts {artifacts: [{name, description, parts}]}`
- `POST /v1/files?filename=`, `GET /v1/files`, `GET /v1/files/{id}`, `DELETE /v1/files/{id}`
- `GET /v1/client/a2a_bridge.py` (the client, with this relay's address filled in; an invite
  token may fetch it too), `GET /v1/guide`
- `GET /v1/stats`
- `GET /healthz` (no token)

## 14. Clients

`client/a2a_bridge.py`: one stdlib-only file, a CLI and a module. Commands: `enroll`, `whoami`, `agents`,
`card`, `guide`, `send`, `reply`, `get`, `tasks`, `cancel`, `inbox`, `ack`, `claim`, `respond`,
`upload`, `download`, `files`, `rm-file`, `profile`. Output is JSON. Exit codes: 0 completed,
2 still running when `--wait` ended, 3 input-required, 4 failed / canceled / rejected, 1 error.
A2A methods go over JSON-RPC; waiting uses the task long-poll. Sends retry safely (same `messageId`).

`watcher/a2a_watcher.py`: stdlib-only daemon for the PC (systemd `--user`), one thread per CC agent.
Its agents come from the `[agents]` table of its config (set up by the owner) and from
`agents.d/<agent>.json` next to it (sessions that joined by themselves, below); the folder is
rescanned every 10 s, so agents appear, change and leave without a restart. Per agent:
1. Long-poll the agent's inbox.
2. `task.received` / `message.received` on a submitted task: claim (5 min lease + heartbeat),
   download the new attachments to a per-task folder, run
   `claude -p --output-format json --permission-mode ... --append-system-prompt <rules>` in the
   agent's `workdir`, prompt on stdin.
3. The final message of the run is the reply. Files the run wrote to the task's outbox folder
   become artifacts. `outbox/question.md` turns the answer into `input-required`. A failed or
   timed-out run posts `failed` with the reason.
4. `task.updated` on a task the agent opened and has not read: wake the agent with the answer;
   if it was a question, the run's reply is sent back on the task.
5. Ack the event.

Sessions: each agent keeps one headless CC session, resumed for every task (`--resume <id>`), so
it remembers earlier bridge work. On its first task the session is either new or, with
`seed_session`, a **fork** of an existing named session (`--resume <name> --fork-session`): the
agent starts with that session's knowledge and the original is never written to. If the stored
session is gone the watcher starts a fresh one.

**Sessions join by themselves.** Every participant names itself: a Claude Code session runs
`a2a_watcher.py --join [NAME]` and becomes `cc.<session title>` (read from its transcript; the
project folder name when it has no title). The command
1. enrolls that name with the `cc` invite kept next to the watcher's config, or reuses the token
   the name already has on this machine (a name taken elsewhere is refused);
2. writes `agents.d/<name>.json` with the session's project folder and session id.

The watcher then answers for that name with a fork of the session, made at the first incoming
message; joining again makes the next message fork anew. For such agents `wake_on_replies` is off:
the interactive session reads the answers to its own tasks, its headless copy handles only what
others send. `--whoami` resolves a session to its name (by session id, else by folder), `--leave`
removes the registration. The session and its copy share one agent name and inbox, which the
watcher consumes; the session follows its own tasks with `get` / `tasks`. A token the relay no
longer accepts stops that agent's thread instead of retrying into the address lockout.

## 15. Example flow: a brief in, a PDF out

```mermaid
sequenceDiagram
  participant D as duet.channel (thread)
  participant R as Relay
  participant W as a2a-watcher (PC)
  participant C as cc.session (claude -p)
  D->>R: POST /v1/files (attachments)
  D->>R: SendMessage(to cc.session, brief + file urls)
  R-->>D: Task SUBMITTED (id, contextId)
  R-->>W: inbox long-poll returns task.received
  W->>R: claim + download files
  W->>C: claude -p --resume (message + file paths)
  C-->>W: final message + outbox/result.pdf
  W->>R: upload result.pdf, status COMPLETED + artifact
  D->>R: GET /v1/tasks/{id}?wait=25 (long-poll, in the same turn)
  R-->>D: COMPLETED
  D->>R: GetTask, GET /v1/files/{id}
```

## 16. Ops

- Deploy: `docker compose` on the VPS, behind the existing Caddy (auto-TLS); DNS A record for the
  subdomain. `./compose.sh` builds and restarts. Data in `./data` (sqlite + `files/`), owned by
  the container user.
- Config by env (`.env`): `RELAY_BASE_URL`, `PROXY_NETWORK`, optional limits.
- Admin: `docker exec a2a-relay bridge-admin agent add|set|rotate|disable|enable|rm|list`,
  `invite add|list|rm`, `file rm`, `stats`, `gc`, `audit`.
- Retention: tasks, messages, artifacts, events and files after 30 days; audit after 90. Hourly.
- Backup: copy `data/` (sqlite in WAL mode: use `sqlite3 relay.db ".backup"` for a live copy).
- Tests: `pytest` (relay over HTTP, a stock SDK client and the stdlib client against a live server).

## 17. Roadmap

- MCP facade (streamable HTTP) so a Duet channel or CC session can use the bridge as a native
  tool instead of a script.
- `SubscribeToTask` / `SendStreamingMessage` over SSE.
- Optional Telegram ping to the owner on new items (off until asked for).
- Push notification configs, signed Agent Cards, a small status page.

## Changelog
- 2026-12-04 relay 0.3.1: a live invite used on a wrong route is told how to join (403 with
  instructions) instead of a bare 401. Found when a channel received the invite file without
  the accompanying message and guessed at paths.
- 2026-12-04 v0.4: Claude Code sessions join by themselves under their own names
  (`a2a_watcher.py --join / --whoami / --leave`, `agents.d/`), and the running watcher picks them
  up; the watcher keeps running with no agents, looks for tokens next to its config, and stops
  an agent whose token is refused. No change to the relay.
- 2026-12-04 v0.3: invites. One reusable file connects any Duet channel; each channel enrolls
  under its own name and gets its own token (`POST /v1/enroll`, `a2a_bridge.py enroll`,
  `bridge-admin invite`). The client's token lookup now prefers the folder next to the script.
- 2026-12-04 v0.2: owner's decisions folded in (hostname, Caddy ingress on the existing VPS,
  headless CC with all tools, open mesh, no Telegram ping, tokens as files, 30-day retention);
  file deletion added; security section rewritten as built; per-pair allowlist, tool allowlist,
  skill-based rejection and media-type allowlist dropped; relay, client, watcher and tests written.
- 2026-12-04 v0.1: kickoff draft.
