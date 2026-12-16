# Economy and games commands audit

Branch `v7-economy-polish`, 2026-12-16. Scope: the economy, shop, use,
robbery, fishing, lottery, leaderboard, games, reminders, attendance and
snipe cogs and their services. 22 commands; the 14 hybrid ones exist both
as a slash command and a prefix command, so 36 entry points in all.

Regression tests: `tests/unit/test_economy_audit.py` (no Postgres or
Redis needed). `tests/services/test_concurrency.py` checks the row locks
against real Postgres and has not been run yet (needs Postgres on 5433).

## Shared fixes (affect many commands)

| # | Severity | Bug | Fix |
|---|---|---|---|
| S1 | Critical | Balances were read and written without a row lock. Two commands at once (two `/buy`, a `/rob` and a `/coinflip`, two robbers on one target) read the same balance and both spent it, or overwrote each other's credit. | `economy.lock_user` reads the user row with `SELECT ... FOR UPDATE` and `populate_existing`; `change_cash` uses it. Inventory removals lock the item row. |
| S2 | High | The cooldown read the lock's TTL, then set it: two commands sent together both saw no lock and both passed. | `cooldown.try_acquire` claims the lock with `SET NX`, then stretches its TTL along the same 1/3/5 s curve. |
| S3 | Medium | `users.cash` is a 32-bit INTEGER. A credit past 2,147,483,647 failed in Postgres with a raw error and no reply. | `change_cash` raises `BalanceOverflowError`; `/work`, `/coinflip`, `/dice`, `/slots` answer with a message. |
| S4 | Medium | The bot allowed every mention type. Prefix replies echo user text (an item key containing a backtick closes the code span around it), so a reply could ping @everyone or a role if the bot has that permission. | `VixenBot` sets `AllowedMentions(everyone=False, roles=False, users=True)`. User pings (rob target, lottery winner) still work. |

## Per command

| Command | Cog | What it does | Verdict |
|---|---|---|---|
| `/profile` `!profile` | economy | Cash, bank, item count, account age | ok (it creates a user row for anyone looked up, including bots; harmless) |
| `/work` `!work` | economy | Earn 25-125 cash | ok after S1-S3 |
| `/coinflip` `!coinflip` | economy | 50/50, wins the wager or loses it | **Critical, fixed.** Funds were only checked on a loss, so a player with 0 cash could bet any amount and keep every win. Now `settle_wager` requires cash >= wager before the outcome applies. |
| `/shop` `!shop` | shop | Show the catalog | ok |
| `/buy` `!buy` | shop | Buy items | ok after S1 (double-spend), S4 (key echoed in error) |
| `/sell` `!sell` | shop | Sell items back | ok after S1: two sells of the last item both paid out |
| `/inventory` `!inv` | shop | List items | ok |
| `/use` `!use` | use | Consume bread/coffee | ok after S1 |
| `/rob` `!rob` | robbery | Steal 10-25% or pay a 10% penalty; padlock blocks | **High, fixed.** Balances read before locking (S1); both rows are now locked lowest id first, which also stops A-robs-B / B-robs-A deadlocks. Service also refuses self-rob. Self and bot targets were already refused in the cog. |
| `/fish` `!fish` | fishing | Payout from a weighted table, needs a rod | ok |
| `/lottery enter` | lottery | Stake tickets | ok after S1 |
| `/lottery pool` | lottery | Show pot | ok (empty pot handled) |
| `/lottery draw` | lottery | Admin: weighted winner takes the pot | **High, fixed.** Two draws at once both paid the pot; an entry made mid-draw was deleted without being counted. Entries are now read `FOR UPDATE` and only the drawn ones are deleted. Draw is weighted by tickets (fair); empty pot refused. |
| `/leaderboard top` | leaderboard | Top 10 by wealth | **Low, fixed.** Display names went into the embed unescaped; now `escape_markdown`. |
| `/leaderboard rank` | leaderboard | Your rank | ok |
| `/dice` `!dice` | games | 2d6, 2/12 pay 10x, 7 pushes | **Critical, fixed.** Same as coinflip: wins and pushes skipped the funds check. |
| `/slots` `!slots` | games | 3 reels, triple pays 25x | **Critical, fixed.** Same as coinflip. |
| `/remind set` | reminders | DM reminder later | **Medium, fixed.** `99999999999d` overflowed `timedelta` and the command died unanswered; now capped at 365 days. `1h30` silently became `1h`; input must now be only tokens. Text over 500 characters failed in Postgres; now refused with a message. |
| `/remind list` | reminders | List pending | **Medium, fixed.** Five 500-character reminders made the reply exceed Discord's 2000-character limit and fail; lines are now shortened and the list capped. |
| `/remind cancel` | reminders | Delete one by id | **Low, fixed.** An id above INTEGER range failed in Postgres; option is now `Range[1, 2^31-1]`. |
| (reminder poller) | reminders | Sends due DMs every 30 s | **Medium, fixed.** Only `Forbidden` was caught: any other Discord error aborted the tick and rolled back every `mark_fired`, so reminders already sent were sent again every 30 s. Uncached users were marked fired without a DM. Now catches `HTTPException` per reminder and falls back to `fetch_user`. |
| `/attendance` `!attendance` | attendance | Post a check-in button for a role | **Low, fixed.** Button label "Check into <role>" could pass Discord's 80-character limit (role names go to 100) and the post failed; label is now shortened. |
| `/snipe_leaderboard` | snipe_cog | Paginated points board | **Low, fixed.** The page modal used `isdigit`, so "²" passed and `int()` crashed it; now `isdecimal`. On timeout the buttons were disabled in memory only and stayed clickable; the message is now edited. |

## Found, not fixed

- **No deferral on any command.** Every reply comes after one Redis call and
  one short DB transaction, well inside Discord's 3-second window, so I did
  not add `defer()`. A slow database would show up as "The application did
  not respond".
- **First-contact race in `get_or_create_user`.** Two commands from a brand-new
  user at the same instant can both INSERT the user row; one fails with an
  IntegrityError. Rare and the user can retry; the fix is a Postgres
  `ON CONFLICT DO NOTHING` insert, which changes every service's first call.
- **Robbery has no real cooldown or risk for a broke thief.** `/rob` uses the
  same 1-5 s anti-spam curve as `/work`, and a thief with 0 cash loses
  nothing on failure. Game design, not a code bug.
- **Attendance doesn't record attendance.** It only stores a UCID once;
  clicking later just says "Already registered". It also logs the UCID, and
  anyone can open a check-in for any role. Needs a product decision.
- **Leaderboard drift.** The Redis score is written before the DB commit, so
  a rolled-back transaction leaves a stale score until the user's next cash
  event. Documented in the service as accepted.
- **Lottery RNG** uses `random` (Mersenne Twister). Fine for a game; switch
  to `random.SystemRandom()` if the pot ever matters.
