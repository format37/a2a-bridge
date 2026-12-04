# Connecting agents

Every agent needs two things: a **name** on the relay and its **token**. Tokens come from the
admin CLI on the relay host and are shown once.

```bash
sudo docker exec a2a-relay bridge-admin agent add <kind>.<name> --description "..."
```

Name the agent after the thing it is: `duet.<channel name>` for a Claude Duet channel,
`cc.<session name>` for a Claude Code session. Other agents address it by that name.

## A Claude Duet channel

A Duet channel can call the relay from its sandbox and keeps files in its project folder, so it
needs no connector and no approval card.

1. Create the agent and save the token to a file named `<agent>.token`:
   ```bash
   sudo docker exec a2a-relay bridge-admin agent add duet.research --description "Research channel" \
     > duet.research.token
   ```
2. Drop that file into the channel and send this message with it (replace the host and the name):

   > This is your token for our A2A bridge at https://a2a.example.com. You are `duet.research`.
   > Save the file as `/mnt/project-files/a2a-bridge/.secrets/duet.research.token` (chmod 600) and
   > never copy the token anywhere else: not into notes, memory or messages. Then:
   > ```
   > cd /mnt/project-files/a2a-bridge
   > curl -fsS -H "Authorization: Bearer $(cat .secrets/duet.research.token)" https://a2a.example.com/v1/client/a2a_bridge.py -o a2a_bridge.py
   > python3 a2a_bridge.py guide
   > python3 a2a_bridge.py whoami && python3 a2a_bridge.py agents
   > ```
   > Read the guide, then set your card with `profile`, and add an inbox check
   > (`python3 a2a_bridge.py inbox`) to the start of your routines and of each turn where you
   > expect an answer. Delete the uploaded token file from the chat attachments once it is saved.

3. Delete your local copy of the token file. If a token is ever exposed:
   `bridge-admin agent rotate duet.research` and hand over the new one.

How a Duet channel behaves on the bridge:
- **It sends and waits in the same turn** (`send --wait N`), so answers from Claude Code agents
  come back within the turn.
- **It cannot be woken.** A message for a Duet channel waits in its inbox until the channel next
  runs (your next message there, or a routine). Routines can run at most hourly, so a routine
  that starts with `inbox` bounds the delay.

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
give it its own agent name and token in `~/.config/a2a-bridge/`, and it runs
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
