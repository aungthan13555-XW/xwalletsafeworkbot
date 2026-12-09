import json
import os
import threading
import queue
import urllib.request
import urllib.error
import uuid
import time as time_module
import re
import shutil
import hashlib
from datetime import datetime, timedelta, time, date
from zoneinfo import ZoneInfo
import telebot
from telebot.types import ReplyKeyboardMarkup
from collections import defaultdict

# Railway Volume: set DATA_DIR to the volume mount path (for example /data).
# Existing relative JSON files are migrated once when the persistent directory is empty.
DATA_DIR = os.getenv("DATA_DIR") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or os.getcwd()
os.makedirs(DATA_DIR, exist_ok=True)
DATA_FILE = os.path.join(DATA_DIR, "attendance.json")
REGISTER_FILE = os.path.join(DATA_DIR, "registered_users.json")
DISCIPLINE_FILE = os.path.join(DATA_DIR, "discipline_stats.json")
RUNTIME_STATE_FILE = os.path.join(DATA_DIR, "runtime_state.json")

def migrate_legacy_file(filename):
    legacy = os.path.join(os.getcwd(), filename)
    target = os.path.join(DATA_DIR, filename)
    if os.path.abspath(legacy) != os.path.abspath(target) and os.path.exists(legacy) and not os.path.exists(target):
        try:
            shutil.copy2(legacy, target)
            print(f"✅ Migrated {filename} into persistent DATA_DIR")
        except Exception as exc:
            print(f"⚠️ Could not migrate {filename}: {exc}")

migrate_legacy_file("attendance.json")
migrate_legacy_file("registered_users.json")

ATTENDANCE = defaultdict(lambda: defaultdict(dict))
REGISTERED_USERS = set()

# Monthly discipline counters. Monthly buckets roll over naturally at Yangon midnight
# on the first day of each month; prior months and event history are never deleted.
DISCIPLINE = {"months": {}, "events": [], "seen_messages": []}
DISCIPLINE_LOCK = threading.RLock()

def _month_key(dt=None):
    return (dt or now()).strftime("%Y-%m")

def _empty_discipline_record():
    return {"late": 0, "timeout": 0, "leave_days": 0, "points": 0, "early_leave": 0, "leave_dates": []}

def load_discipline():
    global DISCIPLINE
    try:
        if os.path.exists(DISCIPLINE_FILE):
            with open(DISCIPLINE_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                DISCIPLINE = {
                    "months": loaded.get("months", {}),
                    "events": loaded.get("events", []),
                    "seen_messages": loaded.get("seen_messages", [])
                }
        DISCIPLINE.setdefault("months", {}).setdefault(_month_key(), {})
        save_discipline()
        print("✅ Monthly discipline records loaded")
    except Exception as exc:
        print("❌ Failed to load discipline records:", exc)

def save_discipline():
    with DISCIPLINE_LOCK:
        tmp_path = DISCIPLINE_FILE + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(DISCIPLINE, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, DISCIPLINE_FILE)
        except Exception as exc:
            print("❌ Failed to save discipline records:", exc)

def _employee_ids_from_message(message):
    ids = set()
    # Telegram text_mention entities carry the real Telegram user ID.
    for entity in (getattr(message, "entities", None) or []) + (getattr(message, "caption_entities", None) or []):
        mentioned = getattr(entity, "user", None)
        if mentioned and not getattr(mentioned, "is_bot", False):
            ids.add(int(mentioned.id))
    text = (getattr(message, "text", None) or getattr(message, "caption", None) or "")
    # Existing group templates include +<Telegram user ID>; tg://user?id=... links
    # are also supported when messages are forwarded or formatted as plain text.
    for match in re.findall(r"(?:tg://user\?id=|\+)(\d{6,15})", text):
        ids.add(int(match))
    for match in re.findall(r"\b(\d{6,15})\s*\+", text):
        ids.add(int(match))
    # Exact leave approval template: "User ID: 7019129316 (Employee Name)"
    for match in re.findall(r"\buser\s*id\s*[:：#]?\s*(\d{6,15})\b", text, flags=re.IGNORECASE):
        ids.add(int(match))
    return ids, text

def _classify_discipline_message(text):
    low = (text or "").lower()
    # A leave day is counted only when the message explicitly signals approval/leave.
    normalized = re.sub(r"\\s+", " ", low)
    is_leave = (
        any(k in normalized for k in ("leave approved", "approved leave", "day off approved", "leave: approved"))
        or (("请假" in low) and any(k in low for k in ("批准", "通过", "已批", "approved")))
    )
    is_timeout = "timeout" in low or "超时" in low
    is_early = "early leave" in low or "提前下班" in low or "早退" in low
    is_late = ("late" in low or "迟到" in low) and not is_timeout and not is_early
    point_match = re.search(r"(?:deduct|扣除|扣分)\s*(\d+(?:\.\d+)?)\s*(?:point|points|分)?", low)
    if not point_match:
        point_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:point|points|分)", low)
    points = float(point_match.group(1)) if point_match else 0
    return {"leave": is_leave, "timeout": is_timeout, "early_leave": is_early,
            "late": is_late, "points": points}

