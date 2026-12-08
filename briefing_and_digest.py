#!/usr/bin/env python3
"""Утренний брифинг (/briefing) и саммаризатор групповых обсуждений (/digest)."""
import asyncio
import datetime
import html
import re
import traceback
from zoneinfo import ZoneInfo

from google.genai import types as gtypes
from telethon import Button, events

import dgist_accounts
import dgist_campus
import korea_docs_guard
import llm
import models
from database import SessionLocal
from env import OWNER_ID
from google_calendar import get_gmail_client_for, list_calendar_events, load_user_creds
from group_memory import format_messages_for_prompt, get_accessible_chat_ids_for_event, get_topic_id
from tg_formatter import safe_edit_message
from timezone_helper import get_user_now

_briefing_task = None


def _is_owner(uid: int | None) -> bool:
    return bool(uid and OWNER_ID and int(uid) == int(OWNER_ID))


def get_or_update_briefing_pref_sync(
    uid: int,
    enabled: bool | None = None,
    hour: int | None = None,
    minute: int | None = None,
) -> dict:
    with SessionLocal() as db:
        row = db.query(models.UserFeaturePref).filter_by(telegram_user_id=int(uid)).first()
        if not row and (enabled is not None or hour is not None):
            row = models.UserFeaturePref(telegram_user_id=int(uid))
            db.add(row)
        if row:
            changed = False
            if enabled is not None:
                row.briefing_enabled = bool(enabled)
                changed = True
            if hour is not None and 0 <= hour <= 23:
                row.briefing_hour = int(hour)
                row.briefing_minute = int(minute or 0)
                changed = True
            if changed:
                row.updated_at = datetime.datetime.utcnow()
                db.commit()
                db.refresh(row)
            return {
                "enabled": bool(row.briefing_enabled),
                "hour": int(row.briefing_hour if row.briefing_hour is not None else 8),
                "minute": int(row.briefing_minute if row.briefing_minute is not None else 30),
            }
        return {"enabled": False, "hour": 8, "minute": 30}


def _fetch_today_calendar_sync(uid: int, today_iso: str, tz_name: str) -> list[dict]:
    creds = load_user_creds(uid)
    if not creds:
        return []
    return list_calendar_events(
        creds,
        max_results=8,
        time_min_iso=f"{today_iso}T00:00:00",
        time_max_iso=f"{today_iso}T23:59:59",
        tz_name=tz_name,
    )


def _fetch_important_unread_gmail_sync(uid: int) -> list[tuple[str, str]]:
    gmail = get_gmail_client_for(uid)
    if not gmail:
        return []
    res = gmail.users().messages().list(
        userId="me",
        q="is:unread newer_than:1d -category:promotions -category:social",
        maxResults=8,
    ).execute()
    out: list[tuple[str, str]] = []
    for m in (res.get("messages") or [])[:8]:
        detail = gmail.users().messages().get(
            userId="me",
            id=m["id"],
            format="metadata",
            metadataHeaders=["From", "Subject"],
        ).execute()
        hdrs = {h["name"]: h["value"] for h in (detail.get("payload", {}).get("headers") or [])}
        frm = hdrs.get("From", "")
        subj = hdrs.get("Subject", "") or "(Без темы)"
        low = (frm + " " + subj).lower()
        if any(s in low for s in ("2차 인증", "인증 코드", "인증번호", "verification code", "one-time password", "newsletter", "unsubscribe", "digest@", "marketing@")):
            continue
        short_from = frm.split("<")[0].strip().strip('"') or frm.split("@")[0]
        out.append((short_from[:28], subj[:75]))
        if len(out) >= 3:
            break
    return out


def _fetch_portal_highlights_sync(uid: int) -> list[dict]:
    if not _is_owner(uid):
        return []
    seen = dgist_accounts.load_dgist_seen_ids(uid)
    posts = (seen or {}).get("__recent_posts__") or []
    picked = [p for p in posts if p.get("is_free_dinner_event") or p.get("important")]
    return picked[:2]


