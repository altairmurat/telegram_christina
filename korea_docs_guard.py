#!/usr/bin/env python3
"""Трекер корейских документов и сроков (/visa, /docs): ARC, D-2, общежитие DGIST, паспорт, стипендия."""
import asyncio
import datetime
import html
import json
import re
import traceback
from zoneinfo import ZoneInfo

from google.genai import types as gtypes
from pydantic import BaseModel, Field
from telethon import Button, events

import llm
import models
from database import SessionLocal
from google_calendar import create_calendar_event, load_user_creds, schedule_telegram_reminder
from timezone_helper import get_user_now

ALERT_MILESTONES_DAYS = (60, 30, 14, 7, 3, 1, 0)

DOC_PRESETS = {
    "arc": {
        "icon": "🪪",
        "title": "ARC / Виза D-2 (외국인등록증)",
        "checklist": [
            "Паспорт + оригинал ARC (외국인등록증)",
            "Справка об обучении (재학증명서 / Portal)",
            "Выписка оценок (성적증명서)",
            "Подтверждение проживания в общаге (거주숙소제공확인서)",
            "Выписка из банка (при необходимости)",
            "Бронь визита в HiKorea за 3–4 недели",
            "Пошлина 60,000₩ (체류기간 연장)",
        ],
    },
    "dorm": {
        "icon": "🏠",
        "title": "Общежитие DGIST (Dormitory)",
        "checklist": [
            "Заявка на продление/заселение на портале DGIST",
            "Справка TB-test (결핵검진서)",
            "Оплата проживания в срок",
            "Осмотр и сдача/приёмка комнаты",
        ],
    },
    "scholarship": {
        "icon": "🎓",
        "title": "Стипендия DGIST / Отчёт",
        "checklist": [
            "Проверить минимальный GPA и статус",
            "Подготовить нужные подписи/справки",
            "Отправить форму до дедлайна",
        ],
    },
    "passport": {
        "icon": "🛂",
        "title": "Загранпаспорт (РК)",
        "checklist": [
            "Проверить срок (> 6 мес. до истечения)",
            "Записаться в Посольство Казахстана в Сеуле",
            "Обновить номер паспорта в HiKorea в течение 15 дней после получения",
        ],
    },
    "insurance": {
        "icon": "🏥",
        "title": "Медстраховка (NHIS / студенч.)",
        "checklist": [
            "Проверить статус и задолженность NHIS",
            "Сохранить актуальный полис/квитанцию",
        ],
    },
    "other": {
        "icon": "📌",
        "title": "Документ / Дедлайн",
        "checklist": [
            "Подготовить необходимые бумаги",
            "Подать заявление заранее",
        ],
    },
}

_MONTHS_MAP = {
    "янв": 1, "jan": 1, "фев": 2, "feb": 2, "мар": 3, "mar": 3,
    "апр": 4, "apr": 4, "мая": 5, "май": 5, "may": 5, "июн": 6, "jun": 6,
    "июл": 7, "jul": 7, "авг": 8, "aug": 8, "сен": 9, "sep": 9,
    "окт": 10, "oct": 10, "ноя": 11, "nov": 11, "дек": 12, "dec": 12,
}

_guard_task = None


class DocDateParse(BaseModel):
    ok: bool = Field(default=False)
    expiry_date: str = Field(default="", description="YYYY-MM-DD")


class DocScanResult(BaseModel):
    ok: bool = Field(default=False, description="True if document expiry/deadline date found on image")
    doc_type: str = Field(default="other", description="arc|dorm|scholarship|passport|insurance|other")
    title: str = Field(default="", description="Short Russian title")
    expiry_date: str = Field(default="", description="Expiry date YYYY-MM-DD")
    notes: str = Field(default="", description="Brief note (e.g. visa type or dorm building)")