def record_discipline_message(message):
    if not LATE_GROUP_ID or not message or getattr(getattr(message, "chat", None), "id", None) != LATE_GROUP_ID:
        return
    ids, text = _employee_ids_from_message(message)
    if not ids:
        return
    classification = _classify_discipline_message(text)
    if not any(classification.values()):
        return
    msg_key = f"{message.chat.id}:{message.message_id}"
    event_time = getattr(message, "date", None)
    if event_time:
        event_dt = datetime.fromtimestamp(event_time, LOCAL_TZ)
    else:
        event_dt = now()
    month = _month_key(event_dt)
    event_type = ",".join(k for k, v in classification.items() if v)
    with DISCIPLINE_LOCK:
        if msg_key in DISCIPLINE.setdefault("seen_messages", []):
            return
        month_records = DISCIPLINE.setdefault("months", {}).setdefault(month, {})
        for uid in ids:
            rec = month_records.setdefault(str(uid), _empty_discipline_record())
            if classification["late"]:
                rec["late"] = int(rec.get("late", 0)) + 1
            if classification["timeout"]:
                rec["timeout"] = int(rec.get("timeout", 0)) + 1
            if classification["early_leave"]:
                rec["early_leave"] = int(rec.get("early_leave", 0)) + 1
            if classification["points"]:
                rec["points"] = round(float(rec.get("points", 0)) + classification["points"], 2)
            if classification["leave"]:
                # Each unique approved "Leave type: one" message represents one leave day.
                rec["leave_days"] = int(rec.get("leave_days", 0)) + 1
                rec.setdefault("leave_dates", []).append(event_dt.strftime("%Y-%m-%d"))
            DISCIPLINE.setdefault("events", []).append({
                "message_key": msg_key, "telegram_user_id": str(uid),
                "month": month, "date": event_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "type": event_type, "points": classification["points"],
                "message": text[:1000]
            })
        seen = DISCIPLINE["seen_messages"]
        seen.append(msg_key)
        # Keep deduplication keys bounded while preserving the full event history.
        if len(seen) > 20000:
            del seen[:len(seen)-20000]
    save_discipline()

def discipline_summary_text(month=None):
    month = month or _month_key()
    records = DISCIPLINE.get("months", {}).get(month, {})
    if not records:
        return f"📊 X-WALLET Monthly Discipline — {month}\nNo records yet."
    lines = [f"📊 X-WALLET Monthly Discipline — {month}"]
    for uid, rec in sorted(records.items(), key=lambda item: item[0]):
        lines.append(
            f"👤 +{uid}\n"
            f"⏰ Late: {rec.get('late', 0)} | TIMEOUT: {rec.get('timeout', 0)}\n"
            f"🏖 Leave days: {rec.get('leave_days', 0)} | "
            f"⚠️ Points deducted: {rec.get('points', 0)} | "
            f"🚪 Early leave: {rec.get('early_leave', 0)}"
        )
    return "\n\n".join(lines)

def load_attendance():
    global ATTENDANCE
    if not os.path.exists(DATA_FILE):
        print("📂 attendance.json not found, starting fresh")
        return

    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)

        for uid, months in raw.items():
            uid = int(uid)
            for month, days in months.items():
                for day, rec in days.items():
                    ATTENDANCE[uid][month][day] = {}

                    # ===== 上下班时间 =====
                    if rec.get("checkin"):
                        ATTENDANCE[uid][month][day]["checkin"] = datetime.fromisoformat(rec["checkin"])

                    if rec.get("checkout"):
                        ATTENDANCE[uid][month][day]["checkout"] = datetime.fromisoformat(rec["checkout"])

                    # ===== 早班/晚班上班时间 =====
                    if rec.get("morning_checkin"):
                        ATTENDANCE[uid][month][day]["morning_checkin"] = datetime.fromisoformat(rec["morning_checkin"])

                    if rec.get("morning_checkout"):
                        ATTENDANCE[uid][month][day]["morning_checkout"] = datetime.fromisoformat(rec["morning_checkout"])

                    if rec.get("night_checkin"):
                        ATTENDANCE[uid][month][day]["night_checkin"] = datetime.fromisoformat(rec["night_checkin"])

                    if rec.get("night_checkout"):
                        ATTENDANCE[uid][month][day]["night_checkout"] = datetime.fromisoformat(rec["night_checkout"])

                    # ===== 迟到 / 早退 =====
                    ATTENDANCE[uid][month][day]["late_minutes"] = rec.get("late_minutes", 0)
                    ATTENDANCE[uid][month][day]["early_leave_minutes"] = rec.get("early_leave_minutes", 0)

        print("✅ Attendance loaded from JSON")

    except Exception as e:
        print("❌ Failed to load attendance.json:", e)

