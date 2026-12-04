import json
import os
import re
import time
from pathlib import Path
from typing import Any

import requests

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.environ.get("TELEGRAM_ADMIN_ID", "").strip()
ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW.isdigit() else None

STATE_FILE = Path("state.json")
MAX_USERS = 20
REQUEST_TIMEOUT = 20
IG_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/121.0.0.0 Mobile Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {"offset": 0, "users": {}}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("state must be an object")
        data.setdefault("offset", 0)
        data.setdefault("users", {})
        return data
    except Exception:
        # Do not silently overwrite a corrupted state file.
        raise RuntimeError("state.json is unreadable; restore it from Git history.")


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def telegram(method: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    if not BOT_TOKEN:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN GitHub Actions secret.")
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    response = requests.post(url, json=payload or {}, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error in {method}: {result}")
    return result


def send_message(chat_id: int, text: str) -> None:
    telegram("sendMessage", {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    })


def clean_username(value: str) -> str | None:
    value = value.strip()
    if value.startswith("https://www.instagram.com/"):
        value = value.split("instagram.com/", 1)[1].split("/", 1)[0]
    value = value.lstrip("@").strip().strip("/")
    if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", value):
        return None
    return value.lower()


def check_instagram(username: str) -> tuple[str, str]:
    """Return a cautious public-page signal, never a definitive recovery verdict."""
    url = f"https://www.instagram.com/{username}/"
    try:
        response = requests.get(
            url,
            headers=IG_HEADERS,
            timeout=REQUEST_TIMEOUT,
            allow_redirects=True,
        )
    except requests.RequestException as exc:
        return "unknown", f"Network error: {type(exc).__name__}"

    body = response.text[:1_500_000].lower()

    if response.status_code == 404 or "sorry, this page isn't available" in body:
        return "unavailable_signal", "Instagram returned a not-found/unavailable signal"

    if response.status_code == 200:
        # Look for a public profile title/canonical page, without assuming every 200 is a profile.
        has_profile_title = (
            'property="og:title"' in body
            or "og:title" in body and "instagram" in body
        )
        has_profile_canonical = (
            f'instagram.com/{username}/' in body
            or f'"username":"{username}"' in body
        )
        if has_profile_title and has_profile_canonical:
            return "visible_signal", "Public profile page appears visible"
        return "unknown", "HTTP 200, but Instagram did not expose a clear public profile signal"

    if response.status_code in (401, 403, 429):
        return "unknown", f"Instagram limited or blocked the request (HTTP {response.status_code})"

    return "unknown", f"Unclear response (HTTP {response.status_code})"


def state_label(status: str) -> str:
    return {
        "visible_signal": "ظهرت إشارة أن الملف الشخصي ظاهر",
        "unavailable_signal": "ظهرت إشارة أن الصفحة غير متاحة",
        "unknown": "الحالة غير مؤكدة (حجب/تقييد/استجابة غير واضحة)",
    }.get(status, "غير معروف")


def handle_message(message: dict[str, Any], state: dict[str, Any]) -> bool:
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    sender_id = (message.get("from") or {}).get("id")
    text = (message.get("text") or "").strip()

    if not chat_id or not sender_id or not text:
        return False

    if ADMIN_ID is None:
        if text.startswith("/start") or text.startswith("/id"):
            send_message(
                chat_id,
                "أهلاً! رقم حساب Telegram الخاص بك هو:\n"
                f"{sender_id}\n\n"
                "ضع هذا الرقم في GitHub → Settings → Secrets and variables → Actions "
                "باسم TELEGRAM_ADMIN_ID، ثم أعد تشغيل Workflow.",
            )
        else:
            send_message(chat_id, "إعداد المالك غير مكتمل. أرسل /start لمعرفة رقم Telegram الخاص بك.")
        return False

    if int(sender_id) != ADMIN_ID:
        return False

    users: dict[str, Any] = state["users"]

    if text.startswith("/start") or text.startswith("/help"):
        send_message(
            chat_id,
            "بوت مراقبة إشارات صفحات Instagram العامة.\n\n"
            "أرسل اسم المستخدم فقط مثل: @example\n"
            "/add username — إضافة\n"
            "/remove username — حذف\n"
            "/list — عرض القائمة\n"
            "/status — شرح الحالات\n\n"
            "الفحص مجدول كل 5 دقائق تقريباً. النتائج إشارات عامة وليست تأكيداً لفك التعطيل.",
        )
        return False

    if text.startswith("/list"):
        if not users:
            send_message(chat_id, "لا توجد أسماء مستخدمين قيد المتابعة.")
        else:
            lines = ["الحسابات قيد المتابعة:"]
            for name, item in sorted(users.items()):
                lines.append(f"@{name} — {state_label(item.get('status', 'unknown'))}")
            send_message(chat_id, "\n".join(lines))
        return False

    if text.startswith("/status"):
        send_message(
            chat_id,
            "visible_signal: إشارة ظهور عامة.\n"
            "unavailable_signal: إشارة صفحة غير متاحة.\n"
            "unknown: لا يمكن الجزم بسبب قيود Instagram أو استجابة غير واضحة.\n"
            "أي تغير لا يثبت وحده أن الحساب استُعيد من التعطيل.",
        )
        return False

    if text.startswith("/remove"):
        parts = text.split(maxsplit=1)
        if len(parts) != 2:
            send_message(chat_id, "استخدم: /remove username")
            return False
        name = clean_username(parts[1])
        if not name or name not in users:
            send_message(chat_id, "اسم المستخدم غير موجود في قائمة المتابعة.")
            return False
        del users[name]
        send_message(chat_id, f"تم حذف @{name} من قائمة المتابعة.")
        return True

    if text.startswith("/add"):
        parts = text.split(maxsplit=1)
        if len(parts) != 2:
            send_message(chat_id, "استخدم: /add username")
            return False
        raw_name = parts[1]
    else:
        raw_name = text

    name = clean_username(raw_name)
    if not name:
        send_message(chat_id, "لم أفهم اسم المستخدم. أرسل اليوزر فقط مثل @example.")
        return False

    if name in users:
        send_message(chat_id, f"@{name} موجود بالفعل في قائمة المتابعة.")
        return False

    if len(users) >= MAX_USERS:
        send_message(chat_id, f"وصلت للحد التجريبي وهو {MAX_USERS} حساباً.")
        return False

    users[name] = {"status": None, "detail": ""}
    send_message(
        chat_id,
        f"تمت إضافة @{name}.\nسيُسجّل البوت أول حالة عامة في دورة الفحص القادمة.",
    )
    return True


def process_updates(state: dict[str, Any]) -> bool:
    changed = False
    result = telegram("getUpdates", {
        "offset": int(state.get("offset", 0)),
        "timeout": 0,
        "allowed_updates": ["message"],
    })
    for update in result.get("result", []):
        state["offset"] = max(int(state.get("offset", 0)), int(update["update_id"]) + 1)
        message = update.get("message")
        if message:
            changed = handle_message(message, state) or changed
        # Persist offset even when a message is not an admin command.
        changed = True
    return changed


def monitor_users(state: dict[str, Any]) -> bool:
    changed = False
    users: dict[str, Any] = state["users"]
    for index, (username, item) in enumerate(list(users.items())):
        status, detail = check_instagram(username)
        previous = item.get("status")

        if previous is None:
            item["status"] = status
            item["detail"] = detail
            changed = True
        elif status != previous:
            item["status"] = status
            item["detail"] = detail
            changed = True
            if ADMIN_ID is not None:
                send_message(
                    ADMIN_ID,
                    "🔔 تم رصد تغيّر في إشارة الصفحة\n"
                    f"الحساب: @{username}\n"
                    f"الحالة السابقة: {state_label(previous)}\n"
                    f"الحالة الحالية: {state_label(status)}\n"
                    f"التفصيل: {detail}\n\n"
                    "تنبيه: هذا تغيّر في استجابة الصفحة العامة، وليس تأكيداً رسمياً لاستعادة الحساب.",
                )
        # Keep request volume modest.
        if index < len(users) - 1:
            time.sleep(2)

    return changed


def main() -> None:
    state = load_state()
    changed = process_updates(state)
    changed = monitor_users(state) or changed
    if changed:
        save_state(state)


if __name__ == "__main__":
    main()
