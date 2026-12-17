# Going live on the PC: checklist for Mal

About 15 minutes. Each step says how to tell it worked. Stop at the first one that
doesn't, and paste what you see to Claude.

## Before you start (one time, Discord settings)

1. **Drag the Vixen role up.** In MΛL's server: Server Settings > Roles. Drag "Vixen" above Owner, Admin and Moderator, just under sigbot and skibidi. Vixen can only manage roles below its own, and the colour roles, level rewards and timeouts all depend on this.
2. **Give Vixen three more permissions** (optional, but they fill gaps): on the Vixen role, turn on **Timeout Members**, **Manage Threads** and **Create Private Threads**. Without them, spam is deleted but nobody is timed out, and closed tickets are archived rather than locked.
3. **Staff permissions**: the note pinned in #mal-vixen says where to give Admin and Moderator kick, ban and timeout.

## Start

4. Open Docker Desktop and wait until it says "Engine running".
5. In PowerShell:
   ```powershell
   cd "$HOME\Github Stuff\Vixen"
   powershell -ExecutionPolicy Bypass -File scripts\start_local.ps1
   ```
   The first run creates `.venv` and installs packages, which takes a few minutes. It should end with `Vixen started (pid ...)`.
6. Health check:
   ```powershell
   .venv\Scripts\python.exe scripts\health.py
   ```
   It should end with `0 fail`. Warnings about optional permissions are fine.
7. In Discord, Vixen should show as online.

## Turn the features on (in #mal-vixen; your user ID is the only one allowed)

8. `/setup modlog channel:#mod-log`
9. `/setup welcome channel:#welcome role:Member`
10. `/setup automod enabled:True`, then `/automod sync`. Server Settings > AutoMod should list three "Vixen: ..." rules.
11. `/setup levels enabled:True`, and optionally `/levels reward level:5 role:Contributor`.
12. `/setup tickets channel:#help-desk staff_role:Moderator`, then run `/ticket panel` in #help-desk.
13. `/setup show` lists all the settings at once.

## Smoke test (2 minutes)

14. **Claude**: in #mal-vixen, type `@Vixen what channels are in this server?` Expect a short answer. Then try `@Vixen make a text channel called scratch in TECH`. Expect a plan with Approve and Cancel buttons. Press **Cancel**.
14b. **Undo**: ask `@Vixen make a text channel called scratch`, press **Approve**, then **Undo** on the result and approve the undo plan. The channel should be gone. The full guide is `docs/CLAUDE_BRIDGE.md`.
14c. **Journal**: in a DM to Vixen, send `!changes`. Expect a "What changed" report by DM. (Run `.venv\Scripts\python.exe -m alembic upgrade head` once first.)
15. **Colours**: in #roles-and-access, press a colour button. Expect a private "Your name colour is now ..." reply, and your name changes colour. Press it again to remove it.
16. **Ticket**: in #help-desk, press "Open a ticket", then "Close ticket" inside it. The transcript should appear in #mod-log.
17. **Help**: `/help` should list everything under plain category names.

## Stop or restart

- Stop: `scripts\start_local.ps1 -Stop`
- Restart after pulling new code: `scripts\start_local.ps1 -Restart`
- Logs: `logs\vixen.log` and `logs\vixen.log.err`

## If something fails

| Symptom | Likely cause |
|---|---|
| `Docker is not running` | Docker Desktop isn't open yet |
| Health: schema not at head | Run `.venv\Scripts\python.exe -m alembic upgrade head` |
| Vixen offline, error mentions intents | Developer Portal > Bot: turn on Message Content and Server Members |
| Buttons say "This interaction failed" | Vixen isn't running, or it crashed (see the log) |
| Colour button says "My role has to be above" | Step 1 |
| Claude replies "Claude call failed" | Run `claude` once in a terminal to check you're signed in |