async def build_morning_briefing_html(uid: int) -> tuple[str, list]:
    now_dt, tz_name, _ = await asyncio.to_thread(get_user_now, uid)
    today_iso = now_dt.strftime("%Y-%m-%d")
    wd_ru = dgist_campus._WEEKDAYS_RU[now_dt.weekday()]

    cal_res, mail_res, docs_res, portal_res, food_res, pref = await asyncio.gather(
        asyncio.to_thread(_fetch_today_calendar_sync, uid, today_iso, tz_name),
        asyncio.to_thread(_fetch_important_unread_gmail_sync, uid),
        asyncio.to_thread(korea_docs_guard.get_urgent_documents_sync, uid, 30),
        asyncio.to_thread(_fetch_portal_highlights_sync, uid),
        asyncio.to_thread(dgist_campus.get_today_cafeteria_oneline_cached),
        asyncio.to_thread(get_or_update_briefing_pref_sync, uid),
        return_exceptions=True,
    )

    lines = [f"☀️ <b>Утренний брифинг · {wd_ru}, {now_dt.strftime('%d.%m')}</b> ({html.escape(tz_name)})"]

    cal_events = cal_res if isinstance(cal_res, list) else []
    if cal_events:
        lines.append("\n📅 <b>План на сегодня:</b>")
        for ev in cal_events[:5]:
            badge = "🔥 " if ev.get("is_important") else ""
            st = ev.get("start_local") or ev.get("start") or ""
            hhmm = st.split(" в ")[-1] if " в " in st else st[:16]
            lines.append(f"• {badge}<b>{html.escape(hhmm)}</b> — {html.escape(ev.get('summary') or 'Событие')}")
    else:
        lines.append("\n📅 <b>Календарь:</b> на сегодня событий нет.")

    unread = mail_res if isinstance(mail_res, list) else []
    if unread:
        lines.append("\n📬 <b>Важные письма (24ч):</b>")
        for frm, subj in unread:
            lines.append(f"• <b>{html.escape(frm)}:</b> {html.escape(subj)}")

    urgent_docs = docs_res if isinstance(docs_res, list) else []
    if urgent_docs:
        lines.append("\n🛡 <b>Сроки документов:</b>")
        for d in urgent_docs[:3]:
            badge, rem_txt = korea_docs_guard._days_badge(d["days_left"])
            lines.append(f"• {badge} {html.escape(d['title'])} — {rem_txt} (<code>{d['expiry_date']}</code>)")

    portal_hi = portal_res if isinstance(portal_res, list) else []
    if portal_hi:
        lines.append("\n🎓 <b>DGIST Portal:</b>")
        for p in portal_hi:
            tag = "🍽 " if p.get("is_free_dinner_event") else "📢 "
            lines.append(f"• {tag}{html.escape((p.get('title') or '')[:80])}")

    if isinstance(food_res, str) and food_res:
        lines.append(f"\n🍱 <b>Столовая:</b> {html.escape(food_res)}")

    hh, mm = (pref["hour"], pref["minute"]) if isinstance(pref, dict) else (8, 30)
    is_on = pref["enabled"] if isinstance(pref, dict) else False
    toggle_lbl = f"🔔 Авто {hh:02d}:{mm:02d}: ВКЛ" if is_on else f"🔕 Авто {hh:02d}:{mm:02d}: ВЫКЛ"

    buttons = [
        [
            Button.inline(toggle_lbl, b"brief:toggle"),
            Button.inline("🔄 Обновить", b"brief:refresh"),
        ],
        [
            Button.inline("🍽 Столовая", b"campus:food:today"),
            Button.inline("🚌 Шаттл", b"campus:bus:next"),
        ],
    ]
    return "\n".join(lines)[:3950], buttons


