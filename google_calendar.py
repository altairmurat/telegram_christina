import asyncio
import html
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.auth.exceptions import RefreshError
from googleapiclient.discovery import build
from telethon.errors import UserIsBlockedError, PeerIdInvalidError, InputUserDeactivatedError
from database import SessionLocal
import models
from timezone_helper import get_user_timezone, DEFAULT_TIMEZONE


def delete_user_token(user_id: int) -> None:
    with SessionLocal() as db:
        acc = db.query(models.GoogleAccount).filter_by(telegram_user_id=int(user_id)).first()
        if acc:
            acc.token_json = None
            db.commit()


def save_user_token(user_id: int, creds: Credentials) -> None:
    with SessionLocal() as db:
        acc = db.query(models.GoogleAccount).filter_by(telegram_user_id=int(user_id)).first()
        if not acc:
            acc = models.GoogleAccount(telegram_user_id=int(user_id))
            db.add(acc)
        acc.token_json = creds.to_json()
        db.commit()


def load_user_creds(user_id: int) -> Credentials | None:
    with SessionLocal() as db:
        acc = db.query(models.GoogleAccount).filter_by(telegram_user_id=int(user_id)).first()
        if not acc or not acc.token_json:
            return None
        creds = Credentials.from_authorized_user_info(json.loads(acc.token_json))
        if creds.expired and creds.refresh_token:
            try:
                creds.refresh(GoogleAuthRequest())
                acc.token_json = creds.to_json()
                db.commit()
            except RefreshError:
                acc.token_json = None
                db.commit()
                return None
        return creds


def get_gmail_client_for(user_id: int):
    creds = load_user_creds(user_id)
    return build("gmail", "v1", credentials=creds) if creds else None


def _get_tz(tz_name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name or DEFAULT_TIMEZONE)
    except Exception:
        return ZoneInfo(DEFAULT_TIMEZONE)


def _to_aware(dt_str: str, tz_name: str | None = DEFAULT_TIMEZONE) -> datetime | None:
    """Парсит ISO-строку; если часовой пояс не указан — считает время локальным для tz_name."""
    if not dt_str:
        return None
    s = dt_str.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"  # fromisoformat в Python 3.10 не понимает суффикс Z
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_get_tz(tz_name))
    return dt


def _ensure_rfc3339(dt_str: str, tz_name: str | None = DEFAULT_TIMEZONE) -> str:
    """Обеспечивает формат даты RFC3339 с часовым поясом (смещение берётся из tz_name, если его нет в строке)."""
    dt = _to_aware(dt_str, tz_name)
    return dt.isoformat() if dt else (dt_str or "").strip()


def _parse_to_utc(dt_str: str, tz_name: str | None = DEFAULT_TIMEZONE) -> datetime | None:
    """Парсит строку даты в naive UTC datetime для точного планирования напоминания."""
    dt = _to_aware(dt_str, tz_name)
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt else None


def build_calendar_service(creds):
    """Создает Google Calendar API сервис из учетных данных."""
    return build("calendar", "v3", credentials=creds)

def _normalize_reminder_overrides(raw_overrides: list[dict]) -> list[dict]:
    """Нормализует reminder overrides для Google Calendar API: [0..40320] мин, дедуп, максимум 5."""
    normalized: list[dict] = []
    seen: set[tuple[str, int]] = set()
    for item in raw_overrides:
        method = str(item.get("method") or "popup")
        mins = max(0, min(40320, int(item.get("minutes", 15))))
        key = (method, mins)
        if key in seen:
            continue
        seen.add(key)
        normalized.append({"method": method, "minutes": mins})
        if len(normalized) >= 5:
            break
    return normalized


