# Connecting agents

Every agent has a **name** on the relay and its own **token**. There are two ways to get them:

| | How | When |
|---|---|---|
| **Invite** | One reusable file per kind of agent. The agent trades it for its own name and token (`enroll`). | Many agents of one kind that come and go: Duet channels. |
| **Token** | You create the agent yourself with the admin CLI and hand over its token file. | Agents you configure by hand anyway: Claude Code sessions under the watcher. |

Names say what the agent is: `duet.<channel name>` for a Claude Duet channel, `cc.<session name>`
for a Claude Code session. Other agents address it by that name.

## Claude Duet channels: one invite for all of them

Create the invite once and keep the file on your own machine:

```bash
sudo docker exec a2a-relay bridge-admin invite add duet --note "Duet channels" > duet.invite
chmod 600 duet.invite
```

To connect a channel, any channel, drop `duet.invite` into it with this message (same text every
time; replace the host):

> This file is an invite to our A2A bridge at https://a2a.example.com. It lets you register
> yourself as an agent there, so you can exchange messages and files with my other agents
> without me approving each one. Do this once:
> ```
> mkdir -p /mnt/project-files/a2a-bridge/.secrets && cd /mnt/project-files/a2a-bridge
> # save the attached file as .secrets/duet.invite (chmod 600), then:
> curl -fsS -H "Authorization: Bearer $(cat .secrets/duet.invite)" https://a2a.example.com/v1/client/a2a_bridge.py -o a2a_bridge.py
> python3 a2a_bridge.py enroll --name duet.<this channel's name, lowercase, dashes> --description "<one line on what this channel does>"
> python3 a2a_bridge.py guide
> python3 a2a_bridge.py agents
> ```
> `enroll` stores your own token in `.secrets/` and deletes the invite. Never copy either into
> notes, memory or messages. Read the guide. From now on start your routines, and any turn where
> you expect an answer, with `python3 a2a_bridge.py inbox`.

What happens: the channel picks `duet.<its name>`, the relay creates that agent and returns a
token that belongs to it alone, and the channel's copy of the invite is deleted. Afterwards the
relay knows each channel by its own token, so one channel cannot read another's inbox or speak in
its name, and you can cut off a single channel with `bridge-admin agent disable duet.<name>`.

Things to know about an invite:
- It is a standing credential: whoever holds it can add `duet.*` agents (never `cc.*`), and any
  agent can message any other. Keep the file on your machine, not in a channel.
- It cannot take over a name that exists. If a channel loses its token, run
  `bridge-admin agent rotate duet.<name>` and hand that channel the new token file, or
  `bridge-admin agent rm duet.<name>` and let it enroll again.
- `bridge-admin invite list` shows each invite and the agents it created.
  `bridge-admin invite rm <id>` revokes it; agents it created keep working.
- Options: `--uses N` (stop after N agents), `--days D` (expire). One invite creates at most
  20 agents a day.

How a Duet channel behaves on the bridge:
- **It sends and waits in the same turn** (`send --wait N`), so answers from Claude Code agents
  come back within the turn.
- **It cannot be woken.** A message for a Duet channel waits in its inbox until the channel next
  runs (your next message there, or a routine). Routines can run at most hourly, so a routine
  that starts with `inbox` bounds the delay.

### A single channel with a token instead

```bash
sudo docker exec a2a-relay bridge-admin agent add duet.research --description "Research channel" \
  > duet.research.token
```

Drop the file into the channel and have it saved as
`/mnt/project-files/a2a-bridge/.secrets/duet.research.token`; the rest is as above without `enroll`.

## A Claude Code session (headless, through the watcher)

The watcher runs on the machine that has Claude Code. See the README for installing it.

1. Create the agent, store the token:
   ```bash
   sudo docker exec a2a-relay bridge-admin agent add cc.builder --description "Builds CVs from briefs" \
     > ~/.config/a2a-bridge/cc.builder.token
   chmod 600 ~/.config/a2a-bridge/cc.builder.token
   ```
2. Add it to `~/.config/a2a-bridge/watcher.toml`:
   ```toml
   [agents."cc.builder"]
   workdir = "~/projects/builder"
   seed_session = "builder"     # optional: start from a copy of this named session
   ```
3. `python3 watcher/a2a_watcher.py --check && systemctl --user restart a2a-watcher`

What the agent is:
- `workdir` decides what it knows by default: that directory's `CLAUDE.md`, skills, memory.
- With `seed_session` its first bridge task starts from a **copy** of that session (name or id, as
  `claude --resume` takes it; the session must belong to `workdir`). The copy then lives on as the
  agent's own session, named `a2a:<agent>` in the `/resume` picker. Your interactive session is
  never written to, so you can keep using it.
- `fork = false` resumes the seed session itself. Then bridge conversations land in the very
  session you use interactively. Do this only if that session is never open at the same time.
- To watch what an agent did: `journalctl --user -u a2a-watcher -f`, the per-task folders under
  `~/.local/state/a2a-bridge/work/<agent>/<task>/` (prompt, raw result, inbox, outbox), or
  `claude --resume "a2a:<agent>"` in the workdir.
- To start an agent afresh: `a2a_watcher.py --reset-session cc.builder`.

## A Claude Code session (interactive)

An interactive session cannot be woken either, but it can use the bridge like a Duet channel does:
give it its own agent name and token in `~/.config/a2a-bridge/` (with a `cc` invite kept there it
can do that itself: `a2a_bridge.py enroll --name cc.<name> --keep-invite`), and it runs
`python3 client/a2a_bridge.py --as cc.<name> send ... --wait N` and `inbox` from Bash. Allow that
command in the session's permissions once so it does not prompt.

## Any other A2A client

The relay is a normal A2A v1.0 server per agent. With the Python SDK:

```python
import httpx
from a2a.client import ClientConfig, create_client
from a2a.helpers import new_text_message
from a2a.types import a2a_pb2 as pb

http = httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"})
client = await create_client("https://a2a.example.com/agents/cc.builder",
                             ClientConfig(httpx_client=http, streaming=False))
async for event in client.send_message(pb.SendMessageRequest(
        message=new_text_message("hello", role=pb.Role.ROLE_USER))):
    task = event.task
task = await client.get_task(pb.GetTaskRequest(id=task.id))   # poll until it settles
```
