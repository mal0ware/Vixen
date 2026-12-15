# Vixen Architect — Claude operates Discord servers through Vixen

_Design spec · 2026-10-12 · revised 2026-12-13 (§4a) · status checked against the code 2026-12-15 (see "Where the code stands" below)_

## Where the code stands (2026-12-15)

This spec is the long-term design. What exists today is smaller and was built first because Mal wanted to talk to Vixen directly.

| Spec piece | State on 2026-12-15 |
|---|---|
| §4a talking to Claude from Discord | **Built, narrower**: `cogs/claude_bridge.py`. Only `OWNER_USER_ID` reaches Claude (Mal decided no allowlist for now). There is no `CLAUDE_ALLOWED_USERS` and no `CLAUDE_CHANNELS` yet; the bridge answers his DMs and @mentions anywhere. Everyone else gets one fixed chat reply. |
| Claude's side | **Different from §3**: no `vixen-mcp` and no ops API yet. Vixen runs a headless `claude -p` call on the PC, in Alexandria, with MCP servers and skills turned off. Claude returns JSON: a reply and optional typed actions. |
| Plans (Phase 2) | **Partly built**: twelve typed actions, an Approve/Cancel button only the owner's ID can press, writes limited to `CLAUDE_MANAGED_GUILDS`. Administrator is refused, and so is emoji. No stored plans or preconditions yet. |
| `/claude off` (§4a.8) | Built as plain text: "claude off" / "claude on" from the owner. |
| Journal (§5) | **Not built.** A read-only REST indexer (`scripts/discord_index.py`, SQLite with full-text search) and meaning search (`scripts/discord_semantic.py`) cover searching history for now. |
| Phase 3 blueprints | **Not built.** MΛL's server was laid out once by a one-off script on 2026-12-14. Colour roles and embed designs are in `data/` and `src/vixen/services/`. |
| Hosting (§9) | **Not done.** Vixen runs only on the PC. `docs/design/2026-12-15-roles-embeds-hosting.md` compares Hetzner with Oracle Always Free and splits the bridge so Claude credentials stay on the PC. |
| Hard refusals (§4) | Partly enforced: no Administrator, managed servers only, owner-only approval. Ownership transfer and deleting the server are not actions at all. |

Changed decisions:
- **One bot.** The separate Claude Discord-plugin bot was dropped. Two connections on one token would both answer, and Mal wanted to talk to Vixen itself.
- **Vixen does not hold Administrator** in MΛL's server. Mal re-invited it with Manage Server, Roles, Channels, Messages and Webhooks only. So it can't give out permissions it lacks, and it can't arrange roles above its own.

## 1. Intent

**Outcome.** Mal can manage the full lifecycle of his personal and themed Discord
servers by talking to Claude (Claude Code / Claude Desktop on his own machine):
see everything about a server, investigate trouble, design roles, build or
clean up whole servers — and Claude carries every change out **through Vixen**.

**Who it's for.** One operator: Mal, the owner of every managed server.

**Success looks like.**
- "This week was troublesome, fix that" → Claude returns an evidence-backed
  incident report (who, what, message links) and a sized response plan
  (timeouts / bans with durations, slowmode, rule rewrites, permission fixes);
  Mal approves some or all; Vixen executes and records why.
- "Make me an Event Host role" → Claude proposes least-privilege permissions,
  hierarchy position, and candidate members; one approval applies it.
- "Spin up a lo-fi music server" → a full build (roles, categories, channels,
  rules, self-roles, intro gate, emojis, AutoMod, welcome screen) previewed as
  a diff, applied in one go.
- Server safety comes from *structure* (permissions, gates, filters), not from
  trusting members to behave.

**Explicit non-goals.**
- **No open AI path from Discord.** Claude answers in Discord only to Mal and
  to the specific people Mal adds by user ID (§4a). Roles never grant access.
  Every other Discord message reaches Claude only as *data*.
- **Claude is not Vixen's engine.** Vixen will get its own conversational
  engine later; this spec leaves a seam for it and nothing more.
- **No paid infrastructure.** Hosting must be $0/month.
- Configuring third-party bots' own dashboards (out of reach of Discord's API).

## 2. Constraints that shaped the design

| Constraint | Consequence |
|---|---|
| Owner-only, security-sensitive | The ops API is reachable only from Mal's machine over a private network. Discord is a command channel only for user IDs on the allowlist (§4a), never by role. |
| Claude reads member messages | Prompt injection is a real attack. Content from anyone not on the allowlist is evidence, never instructions. Every write needs Mal's approval, and a hard-refuse list is enforced server-side. |
| Journal must run 24/7 | Needs an always-on host → Oracle Cloud Always Free (ARM, $0). |
| Host may blip | Journal backfills on reconnect; gaps are tolerable. |
| Disk must stay small forever | Tiered retention: raw messages roll off; counts and events stay. |
| Discord can't add bots via API | Bot onboarding = generated least-privilege invite links + a checklist. |