def parse_date_to_iso_sync(raw: str, uid: int = 0) -> str:
    s = (raw or "").strip()
    if not s:
        return ""

    # 1. YYYY-MM-DD / YYYY.MM.DD / YYYY/MM/DD
    m_ymd = re.search(r"\b(20\d{2})[-./](\d{1,2})[-./](\d{1,2})\b", s)
    if m_ymd:
        try:
            dt = datetime.date(int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3)))
            return dt.isoformat()
        except ValueError:
            pass

    # 2. DD.MM.YYYY / DD/MM/YYYY / DD-MM-YYYY
    m_dmy = re.search(r"\b(\d{1,2})[-./](\d{1,2})[-./](20\d{2})\b", s)
    if m_dmy:
        try:
            dt = datetime.date(int(m_dmy.group(3)), int(m_dmy.group(2)), int(m_dmy.group(1)))
            return dt.isoformat()
        except ValueError:
            pass

    # 3. «31 марта 2027» / «March 31 2027»
    m_txt = re.search(r"\b(\d{1,2})\s+([а-яёa-z]+)\s+(20\d{2})\b", s, re.I)
    if m_txt:
        mon_prefix = m_txt.group(2).lower()[:3]
        if mon_prefix in _MONTHS_MAP:
            try:
                dt = datetime.date(int(m_txt.group(3)), _MONTHS_MAP[mon_prefix], int(m_txt.group(1)))
                return dt.isoformat()
            except ValueError:
                pass

    m_eng = re.search(r"\b([a-z]{3,9})\s+(\d{1,2}),?\s+(20\d{2})\b", s, re.I)
    if m_eng:
        mon_prefix = m_eng.group(1).lower()[:3]
        if mon_prefix in _MONTHS_MAP:
            try:
                dt = datetime.date(int(m_eng.group(3)), _MONTHS_MAP[mon_prefix], int(m_eng.group(2)))
                return dt.isoformat()
            except ValueError:
                pass

    # 4. Фолбэк через Gemini для относительных фраз
    if llm.client:
        now_dt, _, _ = get_user_now(uid)
        prompt = f"Today is {now_dt.strftime('%Y-%m-%d')}. Convert this date expression to YYYY-MM-DD:\n\"{s}\""
        cfg = gtypes.GenerateContentConfig(response_mime_type="application/json", response_schema=DocDateParse, temperature=0.0)
        try:
            res = llm.client.models.generate_content(model=llm.MODEL, contents=prompt, config=cfg)
            parsed = DocDateParse.model_validate_json(res.text or "{}")
            if parsed.ok and re.match(r"^20\d{2}-\d{2}-\d{2}$", parsed.expiry_date or ""):
                datetime.date.fromisoformat(parsed.expiry_date)
                return parsed.expiry_date
        except Exception:
            pass
    return ""


def _row_to_doc_dict(row: models.DocumentTracker, today_local: datetime.date) -> dict:
    try:
        chk = json.loads(row.checklist_json) if row.checklist_json else []
    except Exception:
        chk = []
    try:
        rem = json.loads(row.reminded_days_json) if row.reminded_days_json else []
    except Exception:
        rem = []
    try:
        exp_d = datetime.date.fromisoformat(row.expiry_date)
        days_left = (exp_d - today_local).days
    except Exception:
        days_left = 9999
    return {
        "id": int(row.id),
        "uid": int(row.telegram_user_id),
        "doc_type": row.doc_type or "other",
        "title": row.title,
        "expiry_date": row.expiry_date,
        "days_left": days_left,
        "checklist": chk,
        "notes": row.notes or "",
        "reminded_days": rem,
    }


