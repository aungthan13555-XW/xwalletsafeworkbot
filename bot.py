import json
import os
import re
import fcntl
import threading
import queue
import urllib.request
import urllib.error
import uuid
import time as time_module
import re
from datetime import datetime, timedelta, time
from zoneinfo import ZoneInfo
import telebot
from telebot.types import ReplyKeyboardMarkup
from collections import defaultdict

# Persistent storage: DATA_DIR must match the Railway Volume Mount Path.
DATA_DIR = os.getenv("DATA_DIR") or os.getcwd()
os.makedirs(DATA_DIR, exist_ok=True)
DATA_FILE = os.path.join(DATA_DIR, "attendance.json")
REGISTER_FILE = os.path.join(DATA_DIR, "registered_users.json")
DISCIPLINE_FILE = os.path.join(DATA_DIR, "discipline_stats.json")
RUNTIME_STATE_FILE = os.path.join(DATA_DIR, "runtime_state.json")

def _migrate_existing_file(filename):
    old_path = os.path.join(os.getcwd(), filename)
    new_path = os.path.join(DATA_DIR, filename)
    if os.path.abspath(old_path) != os.path.abspath(new_path) and os.path.exists(old_path) and not os.path.exists(new_path):
        try:
            import shutil
            shutil.copy2(old_path, new_path)
            print(f"✅ Migrated {filename} to persistent DATA_DIR")
        except Exception as exc:
            print(f"⚠️ Could not migrate {filename}: {exc}")

_migrate_existing_file("attendance.json")
_migrate_existing_file("registered_users.json")

ATTENDANCE = defaultdict(lambda: defaultdict(dict))
REGISTERED_USERS = set()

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

# ===== Monthly discipline statistics; historical records are retained =====
DISCIPLINE_LOCK = threading.RLock()
DISCIPLINE = {"months": {}, "events": [], "seen_events": []}

def _month_key(dt=None):
    return (dt or now()).strftime("%Y-%m")

def _empty_discipline_record():
    return {"late": 0, "early_leave": 0, "timeout": 0,
            "leave_days": 0, "leave_count": 0, "points": 0,
            "leave_dates": []}

def load_discipline():
    global DISCIPLINE
    if not os.path.exists(DISCIPLINE_FILE):
        print("ℹ️ discipline_stats.json not found; starting monthly stats fresh")
        return
    try:
        with open(DISCIPLINE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            DISCIPLINE = {"months": data.get("months", {}),
                          "events": data.get("events", []),
                          "seen_events": data.get("seen_events", [])}
        print("✅ Monthly discipline history loaded")
    except Exception as exc:
        print(f"❌ Failed to load discipline history: {exc}")

def save_discipline():
    with DISCIPLINE_LOCK:
        temp_path = DISCIPLINE_FILE + ".tmp"
        try:
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(DISCIPLINE, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, DISCIPLINE_FILE)
        except Exception as exc:
            print(f"❌ Failed to save discipline history: {exc}")

def _record_discipline(uid, field, amount=1, event_type=None, event_at=None, event_id=None, details=None):
    event_at = event_at or now()
    month = _month_key(event_at)
    event_id = str(event_id or uuid.uuid4().hex)
    details = details or {}
    with DISCIPLINE_LOCK:
        seen = DISCIPLINE.setdefault("seen_events", [])
        if event_id in seen:
            return False
        rec = DISCIPLINE.setdefault("months", {}).setdefault(month, {}).setdefault(str(uid), _empty_discipline_record())
        rec[field] = rec.get(field, 0) + amount
        if field == "leave_days":
            rec["leave_count"] = rec.get("leave_count", 0) + 1
            leave_date = details.get("leave_date")
            if leave_date and leave_date not in rec.setdefault("leave_dates", []):
                rec["leave_dates"].append(leave_date)
        DISCIPLINE.setdefault("events", []).append({
            "event_id": event_id, "telegram_user_id": str(uid),
            "type": event_type or field, "field": field, "amount": amount,
            "timestamp": event_at.isoformat(), "month": month, "details": details
        })
        seen.append(event_id)
        if len(seen) > 20000:
            del seen[:-10000]
    save_discipline()
    return True

def get_monthly_discipline(uid, dt=None):
    with DISCIPLINE_LOCK:
        source = DISCIPLINE.get("months", {}).get(_month_key(dt), {}).get(str(uid), {})
        result = _empty_discipline_record()
        result.update(source)
        return result

def _leave_approved_for_date(uid, date_value):
    month = date_value.strftime("%Y-%m")
    with DISCIPLINE_LOCK:
        rec = DISCIPLINE.get("months", {}).get(month, {}).get(str(uid), {})
        return date_value.isoformat() in rec.get("leave_dates", [])

# ===== Load env =====
BOT_TOKEN = os.getenv("BOT_TOKEN")
GROUP_CHAT_ID = int(os.getenv("GROUP_CHAT_ID")) if os.getenv("GROUP_CHAT_ID") else None

# ===== Dual attendance event push: X-Wallet Chat Server + SaveForward =====
# Each destination has its own URL and shared secret. Never reuse one destination's secret.
XWALLET_CHAT_ATTENDANCE_URL = (os.getenv("XWALLET_CHAT_ATTENDANCE_URL") or "").rstrip("/")
XWALLET_CHAT_ATTENDANCE_SECRET = os.getenv("XWALLET_CHAT_ATTENDANCE_SECRET") or ""
SAVEFORWARD_ATTENDANCE_URL = (os.getenv("SAVEFORWARD_ATTENDANCE_URL") or "").rstrip("/")
SAVEFORWARD_ATTENDANCE_SECRET = os.getenv("SAVEFORWARD_ATTENDANCE_SECRET") or ""
attendance_event_queue = queue.Queue()

def _post_attendance_event(base_url, secret, payload, destination):
    if not base_url or not secret:
        print(f"ℹ️ {destination} attendance push is not configured; skipping this destination.")
        return False
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        base_url + "/api/integrations/attendance/events",
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Attendance-Secret": secret,
        },
        method="POST",
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                response_body = response.read(2048).decode("utf-8", errors="replace")
                if 200 <= response.status < 300:
                    print(f"✅ {destination} attendance event pushed: {payload.get('action')} user={payload.get('telegram_user_id')}")
                    return True
                print(f"⚠️ {destination} attendance push returned HTTP {response.status}: {response_body}")
        except urllib.error.HTTPError as exc:
            detail = exc.read(2048).decode("utf-8", errors="replace")
            print(f"⚠️ {destination} attendance push HTTP {exc.code}: {detail}")
            if 400 <= exc.code < 500 and exc.code not in (408, 429):
                break
        except Exception as exc:
            print(f"⚠️ {destination} attendance push attempt {attempt + 1}/3 failed: {exc}")
        if attempt < 2:
            time_module.sleep(1.5 * (attempt + 1))
    print(f"❌ {destination} attendance event was not delivered after retries: {payload.get('event_id')}")
    return False

