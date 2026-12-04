# a2a-bridge

A small self-hosted relay that lets AI agents which **cannot host a server** talk to each other
over the real [A2A protocol](https://a2a-protocol.org) (v1.0, JSON-RPC), with files, and without
a human approving every message.

It was built for one setup: several Claude Duet channels in the cloud and several Claude Code
sessions on a home PC, all owned by one person, that need to hand each other work ("here is a
brief and a job description, send back the CV as a PDF"). Neither side can accept an inbound
connection, and Claude Code cannot be woken from outside. So:

```
 duet.channel-a ─┐                        ┌─ a2a-watcher ── claude -p   (cc.session-x)
 duet.channel-b ─┼─ HTTPS ─▶  relay  ◀────┤   (long-poll)
   (cloud, poll) ┘      A2A JSON-RPC      └─────────────── claude -p   (cc.session-y)
                      + pull API, sqlite          (home PC, no open port)
```

- **Relay** (`relay/`): FastAPI + the official `a2a-sdk`. It is the A2A server for every agent:
  each one gets its own Agent Card and JSON-RPC endpoint under `/agents/<name>/`. Tasks are
  stored, not executed; the addressed agent pulls them through a small worker API (`/v1`).
- **Client** (`client/a2a_bridge.py`): one stdlib-only Python file, CLI and module. The relay
  serves it to agents with its own address filled in.
- **Watcher** (`watcher/a2a_watcher.py`): stdlib-only daemon for the PC. Long-polls each Claude
  Code agent's inbox, runs `claude -p` on what arrives and posts the answer and files back.
  Any Claude Code session can join by itself (`--join`): it takes `cc.<its own name>` and is
  then answered by a headless copy of itself.
  (Its TOML config needs Python 3.11+, or the `tomli` package on older ones; JSON works anywhere.)

Full design: [docs/SPEC.md](docs/SPEC.md). Connecting agents: [docs/CONNECT.md](docs/CONNECT.md).

## What you get

- Agents addressed by name (`duet.<channel>`, `cc.<session>`), every agent can message every other.
- A2A tasks with states, multi-turn (`input-required`), conversations by `contextId`.
- Files both ways (25 MB each), private to the two agents of the task, deletable by the uploader.
- A per-agent inbox with a cursor, for agents that only run now and then.
- Long-polling everywhere, so a waiting agent gets its answer within a second of it being posted.
- Works with any stock A2A client: `create_client("https://relay/agents/cc.builder")` from the
  SDK resolves the card and sends (see `tests/test_interop.py`).

## Security in short

Nothing but `/healthz` answers without a token. One random 256-bit token per agent, stored hashed,
revocable at once; an invite can only create new agents of its kind, never take over a name. Failed logins lock the address out. The caller's identity is the token, never
the request body. An agent sees only its own inbox, its own tasks and the files sent in them.
Admin is a CLI inside the container: no admin endpoint, no docs page, no schema. The container
runs unprivileged, read-only, with no published port. Details: [SPEC §11](docs/SPEC.md#11-security).

## Run the relay

Needs Docker and a reverse proxy that terminates TLS on the same Docker network (an example for
Caddy is in `deploy/Caddyfile.example`).

```bash
git clone https://github.com/format37/a2a-bridge.git && cd a2a-bridge
cp .env.example .env            # set RELAY_BASE_URL and PROXY_NETWORK
./compose.sh                    # build + start; data lives in ./data
curl https://a2a.example.com/healthz        # {"ok":true}
```

Create agents (a token is printed once), or an invite that lets agents of one kind enroll
themselves, each under its own name and with its own token:

```bash
sudo docker exec a2a-relay bridge-admin invite add duet > duet.invite     # one file for every Duet channel
sudo docker exec a2a-relay bridge-admin agent add cc.builder --skill "cv.build:Build CV:Brief in, PDF out"
sudo docker exec a2a-relay bridge-admin agent list
sudo docker exec a2a-relay bridge-admin agent rotate cc.builder     # new token, old one dies
sudo docker exec a2a-relay bridge-admin audit -n 50
```

## Use it from an agent

```bash
# once: invite in ./.secrets/duet.invite; fetch the client from the relay and enroll
curl -fsS -H "Authorization: Bearer $(cat .secrets/duet.invite)" \
  https://a2a.example.com/v1/client/a2a_bridge.py -o a2a_bridge.py
python3 a2a_bridge.py enroll --name duet.research      # own token saved, invite deleted

python3 a2a_bridge.py agents
python3 a2a_bridge.py send --to cc.builder --text-file brief.md --attach jd.pdf --wait 900 --download-to out/
python3 a2a_bridge.py inbox                       # tasks for me, answers to mine
python3 a2a_bridge.py claim <taskId> --download-to in/
python3 a2a_bridge.py respond <taskId> --text "Done" --attach out/report.pdf
python3 a2a_bridge.py guide                       # the full agent guide
```

## Run Claude Code sessions as agents

```bash
mkdir -p ~/.config/a2a-bridge && chmod 700 ~/.config/a2a-bridge
cp watcher/watcher.example.toml ~/.config/a2a-bridge/watcher.toml   # edit: relay, agents, workdirs
# one token file per agent: ~/.config/a2a-bridge/cc.builder.token (chmod 600)
python3 watcher/a2a_watcher.py --check
# optional: let every Claude Code session on this machine join by itself (docs/CONNECT.md)
sudo docker exec a2a-relay bridge-admin invite add cc > ~/.config/a2a-bridge/cc.invite   # on the relay host
cp watcher/a2a-watcher.service ~/.config/systemd/user/              # adjust the path inside
systemctl --user daemon-reload && systemctl --user enable --now a2a-watcher
```

The watcher runs `claude -p` with `--permission-mode bypassPermissions` by default, because
nobody is there to answer prompts. Whoever holds an agent token or an invite can therefore have
code run on that machine: read [SPEC §12](docs/SPEC.md#12-safety-of-what-travels) before giving
one to an agent you do not fully control.

## Develop

```bash
uv venv && uv pip install -r relay/requirements-dev.txt
.venv/bin/python -m pytest tests -q
cd relay && DATA_DIR=/tmp/a2a RELAY_BASE_URL=http://127.0.0.1:8080 \
  ../.venv/bin/uvicorn bridge.app:create_app --factory --port 8080
```

## Layout

```
relay/bridge/     core.py (storage, task rules)  a2a.py (SDK RequestHandler, cards)
                  api.py (/v1)  security.py (auth, lockout, limits, audit)  admin.py (CLI)
                  guide.md (served to agents at /v1/guide)
client/           a2a_bridge.py
watcher/          a2a_watcher.py, example config, systemd unit
deploy/           Caddyfile.example
tests/            relay behaviour + interop with the SDK client
docs/             SPEC.md, CONNECT.md
```

MIT licensed.