def create_document_tracker_sync(
    uid: int,
    doc_type: str,
    title: str,
    expiry_date_iso: str,
    notes: str = "",
) -> dict:
    dtype = doc_type if doc_type in DOC_PRESETS else "other"
    preset = DOC_PRESETS[dtype]
    final_title = (title or preset["title"]).strip()[:150]
    checklist = [{"text": item, "done": False} for item in preset["checklist"]]
    now_dt, _, _ = get_user_now(uid)

    with SessionLocal() as db:
        row = models.DocumentTracker(
            telegram_user_id=int(uid),
            doc_type=dtype,
            title=final_title,
            expiry_date=expiry_date_iso,
            checklist_json=json.dumps(checklist, ensure_ascii=False),
            notes=(notes or "").strip()[:300],
            reminded_days_json="[]",
            is_active=True,
            created_at=datetime.datetime.utcnow(),
            updated_at=datetime.datetime.utcnow(),
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return _row_to_doc_dict(row, now_dt.date())


def list_user_documents_sync(uid: int) -> list[dict]:
    now_dt, _, _ = get_user_now(uid)
    today_local = now_dt.date()
    with SessionLocal() as db:
        rows = (
            db.query(models.DocumentTracker)
            .filter_by(telegram_user_id=int(uid), is_active=True)
            .order_by(models.DocumentTracker.expiry_date.asc())
            .all()
        )
        return [_row_to_doc_dict(r, today_local) for r in rows]


def get_urgent_documents_sync(uid: int, within_days: int = 30) -> list[dict]:
    docs = list_user_documents_sync(uid)
    return [d for d in docs if -3 <= d["days_left"] <= within_days]


def get_user_document_sync(uid: int, doc_id: int) -> dict | None:
    now_dt, _, _ = get_user_now(uid)
    with SessionLocal() as db:
        row = (
            db.query(models.DocumentTracker)
            .filter_by(id=int(doc_id), telegram_user_id=int(uid), is_active=True)
            .first()
        )
        return _row_to_doc_dict(row, now_dt.date()) if row else None


def toggle_checklist_item_sync(uid: int, doc_id: int, idx: int) -> dict | None:
    now_dt, _, _ = get_user_now(uid)
    with SessionLocal() as db:
        row = (
            db.query(models.DocumentTracker)
            .filter_by(id=int(doc_id), telegram_user_id=int(uid), is_active=True)
            .first()
        )
        if not row:
            return None
        chk = json.loads(row.checklist_json) if row.checklist_json else []
        if 0 <= idx < len(chk):
            chk[idx]["done"] = not bool(chk[idx].get("done"))
            row.checklist_json = json.dumps(chk, ensure_ascii=False)
            row.updated_at = datetime.datetime.utcnow()
            db.commit()
            db.refresh(row)
        return _row_to_doc_dict(row, now_dt.date())


def delete_document_sync(uid: int, doc_id: int) -> bool:
    with SessionLocal() as db:
        row = (
            db.query(models.DocumentTracker)
            .filter_by(id=int(doc_id), telegram_user_id=int(uid))
            .first()
        )
        if not row:
            return False
        db.delete(row)
        db.commit()
        return True


def _days_badge(days_left: int) -> tuple[str, str]:
    if days_left < 0:
        return "⛔", f"просрочено {-days_left} дн."
    if days_left == 0:
        return "🔴", "сегодня!"
    if days_left <= 7:
        return "🔴", f"осталось {days_left} дн."
    if days_left <= 30:
        return "🟡", f"осталось {days_left} дн."
    return "🟢", f"осталось {days_left} дн."


def build_docs_hub_html(uid: int) -> tuple[str, list]:
    docs = list_user_documents_sync(uid)
    lines = ["🛂 <b>Корейские документы и сроки (/visa)</b>\n"]
    buttons = []

    if not docs:
        lines.append(
            "📭 Отслеживаемых документов пока нет.\n"
            "Добавь <b>ARC (D-2)</b>, общежитие, паспорт или страховку — я буду заранее напоминать "
            "(за 60 / 30 / 14 / 7 / 3 / 1 дн.) и дам готовый чек-лист продления."
        )
    else:
        open_row = []
        for idx, d in enumerate(docs, 1):
            badge, rem_txt = _days_badge(d["days_left"])
            chk = d["checklist"]
            done_cnt = sum(1 for c in chk if c.get("done"))
            icon = DOC_PRESETS.get(d["doc_type"], DOC_PRESETS["other"])["icon"]
            lines.append(
                f"{idx}. {badge} {icon} <b>{html.escape(d['title'])}</b>\n"
                f"   📅 До <code>{d['expiry_date']}</code> ({rem_txt}) · Чек-лист: {done_cnt}/{len(chk)}"
            )
            open_row.append(Button.inline(f"#{idx} {icon}", f"docg:view:{d['id']}".encode("utf-8")))
            if len(open_row) == 3:
                buttons.append(open_row)
                open_row = []
        if open_row:
            buttons.append(open_row)

    buttons.append([
        Button.inline("➕ Добавить документ", b"docg:addmenu"),
        Button.inline("📸 Скан фото даты", b"docg:scan"),
    ])
    return "\n".join(lines)[:3950], buttons


def build_doc_detail_html(uid: int, doc_id: int) -> tuple[str, list]:
    d = get_user_document_sync(uid, doc_id)
    if not d:
        return "⚠️ Документ не найден.", [[Button.inline("⬅️ К списку", b"docg:hub")]]

    badge, rem_txt = _days_badge(d["days_left"])
    icon = DOC_PRESETS.get(d["doc_type"], DOC_PRESETS["other"])["icon"]
    lines = [
        f"{badge} {icon} <b>{html.escape(d['title'])}</b>",
        f"📅 Срок до: <code>{d['expiry_date']}</code> ({rem_txt})",
    ]
    if d.get("notes"):
        lines.append(f"📝 {html.escape(d['notes'])}")

    lines.append("\n<b>Чек-лист продления (жми для отметки):</b>")
    chk = d["checklist"]
    buttons = []
    row = []
    for idx, item in enumerate(chk):
        mark = "✅" if item.get("done") else "⬜"
        lines.append(f"{idx + 1}. {mark} {html.escape(item.get('text', ''))}")
        row.append(Button.inline(f"{mark} #{idx + 1}", f"docg:chk:{doc_id}:{idx}".encode("utf-8")))
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)

    buttons.append([
        Button.inline("📅 В Календарь", f"docg:cal:{doc_id}".encode("utf-8")),
        Button.inline("🗑 Удалить", f"docg:del:{doc_id}".encode("utf-8")),
        Button.inline("⬅️ Назад", b"docg:hub"),
    ])
    return "\n".join(lines)[:3950], buttons