def load_registered_users():
    global REGISTERED_USERS
    if not os.path.exists(REGISTER_FILE):
        print("📂 registered_users.json not found, starting fresh")
        return

    try:
        with open(REGISTER_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            REGISTERED_USERS = set(map(int, data))
        print("✅ Registered users loaded")
    except Exception as e:
        print("❌ Failed to load registered users:", e)


def save_registered_users():
    try:
        with open(REGISTER_FILE, "w", encoding="utf-8") as f:
            json.dump(list(REGISTERED_USERS), f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("❌ Failed to save registered users:", e)

def save_attendance():
    data = {}

    for uid, months in ATTENDANCE.items():
        data[str(uid)] = {}
        for month, days in months.items():
            data[str(uid)][month] = {}
            for day, rec in days.items():
                data[str(uid)][month][day] = {
                    "checkin": rec.get("checkin").isoformat() if rec.get("checkin") else None,
                    "checkout": rec.get("checkout").isoformat() if rec.get("checkout") else None,

                    "morning_checkin": rec.get("morning_checkin").isoformat() if rec.get("morning_checkin") else None,
                    "morning_checkout": rec.get("morning_checkout").isoformat() if rec.get("morning_checkout") else None,
                    "night_checkin": rec.get("night_checkin").isoformat() if rec.get("night_checkin") else None,
                    "night_checkout": rec.get("night_checkout").isoformat() if rec.get("night_checkout") else None,

                    "late_minutes": rec.get("late_minutes", 0),
                    "early_leave_minutes": rec.get("early_leave_minutes", 0),
                }

    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print("❌ Failed to save attendance.json:", e)

# ===== Timezone =====
LOCAL_TZ = ZoneInfo("Asia/Yangon")  # 缅甸

def now():
    return datetime.now(LOCAL_TZ)

# ===== Load env =====
BOT_TOKEN = os.getenv("BOT_TOKEN")
GROUP_CHAT_ID = int(os.getenv("GROUP_CHAT_ID")) if os.getenv("GROUP_CHAT_ID") else None

# ===== X-WALLET attendance event push (separate Railway service; no Telegram polling) =====
# Set XWALLET_ATTENDANCE_URL to the X-WALLET Railway base URL, for example:
# https://your-xwallet-service.up.railway.app
# Set ATTENDANCE_INGEST_SECRET to the same secret configured in X-WALLET Railway.
XWALLET_ATTENDANCE_URL = (os.getenv("XWALLET_ATTENDANCE_URL") or "").rstrip("/")
ATTENDANCE_INGEST_SECRET = os.getenv("ATTENDANCE_INGEST_SECRET") or ""
attendance_event_queue = queue.Queue()

def _attendance_push_worker():
    """Send queued events serially so break/return events cannot overtake each other."""
    while True:
        payload = attendance_event_queue.get()
        try:
            if not XWALLET_ATTENDANCE_URL or not ATTENDANCE_INGEST_SECRET:
                print("ℹ️ X-WALLET attendance push is not configured; Bot A continues normally.")
                continue
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            request = urllib.request.Request(
                XWALLET_ATTENDANCE_URL + "/api/integrations/attendance/events",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Attendance-Secret": ATTENDANCE_INGEST_SECRET,
                },
                method="POST",
            )
            delivered = False
            for attempt in range(3):
                try:
                    with urllib.request.urlopen(request, timeout=8) as response:
                        response_body = response.read(2048).decode("utf-8", errors="replace")
                        if 200 <= response.status < 300:
                            delivered = True
                            print(f"✅ X-WALLET attendance event pushed: {payload.get('action')} user={payload.get('telegram_user_id')}")
                            break
                        print(f"⚠️ X-WALLET attendance push returned HTTP {response.status}: {response_body}")
                except urllib.error.HTTPError as exc:
                    detail = exc.read(2048).decode("utf-8", errors="replace")
                    print(f"⚠️ X-WALLET attendance push HTTP {exc.code}: {detail}")
                    if 400 <= exc.code < 500 and exc.code not in (408, 429):
                        break
                except Exception as exc:
                    print(f"⚠️ X-WALLET attendance push attempt {attempt + 1}/3 failed: {exc}")
                if attempt < 2:
                    time_module.sleep(1.5 * (attempt + 1))
            if not delivered:
                print(f"❌ Attendance event was not delivered after retries: {payload.get('event_id')}")
        finally:
            attendance_event_queue.task_done()

def push_xwallet_attendance(action, uid, break_type="Other", event_at=None):
    """Queue a break/return event; never calls Telegram getUpdates or blocks Bot A handlers."""
    if not XWALLET_ATTENDANCE_URL or not ATTENDANCE_INGEST_SECRET:
        return
    payload = {
        "action": action,
        "telegram_user_id": str(uid),
        "group_chat_id": str(GROUP_CHAT_ID or ""),
        "break_type": break_type or "Other",
        "event_at": event_at.isoformat() if event_at else now().isoformat(),
        "event_id": uuid.uuid4().hex,
    }
    try:
        attendance_event_queue.put_nowait(payload)
    except Exception as exc:
        print(f"⚠️ Could not queue X-WALLET attendance event: {exc}")

ADMIN_ID = int(os.getenv("ADMIN_ID")) if os.getenv("ADMIN_ID") else None
LATE_BOT_TOKEN = os.getenv("LATE_BOT_TOKEN")
LATE_GROUP_ID = int(os.getenv("LATE_GROUP_ID")) if os.getenv("LATE_GROUP_ID") else None

late_bot = None
if LATE_BOT_TOKEN and LATE_GROUP_ID:
    late_bot = telebot.TeleBot(LATE_BOT_TOKEN)

if not BOT_TOKEN:
    raise Exception("❌ BOT_TOKEN is not set")

bot = telebot.TeleBot(BOT_TOKEN)

# Reuse the existing bot when both group integrations use the same token.
if LATE_BOT_TOKEN == BOT_TOKEN:
    late_bot = bot

def _late_group_message_filter(message):
    return bool(LATE_GROUP_ID and getattr(getattr(message, "chat", None), "id", None) == LATE_GROUP_ID)

@bot.message_handler(commands=["monthly_stats"], func=_late_group_message_filter)
def monthly_stats_command(message):
    bot.reply_to(message, discipline_summary_text())

@bot.message_handler(func=_late_group_message_filter, content_types=["text"])
def capture_late_group_message(message):
    record_discipline_message(message)

if late_bot and late_bot is not bot:
    @late_bot.message_handler(commands=["monthly_stats"], func=_late_group_message_filter)
    def late_monthly_stats_command(message):
        late_bot.reply_to(message, discipline_summary_text())

    @late_bot.message_handler(func=_late_group_message_filter, content_types=["text"])
    def late_capture_group_message(message):
        record_discipline_message(message)

# ===== Config =====
ACTIVITY_TIMES = {
    "Eating": 30,
    "ToiletLarge": 15,
    "ToiletSmall": 10,
    "Smoking": 10,
    "Other": 15,
}

MAX_TIMES = {
    "Eating": 3,
    "ToiletLarge": 1,
    "ToiletSmall": 4,
    "Smoking": 4,
    "Other": 2,
}

ACTIVITY_LABELS = {
    "Eating": "Eat",
    "ToiletLarge": "Toilet",
    "ToiletSmall": "Pee",
    "Smoking": "Smoking",
    "Other": "Other",
}

def ordinal(n):
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1:'st', 2:'nd', 3:'rd'}.get(n % 10, 'th') }"