## 3. Architecture

```
 Mal's PC                                    Oracle Always Free (ARM)
┌───────────────────────────┐   Tailscale   ┌──────────────────────────────────────┐
│ Claude Code / Desktop      │  (private,   │  Vixen process                         │
│   │ stdio                  │   WireGuard) │   ├─ existing cogs (economy, etc.)     │
│   ▼                        │              │   ├─ journal  (gateway listeners,      │
│ vixen-mcp  (thin client)   │ ──HTTPS+key─▶│   │            backfill, retention)    │
│   - tool schemas           │              │   ├─ ops API  (aiohttp, bound to the   │
│   - no Discord token       │              │   │            tailscale IP only)      │
│   - no safety logic        │              │   ├─ planner / applier (Phase 2+)      │
└───────────────────────────┘              │   └─ guard    (hard-refuse rules)       │
                                            │  Postgres 16 · Redis 7                 │
                                            └──────────────────────────────────────┘
```

**Units and their single jobs**

| Unit | Lives in | Does | Depends on |
|---|---|---|---|
| `journal` | `src/vixen/journal/` | Records gateway events into Postgres; backfills after downtime; runs rollup + retention. | discord.py, db |
| `inspect` | `src/vixen/inspect/` | Pure functions turning Discord objects + journal rows into plain read models (overview, layout, member profile, permission explanation, health findings). | journal models |
| `opsapi` | `src/vixen/opsapi/` | aiohttp web app inside the bot process. Auth, request validation, routes to `inspect` (reads) and `plans` (writes). | inspect, plans, guard |
| `plans` (Phase 2+) | `src/vixen/plans/` | Builds a **Plan** (ordered list of typed operations + preconditions), stores it, applies it, records outcomes. | guard, discord.py |
| `guard` | `src/vixen/guard.py` | Hard-refuse rules checked at plan *and* apply time. | — |
| `blueprints` (Phase 3) | `src/vixen/blueprints/` | Blueprint schema + intent→permission compiler + blueprint↔live diff. | plans |
| `vixen_mcp` | `src/vixen_mcp/` (separate entry point `vixen-mcp`) | MCP stdio server; one tool ≈ one ops API route; formats responses for Claude. | `mcp` SDK, aiohttp client |

Why the token and the rules live server-side: if the PC-side client is ever
misused, it still can't do anything the ops API won't allow, and it never holds
the Discord token.

**Why not let the MCP server call Discord directly?** It would put the bot
token on the laptop, duplicate safety logic in two places, and couldn't read
the journal without exposing Postgres. One authority (Vixen) is simpler.

## 4a. Talking to Claude from Discord (added 2026-12-13)

> As built, only the owner is allowed; rules 1 to 3 describe the later allowlist. See "Where the code stands".

Mal can talk to Claude through Vixen, by DM or in a server channel. Access is
decided by **user ID only**:

1. **Allowlist, not roles.** `CLAUDE_ALLOWED_USERS` is a list of Discord user
   IDs. `OWNER_USER_ID` is always on it. Nobody else is on it until Mal adds
   them. Roles, permissions, server ownership, nicknames and display names are
   never checked, so being given a role (by anyone, including a compromised
   moderator) grants nothing.
2. **DMs.** Vixen passes a DM on to Claude only if the sender's ID is on the
   allowlist. Any other DM gets no reply and is not passed on.
3. **Server channels.** Two checks, and both must pass: the channel is in
   `CLAUDE_CHANNELS` (channel IDs Mal turns on one at a time), and the sender's
   ID is on that channel's allowlist (by default, only the owner). The bot must
   be @mentioned or replied to. Everyone else in the channel is ignored, and
   their messages are never treated as instructions, even when quoted.
4. **Who can change the lists.** Only Mal, from his own machine (`.env` or an
   ops API route). There is no Discord command that adds people, so nobody can
   talk their way onto the list.
5. **What allowlisted people can do.** Ask questions and ask for read-only
   lookups. Anything that changes a server is still a Plan, and only Mal can
   apply it: from Claude on his machine (always-ask) or with a Discord
   Approve button that answers to `OWNER_USER_ID` and nobody else. Other
   allowlisted people can see a plan but not apply it.
6. **Context isolation.** Each allowlisted person gets their own conversation.
   One person's chat never shows up in another's.