async def _briefing_loop(client):
    await asyncio.sleep(120)
    while True:
        try:
            def _due_users() -> list[tuple[int, str]]:
                with SessionLocal() as db:
                    rows = db.query(models.UserFeaturePref).filter_by(briefing_enabled=True).all()
                    out = []
                    for r in rows:
                        now_dt, _, _ = get_user_now(r.telegram_user_id)
                        today_s = now_dt.strftime("%Y-%m-%d")
                        if r.last_briefing_date == today_s:
                            continue
                        cur_m = now_dt.hour * 60 + now_dt.minute
                        target_m = int(r.briefing_hour or 8) * 60 + int(r.briefing_minute or 30)
                        if target_m <= cur_m <= target_m + 120:
                            out.append((int(r.telegram_user_id), today_s))
                    return out

            due = await asyncio.to_thread(_due_users)
            for uid, today_s in due:
                try:
                    txt, btns = await build_morning_briefing_html(uid)
                    await client.send_message(uid, txt, parse_mode="html", buttons=btns, link_preview=False)
                    def _mark(u=uid, d_s=today_s):
                        with SessionLocal() as db:
                            r = db.query(models.UserFeaturePref).filter_by(telegram_user_id=u).first()
                            if r:
                                r.last_briefing_date = d_s
                                db.commit()
                    await asyncio.to_thread(_mark)
                except Exception as ex:
                    print(f"[BRIEFING LOOP] uid={uid}: {ex}")
        except Exception:
            traceback.print_exc()
        await asyncio.sleep(15 * 60)


# ==================== GROUP THREAD SUMMARIZER (/digest) ====================

def parse_digest_args(raw: str) -> tuple[int, str]:
    s = (raw or "").strip()
    if not s:
        return 24, ""
    hours = 24
    m = re.search(r"\b(\d{1,3})\s*(h|hr|hrs|ч|час\w*|d|д|дн\w*|день)\b", s, re.I)
    if m:
        val = int(m.group(1))
        unit = m.group(2).lower()
        hours = val * 24 if unit.startswith(("d", "д")) else val
        s = (s[: m.start()] + " " + s[m.end() :]).strip()
    hours = max(1, min(336, hours))
    return hours, s


def _fetch_group_messages_for_digest_sync(
    chat_ids: list[int],
    hours: int,
    topic_name: str = "",
    topic_id: int | None = None,
) -> list[dict]:
    if not chat_ids:
        return []
    cutoff = datetime.datetime.utcnow() - datetime.timedelta(hours=hours)
    with SessionLocal() as db:
        q = db.query(models.GroupMessage).filter(
            models.GroupMessage.chat_id.in_([int(c) for c in chat_ids]),
            models.GroupMessage.created_at >= cutoff,
        )
        if topic_name:
            q = q.filter(models.GroupMessage.topic_title.ilike(f"%{topic_name.strip()}%"))
        elif topic_id is not None:
            q = q.filter(models.GroupMessage.topic_id == int(topic_id))
        rows = q.order_by(models.GroupMessage.created_at.desc()).limit(120).all()
        return [
            {
                "id": r.message_id,
                "topic": r.topic_title or "General",
                "sender": r.sender_name or "Участник",
                "text": r.text or "",
                "date": r.created_at.strftime("%m-%d %H:%M") if r.created_at else "",
            }
            for r in reversed(rows)
        ]


def _summarize_digest_sync(msgs: list[dict], hours: int, scope_lbl: str) -> str:
    transcript = format_messages_for_prompt(msgs)[:24000]
    prompt = (
        f"Ниже переписка из Telegram ({scope_lbl}) за последние {hours} ч. ({len(msgs)} сообщ.):\n"
        f"---\n{transcript}\n---\n\n"
        "Сделай очень сжатый, чёткий дайджест в Telegram HTML (без воды и вводных фраз):\n"
        "1. <b>Главное:</b> 2–4 коротких буллита сути обсуждений.\n"
        "2. <b>Решения / дедлайны:</b> только если были в тексте (иначе опусти блок).\n"
        "3. <b>Ссылки / файлы:</b> только если упоминались важные."
    )
    cfg = gtypes.GenerateContentConfig(
        system_instruction="Ты Кристина. Выдавай максимально сжатую и точную сводку обсуждений в Telegram HTML (<b>, <i>, <code>)." + llm.TG_HTML_STYLE_INSTRUCTION,
        temperature=0.2,
        max_output_tokens=900,
    )
    res = llm.client.models.generate_content(model=llm.MODEL, contents=prompt, config=cfg)
    return (res.text or "").strip() or "Не удалось сформировать дайджест."


