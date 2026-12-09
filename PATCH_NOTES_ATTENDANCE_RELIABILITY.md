# X-WALLET Work Bot — monthly discipline additions

## Base source
`NEXBITSAFEWORKBOT_ATTENDANCE_RELIABILITY_FIX(2).zip` (the backup uploaded by the user).

## Only intended code file changed
- `nexbitsafeworkbot/bot.py`

## Added
- Persistent `discipline_stats.json` under `DATA_DIR`.
- Monthly counters: late, early leave, activity timeout, approved leave days, deducted points.
- Checkout notice includes the agreed X-WALLET monthly statistics layout and `YYYY/M月` period.
- Leave type `one` is recorded as exactly one approved leave day.
- Approved leave date is excluded from existing missed-check-in alerts.
- Admin commands `/leaveapproved`, `/deduct`, and `/monthly_stats`.
- Event IDs prevent the same command/shift event from being counted twice.
- Monthly totals roll over naturally at Yangon month change; prior month/event history remains stored.
- Existing attendance and registered-user JSON files are migrated to DATA_DIR only if the persistent target does not exist.

## Not changed
- Telegram Bot initialization and polling flow.
- Main Bot token / late Bot token setup.
- Existing check-in/check-out logic except the requested checkout notification and early-leave counter.
- Activity buttons, limits, shift definitions, X-WALLET HTTP push integration, and Procfile.
- No additional Telegram polling thread, polling lock, or restart-recovery code was added.

## Cross-bot leave approval limitation
The Rest-Bot approval message is sent by a different Telegram bot. The Bot API does not deliver one bot's messages to another bot. The admin `/leaveapproved` command is provided as the safe recording path. Full automatic approval sync requires a server-to-server event from the Rest-Bot.


## Railway restart recovery additions
- Added `runtime_state.json` in DATA_DIR for active check-ins, active activities,
  per-shift activity counters, and activity timeout flags.
- Writes snapshots atomically using a temporary file, flush/fsync, and replace.
- Saves state after Check In, activity start, Return, Check Out, and timeout.
- Restores in-progress check-ins and activities at startup.
- Recalculates the remaining activity timeout from the original activity start
  time instead of restarting the full allowed break duration.
- Added a per-Volume OS file lock so overlapping processes sharing the same
  Railway Volume cannot poll the same main BOT_TOKEN simultaneously.
- Kept exactly one Telegram polling entry point. `LATE_BOT_TOKEN` remains a
  send-only bot and is not started as a second poller.
- Added outer recovery for polling calls that return/raise; Telegram 409 logs
  explicitly indicate that a duplicate process outside the shared Volume lock
  must be stopped.
- Corrected checkout notification newline escaping so the message displays
  as separate lines.

## Deployment notes and limits
- Set DATA_DIR to the actual Railway Volume Mount Path (`/app/data` in the
  user's shown configuration), attach that Volume to this service, and use
  one Railway replica.
- The file lock coordinates only processes sharing the same mounted Volume.
  It cannot prevent a second machine/service with a different Volume from
  using the same Telegram token.
- The first deployment cannot recover a currently active shift that existed
  only in the previous process memory; after this version saves the first
  runtime snapshot, later restarts can restore it.
- Python syntax compilation and a local runtime-state JSON round-trip test
  passed. A live Railway restart / Telegram integration test has not been run.