def build_doc_presets_menu() -> tuple[str, list]:
    txt = "➕ <b>Выбери тип документа/срока для отслеживания:</b>"
    buttons = [
        [
            Button.inline("🪪 ARC / Виза D-2", b"docg:preset:arc"),
            Button.inline("🏠 Общежитие", b"docg:preset:dorm"),
        ],
        [
            Button.inline("🛂 Паспорт", b"docg:preset:passport"),
            Button.inline("🎓 Стипендия", b"docg:preset:scholarship"),
        ],
        [
            Button.inline("🏥 Страховка", b"docg:preset:insurance"),
            Button.inline("📌 Другое", b"docg:preset:other"),
        ],
        [Button.inline("⬅️ Назад", b"docg:hub")],
    ]
    return txt, buttons


def _scan_doc_image_sync(image_bytes: bytes, mime_type: str) -> dict:
    prompt = (
        "Inspect this photo of a Korean ARC (Residence Card), passport, or dormitory/visa notice.\n"
        "Extract the document type (arc|dorm|scholarship|passport|insurance|other), concise Russian title, "
        "and expiry/deadline date formatted strictly as YYYY-MM-DD."
    )
    cfg = gtypes.GenerateContentConfig(response_mime_type="application/json", response_schema=DocScanResult, temperature=0.1)
    part = gtypes.Part.from_bytes(data=image_bytes, mime_type=mime_type or "image/jpeg")
    res = llm.client.models.generate_content(model=llm.MODEL, contents=[part, prompt], config=cfg)
    parsed = DocScanResult.model_validate_json(res.text or "{}")
    return parsed.model_dump()


async def add_document_from_text_or_intent(event, uid: int, doc_type: str, title: str, date_raw: str, notes: str = ""):
    exp_iso = await asyncio.to_thread(parse_date_to_iso_sync, date_raw, uid)
    if not exp_iso:
        await event.reply(
            "⚠️ Не распознала дату. Напиши в формате <code>2027-03-31</code> или <code>31.03.2027</code>.",
            parse_mode="html",
        )
        return
    created = await asyncio.to_thread(create_document_tracker_sync, uid, doc_type, title, exp_iso, notes)
    txt, btns = build_doc_detail_html(uid, created["id"])
    await event.reply("✅ <b>Документ добавлен!</b>\n\n" + txt, parse_mode="html", buttons=btns)


