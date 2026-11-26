import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from googleapiclient.discovery import build
from database import SessionLocal
import models
from timezone_helper import get_user_timezone, DEFAULT_TIMEZONE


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
    service = build_calendar_service(creds)
    
    start_rfc = _ensure_rfc3339(start_iso, tz_name)
    end_rfc = _ensure_rfc3339(end_iso, tz_name) if end_iso else ""
    if not end_rfc:
        # Конец не указан — событие длительностью 1 час
        st_dt = _to_aware(start_iso, tz_name)
        end_rfc = (st_dt + timedelta(hours=1)).isoformat() if st_dt else start_rfc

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
        body["reminders"]["overrides"] = [
            {"method": "popup", "minutes": 10},
            {"method": "popup", "minutes": 30},
            {"method": "popup", "minutes": 60},
            {"method": "email", "minutes": 60}
        ]
    else:
        mins = reminder_minutes if reminder_minutes is not None else [15]
        body["reminders"]["overrides"] = [{"method": "popup", "minutes": max(0, int(m))} for m in mins]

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
    t_min = _ensure_rfc3339(time_min_iso, tz_name) if time_min_iso else now_utc

    kwargs = {
        "calendarId": "primary",
        "timeMin": t_min,
        "maxResults": max_results,
        "singleEvents": True,
        "orderBy": "startTime"
    }
    if time_max_iso:
        kwargs["timeMax"] = _ensure_rfc3339(time_max_iso, tz_name)

    res = service.events().list(**kwargs).execute()
    items = res.get("items", [])
    
    events_list = []
    for it in items:
        st = it.get("start", {}).get("dateTime") or it.get("start", {}).get("date") or ""
        en = it.get("end", {}).get("dateTime") or it.get("end", {}).get("date") or ""
        color = it.get("colorId", "1")
        events_list.append({
            "id": it.get("id"),
            "summary": it.get("summary", "Без названия"),
            "start": st,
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

async def run_reminder_worker(client):
    """
    Фоновый воркер: каждые 30 секунд проверяет базу на наступление времени напоминаний
    и отправляет сообщения пользователям в Telegram.
    """
    while True:
        try:
            now_utc = datetime.utcnow()
            due_reminders = []
            with SessionLocal() as db:
                due_reminders = db.query(models.CalendarReminder).filter(
                    models.CalendarReminder.remind_at <= now_utc,
                    models.CalendarReminder.is_sent == False
                ).all()

                for rem in due_reminders:
                    priority_text = "⚡ **Приоритет: Очень важно!**" if rem.is_important else "📌 **План из календаря**"
                    msg_text = (
                        f"⏰ **НАПОМИНАНИЕ!**\n\n"
                        f"{priority_text}\n"
                        f"🎯 **Задача:** {rem.title}\n"
                        f"🕒 **Время:** {rem.event_time_str or 'Скоро'}\n\n"
                        f"Не забудь выполнить!"
                    )
                    try:
                        await client.send_message(rem.telegram_user_id, msg_text)
                    except Exception as ex:
                        print(f"Error sending reminder to {rem.telegram_user_id}: {ex}")
                    rem.is_sent = True
                
                if due_reminders:
                    db.commit()
        except Exception as e:
            print(f"Reminder worker error: {e}")

        await asyncio.sleep(30)