7. **Logged.** Every message passed to Claude, and every refusal, is written to
   `journal_events` as kind `claude_inbound` with the sender ID and channel.
   Checks 1 to 3 run in Vixen before anything reaches Claude, so Claude never
   decides who is allowed.
8. **Kill switch.** `/claude off` (owner ID only) stops all inbound messages at
   once.

New config: `CLAUDE_ALLOWED_USERS`, `CLAUDE_CHANNELS` (each channel ID with its
own allowlist).

## 4. Security model

1. **Network.** Ops API binds to the Tailscale interface only (`OPS_BIND_HOST`),
   never `0.0.0.0`. Oracle's security list exposes no inbound ports except SSH.
2. **Auth.** A long random `OPS_API_KEY` (bearer) shared between Vixen and
   `vixen-mcp` via env/`.env`, never committed. Constant-time comparison.
3. **Owner binding.** Every guild operation verifies `guild.owner_id ==
   OWNER_USER_ID`. Vixen refuses to operate on servers Mal doesn't own.
4. **Two-step writes (Phase 2+).** Write tools only *create a Plan* (returns a
   human-readable preview + `plan_id`). A separate `apply_plan(plan_id)` tool
   executes. `apply_plan` is configured as **always-ask** in Claude's
   permission settings, so Mal's approval is enforced by the client, not by
   Claude's judgment. Plans expire after 30 minutes and record preconditions
   (e.g. role position, current overwrites); apply aborts if live state drifted.
5. **Hard-refuse list (`guard`)**, enforced even with approval: transferring
   ownership; granting `Administrator` to any role or member; editing or
   removing Vixen's own role/permissions; actions against `OWNER_USER_ID`;
   deleting a guild. Destructive ops (channel/role delete, ban with message
   purge) are flagged `destructive` and shown separately in the preview.
6. **Prompt-injection posture.** Journal content returned to Claude is wrapped
   and labeled as member-authored data; tool descriptions state it is evidence
   only. Combined with (4) and (5), the worst a hostile message can do is get
   itself reported.
7. **Audit.** Every ops API call (read or write) is logged with structlog;
   every applied operation becomes a `journal_events` row of kind
   `vixen_action` with the plan id and stated reason.

## 5. The journal

### 5.1 What is recorded

Gateway intents added: `members` (privileged — enable in Developer Portal),
`moderation`, `auto_moderation_execution`; `message_content` is already on.

| Source | Stored as |
|---|---|
| message create | `journal_messages` row |
| message edit (raw) | `journal_events` `message_edit` with before/after text (before taken from `journal_messages` if present), and row updated |
| message delete / bulk delete (raw) | `journal_events` `message_delete` with original text if we had it |
| member join / leave / update (roles, nick, timeout) | `journal_events` |
| ban / unban | `journal_events` |
| AutoMod action | `journal_events` `automod_hit` (rule, matched content) |
| audit log entries (moderator actions) | `journal_events` `audit` (deduped by audit entry id) |
| channel / role create / update / delete | `journal_events` |