# ===== 用户配置 =====
HR_USERS = {6917597442,8976501178,8163895281,5894768140}
FINDING_USERS = {}
CUSTOM_NIGHT_USERS = {8766878959,9264236793,7019129316,8018330760,8786078949,8309550044,6817320409,1611851269,587512126,7663079022}

# ===== Memory =====
user_activity = {}
user_sessions = {}
CHECK_IN_STATUS = {}
user_logs = {}
activity_timeout = {}
RUNTIME_STATE_LOCK = threading.RLock()

def _runtime_json_default(value):
    if isinstance(value, datetime):
        return {"__type__": "datetime", "value": value.isoformat()}
    if isinstance(value, time):
        return {"__type__": "time", "value": value.isoformat()}
    if isinstance(value, date):
        return {"__type__": "date", "value": value.isoformat()}
    return str(value)

def _runtime_json_hook(value):
    kind = value.get("__type__") if isinstance(value, dict) else None
    if kind == "datetime":
        return datetime.fromisoformat(value["value"])
    if kind == "time":
        return time.fromisoformat(value["value"])
    if kind == "date":
        return date.fromisoformat(value["value"])
    return value

def save_runtime_state():
    """Persist in-progress shifts, breaks and per-shift activity counters."""
    with RUNTIME_STATE_LOCK:
        payload = {
            "saved_at": now(),
            "check_in_status": CHECK_IN_STATUS,
            "user_activity": user_activity,
            "user_sessions": user_sessions,
            "activity_timeout": activity_timeout,
        }
        tmp = RUNTIME_STATE_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2, default=_runtime_json_default)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, RUNTIME_STATE_FILE)
        except Exception as exc:
            print(f"❌ Failed to persist runtime state: {exc}")

def load_runtime_state():
    """Restore active check-ins and breaks after a Railway restart."""
    if not os.path.exists(RUNTIME_STATE_FILE):
        print("ℹ️ No saved runtime state; starting with no active shifts")
        return
    try:
        with open(RUNTIME_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f, object_hook=_runtime_json_hook)
        CHECK_IN_STATUS.update({int(k): v for k, v in data.get("check_in_status", {}).items()})
        user_activity.update({int(k): v for k, v in data.get("user_activity", {}).items()})
        user_sessions.update({int(k): v for k, v in data.get("user_sessions", {}).items()})
        activity_timeout.update({int(k): v for k, v in data.get("activity_timeout", {}).items()})
        print(f"✅ Restored runtime state: {len(CHECK_IN_STATUS)} checked-in, {len(user_activity)} active activities")
    except Exception as exc:
        print(f"❌ Failed to restore runtime state: {exc}")

# ===== Keyboard =====
def main_keyboard():
    kb = ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row("🏢 Check In", "🏠 Check Out")
    kb.row("🍽 Eat", "🚬 Smoking")
    kb.row("💧 Pee", "🚽 Toilet")
    kb.row("📝 Other", "↩ Return")
    return kb

# ===== Stats =====
def stats_text(uid):
    user_sessions.setdefault(uid, {"Eating": 0, "ToiletLarge": 0, "ToiletSmall": 0, "Smoking": 0, "Other": 0})
    s = user_sessions[uid]
    return (
        f"👤 User ID: {uid}\n\n"
        f"🍽 Eat: {s['Eating']} / {MAX_TIMES['Eating']} TIME\n"
        f"💧 Pee: {s['ToiletSmall']} / {MAX_TIMES['ToiletSmall']} TIME\n"
        f"🚽 Toilet: {s['ToiletLarge']} / {MAX_TIMES['ToiletLarge']} TIME\n"
        f"🚬 Smoking: {s['Smoking']} / {MAX_TIMES['Smoking']} TIME\n"
        f"📝 Other: {s['Other']} / {MAX_TIMES['Other']} TIME"
    )

def get_attendance_summary(uid):
    if uid not in ATTENDANCE:
        return 0, 0
    now_dt = now()
    current_month = now_dt.strftime("%Y-%m")
    total_days = set()
    month_days = set()

    for month, days in ATTENDANCE[uid].items():
        for day, rec in days.items():
            if uid in HR_USERS:
                if rec.get("checkin") and rec.get("checkout"):
                    full_date = f"{month}-{day[-2:]}"
                    total_days.add(full_date)
                    if month == current_month:
                        month_days.add(full_date)
            else:
                if (rec.get("morning_checkin") and rec.get("morning_checkout") and
                    rec.get("night_checkin") and rec.get("night_checkout")):
                    full_date = f"{month}-{day[-2:]}"
                    total_days.add(full_date)
                    if month == current_month:
                        month_days.add(full_date)
    return len(month_days), len(total_days)

