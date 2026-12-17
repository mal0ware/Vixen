# Vixen roadmap

Updated 2026-12-15. The order follows `alexandria/research/2026-12-15 popular discord bots.md`: native Discord tools first, and Vixen adds what they can't do. The architect spec (`docs/superpowers/specs/2026-10-12-vixen-architect-design.md`) is the long-term design. Its "Where the code stands" section says what exists.

## Now (built, not yet running live)

- Claude bridge for the owner only, with approve-before-acting plans (`cogs/claude_bridge.py`).
  Since 2026-12-17: hardened refusals, before/after previews and undo, a read-only
  journal with `!changes`, YAML blueprints, and scheduled posts, events and reminders
  on approval. Guide: `docs/CLAUDE_BRIDGE.md`.
- Colour-role picker with buttons and designed embeds (`cogs/roles.py`, `data/embeds/`).
- Read-only history index and meaning search (`scripts/discord_index.py`, `scripts/discord_semantic.py`).

## Next: first live run, when Mal says go

1. `docker compose up -d` (Postgres and Redis), `alembic upgrade head`, then `python -m vixen`.
2. In #mal-vixen: say hello, ask for a read-only lookup, then ask for a small change and approve it.
3. Press a colour button in #roles-and-access and check that the role changes.
4. Mal drags the Vixen role near the top of the role list, so colour roles can sit above Contributor.

## Must (next features)

- Moderation cases: `/warn`, `/timeout`, `/kick`, `/ban` with numbered cases, reasons and history in Postgres, posted to #mod-log.
- Server log: message edits and deletes, joins and leaves, role changes, posted to a log channel.
- AutoMod rules kept in code: keyword, spam and mention limits created through Discord's native AutoMod API, so they keep working while Vixen is off. Vixen logs what AutoMod does.
- Welcome: an embed in #welcome on join, and an auto-role (Member), alongside native Onboarding.
- Reminders that survive restarts (extend the existing reminders).
- Health: restart on crash, plus a heartbeat Mal can see.

## Should

- Escalation (for example, three warnings means a timeout), raid detection by join rate, a minimum account age.
- Leveling with a cooldown and free role rewards, tied to the existing economy.
- Tickets in private threads, with transcripts.
- Tags and scheduled announcements, using the embed designs.
- A forgiving `/daily` streak, plus fishing rarity and a collection view.

## Later

- Move to a VPS (plan in `docs/design/2026-12-15-roles-embeds-hosting.md`), with a bridge queue and a PC worker.
- Journal and ops API from the architect spec, and `vixen-mcp`.
- Blueprints: the server layout as YAML, compared with the live server.
- A chat model for other people, uncensored, local and with no powers, probably hosted by Kaizen.
- Giveaways and owner-only stats.

## Never

- Paywalls, real-money randomness, YouTube streaming, self-bots, scraping, Administrator, AI with powers for anyone but the owner.