Not stored: attachment bytes (only filename, size, content-type), embeds,
link previews, DMs, bot-authored messages (except Vixen's own actions).

### 5.2 Tables

```
journal_messages            -- Tier 1, rolling window, PARTITIONED BY RANGE (message_id)
  message_id   bigint  PK   -- snowflake; encodes created time → no timestamp column
  guild_id     bigint
  channel_id   bigint
  author_id    bigint
  content      text         -- TOAST-compressed (lz4) automatically when long
  attachments  jsonb  NULL  -- [{name,size,type}]
  reply_to_id  bigint NULL
  flags        smallint     -- bit flags: edited, deleted, has_mentions_everyone, ...
  index (guild_id, author_id, message_id), (channel_id, message_id)

member_daily_stats          -- Tier 2, forever
  guild_id, user_id, channel_id, day date   PK(all four)
  messages, edits, deletes, automod_hits    integer

journal_events              -- Tier 3, forever
  id bigserial PK, guild_id, kind text, at timestamptz,
  actor_id NULL, target_id NULL, channel_id NULL, data jsonb
  index (guild_id, at), (guild_id, target_id, at)

incidents / incident_evidence   -- Phase 2; evidence copies message text permanently

journal_cursors             -- backfill bookkeeping
  channel_id PK, guild_id, last_message_id, updated_at

journal_settings            -- per guild
  guild_id PK, enabled bool, notice_posted_at NULL
```

Partitioning: `journal_messages` is range-partitioned on `message_id` using
**weekly** snowflake boundaries (`(unix_ms − DISCORD_EPOCH) << 22`). A
maintenance task creates the next two weeks' partitions ahead of time.

### 5.3 Lifecycle (one daily maintenance task)

1. **Roll up**: for each fully elapsed UTC day not yet rolled up, aggregate
   `journal_messages` + edit/delete/automod events into `member_daily_stats`
   (idempotent upsert; a `rollup_done` marker per day in `journal_events`).
2. **Retire**: drop any weekly partition whose newest possible message is older
   than `JOURNAL_RETENTION_DAYS` (default **30**) and whose days are rolled up.
   Messages cited by an incident were already copied into `incident_evidence`.
   Dropping a partition is O(1) and leaves no bloat.
3. **Budget**: compute journal size (`pg_total_relation_size`); if above
   `JOURNAL_BUDGET_MB` (default 500) log a warning and surface it in the
   `storage_status` tool and the health check.

Retention is one global setting in v1 (per-guild retention is deferred; the
earlier "per-server setting" idea is not needed while every server is Mal's).

### 5.4 Backfill after downtime

On `on_ready` (and reconnects), for each journaled text channel the bot can
read: page `channel.history(after=last_message_id)` up to a cap
(`JOURNAL_BACKFILL_MAX=2000` per channel), insert with `ON CONFLICT DO
NOTHING`, advance the cursor. Also pull audit log entries since the newest
stored `audit` event. Deletions that happened while offline are unrecoverable
and accepted. Backfill runs as a background task with gentle pacing so it
never starves the gateway.

### 5.5 Sizing (busy personal server ≈ 50 members, 2k msgs/day)

Tier 1 ≈ 25 MB steady (rolling) · Tier 2 ≈ 3 MB/yr · Tier 3 < 1 MB/yr →
under 50 MB per server at steady state. Oracle's 200 GB is never a concern;
the budget check exists to catch bugs, not growth.

### 5.6 Privacy

Each journaled server gets a line in its rules: _"Messages are logged for
moderation and kept for 30 days."_ Vixen can post it (Phase 4) or Mal adds it.
A `forget_member` operation (Phase 2) erases a user's rows across all tiers.

## 6. Capabilities by phase

### Phase 1 — Eyes (read-only; this is the first implementation plan)

Ops API read routes + MCP tools:

| MCP tool | Returns |
|---|---|
| `list_servers` | Servers Vixen is in that Mal owns: name, id, member count, journal on/off. |
| `server_overview` | Members (humans/bots), boost level, verification level, content filter, channel/role counts, 7-day activity summary, newest joins. |
| `server_layout` | Categories → channels with type/topic/slowmode/NSFW and permission overwrites; roles in hierarchy order with members count and permissions in plain English. |
| `find_members` | Search by name / role / joined-since / inactive-since; paged. |
| `member_profile` | Roles, join date, account age, timeouts/bans history, message counts by channel (7d / 30d / all-time from stats), recent deleted/edited messages, AutoMod hits. |
| `explain_permissions` | "Who can do X in #channel?" or "What can @member do in #channel?" — the computed effective permissions with the reason chain (role → overwrite). |
| `health_check` | Findings with severity and a plain-English fix suggestion (see below). |
| `activity` | Journal query: messages by channel/member/time window/text match, events by kind; capped and paged; content labeled as member-authored. |
| `audit_log` | Recent moderator/admin actions merged from Discord + journal. |
| `storage_status` | Journal size, oldest message retained, partitions, backfill status. |

`health_check` rules (v1): non-owner roles with Administrator; roles/@everyone
that can mention everyone/here; bots with more permissions than needed
(Administrator, Manage Server/Roles without reason); private-looking channels
(`staff`, `mod`, `admin`, `log`) visible to @everyone; @everyone able to
create invites / manage webhooks / embed links in rules-type channels;
verification level `none`/`low`; explicit content filter off; no AutoMod
rules; empty roles; channels with no messages in 60 days; Vixen's role not
above the roles it would need to manage.

Also in Phase 1: Oracle deploy (`deploy/oracle/` compose with Vixen + Postgres
+ Redis, ARM images), Tailscale setup runbook, Developer Portal intents
checklist, `.mcp.json` example for Claude Code.

### Phase 2 — Hands (writes, via Plans)

Plan operations: `timeout(member, duration, reason)`, `kick`, `ban(member,
delete_messages_seconds, reason)`, `unban`, `set_slowmode(channel, seconds,
until?)`, `lock_channel` / `unlock_channel`, `purge(channel, filter)`,
`create_role` / `edit_role` / `move_role` / `assign_role` / `remove_role`,
`set_overwrite(channel, target, allow/deny)`, `edit_channel`, `create_automod_rule`,
`notify_member(dm text)`. Timed actions (slowmode-until, temporary role)
are scheduled with the same poller pattern as reminders.

Tools: `propose_actions(server, operations[], reason)` → preview + `plan_id`;
`apply_plan(plan_id)` (always-ask); `plan_status`; `open_incident` /
`incident_report` (stores cited evidence); `design_role(description)` returns
a proposed role spec (least-privilege permissions + position + candidates) as
a plan; `forget_member`.

The "fix this week" flow is Claude composing `activity` + `member_profile` +
`audit_log` + `health_check` into a report, then a single `propose_actions`.
No special server-side "fix" endpoint — the judgment stays with Claude and Mal.

### Phase 3 — Builder (blueprints)

A YAML blueprint describes: roles (ordered, with permission **intents** such as
`read`, `chat`, `voice`, `moderate_chat`, `manage_events`), categories and
channels with visibility intents (`everyone_read_only`, `members_only`,
`staff_only`, `gated_until: intro`), rules text, self-role menus, intro gate,
emojis (image paths/URLs), AutoMod rules, onboarding/welcome screen, and a
`bots:` list (name, invite permissions, role placement). The compiler turns
intents into concrete permission bits with safe defaults always applied;
`export_blueprint(server)` reverse-engineers a live server; `plan_blueprint`
diffs blueprint vs live into an ordinary Plan. Saved blueprints become themes.
Runtime cogs added: self-role menus (persistent views), intro gate (grant role
after a post in #introductions), verification button.

### Phase 4 — Voice

`post_as_vixen(channel, content | embed)` and `pin` as plan operations.
A `persona` config (tone, emoji use) is the seam for Vixen's future engine.

## 7. Error handling

- Ops API returns typed errors (`not_owner`, `not_found`, `forbidden_by_discord`,
  `guard_refused`, `plan_expired`, `precondition_failed`, `rate_limited`) that
  `vixen-mcp` turns into plain sentences for Claude.
- Discord 429s are handled by discord.py; long-running applies report progress
  per operation and stop at the first failure, returning what was done and
  what wasn't (no silent partial success).
- Journal writes never block event handling: listeners enqueue to an
  in-process bounded queue drained by one writer task in batches; on overflow,
  drop oldest message rows and count drops (events are never dropped).
- If Postgres is down, the bot keeps running its other cogs; the journal pauses
  and backfill closes the gap later.

## 8. Testing

- Service/unit tests against real Postgres per the existing `conftest.py`
  pattern: partition math, rollup idempotency, retention selection, backfill
  cursor logic, guard rules, health-check rules (fed constructed fakes of
  guild/role/channel objects), permission explanation.
- Ops API tests with `aiohttp` test client: auth, owner binding, routing,
  error shapes.
- `vixen-mcp` tests against a stub ops API.
- Phase 2+: plan building / precondition checks with fakes; one manual
  smoke checklist against a throwaway test server before any real one.
- CI: existing ruff + pytest workflow covers new packages.

## 9. Hosting runbook (summary; full steps land in Phase 1)

1. Oracle Cloud Always Free signup (card for verification only) → Ampere A1
   VM, 1–2 OCPU / 6–12 GB, Ubuntu 24.04. Keep usage modest; the journal's
   steady work keeps it out of the idle-reclaim zone.
2. Install Docker + Tailscale on the VM and on Mal's PC (free personal plan).
3. `deploy/oracle/docker-compose.yml` runs Vixen + Postgres + Redis; Postgres
   and Redis bound to localhost only.
4. Developer Portal: enable **Server Members** and **Message Content** intents.
5. In each managed server: drag Vixen's role to the top.
6. On Mal's PC: add `vixen-mcp` to Claude's MCP config with `OPS_URL`
   (tailscale address) and `OPS_API_KEY`; set `apply_plan` to always-ask.

## 10. New config

`OWNER_USER_ID`, `OPS_BIND_HOST`, `OPS_PORT` (default 8787), `OPS_API_KEY`,
`JOURNAL_RETENTION_DAYS` (30), `JOURNAL_BUDGET_MB` (500),
`JOURNAL_BACKFILL_MAX` (2000). Client side: `OPS_URL`, `OPS_API_KEY`.

New dependencies: `mcp` (client-side package only). Ops API uses the
already-present `aiohttp`.

## 11. Open items (decide during planning, not blockers)

- Whether existing economy/game cogs keep running on the same Vixen instance
  (default: yes, unchanged).
- Exact blueprint YAML schema (Phase 3 spec addendum).