def get_shift_standard(dt, uid):
    t = dt.time()
    if uid in HR_USERS:
        return {"role": "HR", "shift": "DAY", "start": time(9, 0), "end": time(19, 0)}
    if uid in FINDING_USERS:
        if time(7, 0) <= t <= time(12, 0):
            return {"role": "FINDING", "shift": "MORNING", "start": time(7, 0), "end": time(12, 0)}
        if t >= time(19, 0) or t < time(2, 0):
            return {"role": "FINDING", "shift": "NIGHT", "start": time(19, 0), "end": time(2, 0), "cross_day": True}
        return {"role": "FINDING", "shift": "MORNING", "start": time(7, 0), "end": time(12, 0)}
    return {"role": "PROMO", "shift": "NIGHT", "start": time(20, 30), "end": time(9, 30), "cross_day": True}

# ===== Send functions =====
def send_group(msg, parse_mode=None):
    if not GROUP_CHAT_ID:
        return
    try:
        bot.send_message(GROUP_CHAT_ID, msg, parse_mode=parse_mode)
    except Exception as e:
        print("❌ send_group failed:", e)

def send_late_notice(msg, parse_mode=None):
    if late_bot and LATE_GROUP_ID:
        try:
            sent = late_bot.send_message(LATE_GROUP_ID, msg, parse_mode=parse_mode)
            # Telegram does not deliver bot-authored messages back to bot updates.
            # Record our own outgoing alert directly using the returned message ID.
            record_discipline_message(sent)
        except Exception as e:
            print("❌ send_late_notice failed:", e)

# ===== 未打卡提醒 =====
MISSED_CHECK_SENT = set()

def check_missing_checkins():
    while True:
        try:
            now_dt = now()
            today = now_dt.date()
            all_staff = REGISTERED_USERS

            for uid in all_staff:
                month_key = today.strftime("%Y-%m")
                date_key = today.strftime("%Y-%m-%d")
                rec = ATTENDANCE.get(uid, {}).get(month_key, {}).get(date_key, {})

                if uid in HR_USERS:
                    limit_dt = datetime.combine(today, time(9, 4), tzinfo=LOCAL_TZ)
                    key = (uid, "HR_DAY", today)
                    if limit_dt <= now_dt < limit_dt + timedelta(seconds=60) and key not in MISSED_CHECK_SENT:
                        if not rec.get("checkin"):
                            send_late_notice_by_id(uid, "HR")
                            MISSED_CHECK_SENT.add(key)
                    continue

                if uid in FINDING_USERS:
                    m_limit = datetime.combine(today, time(7, 4), tzinfo=LOCAL_TZ)
                    key_m = (uid, "FINDING_M", today)
                    if m_limit <= now_dt < m_limit + timedelta(seconds=60) and key_m not in MISSED_CHECK_SENT:
                        if not rec.get("morning_checkin"):
                            send_late_notice_by_id(uid, "FINDING 早班")
                            MISSED_CHECK_SENT.add(key_m)
                    
                    n_limit = datetime.combine(today, time(19, 4), tzinfo=LOCAL_TZ)
                    key_n = (uid, "FINDING_N", today)
                    if n_limit <= now_dt < n_limit + timedelta(seconds=60) and key_n not in MISSED_CHECK_SENT:
                        if not rec.get("night_checkin"):
                            send_late_notice_by_id(uid, "FINDING 晚班")
                            MISSED_CHECK_SENT.add(key_n)
                    continue

                p_limit = datetime.combine(today, time(20, 34), tzinfo=LOCAL_TZ)
                key_p = (uid, "PROMO_NIGHT_NEW", today)
                if p_limit <= now_dt < p_limit + timedelta(seconds=60) and key_p not in MISSED_CHECK_SENT:
                    if not rec.get("checkin") and not rec.get("night_checkin"):
                        send_late_notice_by_id(uid, "推广/夜班(20:30)")
                        MISSED_CHECK_SENT.add(key_p)

        except Exception as e:
            print("❌ missing checkin loop error:", e)

        threading.Event().wait(30)

def send_late_notice_by_id(uid, role_name):
    try:
        chat = bot.get_chat(uid)
        name = chat.first_name or "User"
        # 🟢【未打卡】两群同步发送 HTML @通知
        notice = f"👤 <a href=\"tg://user?id={uid}\">{name}</a>💸+{uid} {role_name} 未打卡 ⚠️"
        send_late_notice(notice, parse_mode="HTML")
        send_group(notice, parse_mode="HTML") 
    except Exception as e:
        print(f"Notice error for {uid}: {e}")

# ===== Commands =====
@bot.message_handler(commands=["start"])
def start(message):
    if message.from_user.is_bot:
        return
    uid = message.from_user.id

    if uid not in REGISTERED_USERS:
        REGISTERED_USERS.add(uid)
        save_registered_users()

    if uid in CHECK_IN_STATUS:
        status_line = f"🟢 已上班：{CHECK_IN_STATUS[uid]['time'].strftime('%H:%M:%S')}"
    else:
        status_line = "🔴 未上班"

    panel_msg = (
        f"✅ 已注册\n"
        f"{status_line}\n\n"
        f"{stats_text(uid)}"
    )
    bot.send_message(message.chat.id, panel_msg, reply_markup=main_keyboard())