def _attendance_push_worker():
    """Send each event to both independent servers, preserving event order."""
    while True:
        payload = attendance_event_queue.get()
        try:
            # Failure at one destination never prevents delivery to the other.
            _post_attendance_event(
                XWALLET_CHAT_ATTENDANCE_URL,
                XWALLET_CHAT_ATTENDANCE_SECRET,
                payload,
                "X-Wallet Chat Server",
            )
            _post_attendance_event(
                SAVEFORWARD_ATTENDANCE_URL,
                SAVEFORWARD_ATTENDANCE_SECRET,
                payload,
                "SaveForward",
            )
        finally:
            attendance_event_queue.task_done()

def push_xwallet_attendance(action, uid, break_type="Other", event_at=None, employee_name=None):
    """Queue one attendance event for both servers; does not use Telegram getUpdates."""
    if not (
        (XWALLET_CHAT_ATTENDANCE_URL and XWALLET_CHAT_ATTENDANCE_SECRET) or
        (SAVEFORWARD_ATTENDANCE_URL and SAVEFORWARD_ATTENDANCE_SECRET)
    ):
        return
    payload = {
        "action": action,
        "telegram_user_id": str(uid),
        "employee_name": str(employee_name or ""),
        "group_chat_id": str(GROUP_CHAT_ID or ""),
        "break_type": break_type or "Other",
        "event_at": event_at.isoformat() if event_at else now().isoformat(),
        "event_id": uuid.uuid4().hex,
    }
    try:
        attendance_event_queue.put_nowait(payload)
    except Exception as exc:
        print(f"⚠️ Could not queue attendance event: {exc}")


def _parse_id_env(*names):
    """Read Telegram IDs from Railway variables (comma/semicolon/space separated)."""
    parsed = set()
    for env_name in names:
        for value in re.split(r"[,;\s]+", os.getenv(env_name, "").strip()):
            if value:
                try:
                    parsed.add(int(value))
                except ValueError:
                    print(f"⚠️ Ignoring invalid Telegram ID in {env_name}: {value!r}")
    return parsed

