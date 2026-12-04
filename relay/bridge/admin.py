"""Admin CLI. Runs inside the relay container; there is no admin HTTP endpoint.

    docker exec a2a-relay bridge-admin agent add duet.research --description "..."
"""

from __future__ import annotations

import argparse
import json
import sys

from .config import Settings
from .core import Bridge, BridgeError


def _skills(items: list[str] | None) -> list[dict] | None:
    """--skill id[:name[:description]] (repeatable)."""
    if not items:
        return None
    out = []
    for item in items:
        sid, _, rest = item.partition(":")
        name, _, desc = rest.partition(":")
        out.append({"id": sid, "name": name or sid, "description": desc or name or sid})
    return out


def _token_note(name: str, token: str) -> None:
    print(token)
    print(
        f"# Token for {name}. Shown once: store it in a file with mode 600 and hand it to that agent only.",
        file=sys.stderr,
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="bridge-admin", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    agent = sub.add_parser("agent", help="manage agents and their tokens").add_subparsers(dest="sub", required=True)
    a = agent.add_parser("add", help="create an agent and print its token (once)")
    a.add_argument("name")
    a.add_argument("--description", default="")
    a.add_argument("--skill", action="append", help="id[:name[:description]], repeatable")
    a = agent.add_parser("set", help="change an agent's description or skills")
    a.add_argument("name")
    a.add_argument("--description")
    a.add_argument("--skill", action="append")
    for name, text in (
        ("rotate", "replace the token (the old one stops working at once)"),
        ("disable", "block the agent without deleting anything"),
        ("enable", "undo disable"),
        ("rm", "delete the agent record; its tasks stay until retention"),
    ):
        agent.add_parser(name, help=text).add_argument("name")
    agent.add_parser("list", help="list agents").add_argument("--all", action="store_true")

    inv = sub.add_parser("invite", help="reusable invites: one file lets many agents enrol themselves")
    inv = inv.add_subparsers(dest="sub", required=True)
    a = inv.add_parser("add", help="create an invite for one kind of agent and print its token (once)")
    a.add_argument("kind", help="agents it may create, e.g. 'duet' for duet.*")
    a.add_argument("--uses", type=int, help="stop after this many agents (default: no limit)")
    a.add_argument("--days", type=int, help="expire after this many days (default: never)")
    a.add_argument("--note", default="")
    inv.add_parser("list", help="invites and the agents each one created")
    inv.add_parser("rm", help="revoke an invite (agents it created keep working)").add_argument("id")

    f = sub.add_parser("file", help="manage stored files").add_subparsers(dest="sub", required=True)
    f.add_parser("rm", help="delete a file's bytes for good").add_argument("id")

    sub.add_parser("stats", help="row counts")
    sub.add_parser("gc", help="run retention now")
    t = sub.add_parser("audit", help="recent requests")
    t.add_argument("-n", type=int, default=30)

    args = p.parse_args(argv)
    bridge = Bridge(Settings.from_env())
    try:
        if args.cmd == "agent":
            if args.sub == "add":
                _token_note(args.name, bridge.add_agent(args.name, args.description, _skills(args.skill)))
            elif args.sub == "set":
                print(json.dumps(bridge.update_agent(args.name, args.description, _skills(args.skill)), indent=2))
            elif args.sub == "rotate":
                _token_note(args.name, bridge.rotate_agent(args.name))
            elif args.sub in ("disable", "enable"):
                bridge.set_disabled(args.name, args.sub == "disable")
                print(f"{args.name}: {args.sub}d")
            elif args.sub == "rm":
                bridge.remove_agent(args.name)
                print(f"{args.name}: removed")
            elif args.sub == "list":
                for ag in bridge.list_agents(include_disabled=args.all):
                    flag = " (disabled)" if ag["disabled"] else ""
                    print(
                        f"{ag['name']:<32} a2a_{bridge.agent_token_prefix(ag['name'])}…  "
                        f"last seen {ag['lastSeenAt'] or 'never':<24}  via {bridge.agent_origin(ag['name'])}{flag}"
                    )
        elif args.cmd == "invite":
            if args.sub == "add":
                invite_id, token = bridge.add_invite(args.kind, args.uses, args.days, args.note)
                print(token)
                print(
                    f"# Invite {invite_id}: whoever holds it can create {args.kind}.* agents. Shown once. "
                    f"Revoke with: bridge-admin invite rm {invite_id}",
                    file=sys.stderr,
                )
            elif args.sub == "list":
                for i in bridge.list_invites():
                    state = "revoked" if i["revoked"] else "live"
                    limit = f"/{i['maxUses']}" if i["maxUses"] else ""
                    print(
                        f"{i['id']:<16} {i['kind']}.*  a2a_inv_{i['tokenPrefix']}…  {state}  "
                        f"used {i['uses']}{limit}  expires {i['expiresAt'] or 'never'}  "
                        f"agents: {', '.join(i['agents']) or '-'}"
                    )
            elif args.sub == "rm":
                bridge.revoke_invite(args.id)
                print(f"{args.id}: revoked")
        elif args.cmd == "file":
            print(json.dumps(bridge.delete_file(None, args.id)))
        elif args.cmd == "stats":
            print(json.dumps(bridge.stats(), indent=2))
        elif args.cmd == "gc":
            print(json.dumps(bridge.gc()))
        elif args.cmd == "audit":
            rows = bridge.db.execute(
                "SELECT datetime(ts, 'unixepoch') AS at, agent, method, path, status, ip, ms"
                " FROM audit ORDER BY id DESC LIMIT ?",
                (args.n,),
            ).fetchall()
            for r in reversed(rows):
                print(f"{r['at']}  {r['status']}  {r['agent'] or '-':<28} {r['method']:<6} {r['path']}  {r['ip']} {r['ms']}ms")
    except BridgeError as e:
        print(f"error: {e.message}", file=sys.stderr)
        return 1
    finally:
        bridge.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