@bot.message_handler(commands=["attendance"])
def attendance_report(message):
    bot.reply_to(message, "📊 考勤统计功能已关闭")

# ===== Return (回座) =====
def back(message):
    uid = message.from_user.id
    name = message.from_user.first_name
    
    if uid not in user_activity:
        safe_pm(uid, "❌ 您当前没有进行中的 activity。")
        return

    act_data = user_activity.pop(uid)
    save_runtime_state()
    start_dt = act_data["start_dt"]
    end_dt = now()
    
    diff = end_dt - start_dt
    minutes = int(diff.total_seconds() // 60)
    seconds = int(diff.total_seconds() % 60)
    duration_str = f"{minutes}:{seconds:02d}"
    
    timeout_flag = minutes >= ACTIVITY_TIMES.get(act_data["act"], 0)
    warning = " ⚠️" if timeout_flag else ""
    s = user_sessions.get(uid, {})

    msg = (
        f"👤 {name}\n"
        f"🍽 {s.get('Eating',0)} / {MAX_TIMES['Eating']}  "
        f"💧 {s.get('ToiletSmall',0)} / {MAX_TIMES['ToiletSmall']}  "
        f"🚽 {s.get('ToiletLarge',0)} / {MAX_TIMES['ToiletLarge']}  "
        f"🚬 Smoking: {s.get('Smoking',0)} / {MAX_TIMES['Smoking']}  "
        f"📝 {s.get('Other',0)} / {MAX_TIMES['Other']}\n\n"
        f"↩️ Returned\n"
        f"{act_data['act']}\n"
        f"Start: {start_dt.strftime('%H:%M:%S')}\n"
        f"End: {end_dt.strftime('%H:%M:%S')}\n"
        f"Duration: {duration_str}{warning}"
    )

    # Notify the separate X-WALLET backend that the employee returned.
    push_xwallet_attendance("return", uid, break_type=ACTIVITY_LABELS.get(act_data["act"], "Other"), event_at=end_dt)
    send_group(msg)
    safe_pm(uid, f"✅ 已回座，耗时 {duration_str}", reply_markup=main_keyboard())

def check_out(uid, name):
    if uid not in CHECK_IN_STATUS:
        safe_pm(uid, "❌ 您尚未上班打卡，无需下班。")
        return

    checkin_info = CHECK_IN_STATUS.pop(uid)
    save_runtime_state()
    in_time = checkin_info["time"]
    shift_info = checkin_info["shift"]
    logical_date = checkin_info["logical_date"]
    out_time = now()
    
    # 1. 动态计算班次结束时间
    shift_end_dt = datetime.combine(logical_date, shift_info["end"], tzinfo=LOCAL_TZ)
    if shift_info.get("cross_day"):
        shift_end_dt += timedelta(days=1)
    
    # 2. 计算时长
    diff = out_time - in_time
    duration_str = f"{int(diff.total_seconds() // 3600)}h {int((diff.seconds % 3600) // 60)}m {diff.seconds % 60}s"
    
    status_msg = "✅ On time"
    
    # 3. 判定早退 (凌晨 00:00 - 02:00 豁免)
    is_night_finish = (shift_info.get("cross_day") and out_time.time() < time(2, 0))
    
    if not is_night_finish and out_time < shift_end_dt:
        early_leave = int((shift_end_dt - out_time).total_seconds() // 60)
        if early_leave > 5:
            _increment_month_counter(uid, "early_leave", event_type="early_leave", event_at=out_time)
            status_msg = f"⚠️ Early Leave: {early_leave} min"
            late_group_out_msg = f"👤 <a href=\"tg://user?id={uid}\">{name}</a>💸+{uid} 提前下班 ⚠️ Early Leave: {early_leave} min"
            send_late_notice(late_group_out_msg, parse_mode="HTML")

    # 4. Read this employee's current Yangon-month discipline totals.
    current_month = _month_key(out_time)
    with DISCIPLINE_LOCK:
        monthly = DISCIPLINE.get("months", {}).get(current_month, {}).get(str(uid), _empty_discipline_record())
        monthly_late = monthly.get("late", 0)
        monthly_early = monthly.get("early_leave", 0)
        monthly_timeout = monthly.get("timeout", 0)
        monthly_leave_days = monthly.get("leave_days", 0)
        monthly_points = monthly.get("points", 0)

    # 5. Send checkout notification with monthly totals.
    msg = (
        f"👤 {name}💸+{uid}【X-WALLET】\n\n"
        f"✅ Checked out successfully\n"
        f"📅 Check-in time: {in_time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"📅 Check-out time: {out_time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"⏰ Work duration: {duration_str}\n"
        f"{status_msg}\n\n"
        f"📊 Monthly Attendance Statistics\n\n"
        f"⏰ Late: {monthly_late} times\n"
        f"🚪 Early Leave: {monthly_early} times\n"
        f"⚠️ TIMEOUT: {monthly_timeout} times\n"
        f"🏖 Leave: {monthly_leave_days} days\n"
        f"❌ Deducted Points: {monthly_points} Points\n\n"
        f"📅 Statistics Period: {out_time.year}/{out_time.month}月\n"
        f"🛡️ X-WALLET Attendance System"
    )

    user_sessions.pop(uid, None)
    save_runtime_state()
    send_group(msg)
    safe_pm(uid, f"🏠 下班成功！\n工作时长：{duration_str}", reply_markup=main_keyboard())
def safe_pm(uid, text, reply_markup=None):
    try:
        bot.send_message(uid, text, reply_markup=reply_markup)
    except Exception as e:
        print(f"❌ 无法私聊用户 {uid}: {e}")

def _send_activity_timeout(uid, name, act, start_dt):
    current = user_activity.get(uid)
    if not current or current.get("start_dt") != start_dt or activity_timeout.get(uid):
        return
    activity_timeout[uid] = True
    save_runtime_state()
    _increment_month_counter(uid, "timeout", event_type="timeout", event_at=now())
    activity_name = ACTIVITY_LABELS.get(act, "Other")
    timeout_msg = f'⏰ <a href="tg://user?id={uid}">{name}</a>💸+{uid} 【X-WALLET】 {activity_name} TIMEOUT ⚠️'
    send_group(timeout_msg, parse_mode="HTML")
    send_late_notice(timeout_msg, parse_mode="HTML")

def schedule_activity_timeout(uid, name, act, start_dt):
    limit_seconds = ACTIVITY_TIMES.get(act, 0) * 60
    elapsed = max(0, (now() - start_dt).total_seconds())
    remaining = max(0, limit_seconds - elapsed)
    timer = threading.Timer(remaining, _send_activity_timeout, args=(uid, name, act, start_dt))
    timer.daemon = True
    timer.start()

def restore_activity_timers():
    for uid, data in list(user_activity.items()):
        act = data.get("act")
        start_dt = data.get("start_dt")
        if act in ACTIVITY_TIMES and isinstance(start_dt, datetime):
            # Name may not be stored in the runtime snapshot; use a safe ID label.
            schedule_activity_timeout(uid, data.get("name") or str(uid), act, start_dt)

# ===== Start Activity (开始活动) =====
def start_activity(uid, name, act):
    if uid not in REGISTERED_USERS:
        REGISTERED_USERS.add(uid)
        save_registered_users()

    user_sessions.setdefault(uid, {"Eating": 0, "ToiletLarge": 0, "ToiletSmall": 0, "Smoking": 0, "Other": 0})
    user_logs.setdefault(uid, [])

    if uid in user_activity:
        safe_pm(uid, "❌ Please finish your current activity first.")
        return

    if uid not in CHECK_IN_STATUS:
        safe_pm(uid, "❌ Please check in first.")
        return

    if user_sessions[uid][act] >= MAX_TIMES[act]:
        safe_pm(uid, f"❌ {ACTIVITY_LABELS[act]} limit reached.")
        return

    start_dt = now()
    user_sessions[uid][act] += 1

    user_activity[uid] = {
        "act": act,
        "start_dt": start_dt,
        "name": name
    }
    activity_timeout[uid] = False
    save_runtime_state()

    # Notify X-WALLET that this employee is on an approved break.
    push_xwallet_attendance("break", uid, break_type=ACTIVITY_LABELS.get(act, "Other"), event_at=start_dt)

    display_name = f"{uid}+{name} 【Nexbit-Safe】"
    activity_name = ACTIVITY_LABELS[act]

    send_group(
        f"👤 {display_name}\n"
        f"📅 Time: {start_dt.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"✅ Activity: {activity_name}\n"
        f"⚠️ This is your {ordinal(user_sessions[uid][act])} {activity_name}, "
        f"remaining {MAX_TIMES[act]-user_sessions[uid][act]} times this shift\n\n"
        f"👇 Please click [Return] after finishing the activity"
    )

    safe_pm(uid, f"✅ {activity_name} started")

    schedule_activity_timeout(uid, name, act, start_dt)

# ===== Check In (上班) =====
def _increment_month_counter(uid, field, amount=1, event_type=None, event_at=None):
    event_at = event_at or now()
    month = _month_key(event_at)
    with DISCIPLINE_LOCK:
        rec = DISCIPLINE.setdefault("months", {}).setdefault(month, {}).setdefault(str(uid), _empty_discipline_record())
        rec[field] = rec.get(field, 0) + amount
        DISCIPLINE.setdefault("events", []).append({
            "telegram_user_id": str(uid), "month": month,
            "date": event_at.strftime("%Y-%m-%d %H:%M:%S"),
            "type": event_type or field, "points": amount if field == "points" else 0,
            "message": "Recorded directly by attendance workflow"
        })
    save_discipline()


def check_in(uid, name):
    now_dt = now()

    if uid in CHECK_IN_STATUS:
        safe_pm(uid, "❌ You are already checked in.")
        return

    shift_info = get_shift_standard(now_dt, uid)
    if not shift_info:
        safe_pm(uid, "⛔ 当前不在你的上班班次时间内")
        return

    if shift_info["role"] in ("FINDING", "PROMO", "CUSTOM"):
        night_start = time(19, 0)
        if shift_info["role"] == "CUSTOM":
            night_start = time(20, 30)
        if time(12, 0) <= now_dt.time() < night_start:
            shift_info = {
                "role": shift_info["role"],
                "shift": "NIGHT",
                "start": night_start,
                "end": time(10, 30) if shift_info["role"] == "CUSTOM" else time(2, 0),
                "cross_day": True
            }

    logical_date = now_dt.date()
    if (shift_info["role"] in ("FINDING", "PROMO", "CUSTOM")
        and shift_info.get("shift") == "NIGHT"
        and now_dt.time() < time(3, 0)):
        logical_date -= timedelta(days=1)

    shift_start_dt = datetime.combine(logical_date, shift_info["start"], tzinfo=LOCAL_TZ)
    
    late_minutes = 0
    if now_dt > shift_start_dt:
        late_minutes = int((now_dt - shift_start_dt).total_seconds() // 60)

    CHECK_IN_STATUS[uid] = {
        "time": now_dt,
        "logical_date": logical_date,
        "shift": shift_info
    }
    save_runtime_state()

    month_key = logical_date.strftime("%Y-%m")
    date_key = logical_date.strftime("%Y-%m-%d")
    ATTENDANCE[uid].setdefault(month_key, {})
    ATTENDANCE[uid][month_key].setdefault(date_key, {})
    day_rec = ATTENDANCE[uid][month_key][date_key]

    if shift_info["role"] in ("FINDING", "PROMO"):
        if shift_info["shift"] == "MORNING":
            day_rec["morning_checkin"] = now_dt
        elif shift_info["shift"] == "NIGHT":
            day_rec["night_checkin"] = now_dt
    else:
        day_rec["checkin"] = now_dt

    day_rec["late_minutes"] = max(day_rec.get("late_minutes", 0), late_minutes)
    if late_minutes > 0:
        _increment_month_counter(uid, "late", event_type="late", event_at=now_dt)

    msg = f"✅ {name} checked in at {now_dt.strftime('%H:%M:%S')}"
    if late_minutes > 0:
        msg += f" ⚠️ Late {late_minutes} min"
    send_group(msg)

    # 🟢【迟到】异常通知群 @提及
    if late_minutes > 0:
        shift_name = f"{shift_info['shift']}".lower() # 获取班次名 (morning / night)
        late_group_msg = f"👤 <a href=\"tg://user?id={uid}\">{name}</a>💸+{uid}{shift_name} ⚠️ late {late_minutes}min"
        send_late_notice(late_group_msg, parse_mode="HTML")

    save_attendance()

    bot_checkin_pm = (
        f"✅ 已上班 {name} checked in at {now_dt.strftime('%H:%M:%S')}\n"
        f"👔 班次：{shift_info['role']} {shift_info['shift']}\n"
        f"⏰ 迟到：{late_minutes} 分钟"
    )
    safe_pm(uid, bot_checkin_pm, reply_markup=main_keyboard())

# ===== Handler =====
@bot.message_handler(func=lambda m: True)
def handler(message):
    if message.from_user.is_bot:
        return

    uid = message.from_user.id
    name = message.from_user.first_name
    txt = message.text

    if "Eat" in txt:
        start_activity(uid, name, "Eating")
    elif "Smoking" in txt:
        start_activity(uid, name, "Smoking")
    elif "Pee" in txt:
        start_activity(uid, name, "ToiletSmall")
    elif "Toilet" in txt:
        start_activity(uid, name, "ToiletLarge")
    elif "Other" in txt:
        start_activity(uid, name, "Other")
    elif "Check In" in txt:
        check_in(uid, name)
    elif "Check Out" in txt:
        check_out(uid, name)
    elif "Return" in txt: 
        back(message)
          
def acquire_telegram_polling_lock(token, label):
    """Prevent overlapping deployments sharing the same Railway Volume from polling one token."""
    import fcntl
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
    lock_path = os.path.join(DATA_DIR, f".telegram-polling-{token_hash}.lock")
    handle = open(lock_path, "w")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise RuntimeError(f"Another {label} process already owns this Telegram polling lock")
    print(f"✅ Telegram polling lock acquired for {label}")
    return handle

def run_polling_with_recovery(bot_instance, label):
    """Keep polling alive after transient Telegram/network errors."""
    delay = 5
    while True:
        try:
            bot_instance.infinity_polling(skip_pending=False, timeout=20, long_polling_timeout=20)
            delay = 5
        except Exception as exc:
            message = str(exc)
            if "409" in message or "Conflict" in message:
                print(f"❌ Telegram polling conflict for {label}: another process is using getUpdates. "
                      "Ensure only one Railway replica/service uses this token.")
                time_module.sleep(30)
            else:
                print(f"⚠️ Telegram polling interrupted for {label}: {exc}; retrying in {delay}s")
                time_module.sleep(delay)
                delay = min(delay * 2, 60)

# ===== Run =====
if __name__ == "__main__":
    load_attendance()
    load_registered_users()
    load_discipline()
    load_runtime_state()
    restore_activity_timers()

    # Acquire one shared-volume lock per Telegram token before starting polling.
    # This prevents overlapping Railway deployments on the same Volume from issuing getUpdates twice.
    main_poll_lock = acquire_telegram_polling_lock(BOT_TOKEN, "main bot")
    if late_bot and late_bot is not bot:
        late_poll_lock = acquire_telegram_polling_lock(LATE_BOT_TOKEN, "late-group bot")
        threading.Thread(
            target=run_polling_with_recovery,
            args=(late_bot, "late-group bot"),
            daemon=True,
            name="late-group-discipline-poller"
        ).start()

    threading.Thread(
        target=check_missing_checkins,
        daemon=True
    ).start()

    # One ordered HTTP push worker; this is NOT a second Telegram bot/poller.
    threading.Thread(
        target=_attendance_push_worker,
        daemon=True,
        name="xwallet-attendance-push"
    ).start()

    print(f"🤖 Bot started (persistent JSON storage: {DATA_DIR})")

    run_polling_with_recovery(bot, "main bot")
