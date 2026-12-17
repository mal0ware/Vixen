# Running your servers through Vixen

You ask Vixen for a change, Claude writes a plan, and Vixen carries it out after you press Approve. Only your user ID (`OWNER_USER_ID`) can use any of this. Everyone else gets a chat reply and nothing more.

## Asking

DM Vixen, or @mention it in a server. In a DM, Claude can also read your notes folder. In a server channel it gets no tools, because the reply is public.

You can ask for:

- channels and categories: create, rename, move, set a topic, delete;
- roles: create, edit, delete, give to someone, take away;
- channel permissions for a role, or denies for @everyone;
- a message now, a scheduled message (once or repeating), a server event, or a reminder DMed to you;
- a whole layout, such as "set up a study server with a staff area". Claude answers with a blueprint (see below).

## What you see before anything happens

Each step of a plan lists the IDs it will touch and what changes, for example `name: Member to Members` or `send_messages: inherit to deny`. A step that can't be undone says so. Nothing runs until you press Approve, and only your press counts. A plan too long for one message is shown over several, with the buttons on the last one.

The result message has an Undo button. Undo lives in memory, so a restart of Vixen forgets it. Undo shows its own plan and needs its own Approve. It works once, for 24 hours, and only for the latest plan in that server. If someone changed a field by hand in the meantime, undo leaves that field alone and tells you.

## What Vixen refuses, whatever the plan says

- Any permission beyond everyday ones (talking, reading, threads, reactions, voice). Administrator, Manage Server, Manage Roles, bans, kicks, timeouts, webhooks and the rest stay with you in Server Settings. Vixen checks the permission bit, so alias names can't get past it.
- Giving, taking, editing or deleting a role that has any of those powers, a bot's role, a role above Vixen, a role that restricts people (a Muted role), or a role that can see a private channel.
- Opening a private channel to a new role, or allowing anything to @everyone.
- Changing or posting in the rules, system, community-updates, safety-alerts or AFK channels.
- Ownership transfer, bans, kicks, server settings, webhooks, adding bots.
- Emoji, invisible or direction-changing characters, a value of the wrong type, or anything too long to show in full.

`claude off` (or `!claude off`) stops everything at once: calls in progress, plans already shown, and any undo. `claude on` turns it back on, and the switch survives a restart. Posts already scheduled keep going out while it's off; cancel them with `/schedule cancel` or with Undo.

## Blueprints

A blueprint is a server layout in YAML. Blueprints run in a DM with Vixen, because the plan can name private channels; put the server's name first. To copy a server you can also just ask in a DM ("set up Study like Lab"): Vixen reads the source server's permissions itself. Send `!blueprint` with a `.yaml` file attached (or a ```yaml block```) to get a dry-run plan for that server. For a blueprint, Vixen only adds what's missing; it never edits or deletes. Powers a plan can't grant are left out of roles, and names with emoji are skipped; the plan's Notes list each one. `!blueprint export` (or `!blueprint export <server name>`) DMs you the layout as a file. Its first lines list anything a blueprint can't hold yet, such as permissions set for one member, or announcement and forum channels. To copy a server, export it, check the file, then `!blueprint` it into the other server.

If something is both meant for some roles (`private_to`) and hidden from another (`hidden_from`, or a category's hide), Vixen keeps the hide: in Discord a role's allow would beat another role's deny for a member who has both, so the channel is made private to nobody but Vixen and admins, and the plan says so. Open it by hand afterwards if that's what you want.

```yaml
name: Study group
roles:
  - {name: Tutors, color: "#3FB950", hoist: true}
categories:
  - name: Tutoring
    private_to: [Tutors]        # hidden from everyone but Tutors
    hidden_from: [Newbies]      # or hide it from just these roles
    channels:
      - {name: tutor-chat}
      - {name: notices, read_only: true}
channels:
  - {name: general, topic: Say hi}
  - {name: lounge, type: voice}
```

## The journal and `!changes`

For the servers it manages, Vixen keeps a journal: message counts per channel, joins and leaves, channel and role changes, and a daily layout snapshot. It stores message text only if you set `JOURNAL_KEEP_TEXT=true`. `!changes [days]` DMs you what changed (7 days if you don't say). Claude sees the same report, but only when you DM it.

## Settings

| Setting | Default | What it does |
|---|---|---|
| `OWNER_USER_ID` | none | The one user who can use any of this |
| `CLAUDE_MANAGED_GUILDS` | none | Server IDs plans may change, comma-separated |
| `CLAUDE_BRIDGE` | on | Starting state of the switch (the saved switch wins) |
| `CLAUDE_STATE_FILE` | `data/claude_bridge.json` | Where the switch is saved |
| `JOURNAL_GUILDS` | the managed servers | Servers to keep a journal for |
| `JOURNAL_KEEP_TEXT` | false | Store message text |
| `JOURNAL_KEEP_DAYS` | 30 | Days message text is kept, if stored |
| `JOURNAL_RETAIN_DAYS` | 90 | Days counts and events are kept |

The journal needs one database migration: `.venv\Scripts\python.exe -m alembic upgrade head`.

## Known limits

- A blueprint creates each channel first, then adds its other restrictions (read-only, hides, role denies) as separate steps. If a step fails, or you turn the bridge off part way, Vixen removes what that plan made. If Vixen itself crashes in the middle, it can't: check the new channels' permissions after a crash, or delete them and run the plan again.
- Undo lives in memory, so a restart forgets it.
- If the target server has two roles with the same name and a plan names one of them, the plan is refused; rename one first.
