# Vixen on a small VPS (Hetzner): deploy kit, not deployed yet

The plan and its reasons are in `docs/design/2026-12-15-roles-embeds-hosting.md`.
This folder is the runnable part. Nothing has been bought or deployed; each step
below is Mal's to start.

| File | What it is |
|---|---|
| `bootstrap.sh` | One-time hardening of a fresh Ubuntu 24.04 server: a `vixen` user, key-only SSH, ufw, automatic updates, fail2ban, Docker, Tailscale |
| `docker-compose.yml` | Postgres, Redis, a one-shot `migrate`, and Vixen. No published ports, read-only bot container, memory cap, rotated logs |
| `vixen.env.example`, `db.env.example` | Secrets templates. The real files live in `/etc/vixen/`, mode 600, never in git |
| `vixen.service` | systemd unit that runs the stack at boot |
| `backup.sh` | Nightly `pg_dump`, kept for 7 days |

## Steps

1. **Rent the server** (Mal): Hetzner Cloud, the smallest shared x86 plan, Ubuntu 24.04, with his SSH key added. Check the current price first; it has been about 4 to 5 EUR a month.
2. **Harden it**: `scp deploy/hetzner/bootstrap.sh root@SERVER:` then `ssh root@SERVER bash bootstrap.sh "$(cat ~/.ssh/id_ed25519.pub)"`.
3. **Tailscale**: on the server, `sudo tailscale up` (Mal opens the login link). Check `ssh vixen@<tailscale-name>` works from the PC, then close public SSH: `sudo ufw delete allow OpenSSH`.
4. **Code**: `sudo -u vixen git clone https://github.com/mal0ware/Vixen /opt/vixen`.
5. **Secrets**: make a new bot token in the Developer Portal (this also cancels the PC's copy). Then:
   ```
   sudo cp /opt/vixen/deploy/hetzner/vixen.env.example /etc/vixen/vixen.env
   sudo cp /opt/vixen/deploy/hetzner/db.env.example /etc/vixen/db.env
   sudo chmod 600 /etc/vixen/*.env && sudoedit /etc/vixen/vixen.env /etc/vixen/db.env
   ```
   Use the same database password in both files.
6. **Stop Vixen on the PC** (`scripts\start_local.ps1 -Stop`). Two copies on one token both answer.
7. **Start**: `sudo cp /opt/vixen/deploy/hetzner/vixen.service /etc/systemd/system/ && sudo systemctl enable --now vixen`.
8. **Check**: `docker compose -f deploy/hetzner/docker-compose.yml ps` and `... logs -f vixen`. Then in #mal-vixen, run `/help`.
9. **Backups**: `crontab -e` as `vixen`, then add the line from the top of `backup.sh`.

## What stays on the PC

The Claude bridge. The server has no Claude sign-in, so `CLAUDE_BRIDGE=off` there.
The PC-side worker that answers bridge requests over Tailscale is the next piece
of code (see the design doc).

## Updating

`cd /opt/vixen && git pull && sudo systemctl restart vixen`. The `migrate` service
applies new migrations before the bot starts.