# Every ID in ADMIN_ID or ADMIN_IDS is permanently exempt from missed-check-in alerts.
ADMIN_IDS = _parse_id_env("ADMIN_ID", "ADMIN_IDS")
ADMIN_ID = next(iter(ADMIN_IDS), None)  # backward compatibility for existing admin checks
LATE_BOT_TOKEN = os.getenv("LATE_BOT_TOKEN")
LATE_GROUP_ID = int(os.getenv("LATE_GROUP_ID")) if os.getenv("LATE_GROUP_ID") else None

late_bot = None
if LATE_BOT_TOKEN and LATE_GROUP_ID:
    late_bot = telebot.TeleBot(LATE_BOT_TOKEN)

if not BOT_TOKEN:
    raise Exception("❌ BOT_TOKEN is not set")

bot = telebot.TeleBot(BOT_TOKEN)

# ===== Config =====
ACTIVITY_TIMES = {
    "Eating": 30,
    "ToiletLarge": 20,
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

def format_duration_hms(total_seconds):
    """Format a non-negative duration as hours, minutes, and seconds."""
    seconds = max(0, int(total_seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}h {minutes}m {seconds}s"

# ===== 用户配置 =====
# HR IDs are configured only in Railway using comma-separated Telegram IDs.
HR_USERS = _parse_id_env("HR_IDS")
# All non-HR users automatically use the standard night shift.

# ===== Memory =====
user_activity = {}
user_sessions = {}
CHECK_IN_STATUS = {}
user_logs = {}
activity_timeout = {}

# ===== Persistent in-progress runtime state (Railway restart recovery) =====
RUNTIME_STATE_LOCK = threading.RLock()
STATE_LOCK_FILE = os.path.join(DATA_DIR, ".xwallet-workbot.lock")
_polling_lock_handle = None

def _runtime_json_default(value):
    if isinstance(value, datetime):
        return {"__runtime_type__": "datetime", "value": value.isoformat()}
    if isinstance(value, time):
        return {"__runtime_type__": "time", "value": value.isoformat()}
    if hasattr(value, "isoformat") and value.__class__.__name__ == "date":
        return {"__runtime_type__": "date", "value": value.isoformat()}
    return str(value)

def _runtime_json_hook(value):
    kind = value.get("__runtime_type__") if isinstance(value, dict) else None
    if kind == "datetime":
        return datetime.fromisoformat(value["value"])
    if kind == "time":
        return time.fromisoformat(value["value"])
    if kind == "date":
        from datetime import date
        return date.fromisoformat(value["value"])
    return value

def save_runtime_state():
    """Atomically save active shifts, activities, counters and timeout flags."""
    with RUNTIME_STATE_LOCK:
        payload = {
            "saved_at": now(),
            "check_in_status": CHECK_IN_STATUS,
            "user_activity": user_activity,
            "user_sessions": user_sessions,
            "activity_timeout": activity_timeout,
        }
        temp_path = RUNTIME_STATE_FILE + ".tmp"
        try:
            with open(temp_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2,
                          default=_runtime_json_default)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, RUNTIME_STATE_FILE)
        except Exception as exc:
            print(f"❌ Runtime state save failed: {exc}")

def load_runtime_state():
    """Restore active shifts and in-progress activities after process restart."""
    if not os.path.exists(RUNTIME_STATE_FILE):
        print("ℹ️ No runtime_state.json found; starting with no active shift snapshot")
        return
    try:
        with open(RUNTIME_STATE_FILE, "r", encoding="utf-8") as handle:
            payload = json.load(handle, object_hook=_runtime_json_hook)
        CHECK_IN_STATUS.update({int(k): v for k, v in payload.get("check_in_status", {}).items()})
        user_activity.update({int(k): v for k, v in payload.get("user_activity", {}).items()})
        user_sessions.update({int(k): v for k, v in payload.get("user_sessions", {}).items()})
        activity_timeout.update({int(k): v for k, v in payload.get("activity_timeout", {}).items()})
        print(
            f"✅ Runtime state restored: {len(CHECK_IN_STATUS)} active shifts, "
            f"{len(user_activity)} active activities"
        )
    except Exception as exc:
        print(f"❌ Runtime state restore failed: {exc}")

def acquire_single_instance_lock():
    """Prevent overlapping processes sharing this Railway Volume from polling twice."""
    global _polling_lock_handle
    handle = open(STATE_LOCK_FILE, "a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise RuntimeError(
            "Another X-WALLET Work Bot process already owns this Volume lock. "
            "Keep one Railway replica and one active deployment for this BOT_TOKEN."
        )
    _polling_lock_handle = handle
    print("✅ Single-instance Telegram polling lock acquired")

def schedule_activity_timeout(uid, name, act, start_dt):
    """Resume timeout countdown using the original activity start time."""
    limit_seconds = ACTIVITY_TIMES.get(act, 0) * 60
    elapsed = max(0, (now() - start_dt).total_seconds())
    remaining = max(0, limit_seconds - elapsed)
    timer = threading.Timer(
        remaining, _activity_timeout_callback,
        args=(uid, name, act, start_dt)
    )
    timer.daemon = True
    timer.start()

def _activity_timeout_callback(uid, name, act, start_dt):
    current = user_activity.get(uid)
    if not current or current.get("start_dt") != start_dt:
        return
    if activity_timeout.get(uid):
        return
    activity_timeout[uid] = True
    save_runtime_state()
    _record_discipline(
        uid, "timeout", event_type="timeout",
        event_id=f"timeout:{uid}:{start_dt.isoformat()}:{act}"
    )
    activity_name = ACTIVITY_LABELS.get(act, "Other")
    timeout_msg = (
        f'<a href="tg://user?id={uid}">{name}</a>💸+{uid} '
        f"【X-WALLET】 {activity_name} TIMEOUT ⚠️"
    )
    send_group("⏰ " + timeout_msg, parse_mode="HTML")
    send_late_notice("⏰ " + timeout_msg, parse_mode="HTML")

def restore_activity_timers():
    restored = 0
    for uid, data in list(user_activity.items()):
        act = data.get("act")
        start_dt = data.get("start_dt")
        if act in ACTIVITY_TIMES and isinstance(start_dt, datetime):
            schedule_activity_timeout(uid, data.get("name") or str(uid), act, start_dt)
            restored += 1
    print(f"✅ Restored {restored} active activity timer(s)")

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
        f"🍽 Eat: {s['Eating']} / {MAX_TIMES['Eating']} TIME (1Time-{ACTIVITY_TIMES['Eating']}Min)\n"
        f"💧 Pee: {s['ToiletSmall']} / {MAX_TIMES['ToiletSmall']} TIME (1Time-{ACTIVITY_TIMES['ToiletSmall']}Min)\n"
        f"🚽 Toilet: {s['ToiletLarge']} / {MAX_TIMES['ToiletLarge']} TIME (1Time-{ACTIVITY_TIMES['ToiletLarge']}Min)\n"
        f"🚬 Smoking: {s['Smoking']} / {MAX_TIMES['Smoking']} TIME (1Time-{ACTIVITY_TIMES['Smoking']}Min)\n"
        f"📝 Other: {s['Other']} / {MAX_TIMES['Other']} TIME (1Time-{ACTIVITY_TIMES['Other']}Min)"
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
    if uid in HR_USERS:
        return {"role": "HR", "shift": "DAY", "start": time(9, 0), "end": time(19, 0)}
    # All non-HR employees use the same standard night shift.
    return {"role": "STAFF", "shift": "NIGHT", "start": time(20, 30), "end": time(9, 30), "cross_day": True}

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
            late_bot.send_message(LATE_GROUP_ID, msg, parse_mode=parse_mode)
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
                # Admin IDs configured in Railway are permanently exempt from missed-check-in checks.
                if uid in ADMIN_IDS:
                    continue

                month_key = today.strftime("%Y-%m")
                date_key = today.strftime("%Y-%m-%d")
                rec = ATTENDANCE.get(uid, {}).get(month_key, {}).get(date_key, {})

                if uid in HR_USERS:
                    limit_dt = datetime.combine(today, time(9, 4), tzinfo=LOCAL_TZ)
                    key = (uid, "HR_DAY", today)
                    if limit_dt <= now_dt < limit_dt + timedelta(seconds=60) and key not in MISSED_CHECK_SENT:
                        if not rec.get("checkin") and not _leave_approved_for_date(uid, today):
                            send_late_notice_by_id(uid, "HR")
                            MISSED_CHECK_SENT.add(key)
                    continue

                p_limit = datetime.combine(today, time(20, 34), tzinfo=LOCAL_TZ)
                key_p = (uid, "PROMO_NIGHT_NEW", today)
                if p_limit <= now_dt < p_limit + timedelta(seconds=60) and key_p not in MISSED_CHECK_SENT:
                    if not rec.get("checkin") and not rec.get("night_checkin") and not _leave_approved_for_date(uid, today):
                        send_late_notice_by_id(uid, "普通员工夜班(20:30)")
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

# ===== Admin commands for monthly discipline records =====
def _is_discipline_admin(message):
    return bool(message.from_user and message.from_user.id in ADMIN_IDS)

@bot.message_handler(commands=["leaveapproved"])
def admin_leave_approved(message):
    if not _is_discipline_admin(message):
        return
    # Usage: /leaveapproved <telegram_user_id> one [YYYY-MM-DD] [reason]
    parts = (message.text or "").split(maxsplit=4)
    if len(parts) < 3:
        bot.reply_to(message, "Usage: /leaveapproved <user_id> one [YYYY-MM-DD] [reason]")
        return
    try:
        target_uid = int(parts[1])
    except ValueError:
        bot.reply_to(message, "Invalid Telegram User ID.")
        return
    if parts[2].lower() != "one":
        bot.reply_to(message, "Leave type must be 'one' (1 day).")
        return
    leave_date = now().date()
    reason_index = 3
    if len(parts) >= 4 and re.fullmatch(r"\\d{4}-\\d{2}-\\d{2}", parts[3]):
        try:
            leave_date = datetime.strptime(parts[3], "%Y-%m-%d").date()
            reason_index = 4
        except ValueError:
            bot.reply_to(message, "Invalid date. Use YYYY-MM-DD.")
            return
    reason = parts[reason_index] if len(parts) > reason_index else "Not specified"
    leave_date_text = leave_date.isoformat()
    if _leave_approved_for_date(target_uid, leave_date):
        bot.reply_to(message, "Approved leave for this date is already recorded.")
        return
    event_id = f"leave-approved:{message.chat.id}:{message.message_id}"
    saved = _record_discipline(
        target_uid, "leave_days", 1, event_type="leave_approved",
        event_at=datetime.combine(leave_date, time(12, 0), tzinfo=LOCAL_TZ),
        event_id=event_id,
        details={"leave_type": "one", "reason": reason, "leave_date": leave_date_text}
    )
    if saved:
        bot.reply_to(message, f"✅ Leave approved recorded: {target_uid} — 1 day ({leave_date_text}).")
        mention = f'<a href="tg://user?id={target_uid}">{target_uid}</a>'
        send_late_notice(
            f"✅ Leave approved\\n👤 {mention}\\n🏖 Leave: 1 day\\n"
            f"⚠️ No check-in required for {leave_date_text}.",
            parse_mode="HTML"
        )
    else:
        bot.reply_to(message, "This approval message was already recorded.")

@bot.message_handler(commands=["deduct"])
def admin_deduct_points(message):
    if not _is_discipline_admin(message):
        return
    # Usage: /deduct <telegram_user_id> <points> [reason]
    parts = (message.text or "").split(maxsplit=3)
    if len(parts) < 3:
        bot.reply_to(message, "Usage: /deduct <user_id> <points> [reason]")
        return
    try:
        target_uid = int(parts[1])
        points = int(parts[2])
        if points <= 0:
            raise ValueError
    except ValueError:
        bot.reply_to(message, "User ID and points must be positive integers.")
        return
    reason = parts[3] if len(parts) > 3 else "Not specified"
    event_id = f"deduct:{message.chat.id}:{message.message_id}"
    if _record_discipline(target_uid, "points", points, event_type="points_deducted",
                          event_id=event_id, details={"reason": reason}):
        bot.reply_to(message, f"✅ Deducted {points} point(s) recorded for {target_uid}.")
    else:
        bot.reply_to(message, "This deduction was already recorded.")

@bot.message_handler(commands=["monthly_stats"])
def admin_monthly_stats(message):
    if not _is_discipline_admin(message):
        return
    current = now()
    rows = DISCIPLINE.get("months", {}).get(_month_key(current), {})
    if not rows:
        bot.reply_to(message, f"📊 Monthly statistics: {current.year}/{current.month}月\\nNo records yet.")
        return
    output = [f"📊 X-WALLET Monthly Discipline — {current.year}/{current.month}月"]
    for uid, row in sorted(rows.items()):
        output.append(
            f"\\n👤 {uid}\\n"
            f"⏰ Late: {row.get('late', 0)} times | 🚪 Early Leave: {row.get('early_leave', 0)} times\\n"
            f"⚠️ TIMEOUT: {row.get('timeout', 0)} times | 🏖 Leave: {row.get('leave_days', 0)} days\\n"
            f"❌ Deducted Points: {row.get('points', 0)}"
        )
    bot.reply_to(message, "\\n".join(output))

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
        status_line = f"🟢 已上班：{CHECK_IN_STATUS[uid]['time'].strftime('%I:%M:%S %p')}"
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
        f"Start: {start_dt.strftime('%I:%M:%S %p')}\n"
        f"End: {end_dt.strftime('%I:%M:%S %p')}\n"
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
    push_xwallet_attendance("checkout", uid, event_at=out_time, employee_name=name)
    
    # 1. 动态计算班次结束时间
    shift_end_dt = datetime.combine(logical_date, shift_info["end"], tzinfo=LOCAL_TZ)
    if shift_info.get("cross_day"):
        shift_end_dt += timedelta(days=1)
    shift_start_dt = datetime.combine(logical_date, shift_info["start"], tzinfo=LOCAL_TZ)

    # Overtime includes only time before scheduled start and after scheduled end.
    overtime_before = max(0.0, (shift_start_dt - in_time).total_seconds())
    overtime_after = max(0.0, (out_time - shift_end_dt).total_seconds())
    overtime_seconds = int(overtime_before + overtime_after)
    overtime_str = (
        f"{overtime_seconds // 3600}h "
        f"{(overtime_seconds % 3600) // 60}m "
        f"{overtime_seconds % 60}s"
    )

    # Calculate actual elapsed work duration.
    diff = out_time - in_time
    duration_seconds = int(diff.total_seconds())
    duration_str = f"{duration_seconds // 3600}h {(duration_seconds % 3600) // 60}m {duration_seconds % 60}s"

    status_msg = "✅ On time"
    
    # 3. 判定早退 (凌晨 00:00 - 02:00 豁免)
    is_night_finish = (shift_info.get("cross_day") and out_time.time() < time(2, 0))
    
    if not is_night_finish and out_time < shift_end_dt:
        early_leave_seconds = max(0, int((shift_end_dt - out_time).total_seconds()))
        early_leave_minutes = early_leave_seconds // 60
        early_leave_duration = format_duration_hms(early_leave_seconds)
        if early_leave_seconds > 5 * 60:
            status_msg = f"⚠️ Early Leave: {early_leave_duration}"
            _record_discipline(
                uid, "early_leave", event_type="early_leave",
                event_id=f"early:{uid}:{logical_date.isoformat()}:{shift_info.get('shift')}",
                details={
                    "early_leave_minutes": early_leave_minutes,
                    "early_leave_seconds": early_leave_seconds,
                    "early_leave_duration": early_leave_duration
                }
            )
            late_group_out_msg = f"👤 <a href=\"tg://user?id={uid}\">{name}</a>💸+{uid} 提前下班 ⚠️ Early Leave: {early_leave_duration}"
            send_late_notice(late_group_out_msg, parse_mode="HTML")

    # 4. Monthly discipline summary.
    monthly = get_monthly_discipline(uid, out_time)
    msg = (
        f"👤 {name}💸+{uid}【X-WALLET】\n\n"
        f"✅ Checked out successfully\n"
        f"📅 Check-in time: {in_time.strftime('%Y-%m-%d %I:%M:%S %p')}\n"
        f"📅 Check-out time: {out_time.strftime('%Y-%m-%d %I:%M:%S %p')}\n"
        f"⏰ Work duration: {duration_str}\n"
        f"⏳ Overtime: {overtime_str}\n"
        f"{status_msg}\n\n"
        f"📊 Monthly Attendance Statistics\n\n"
        f"⏰ Late: {monthly.get('late', 0)} times\n"
        f"🚪 Early Leave: {monthly.get('early_leave', 0)} times\n"
        f"⚠️ TIMEOUT: {monthly.get('timeout', 0)} times\n"
        f"🏖 Leave: {monthly.get('leave_days', 0)} days\n"
        f"❌ Deducted Points: {monthly.get('points', 0)} Points\n\n"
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

    display_name = f"{uid}+{name}"
    activity_name = ACTIVITY_LABELS[act]

    send_group(
        f"👤 {display_name}\n"
        f"📅 Time: {start_dt.strftime('%Y-%m-%d %I:%M:%S %p')}\n"
        f"✅ Activity: {activity_name}\n"
        f"⚠️ This is your {ordinal(user_sessions[uid][act])} {activity_name}, "
        f"remaining {MAX_TIMES[act]-user_sessions[uid][act]} times this shift\n\n"
        f"👇 Please click [Return] after finishing the activity"
    )

    safe_pm(uid, f"✅ {activity_name} started")

    schedule_activity_timeout(uid, name, act, start_dt)

# ===== Check In (上班) =====
def check_in(uid, name):
    now_dt = now()

    if uid in CHECK_IN_STATUS:
        safe_pm(uid, "❌ You are already checked in.")
        return

    shift_info = get_shift_standard(now_dt, uid)
    if not shift_info:
        safe_pm(uid, "⛔ 当前不在你的上班班次时间内")
        return

    logical_date = now_dt.date()
    if shift_info.get("shift") == "NIGHT" and now_dt.time() < time(3, 0):
        logical_date -= timedelta(days=1)

    shift_start_dt = datetime.combine(logical_date, shift_info["start"], tzinfo=LOCAL_TZ)
    
    late_seconds = max(0, int((now_dt - shift_start_dt).total_seconds()))
    late_minutes = late_seconds // 60  # Keep the existing minutes field for monthly summaries.
    late_duration = format_duration_hms(late_seconds)

    CHECK_IN_STATUS[uid] = {
        "time": now_dt,
        "logical_date": logical_date,
        "shift": shift_info
    }
    push_xwallet_attendance("checkin", uid, event_at=now_dt)

    month_key = logical_date.strftime("%Y-%m")
    date_key = logical_date.strftime("%Y-%m-%d")
    ATTENDANCE[uid].setdefault(month_key, {})
    ATTENDANCE[uid][month_key].setdefault(date_key, {})
    day_rec = ATTENDANCE[uid][month_key][date_key]

    if shift_info["role"] == "HR":
        day_rec["checkin"] = now_dt
    else:
        day_rec["night_checkin"] = now_dt

    day_rec["late_minutes"] = max(day_rec.get("late_minutes", 0), late_minutes)
    if late_seconds > 0:
        _record_discipline(
            uid, "late", event_type="late",
            event_id=f"late:{uid}:{logical_date.isoformat()}:{shift_info.get('shift')}",
            details={
                "late_minutes": late_minutes,
                "late_seconds": late_seconds,
                "late_duration": late_duration,
                "shift": shift_info.get("shift")
            }
        )

    msg = f"✅ {name} checked in at {now_dt.strftime('%I:%M:%S %p')}"
    if late_seconds > 0:
        msg += f" ⚠️ Late {late_duration}"
    send_group(msg)

    # 🟢【迟到】异常通知群 @提及
    if late_minutes > 0:
        shift_name = f"{shift_info['shift']}".lower() # 获取班次名 (morning / night)
        late_group_msg = f"👤 <a href=\"tg://user?id={uid}\">{name}</a>💸+{uid}{shift_name} ⚠️ late {late_duration}"
        send_late_notice(late_group_msg, parse_mode="HTML")

    save_attendance()
    save_runtime_state()

    bot_checkin_pm = (
        f"✅ 已上班 {name} checked in at {now_dt.strftime('%I:%M:%S %p')}\n"
        f"👔 班次：{shift_info['role']} {shift_info['shift']}\n"
        f"⏰ 迟到：{late_duration}"
    )
    safe_pm(uid, bot_checkin_pm, reply_markup=main_keyboard())


# ===== Admin-only /test: preview every attendance keyboard action =====
TEST_ACTIONS = {
    "checkin": "🏢 Check In",
    "checkout": "🏠 Check Out",
    "eat": "🍽 Eat",
    "smoking": "🚬 Smoking",
    "pee": "💧 Pee",
    "toilet": "🚽 Toilet",
    "other": "📝 Other",
    "return": "↩ Return",
}

def _is_test_admin(user_id):
    return int(user_id) in ADMIN_IDS

@bot.message_handler(commands=["test"])
def admin_test_menu(message):
    if message.chat.type != "private":
        bot.reply_to(message, "🔒 Please use /test in the bot private chat.")
        return
    if not _is_test_admin(message.from_user.id):
        bot.reply_to(message, "⛔ You are not authorized to use /test.")
        return

    keyboard = telebot.types.InlineKeyboardMarkup(row_width=2)
    test_buttons = [
        telebot.types.InlineKeyboardButton(label, callback_data=f"worktest:{key}")
        for key, label in TEST_ACTIONS.items()
    ]
    for index in range(0, len(test_buttons), 2):
        keyboard.row(*test_buttons[index:index + 2])

    bot.send_message(
        message.chat.id,
        "🧪 <b>X-WALLET Work Bot Test</b>\n"
        "Select a button to send its matching test notification to the attendance group.\n"
        "Test messages use the production layout and do not change employee attendance records.",
        parse_mode="HTML",
        reply_markup=keyboard
    )

@bot.callback_query_handler(func=lambda call: call.data and call.data.startswith("worktest:"))
def admin_test_action(call):
    if not _is_test_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Not authorized.", show_alert=True)
        return

    action = call.data.split(":", 1)[1]
    if action not in TEST_ACTIONS:
        bot.answer_callback_query(call.id, "Unknown test action.", show_alert=True)
        return

    test_name = call.from_user.first_name or "Admin Test"
    test_uid = call.from_user.id
    now_dt = now()
    stamp = now_dt.strftime("%Y-%m-%d %I:%M:%S %p")
    checkin_dt = now_dt - timedelta(hours=8, minutes=12, seconds=34)
    duration_seconds = int((now_dt - checkin_dt).total_seconds())
    duration_text = format_duration_hms(duration_seconds)
    test_header = f"🧪 TEST | {test_name} (ID: {test_uid})"

    if action == "checkin":
        text = (
            f"{test_header}\n"
            f"✅ {test_name} checked in at {now_dt.strftime('%I:%M:%S %p')}\n"
            f"👔 Shift: TEST\n"
            f"⏰ Late: 0h 0m 0s"
        )
    elif action == "checkout":
        text = (
            f"{test_header}\n\n"
            f"✅ Checked out successfully\n"
            f"📅 Check-in time: {checkin_dt.strftime('%Y-%m-%d %I:%M:%S %p')}\n"
            f"📅 Check-out time: {stamp}\n"
            f"⏰ Work duration: {duration_text}\n"
            f"⏳ Overtime: 0h 0m 0s\n"
            f"✅ On time\n\n"
            f"📊 Monthly Attendance Statistics\n\n"
            f"⏰ Late: 0 times\n"
            f"🚪 Early Leave: 0 times\n"
            f"⚠️ TIMEOUT: 0 times\n"
            f"🏖 Leave: 0 days\n"
            f"❌ Deducted Points: 0 Points\n\n"
            f"📅 Statistics Period: {now_dt.year}/{now_dt.month}\n"
            f"🛡️ X-WALLET Attendance System"
        )
    elif action in ("eat", "smoking", "pee", "toilet", "other"):
        activity_map = {
            "eat": ("Eating", "Eat", "30", "3"),
            "smoking": ("Smoking", "Smoking", "10", "4"),
            "pee": ("ToiletSmall", "Pee", "10", "4"),
            "toilet": ("ToiletLarge", "Toilet", "20", "1"),
            "other": ("Other", "Other", "15", "2"),
        }
        _, activity_label, allowed_minutes, max_times = activity_map[action]
        text = (
            f"{test_header}\n"
            f"📅 Time: {stamp}\n"
            f"✅ Activity: {activity_label}\n"
            f"⚠️ This is your 1st {activity_label}, remaining {int(max_times)-1} times this shift\n\n"
            f"👇 Please click [Return] after finishing the activity"
        )
    else:  # Return
        text = (
            f"{test_header}\n"
            f"↩️ Returned\n"
            f"Activity: Eating\n"
            f"Start: {checkin_dt.strftime('%I:%M:%S %p')}\n"
            f"End: {now_dt.strftime('%I:%M:%S %p')}\n"
            f"Duration: 8:12"
        )

    try:
        if not GROUP_CHAT_ID:
            bot.answer_callback_query(call.id, "GROUP_CHAT_ID is not configured.", show_alert=True)
            return
        bot.send_message(GROUP_CHAT_ID, text)
        bot.answer_callback_query(call.id, f"{TEST_ACTIONS[action]} test sent.")
        bot.send_message(
            call.message.chat.id,
            f"✅ {TEST_ACTIONS[action]} test notification sent to the group."
        )
    except Exception as exc:
        print(f"❌ Work Bot test action failed ({action}): {exc}")
        bot.answer_callback_query(call.id, "Test failed. Check the bot logs.", show_alert=True)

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
          
# ===== Run =====
if __name__ == "__main__":
    load_attendance()
    load_registered_users()
    load_discipline()
    load_runtime_state()
    restore_activity_timers()
    acquire_single_instance_lock()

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

    print("🤖 Bot started (JSON persistence)")

    polling_delay = 5
    while True:
        try:
            bot.infinity_polling(
                skip_pending=True,
                timeout=20,
                long_polling_timeout=20
            )
            polling_delay = 5
            print("⚠️ Telegram polling returned; restarting polling shortly")
            time_module.sleep(2)
        except Exception as exc:
            message = str(exc)
            if "409" in message or "Conflict" in message:
                print(
                    "❌ Telegram 409 Conflict: another process is using getUpdates "
                    "with this BOT_TOKEN. Check Railway replicas and any other host. "
                    "Retrying in 30 seconds."
                )
                time_module.sleep(30)
            else:
                print(f"⚠️ Telegram polling stopped: {exc}; retrying in {polling_delay}s")
                time_module.sleep(polling_delay)
                polling_delay = min(polling_delay * 2, 60)