async def handle_docs_guard_conversation_step(event, uid: int, state, user_states: dict) -> bool:
    if state == "waiting_for_doc_photo":
        m_type = (getattr(getattr(event.message, "file", None), "mime_type", "") or "").lower()
        if not (event.photo or m_type.startswith("image/")):
            return False
        user_states.pop(uid, None)
        st = await event.reply("🪪 Читаю дату окончания документа (фото не сохраняю в БД)...")
        raw = await event.message.download_media(file=bytes)
        if not raw:
            await st.edit("❌ Не удалось скачать фото.")
            return True
        try:
            ext = await asyncio.to_thread(_scan_doc_image_sync, raw, m_type or "image/jpeg")
        finally:
            del raw
        if not ext.get("ok") or not re.match(r"^20\d{2}-\d{2}-\d{2}$", ext.get("expiry_date") or ""):
            await st.edit("⚠️ Не нашла точную дату окончания на фото. Добавь вручную через <code>/visa add arc 2027-03-31</code>.", parse_mode="html")
            return True
        created = await asyncio.to_thread(
            create_document_tracker_sync,
            uid,
            ext.get("doc_type") or "other",
            ext.get("title") or "",
            ext["expiry_date"],
            ext.get("notes") or "",
        )
        txt, btns = build_doc_detail_html(uid, created["id"])
        await st.edit("✅ <b>Распознала срок и добавила документ!</b>\n\n" + txt, parse_mode="html", buttons=btns)
        return True

    if isinstance(state, tuple) and len(state) >= 3 and state[0] == "waiting_for_doc_date":
        _, dtype, dtitle = state[0], state[1], state[2]
        raw_txt = (event.text or "").strip()
        if not raw_txt:
            return False
        exp_iso = await asyncio.to_thread(parse_date_to_iso_sync, raw_txt, uid)
        if not exp_iso:
            await event.reply("⚠️ Не поняла дату. Пришли, например, <code>2027-03-31</code> или <code>31.03.2027</code> (или /cancel):", parse_mode="html")
            return True
        user_states.pop(uid, None)
        created = await asyncio.to_thread(create_document_tracker_sync, uid, dtype, dtitle, exp_iso)
        txt, btns = build_doc_detail_html(uid, created["id"])
        await event.reply("✅ <b>Добавлено в трекер!</b>\n\n" + txt, parse_mode="html", buttons=btns)
        return True

    return False


async def _docs_guard_loop(client):
    await asyncio.sleep(90)
    while True:
        try:
            def _find_due_alerts() -> list[tuple[dict, int]]:
                alerts = []
                with SessionLocal() as db:
                    rows = db.query(models.DocumentTracker).filter_by(is_active=True).all()
                    for r in rows:
                        now_dt, _, _ = get_user_now(r.telegram_user_id)
                        d = _row_to_doc_dict(r, now_dt.date())
                        if d["days_left"] < 0:
                            continue
                        already = set(int(x) for x in (d.get("reminded_days") or []))
                        due_milestones = [m for m in ALERT_MILESTONES_DAYS if d["days_left"] <= m and m not in already]
                        if due_milestones:
                            target_m = min(due_milestones)
                            alerts.append((d, target_m))
                            updated_set = sorted(already.union(due_milestones), reverse=True)
                            r.reminded_days_json = json.dumps(updated_set)
                            r.updated_at = datetime.datetime.utcnow()
                    if alerts:
                        db.commit()
                return alerts

            due = await asyncio.to_thread(_find_due_alerts)
            for doc, milestone in due:
                badge, rem_txt = _days_badge(doc["days_left"])
                icon = DOC_PRESETS.get(doc["doc_type"], DOC_PRESETS["other"])["icon"]
                todo = [c["text"] for c in doc["checklist"] if not c.get("done")][:4]
                todo_block = "\n".join(f"• ⬜ {html.escape(t)}" for t in todo)
                msg = (
                    f"🛡 <b>Контроль документов · порог {milestone} дн.</b>\n\n"
                    f"{badge} {icon} <b>{html.escape(doc['title'])}</b>\n"
                    f"📅 До <code>{doc['expiry_date']}</code> ({rem_txt})"
                    + (f"\n\n<b>Осталось сделать:</b>\n{todo_block}" if todo_block else "")
                )
                btns = [[Button.inline("📋 Открыть чек-лист", f"docg:view:{doc['id']}".encode("utf-8"))]]
                try:
                    await client.send_message(doc["uid"], msg, parse_mode="html", buttons=btns)
                except Exception as ex:
                    print(f"[DOCS GUARD] notify uid={doc['uid']}: {ex}")
        except Exception:
            traceback.print_exc()
        await asyncio.sleep(6 * 3600)