async def run_group_digest(client, event, hours: int = 24, topic_name: str = ""):
    allowed_cids = await get_accessible_chat_ids_for_event(client, event)
    if not allowed_cids:
        await event.reply("⛔ У тебя пока нет доступных групповых чатов в истории бота.")
        return

    cur_tid = None if (event.is_private or topic_name) else get_topic_id(event)
    st = await event.reply(f"🗂 Собираю дайджест за {hours} ч...")
    msgs = await asyncio.to_thread(
        _fetch_group_messages_for_digest_sync,
        allowed_cids,
        hours,
        topic_name,
        cur_tid,
    )
    if not msgs:
        await st.edit(f"📭 За последние {hours} ч. сообщений не найдено.")
        return
    scope = f"топик «{topic_name}»" if topic_name else ("текущий топик" if cur_tid else "доступные чаты")
    summary = await asyncio.to_thread(_summarize_digest_sync, msgs, hours, scope)
    header = f"🗞 <b>Дайджест ({html.escape(scope)}, {hours}ч, {len(msgs)} сообщ.):</b>\n\n"
    await safe_edit_message(st, header + summary)


def register_briefing_and_digest_handlers(client, user_states: dict):
    global _briefing_task

    @client.on(events.NewMessage(pattern=r"(?i)^/briefing(@\w+)?(?:\s+([\s\S]*))?$"))
    async def briefing_cmd(e):
        uid = e.sender_id
        arg = (e.pattern_match.group(2) or "").strip().lower()
        if arg in ("on", "вкл"):
            pref = await asyncio.to_thread(get_or_update_briefing_pref_sync, uid, True)
            await e.reply(f"🔔 Утренний брифинг включён (каждый день около <b>{pref['hour']:02d}:{pref['minute']:02d}</b>).", parse_mode="html")
            return
        if arg in ("off", "выкл", "stop"):
            await asyncio.to_thread(get_or_update_briefing_pref_sync, uid, False)
            await e.reply("🔕 Автоматический утренний брифинг выключен.")
            return
        m_tm = re.match(r"^(\d{1,2}):(\d{2})$", arg)
        if m_tm:
            hh, mm = int(m_tm.group(1)), int(m_tm.group(2))
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                await asyncio.to_thread(get_or_update_briefing_pref_sync, uid, True, hh, mm)
                await e.reply(f"🔔 Утренний брифинг настроен на <b>{hh:02d}:{mm:02d}</b> по твоему /tz.", parse_mode="html")
                return

        st = await e.reply("☀️ Собираю брифинг...")
        txt, btns = await build_morning_briefing_html(uid)
        await st.edit(txt, parse_mode="html", buttons=btns, link_preview=False)

    @client.on(events.NewMessage(pattern=r"(?i)^/digest(@\w+)?(?:\s+([\s\S]*))?$"))
    async def digest_cmd(e):
        arg = (e.pattern_match.group(2) or "").strip()
        hours, topic_name = parse_digest_args(arg)
        await run_group_digest(client, e, hours=hours, topic_name=topic_name)

    @client.on(events.CallbackQuery(pattern=rb"^brief:"))
    async def on_briefing_callback(event):
        data = event.data.decode("utf-8", errors="ignore")
        action = data.split(":", 1)[1] if ":" in data else ""
        uid = event.sender_id

        if action == "toggle":
            cur = await asyncio.to_thread(get_or_update_briefing_pref_sync, uid)
            await asyncio.to_thread(get_or_update_briefing_pref_sync, uid, not cur["enabled"])
            txt, btns = await build_morning_briefing_html(uid)
            try:
                await event.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
            except Exception:
                pass
            await event.answer("🔔 Авто-брифинг включён" if not cur["enabled"] else "🔕 Авто-брифинг выключен")
            return

        if action == "refresh":
            await event.answer("Обновляю...")
            txt, btns = await build_morning_briefing_html(uid)
            try:
                await event.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
            except Exception:
                pass
            return

    if _briefing_task is None or _briefing_task.done():
        _briefing_task = asyncio.create_task(_briefing_loop(client))