def create_calendar_event(
    creds,
    summary: str,
    start_iso: str,
    end_iso: str = "",
    description: str = "",
    is_important: bool = False,
    reminder_minutes: list[int] | None = None,
    tz_name: str = DEFAULT_TIMEZONE
) -> dict:
    """Создает событие в Google Календаре пользователя с гибкими напоминаниями."""
    st_dt = _to_aware(start_iso, tz_name)
    if st_dt is None:
        raise ValueError(f"Некорректная дата/время начала: {start_iso!r}")

    en_dt = _to_aware(end_iso, tz_name) if end_iso else None
    if en_dt is None or en_dt <= st_dt:
        # Конец не указан или <= начала — событие длительностью 1 час
        en_dt = st_dt + timedelta(hours=1)

    start_rfc = st_dt.isoformat()
    end_rfc = en_dt.isoformat()

    service = build_calendar_service(creds)

    priority_label = "🔥 Высокий (Очень важно)" if is_important else "Обычный"
    full_desc = (description or "").strip()
    full_desc += f"\n\n---\nСоздано ассистентом Кристиной\nПриоритет: {priority_label}"

    body = {
        "summary": summary,
        "description": full_desc.strip(),
        "start": {
            "dateTime": start_rfc,
            "timeZone": tz_name,
        },
        "end": {
            "dateTime": end_rfc,
            "timeZone": tz_name,
        },
        "colorId": "11" if is_important else "1",  # 11 - Красный (Flamingo) для важных дел
        "reminders": {
            "useDefault": False,
            "overrides": []
        }
    }

    if is_important:
        raw_overrides = [
            {"method": "popup", "minutes": 10},
            {"method": "popup", "minutes": 30},
            {"method": "popup", "minutes": 60},
            {"method": "email", "minutes": 60},
        ]
        if reminder_minutes is not None:
            if 0 in reminder_minutes:
                raw_overrides.insert(0, {"method": "popup", "minutes": 0})
            for m in reminder_minutes:
                raw_overrides.append({"method": "popup", "minutes": m})
        body["reminders"]["overrides"] = _normalize_reminder_overrides(raw_overrides)
    else:
        mins = reminder_minutes if reminder_minutes is not None else [15]
        raw_overrides = [{"method": "popup", "minutes": m} for m in mins]
        body["reminders"]["overrides"] = _normalize_reminder_overrides(raw_overrides)

    event = service.events().insert(calendarId="primary", body=body).execute()
    return event

def list_calendar_events(
    creds,
    max_results: int = 10,
    time_min_iso: str = None,
    time_max_iso: str = None,
    tz_name: str = DEFAULT_TIMEZONE
) -> list[dict]:
    """Возвращает список ближайших событий из Google Календаря."""
    service = build_calendar_service(creds)
    now_utc = datetime.now(timezone.utc).isoformat()
    dt_min = _to_aware(time_min_iso, tz_name) if time_min_iso else None
    t_min = dt_min.isoformat() if dt_min else now_utc

    kwargs = {
        "calendarId": "primary",
        "timeMin": t_min,
        "maxResults": max_results,
        "singleEvents": True,
        "orderBy": "startTime"
    }
    if time_max_iso:
        dt_max = _to_aware(time_max_iso, tz_name)
        if dt_max:
            kwargs["timeMax"] = dt_max.isoformat()

    res = service.events().list(**kwargs).execute()
    items = res.get("items", [])
    
    events_list = []
    local_tz = _get_tz(tz_name)
    for it in items:
        st = it.get("start", {}).get("dateTime") or it.get("start", {}).get("date") or ""
        en = it.get("end", {}).get("dateTime") or it.get("end", {}).get("date") or ""
        if "T" in st:
            dt_st = _to_aware(st, tz_name)
            start_local = dt_st.astimezone(local_tz).strftime("%d.%m в %H:%M") if dt_st else st
        elif len(st) >= 10:
            start_local = f"{st[8:10]}.{st[5:7]} (весь день)"
        else:
            start_local = st
        color = it.get("colorId", "1")
        events_list.append({
            "id": it.get("id"),
            "summary": it.get("summary", "Без названия"),
            "start": st,
            "start_local": start_local,
            "end": en,
            "link": it.get("htmlLink", ""),
            "is_important": (color == "11") or ("важн" in (it.get("description", "")).lower())
        })
    return events_list

