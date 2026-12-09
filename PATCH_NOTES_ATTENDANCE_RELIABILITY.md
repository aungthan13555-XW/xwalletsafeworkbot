# X-WALLET attendance and discipline extension

Base source: uploaded `NEXBITSAFEWORKBOT_ATTENDANCE_RELIABILITY_FIX(1).zip`.

## Scope
- Preserved the existing Bot A check-in/check-out, activity, return, timeout,
  missing-check-in, and X-WALLET event-push flows.
- Changed the checkout group label from `Nexbit-Safe` to `X-WALLET`.
- Added monthly discipline counters for late arrivals, timeout alerts,
  approved leave days, deducted points, and early departures.
- Added `/monthly_stats` in the configured late/discipline group.
- Added message de-duplication and an append-only event history.
- Monthly counters roll over by Yangon calendar month; historical months are
  retained rather than deleted.
- Added DATA_DIR / Railway Volume storage support and one-time migration of
  legacy attendance and registered-user JSON files when the destination is empty.

## Important integration limits
- Configure `DATA_DIR` to the exact Railway Volume mount path.
- Telegram does not deliver messages authored by unrelated bots to another bot.
  This code directly records messages sent using its configured LATE_BOT_TOKEN
  and can process human messages visible to that bot. A different bot's
  leave-approval notification needs source-side forwarding/webhook integration.
- Leave days are only counted when the alert text explicitly identifies an
  approved leave. The exact leave-approval message format was not included in
  the supplied project/screenshots, so the classifier deliberately avoids
  treating every "未打卡" notice as a leave day.

## Files changed
- `bot.py`
- `XWALLET_INTEGRATION_SETUP.txt`
- `PATCH_NOTES_ATTENDANCE_RELIABILITY.md`

No requirements, Procfile, attendance.json, or other application files were changed.
