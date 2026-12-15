"""Go-live health check: is everything Vixen needs in place? Read-only.

    python scripts/health.py            # all checks
    python scripts/health.py --no-discord

Checks, each PASS / WARN / FAIL:
- .env has a token, OWNER_USER_ID and CLAUDE_MANAGED_GUILDS (values never printed)
- Postgres (5433) and Redis (6380) answer
- the database schema is at the latest Alembic revision
- the token signs in, and Message Content + Server Members intents are on
- Vixen's role in each managed server: no Administrator, has what the features need
- the `claude` CLI is on PATH (for the bridge)
- a running Vixen process (from logs/vixen.pid) and recent errors in logs/vixen.log

Exit code 0 when nothing FAILs.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

RESULTS: list[tuple[str, str, str]] = []


def report(status: str, name: str, detail: str = "") -> None:
    RESULTS.append((status, name, detail))
    print(f"{status:5} {name}" + (f": {detail}" if detail else ""), flush=True)


def env_values() -> dict[str, str]:
    out: dict[str, str] = {}
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    out.update({k: v for k, v in os.environ.items() if k in out or k == "DISCORD_TOKEN"})
    return out


def check_env(env: dict[str, str]) -> None:
    for key in ("DISCORD_TOKEN", "OWNER_USER_ID", "CLAUDE_MANAGED_GUILDS", "GUILD_ID"):
        ok = env.get(key, "").strip() not in ("", "0")
        report("PASS" if ok else "FAIL", f".env {key}", "set" if ok else "missing or 0")


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


def check_services() -> None:
    for name, port in (("Postgres", 5433), ("Redis", 6380)):
        ok = port_open(port)
        report(
            "PASS" if ok else "FAIL",
            f"{name} on {port}",
            "" if ok else "not reachable: run scripts/start_local.ps1",
        )


def check_migrations() -> None:
    if not port_open(5433):
        report("WARN", "schema", "skipped, Postgres is down")
        return
    try:
        cur = subprocess.run(
            [sys.executable, "-m", "alembic", "current"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        heads = subprocess.run(
            [sys.executable, "-m", "alembic", "heads"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        report("WARN", "schema", f"couldn't run alembic: {e}")
        return
    head = (heads.stdout.split() or ["?"])[0]
    current = cur.stdout.strip()
    if head in current:
        report("PASS", "schema", f"at {head}")
    else:
        report("FAIL", "schema", f"not at {head}: run `alembic upgrade head`")


async def check_discord(env: dict[str, str]) -> None:
    import discord

    token = env.get("DISCORD_TOKEN", "")
    if not token:
        report("FAIL", "Discord sign-in", "no token")
        return
    client = discord.Client(intents=discord.Intents.none())
    try:
        await client.login(token)
    except discord.LoginFailure:
        report("FAIL", "Discord sign-in", "token rejected")
        return
    try:
        report("PASS", "Discord sign-in", f"as {client.user}")
        app = await client.http.request(discord.http.Route("GET", "/applications/@me"))
        flags = app.get("flags", 0)
        content = bool(flags & (1 << 18 | 1 << 19))
        members = bool(flags & (1 << 14 | 1 << 15))
        report("PASS" if content else "FAIL", "Message Content intent", "on" if content else "off")
        report("PASS" if members else "FAIL", "Server Members intent", "on" if members else "off")
        managed = {
            int(x) for x in env.get("CLAUDE_MANAGED_GUILDS", "").replace(" ", "").split(",") if x
        }
        for gid in sorted(managed):
            try:
                guild = await client.fetch_guild(gid)
                me = await guild.fetch_member(client.user.id)
            except discord.HTTPException:
                report("FAIL", f"server {gid}", "Vixen isn't in it")
                continue
            perms = discord.Permissions.none()
            for r in me.roles:
                perms.value |= r.permissions.value
            if perms.administrator:
                report(
                    "WARN",
                    f"{guild.name}: Administrator",
                    "Vixen holds it; the plan says it shouldn't",
                )
            need = ["manage_roles", "manage_channels", "manage_messages", "manage_guild"]
            missing = [p for p in need if not getattr(perms, p)]
            report(
                "PASS" if not missing else "FAIL",
                f"{guild.name}: core permissions",
                "ok" if not missing else "missing " + ", ".join(missing),
            )
            nice = ["moderate_members", "manage_threads", "create_private_threads"]
            lacking = [p for p in nice if not getattr(perms, p)]
            if lacking:
                report(
                    "WARN",
                    f"{guild.name}: optional permissions",
                    "missing " + ", ".join(lacking) + " (timeouts, locking tickets)",
                )
    finally:
        await client.close()


def check_claude() -> None:
    path = shutil.which("claude")
    report("PASS" if path else "WARN", "claude CLI", path or "not on PATH; the bridge will fail")


def check_process() -> None:
    pid_file = ROOT / "logs" / "vixen.pid"
    if not pid_file.exists():
        report("WARN", "Vixen process", "not started (no logs/vixen.pid)")
        return
    pid = pid_file.read_text().strip()
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True
        ).stdout
        alive = pid in out
    except OSError:
        alive = False
    report(
        "PASS" if alive else "FAIL",
        "Vixen process",
        f"pid {pid}" + ("" if alive else " not running"),
    )
    log = ROOT / "logs" / "vixen.log"
    if log.exists():
        tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]
        errors = [line for line in tail if '"level": "error"' in line or " ERROR " in line]
        report(
            "PASS" if not errors else "WARN",
            "recent log errors",
            f"{len(errors)} in the last 200 lines",
        )


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--no-discord", action="store_true", help="skip the Discord API checks")
    args = p.parse_args()
    env = env_values()
    check_env(env)
    check_services()
    check_migrations()
    if not args.no_discord:
        asyncio.run(check_discord(env))
    check_claude()
    check_process()
    fails = sum(1 for s, _, _ in RESULTS if s == "FAIL")
    warns = sum(1 for s, _, _ in RESULTS if s == "WARN")
    print(f"\n{fails} fail, {warns} warn, {len(RESULTS) - fails - warns} pass")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
