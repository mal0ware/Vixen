# Colour roles, designed embeds, and hosting

Date: 2026-12-15. Status: colour roles and embeds are built and tested (`cogs/roles.py`, `src/vixen/services/color_roles.py`, `src/vixen/services/embeds.py`, `tests/unit/`). Hosting is a plan only, and nothing has been bought.

## Decision summary

- Colour roles use **buttons with text labels, not reactions**. Reactions need emoji, and the server has a no-emoji rule. Buttons also tell the member what changed, in a reply only they can see.
- Picker state lives **in the button's custom_id** (`vixen:color:<role_id>`), so presses keep working after any restart without a database row.
- Pre-designed embeds are **JSON files in `data/embeds/`**. They are checked against Discord's limits and the no-emoji rule, both by the tests and by `scripts/vixen_rest.py check-designs`.
- Roles that must work when Vixen is off should use **Discord's own Onboarding** questions, which run without any bot. Vixen's buttons are for extras.
- Hosting: **move the gateway bot, Postgres and Redis to a small VPS; keep the Claude bridge's brain on Mal's PC.** The VPS never holds Claude credentials.

## Colour roles

- Palette: 12 colours (`PALETTE`), each a role named `Color: <Name>`. They are cosmetic and grant no permissions.
- The picker message has an embed that lists each colour as a role mention (Discord draws each mention in its role's colour, which makes a swatch) and up to 24 buttons plus "Clear colour".
- Picking a colour removes any other colour role. Picking the same colour again removes it. "Clear colour" removes all of them. This logic is `plan_change()`, and it is unit-tested.
- Setup, either way:
  - with the bot running: `/colors setup channel:#roles-and-access` (needs Manage Roles);
  - with the bot off: `python scripts/vixen_rest.py colors-setup --guild "MΛL" --channel roles-and-access`.
- **Role order matters.** A member's name shows the colour of their highest coloured role, so colour roles must sit above Member and Contributor. Vixen can only arrange roles below its own, and its role is low in the list. Until Mal drags the Vixen role near the top (Server Settings > Roles), the colour roles sit at the bottom. For now, Member's own colour was removed so picked colours show for ordinary members. Contributor's amber still wins for contributors.

## Designed embeds

- Format: Discord's embed object, plus some conveniences: hex colours, `footer` as a plain string, and `thumbnail`/`image` as plain URLs. See the docstring in `embeds.py`.
- The checks cover the title (256), description (4096), 25 fields, field name and value (256 and 1024), the 6000 total, and https-only URLs. Pictographic emoji, custom `<:emoji:id>` and `:shortcodes:` are all refused.
- Posting:
  - with the bot running: `/embed post name:<design> channel:#x` (needs Manage Server; autocompletes design names);
  - with the bot off: `scripts/vixen_rest.py embed-post <design> --channel x [--edit MESSAGE_ID]`. `--edit` rewrites an existing Vixen message in place, which keeps links and pins.
- Shipped designs: `welcome`, `rules`, `roles`. On 2026-12-15 they replaced the plain-text posts in #welcome, #rules and #roles-and-access.

## When Vixen is off

| Feature | Bot off |
|---|---|
| Existing embeds, channels, roles | Unaffected (Discord stores them) |
| Colour picker buttons | Press fails with "This interaction failed" |
| Slash commands | Shown but fail |
| Claude bridge | No reply |
| Discord Onboarding role questions | Work (no bot involved) |
| Discord AutoMod rules | Work (no bot involved) |

So while Vixen runs only when the PC is on, anything members rely on should be native (Onboarding, AutoMod). Vixen adds what Discord can't do. Onboarding needs the server's Community setting, which is Mal's decision.

## Hosting plan

### What moves and what stays

| Piece | Where | Why |
|---|---|---|
| Vixen gateway process (all cogs) | VPS | Always online, so buttons and commands always answer |
| Postgres 16 + Redis 7 | VPS (docker compose, as now) | Same compose file, private network only |
| Discord message journal / indexer | VPS | Keeps the index current without the PC |
| Claude bridge brain (`claude -p`, Alexandria) | Mal's PC | Uses his Claude subscription and local files; credentials never leave the PC |
| Approve/apply of Claude plans | VPS (Vixen) | Vixen holds the Discord permissions |

The bridge splits in two. On the VPS, Vixen puts the owner's requests in a small queue. A worker on the PC pulls from the queue over Tailscale, runs Claude, and returns a reply or a plan. If the PC is off, Vixen answers "Claude is offline; your message is queued". Applying a plan still needs Mal's Approve press in Discord.

### Provider and cost (approximate, verify before buying)

- **Hetzner Cloud, smallest shared x86 plan** (2 vCPU, 4 GB RAM, 40 GB disk). It has been about 4 to 5 EUR a month plus VAT, and Hetzner changed prices in 2025 and 2026, so check the current page. This is the first choice: plenty for a discord.py bot plus Postgres and Redis.
- **Oracle Cloud Always Free** (Ampere A1). It costs nothing, but signup and capacity are unreliable, and idle instances can be reclaimed. The 2026-10-12 spec picked it, so it stays the fallback.
- Others with a similar price: DigitalOcean's basic droplet (Kaizen's "Box A") and Vultr. One box can host both Vixen and Kaizen if Kaizen's models run elsewhere.

### Security

- **Token**: kept in `/etc/vixen/vixen.env`, owned by root with mode 600, and read through systemd `EnvironmentFile=` or a compose `env_file`. It is never in the image, git or logs. Mal makes a fresh token when moving to the VPS, which also cancels any copies on the PC.
- **Host**:
  - a non-root `vixen` user;
  - SSH by key only, with password login and root login turned off;
  - `ufw` refuses every incoming connection, and SSH is reachable only over Tailscale;
  - automatic security updates;
  - Postgres and Redis bound to the compose network only, never to a public port.
- **Bridge**:
  - the VPS holds no Claude or Anthropic credentials, and the PC worker makes only outgoing connections over Tailscale;
  - the queue accepts only messages whose author is `OWNER_USER_ID`, and Vixen checks that before anything is queued;
  - plans are limited to `CLAUDE_MANAGED_GUILDS`, and Administrator is never granted;
  - every inbound request and every applied action is logged with the user ID;
  - `claude off` works from Discord.
- **Backups**: a nightly `pg_dump` to a second location (Hetzner Storage Box or the PC over Tailscale), keeping 7 days.

### Steps when Mal says go

1. Mal creates the server in his own Hetzner account. Claude doesn't make accounts or purchases.
2. Lock down the host as above, then install Docker and Tailscale.
3. Clone Vixen, copy `docker-compose.yml`, and put the new token in `/etc/vixen/vixen.env`.
4. Run `alembic upgrade head`, then start the bot as a systemd service with automatic restart.
5. Stop running Vixen on the PC. Two gateway sessions with one token would both answer.
6. Build the queue and the PC worker for the bridge. That is the only new code.