def register_docs_guard_handlers(client, user_states: dict):
    global _guard_task

    @client.on(events.NewMessage(pattern=r"(?i)^/(visa|docs)(@\w+)?(?:\s+([\s\S]*))?$"))
    async def visa_docs_cmd(e):
        uid = e.sender_id
        arg = (e.pattern_match.group(3) or "").strip()
        if not arg:
            txt, btns = await asyncio.to_thread(build_docs_hub_html, uid)
            await e.reply(txt, parse_mode="html", buttons=btns)
            return

        if arg.lower().startswith("add "):
            rest = arg[4:].strip()
            parts = rest.rsplit(" ", 1)
            if len(parts) == 2:
                title_part, date_part = parts[0].strip(), parts[1].strip()
                low_t = title_part.lower()
                dtype = "other"
                for k in DOC_PRESETS:
                    if low_t == k or (k == "arc" and ("arc" in low_t or "d-2" in low_t or "виза" in low_t)):
                        dtype = k
                        title_part = "" if low_t == k else title_part
                        break
                await add_document_from_text_or_intent(e, uid, dtype, title_part, date_part)
                return

        txt, btns = build_doc_presets_menu()
        await e.reply(txt, parse_mode="html", buttons=btns)

    @client.on(events.CallbackQuery(pattern=rb"^docg:"))
    async def on_docs_callback(event):
        data = event.data.decode("utf-8", errors="ignore")
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        uid = event.sender_id

        if action == "hub":
            txt, btns = await asyncio.to_thread(build_docs_hub_html, uid)
            await event.edit(txt, parse_mode="html", buttons=btns)
            await event.answer()
            return

        if action == "addmenu":
            txt, btns = build_doc_presets_menu()
            await event.edit(txt, parse_mode="html", buttons=btns)
            await event.answer()
            return

        if action == "scan":
            user_states[uid] = "waiting_for_doc_photo"
            await event.answer()
            await event.respond("📸 Пришли фото ARC, паспорта или уведомления о сроке — я вытащу дату окончания и удалю фото сразу после чтения (или /cancel).")
            return

        if action == "preset" and len(parts) >= 3:
            key = parts[2] if parts[2] in DOC_PRESETS else "other"
            preset = DOC_PRESETS[key]
            user_states[uid] = ("waiting_for_doc_date", key, preset["title"])
            await event.answer()
            await event.edit(
                f"{preset['icon']} <b>{html.escape(preset['title'])}</b>\n\n"
                "Отправь дату окончания следующим сообщением (например: <code>2027-03-31</code> или <code>31.03.2027</code>), или /cancel:",
                parse_mode="html",
                buttons=[[Button.inline("⬅️ Назад", b"docg:addmenu")]],
            )
            return

        if action == "view" and len(parts) >= 3 and parts[2].isdigit():
            txt, btns = await asyncio.to_thread(build_doc_detail_html, uid, int(parts[2]))
            await event.edit(txt, parse_mode="html", buttons=btns)
            await event.answer()
            return

        if action == "chk" and len(parts) >= 4 and parts[2].isdigit() and parts[3].isdigit():
            doc_id, idx = int(parts[2]), int(parts[3])
            await asyncio.to_thread(toggle_checklist_item_sync, uid, doc_id, idx)
            txt, btns = await asyncio.to_thread(build_doc_detail_html, uid, doc_id)
            try:
                await event.edit(txt, parse_mode="html", buttons=btns)
            except Exception:
                pass
            await event.answer("Обновлено")
            return

        if action == "del" and len(parts) >= 3 and parts[2].isdigit():
            ok = await asyncio.to_thread(delete_document_sync, uid, int(parts[2]))
            await event.answer("Удалено" if ok else "Не найдено")
            txt, btns = await asyncio.to_thread(build_docs_hub_html, uid)
            await event.edit(txt, parse_mode="html", buttons=btns)
            return

        if action == "cal" and len(parts) >= 3 and parts[2].isdigit():
            doc = await asyncio.to_thread(get_user_document_sync, uid, int(parts[2]))
            if not doc:
                await event.answer("Документ не найден.", alert=True)
                return
            creds = await asyncio.to_thread(load_user_creds, uid)
            if not creds:
                await event.answer("Сначала подключи Google Календарь через /connectgoogle", alert=True)
                return
            _, tz_name, _ = await asyncio.to_thread(get_user_now, uid)
            start_iso = f"{doc['expiry_date']}T09:00:00"
            await asyncio.to_thread(
                create_calendar_event,
                creds,
                f"Срок документа: {doc['title']}",
                start_iso,
                "",
                "Добавлено из Корейского трекера документов (/visa)",
                True,
                [1440, 10080],
                tz_name,
            )
            await asyncio.to_thread(
                schedule_telegram_reminder,
                uid,
                f"Истекает срок: {doc['title']}",
                start_iso,
                True,
                None,
                1440,
                tz_name,
            )
            await event.answer("📅 Добавлено в Google Календарь!", alert=True)
            return

    if _guard_task is None or _guard_task.done():
        _guard_task = asyncio.create_task(_docs_guard_loop(client))
