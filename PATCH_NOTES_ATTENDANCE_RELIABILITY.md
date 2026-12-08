# Bot A attendance integration reliability patch

Base source: `nexbitsafeworkbot(2).zip`

## Changes
- Attendance event payloads now include a unique `event_id`.
- Temporary HTTP/network delivery failures retry up to three times with short backoff.
- Existing Bot A polling, Telegram handlers, break duration limits, JSON attendance persistence, and group notifications remain unchanged.
- `GROUP_CHAT_ID` in Bot A Railway variables must exactly match the Group Chat ID configured in X-WALLET Admin attendance settings.
- `XWALLET_ATTENDANCE_URL` and `ATTENDANCE_INGEST_SECRET` must be configured as described in `XWALLET_INTEGRATION_SETUP.txt`.

No existing `attendance.json` data is changed by this source patch.
