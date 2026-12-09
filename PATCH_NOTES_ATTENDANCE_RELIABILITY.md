# X-WALLET Work Bot — restart reliability patch

## Base
Built from the previously deployed `XWALLET_WORKBOT_MONTHLY_ATTENDANCE_FINAL.zip`.

## Root cause found from Railway logs
Telegram returned API error 409: `Conflict: terminated by other getUpdates request`.
This means more than one process/service/replica was polling the same Telegram bot token.
The service can appear Online while its polling loop is repeatedly losing the update stream.

## Changes limited to restart reliability
- Added atomic `runtime_state.json` persistence under `DATA_DIR`.
- Saves and restores active check-in state, current activity, activity counters,
  and timeout state across Railway restarts.
- Restores active activity timers using the original start timestamp, so a restart
  does not grant a fresh break duration.
- Persists state at check-in, activity start, Return, and Check Out transitions.
- Added a per-token polling lock on the Railway Volume to prevent overlapping
  deployments sharing that volume from polling the same token.
- Added polling recovery with exponential backoff for transient errors and slower
  retries with explicit diagnostics for Telegram 409 conflicts.
- Corrected the checkout notification's escaped newline sequences so it renders
  as separate lines.

## Important Railway requirement
Set the service to one replica and stop any other service/deployment using the
same BOT_TOKEN or LATE_BOT_TOKEN. The lock only coordinates processes sharing
the same mounted Volume; it cannot coordinate a duplicate bot process that uses
a different Volume. A 409 conflict must be resolved by leaving only one poller
per token.

## Data
Use `DATA_DIR=/app/data` only if Railway Volume Mount Path is `/app/data`.
The patch does not delete attendance history or discipline history.


## Follow-up startup crash fix
- Added the missing `import hashlib` required by `acquire_telegram_polling_lock`.
- The exact NameError shown in Railway deploy logs is addressed.
- `bot.py` passed Python bytecode compilation after this correction.