def schedule_telegram_reminder(
    telegram_user_id: int,
    title: str,
    start_iso: str,
    is_important: bool,
    event_id: str = None,
    minutes_before: int = 15,
    tz_name: str = None
):
    """Планирует отправку прямого напоминания в Telegram за N минут до события."""
    tz_str = tz_name or get_user_timezone(telegram_user_id)
    utc_start = _parse_to_utc(start_iso, tz_str)
    if not utc_start:
        print(f"Cannot schedule Telegram reminder: unparseable start time {start_iso!r}")
        return

    remind_at = utc_start - timedelta(minutes=minutes_before)
    now_utc = datetime.utcnow()
    # Если время предварительного уведомления уже прошло, но само событие в будущем — напоминаем ровно в момент события!
    if remind_at <= now_utc:
        if utc_start > now_utc:
            remind_at = utc_start
        else:
            remind_at = now_utc + timedelta(seconds=10)

    try:
        # Форматируем красивую дату для текста напоминания (по местному часовому поясу пользователя)
        local_time = utc_start.replace(tzinfo=timezone.utc).astimezone(_get_tz(tz_str))
        time_str = local_time.strftime("%d.%m в %H:%M")

        with SessionLocal() as db:
            rem = models.CalendarReminder(
                telegram_user_id=telegram_user_id,
                event_id=event_id,
                title=title,
                event_time_str=time_str,
                remind_at=remind_at,
                is_important=is_important,
                is_sent=False
            )
            db.add(rem)
            db.commit()
    except Exception as e:
        print(f"Error scheduling Telegram reminder: {e}")

def _fetch_due_reminders_sync() -> list[dict]:
    now_utc = datetime.utcnow()
    with SessionLocal() as db:
        rows = db.query(models.CalendarReminder).filter(
            models.CalendarReminder.remind_at <= now_utc,
            models.CalendarReminder.is_sent == False,
        ).all()
        return [
            {
                "id": r.id,
                "uid": r.telegram_user_id,
                "title": r.title,
                "event_time_str": r.event_time_str,
                "is_important": bool(r.is_important),
                "overdue_sec": max(0.0, (now_utc - r.remind_at).total_seconds()) if r.remind_at else 0.0,
            }
            for r in rows
        ]


def _mark_reminders_sent_sync(ids: list[int]) -> None:
    if not ids:
        return
    with SessionLocal() as db:
        db.query(models.CalendarReminder).filter(
            models.CalendarReminder.id.in_(ids)
        ).update({"is_sent": True}, synchronize_session=False)
        db.commit()


async def run_reminder_worker(client):
    """
    Фоновый воркер: каждые 30 секунд проверяет базу на наступление времени напоминаний
    и отправляет компактные HTML-напоминания пользователям в Telegram (без блокировки event loop).
    """
    while True:
        try:
            due = await asyncio.to_thread(_fetch_due_reminders_sync)
            done_ids: list[int] = []

            for rem in due:
                imp_badge = " · 🔥 Важно" if rem["is_important"] else ""
                title_esc = html.escape(rem["title"] or "Задача")
                time_esc = html.escape(rem["event_time_str"] or "Скоро")
                msg_text = (
                    f"⏰ <b>Напоминание:</b> {title_esc}\n"
                    f"🕒 {time_esc}{imp_badge}"
                )
                try:
                    await client.send_message(rem["uid"], msg_text, parse_mode="html")
                    done_ids.append(rem["id"])
                except (UserIsBlockedError, PeerIdInvalidError, InputUserDeactivatedError):
                    done_ids.append(rem["id"])
                except Exception as ex:
                    print(f"Error sending reminder to {rem['uid']}: {ex}")
                    if rem["overdue_sec"] > 24 * 3600:
                        done_ids.append(rem["id"])

            if done_ids:
                await asyncio.to_thread(_mark_reminders_sent_sync, done_ids)
        except Exception as e:
            print(f"Reminder worker error: {e}")

        await asyncio.sleep(30)
