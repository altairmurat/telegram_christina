#!/usr/bin/env python3
"""Трекер личных расходов (/spent, фразы «покушал 5500вон», сканирование чеков) с мультивалютой KRW/KZT/USD."""
import asyncio
import csv
import datetime
import html
import io
import re
import time
from zoneinfo import ZoneInfo

import requests
from google.genai import types as gtypes
from pydantic import BaseModel, Field
from telethon import Button, events

import llm
import models
from database import SessionLocal
from timezone_helper import get_user_now, get_user_timezone

CATEGORY_META = {
    "food": ("🍽", "Еда"),
    "cafe": ("☕", "Кафе и кофе"),
    "groceries": ("🛒", "Продукты"),
    "transport": ("🚕", "Транспорт"),
    "dorm": ("🏠", "Общага и быт"),
    "shopping": ("🛍", "Покупки"),
    "health": ("💊", "Здоровье"),
    "study": ("📚", "Учёба"),
    "entertainment": ("🎮", "Досуг"),
    "other": ("📦", "Другое"),
}

_FALLBACK_RATES_FROM_KRW = {
    "KRW": 1.0,
    "KZT": 0.355,
    "USD": 0.00072,
    "RUB": 0.068,
    "EUR": 0.00066,
}
_fx_cache: dict = {"ts": 0.0, "rates": dict(_FALLBACK_RATES_FROM_KRW)}


class ExpenseTextExtraction(BaseModel):
    ok: bool = Field(default=False, description="True if text clearly mentions an amount spent")
    amount: float = Field(default=0.0, description="Numeric amount (convert 5k/5к -> 5000)")
    currency: str = Field(default="KRW", description="KRW, KZT, USD, RUB, or EUR")
    category: str = Field(default="other", description="food|cafe|groceries|transport|dorm|shopping|health|study|entertainment|other")
    description: str = Field(default="", description="Concise Russian item description")


class ReceiptExtraction(BaseModel):
    is_receipt: bool = Field(default=False, description="True if the image is a receipt, payment confirmation, or bank transfer screenshot")
    merchant: str = Field(default="", description="Store, cafe, or recipient name")
    total_amount: float = Field(default=0.0, description="Final paid total amount")
    currency: str = Field(default="KRW", description="KRW, KZT, USD, RUB, or EUR")
    category: str = Field(default="other", description="food|cafe|groceries|transport|dorm|shopping|health|study|entertainment|other")
    summary_ru: str = Field(default="", description="Very short Russian label (2-5 words, e.g. 'CU супермаркет')")


def get_fx_rates_from_krw_sync() -> dict[str, float]:
    now_ts = time.time()
    if _fx_cache["ts"] and (now_ts - _fx_cache["ts"] < 12 * 3600):
        return _fx_cache["rates"]
    try:
        r = requests.get("https://open.er-api.com/v6/latest/KRW", timeout=8)
        if r.status_code == 200:
            data = r.json()
            rates = data.get("rates") or {}
            if rates.get("KZT") and rates.get("USD"):
                merged = dict(_FALLBACK_RATES_FROM_KRW)
                for code in ("KRW", "KZT", "USD", "RUB", "EUR"):
                    if rates.get(code):
                        merged[code] = float(rates[code])
                merged["KRW"] = 1.0
                _fx_cache["rates"] = merged
                _fx_cache["ts"] = now_ts
                return merged
    except Exception:
        pass
    return _fx_cache["rates"]


def default_currency_for_user(uid: int) -> str:
    tz = get_user_timezone(uid)
    if tz in ("Asia/Almaty", "Asia/Astana", "Asia/Qyzylorda", "Asia/Aqtobe", "Asia/Oral"):
        return "KZT"
    if tz == "Europe/Moscow":
        return "RUB"
    return "KRW"


def normalize_currency(raw: str | None, fallback: str = "KRW") -> str:
    s = (raw or "").strip().upper()
    if s in ("KRW", "WON", "ВОН", "В", "₩", "원"):
        return "KRW"
    if s in ("KZT", "ТГ", "ТЕНГЕ", "₸"):
        return "KZT"
    if s in ("USD", "DOLLAR", "$", "ДОЛЛАР", "ДОЛЛАРОВ"):
        return "USD"
    if s in ("RUB", "RUR", "РУБ", "₽"):
        return "RUB"
    if s in ("EUR", "ЕВРО", "€"):
        return "EUR"
    return fallback if fallback in _FALLBACK_RATES_FROM_KRW else "KRW"


def normalize_category(raw: str | None) -> str:
    c = (raw or "other").strip().lower()
    return c if c in CATEGORY_META else "other"


def to_krw(amount: float, currency: str, rates: dict[str, float] | None = None) -> float:
    rates = rates or get_fx_rates_from_krw_sync()
    cur = normalize_currency(currency)
    rate = float(rates.get(cur) or 1.0)
    if cur == "KRW" or rate <= 0:
        return round(float(amount), 2)
    return round(float(amount) / rate, 2)


def format_krw(amount_krw: float) -> str:
    return f"{int(round(amount_krw)):,} ₩".replace(",", " ")


def format_money_multi(amount_krw: float, rates: dict[str, float] | None = None) -> str:
    rates = rates or get_fx_rates_from_krw_sync()
    krw_str = format_krw(amount_krw)
    kzt_val = int(round(amount_krw * float(rates.get("KZT") or 0.355)))
    usd_val = round(amount_krw * float(rates.get("USD") or 0.00072), 1)
    kzt_str = f"{kzt_val:,}".replace(",", " ")
    return f"{krw_str} (~{kzt_str} ₸ · ${usd_val})"


def _guess_category_from_text(text: str) -> str:
    low = (text or "").lower()
    if any(k in low for k in ("кофе", "латте", "американо", "cafe", "coffee", "스타벅스", "кафе", "матча", "бабл", "чай")):
        return "cafe"
    if any(k in low for k in ("покуш", "еда", "обед", "ужин", "завтрак", "ланч", "рамен", "пицц", "шаурм", "бургер", "чикен", "столов", "학식", "밥", "dinner", "lunch", "food")):
        return "food"
    if any(k in low for k in ("продукт", "супермаркет", "магазин", "emart", "cu", "gs25", "7eleven", "молоко", "хлеб", "фрукт")):
        return "groceries"
    if any(k in low for k in ("такси", "метро", "автобус", "шаттл", "билет", "поезд", "ktx", "uber", "kakao t", "транспорт")):
        return "transport"
    if any(k in low for k in ("общаг", "стирк", "прачеч", "порошок", "шампун", "быт", "комунал")):
        return "dorm"
    if any(k in low for k in ("аптек", "лекар", "врач", "больниц", "витамин")):
        return "health"
    if any(k in low for k in ("учеб", "книг", "тетрад", "печать", "принт", "курс")):
        return "study"
    if any(k in low for k in ("кино", "бар", "пиво", "клуб", "игр", "концерт")):
        return "entertainment"
    if any(k in low for k in ("одежд", "обув", "куртк", "техник", "наушник", "coupang")):
        return "shopping"
    return "other"


def parse_expense_text_sync(text: str, default_currency: str = "KRW") -> dict:
    raw = (text or "").strip()
    if not raw:
        return {"ok": False}

    # Быстрый регекс для коротких фраз вроде «покушал 5500вон», «кофе 4.5к», «такси 12000»
    m = re.search(
        r"(\d+(?:[.,\s]\d+)*)\s*([kк])?\s*(вон|krw|₩|원|тг|тенге|kzt|₸|\$|usd|доллар\w*|руб\w*|rub|₽|eur|евро|€)?",
        raw,
        re.I,
    )
    if m and llm.client:
        num_s = m.group(1).replace(" ", "").replace(",", ".")
        try:
            val = float(num_s)
            if m.group(2):
                val *= 1000.0
            cur = normalize_currency(m.group(3), default_currency)
            desc = (raw[: m.start()] + " " + raw[m.end() :]).strip(" -,:;.")
            if val > 0 and len(raw.split()) <= 5:
                cat = _guess_category_from_text(desc or raw)
                return {
                    "ok": True,
                    "amount": val,
                    "currency": cur,
                    "category": cat,
                    "description": (desc or CATEGORY_META[cat][1])[:120],
                }
        except ValueError:
            pass

    if not llm.client:
        return {"ok": False}

    prompt = (
        f"Extract a personal expense record from this user message (default currency={default_currency}):\n"
        f"\"{raw}\"\n"
        "Convert shorthand like 5k/5к -> 5000. Provide concise Russian description."
    )
    cfg = gtypes.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=ExpenseTextExtraction,
        temperature=0.1,
    )
    res = llm.client.models.generate_content(model=llm.MODEL, contents=prompt, config=cfg)
    try:
        parsed = ExpenseTextExtraction.model_validate_json(res.text or "{}")
        if not parsed.ok or parsed.amount <= 0:
            return {"ok": False}
        cur = normalize_currency(parsed.currency, default_currency)
        cat = normalize_category(parsed.category)
        return {
            "ok": True,
            "amount": float(parsed.amount),
            "currency": cur,
            "category": cat,
            "description": (parsed.description or CATEGORY_META[cat][1])[:120],
        }
    except Exception:
        return {"ok": False}


def _period_start_utc(uid: int, period: str) -> tuple[datetime.datetime, str]:
    now_dt, tz_name, _ = get_user_now(uid)
    tz = ZoneInfo(tz_name)
    local_midnight = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "today":
        start_local = local_midnight
        label = f"Сегодня ({now_dt.strftime('%d.%m')})"
    elif period == "week":
        start_local = local_midnight - datetime.timedelta(days=6)
        label = "Последние 7 дней"
    else:
        start_local = local_midnight.replace(day=1)
        label = f"За {now_dt.strftime('%m.%Y')}"
    if start_local.tzinfo is None:
        start_local = start_local.replace(tzinfo=tz)
    start_utc = start_local.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return start_utc, label


def save_expense_record_sync(
    uid: int,
    amount: float,
    currency: str,
    category: str,
    description: str,
    source: str = "text",
) -> dict:
    rates = get_fx_rates_from_krw_sync()
    cur = normalize_currency(currency, default_currency_for_user(uid))
    cat = normalize_category(category)
    amt = round(float(amount), 2)
    amt_krw = to_krw(amt, cur, rates)
    desc = (description or CATEGORY_META[cat][1]).strip()[:120]
    now_utc = datetime.datetime.utcnow()

    with SessionLocal() as db:
        rec = models.ExpenseRecord(
            telegram_user_id=int(uid),
            amount=amt,
            currency=cur,
            amount_krw=amt_krw,
            category=cat,
            description=desc,
            source=source,
            spent_at=now_utc,
            created_at=now_utc,
        )
        db.add(rec)
        db.commit()
        db.refresh(rec)
        rec_id = rec.id

        today_utc, _ = _period_start_utc(uid, "today")
        today_rows = (
            db.query(models.ExpenseRecord)
            .filter(
                models.ExpenseRecord.telegram_user_id == int(uid),
                models.ExpenseRecord.spent_at >= today_utc,
            )
            .all()
        )
        today_krw = sum(float(r.amount_krw or 0.0) for r in today_rows)

    return {
        "id": rec_id,
        "amount": amt,
        "currency": cur,
        "amount_krw": amt_krw,
        "category": cat,
        "description": desc,
        "today_krw": today_krw,
        "rates": rates,
    }


def delete_expense_record_sync(uid: int, rec_id: int) -> bool:
    with SessionLocal() as db:
        row = (
            db.query(models.ExpenseRecord)
            .filter_by(id=int(rec_id), telegram_user_id=int(uid))
            .first()
        )
        if not row:
            return False
        db.delete(row)
        db.commit()
        return True


def build_expense_stats_html(uid: int, period: str = "month") -> tuple[str, list]:
    period = period if period in ("today", "week", "month") else "month"
    start_utc, label = _period_start_utc(uid, period)
    rates = get_fx_rates_from_krw_sync()
    tz_name = get_user_timezone(uid)
    local_tz = ZoneInfo(tz_name)

    with SessionLocal() as db:
        rows = (
            db.query(models.ExpenseRecord)
            .filter(
                models.ExpenseRecord.telegram_user_id == int(uid),
                models.ExpenseRecord.spent_at >= start_utc,
            )
            .order_by(models.ExpenseRecord.spent_at.desc(), models.ExpenseRecord.id.desc())
            .all()
        )

    total_krw = sum(float(r.amount_krw or 0.0) for r in rows)
    by_cat: dict[str, float] = {}
    for r in rows:
        c = normalize_category(r.category)
        by_cat[c] = by_cat.get(c, 0.0) + float(r.amount_krw or 0.0)

    lines = [f"💸 <b>Расходы · {html.escape(label)}</b>"]
    if not rows:
        lines.append("\n📭 Записей пока нет.\n<i>Просто напиши «покушал 5500вон» или скинь фото чека.</i>")
    else:
        lines.append(f"💰 Итого: <b>{format_money_multi(total_krw, rates)}</b> ({len(rows)} зап.)\n")
        for cat, val_krw in sorted(by_cat.items(), key=lambda kv: kv[1], reverse=True):
            em, cat_lbl = CATEGORY_META.get(cat, ("📦", cat))
            pct = int(round((val_krw / total_krw) * 100)) if total_krw > 0 else 0
            filled = max(1, min(6, round(pct / 17)))
            bar = "▓" * filled + "░" * (6 - filled)
            lines.append(f"{em} <b>{cat_lbl}:</b> {format_krw(val_krw)} <code>{bar}</code> {pct}%")

        lines.append("\n<b>Последние:</b>")
        for r in rows[:5]:
            em, _ = CATEGORY_META.get(normalize_category(r.category), ("📦", ""))
            dt_loc = r.spent_at.replace(tzinfo=datetime.timezone.utc).astimezone(local_tz).strftime("%d.%m %H:%M")
            orig = f"{r.amount:g} {r.currency}"
            lines.append(
                f"• <code>#{r.id}</code> {em} {html.escape(r.description)} — <b>{orig}</b> <i>({dt_loc})</i>"
            )
        lines.append("\n<i>Удалить запись: /spent del &lt;id&gt;</i>")

    buttons = [
        [
            Button.inline(f"{'• ' if period == 'today' else ''}📅 Сегодня", b"exp:stats:today"),
            Button.inline(f"{'• ' if period == 'week' else ''}📆 7 дней", b"exp:stats:week"),
            Button.inline(f"{'• ' if period == 'month' else ''}📊 Месяц", b"exp:stats:month"),
        ],
        [
            Button.inline("📸 Скан чека", b"exp:scan"),
            Button.inline("📥 CSV", f"exp:csv:{period}".encode("utf-8")),
        ],
    ]
    return "\n".join(lines)[:3950], buttons


def export_expenses_csv_bytes(uid: int, period: str = "month") -> bytes:
    start_utc, _ = _period_start_utc(uid, period)
    tz = ZoneInfo(get_user_timezone(uid))
    with SessionLocal() as db:
        rows = (
            db.query(models.ExpenseRecord)
            .filter(
                models.ExpenseRecord.telegram_user_id == int(uid),
                models.ExpenseRecord.spent_at >= start_utc,
            )
            .order_by(models.ExpenseRecord.spent_at.desc())
            .all()
        )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "Date_Local", "Category", "Description", "Amount", "Currency", "Amount_KRW", "Source"])
    for r in rows:
        dt_loc = r.spent_at.replace(tzinfo=datetime.timezone.utc).astimezone(tz).strftime("%Y-%m-%d %H:%M")
        writer.writerow([r.id, dt_loc, r.category, r.description, r.amount, r.currency, r.amount_krw, r.source])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def _format_saved_reply(saved: dict) -> tuple[str, list]:
    em, cat_lbl = CATEGORY_META.get(saved["category"], ("📦", "Другое"))
    amt_str = f"{saved['amount']:g} {saved['currency']}"
    multi = format_money_multi(saved["amount_krw"], saved["rates"])
    today_str = format_krw(saved["today_krw"])
    txt = (
        f"💸 <b>Записано:</b> {em} {html.escape(saved['description'])} — <b>{amt_str}</b>\n"
        f"📂 {cat_lbl} · {multi} · Сегодня всего: <b>{today_str}</b>"
    )
    btns = [[
        Button.inline("🗑 Отменить", f"exp:del:{saved['id']}".encode("utf-8")),
        Button.inline("📊 За месяц", b"exp:stats:month"),
    ]]
    return txt, btns


async def log_expense_from_intent(
    event,
    uid: int,
    amount: float,
    currency: str,
    category: str,
    description: str,
    source: str = "text",
):
    if not amount or amount <= 0:
        await event.reply("⚠️ Укажи сумму расхода (например: <code>покушал 5500вон</code>).", parse_mode="html")
        return
    saved = await asyncio.to_thread(save_expense_record_sync, uid, amount, currency, category, description, source)
    txt, btns = _format_saved_reply(saved)
    await event.reply(txt, parse_mode="html", buttons=btns)


def _extract_receipt_sync(image_bytes: bytes, mime_type: str, caption: str, default_cur: str) -> dict:
    prompt = (
        f"Analyze this image (user caption: '{caption}', default currency: {default_cur}).\n"
        "If it is a receipt, KakaoPay/Toss/bank payment screenshot, or store bill, extract the final paid amount, currency, merchant, category, and 2-5 word Russian summary."
    )
    cfg = gtypes.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=ReceiptExtraction,
        temperature=0.1,
    )
    part = gtypes.Part.from_bytes(data=image_bytes, mime_type=mime_type or "image/jpeg")
    res = llm.client.models.generate_content(model=llm.MODEL, contents=[part, prompt], config=cfg)
    parsed = ReceiptExtraction.model_validate_json(res.text or "{}")
    return parsed.model_dump()


async def parse_receipt_image_and_log(event, uid: int, image_bytes: bytes, caption: str = "", mime_type: str = "image/jpeg"):
    st = await event.reply("🧾 Распознаю чек и записываю расход...")
    default_cur = await asyncio.to_thread(default_currency_for_user, uid)
    try:
        ext = await asyncio.to_thread(_extract_receipt_sync, image_bytes, mime_type, caption, default_cur)
        if not ext.get("is_receipt") or float(ext.get("total_amount") or 0) <= 0:
            await st.edit("⚠️ Не смогла распознать итоговую сумму на чеке. Можешь написать текстом, например: <code>чек 12500 вон</code>.", parse_mode="html")
            return
        desc = ext.get("summary_ru") or ext.get("merchant") or "Чек"
        saved = await asyncio.to_thread(
            save_expense_record_sync,
            uid,
            float(ext["total_amount"]),
            ext.get("currency") or default_cur,
            ext.get("category") or "other",
            desc,
            "receipt",
        )
        txt, btns = _format_saved_reply(saved)
        await st.edit(txt, parse_mode="html", buttons=btns)
    except Exception as ex:
        await st.edit(f"❌ Ошибка разбора чека: {html.escape(str(ex))}", parse_mode="html")


async def handle_expense_conversation_step(event, uid: int, state, user_states: dict) -> bool:
    if state != "waiting_for_receipt_photo":
        return False
    m_type = (getattr(getattr(event.message, "file", None), "mime_type", "") or "").lower()
    is_img = bool(event.photo or m_type.startswith("image/"))
    if not is_img:
        return False
    user_states.pop(uid, None)
    raw = await event.message.download_media(file=bytes)
    if not raw:
        await event.reply("❌ Не удалось скачать фото чека.")
        return True
    await parse_receipt_image_and_log(event, uid, raw, caption=(event.raw_text or "").strip(), mime_type=m_type or "image/jpeg")
    return True


def register_expense_handlers(client, user_states: dict):
    @client.on(events.NewMessage(pattern=r"(?i)^/(spent|expenses)(@\w+)?(?:\s+([\s\S]*))?$"))
    async def spent_cmd(e):
        uid = e.sender_id
        arg = (e.pattern_match.group(3) or "").strip()
        low = arg.lower()

        if not arg or low in ("today", "сегодня", "week", "неделя", "month", "месяц", "stats", "стата"):
            period = "today" if low in ("today", "сегодня") else ("week" if low in ("week", "неделя") else "month")
            txt, btns = await asyncio.to_thread(build_expense_stats_html, uid, period)
            await e.reply(txt, parse_mode="html", buttons=btns)
            return

        if low in ("csv", "export", "экспорт"):
            data = await asyncio.to_thread(export_expenses_csv_bytes, uid, "month")
            buf = io.BytesIO(data)
            buf.name = f"expenses_{datetime.date.today().isoformat()}.csv"
            await client.send_file(e.chat_id, buf, caption="📥 Выгрузка расходов (CSV)", reply_to=e.id)
            return

        m_del = re.match(r"^(?:del|delete|удалить|rm)\s+#?(\d+)$", low)
        if m_del:
            ok = await asyncio.to_thread(delete_expense_record_sync, uid, int(m_del.group(1)))
            await e.reply(f"🗑 Запись #{m_del.group(1)} удалена." if ok else "⚠️ Запись не найдена.")
            return

        default_cur = await asyncio.to_thread(default_currency_for_user, uid)
        parsed = await asyncio.to_thread(parse_expense_text_sync, arg, default_cur)
        if not parsed.get("ok"):
            await e.reply(
                "🤔 Не поняла сумму. Пример: <code>/spent кофе 4500 вон</code> или просто напиши в чат <code>покушал 5500вон</code>.",
                parse_mode="html",
            )
            return
        await log_expense_from_intent(
            e,
            uid,
            parsed["amount"],
            parsed["currency"],
            parsed["category"],
            parsed["description"],
            source="command",
        )

    @client.on(events.CallbackQuery(pattern=rb"^exp:"))
    async def on_expense_callback(event):
        data = event.data.decode("utf-8", errors="ignore")
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        arg = parts[2] if len(parts) > 2 else ""
        uid = event.sender_id

        if action == "stats":
            txt, btns = await asyncio.to_thread(build_expense_stats_html, uid, arg or "month")
            try:
                await event.edit(txt, parse_mode="html", buttons=btns)
            except Exception:
                pass
            await event.answer()
            return

        if action == "del" and arg.isdigit():
            ok = await asyncio.to_thread(delete_expense_record_sync, uid, int(arg))
            if ok:
                await event.answer("Запись удалена")
                await event.edit(f"🗑 Запись расхода <code>#{arg}</code> удалена.", parse_mode="html", buttons=None)
            else:
                await event.answer("Запись не найдена или уже удалена", alert=True)
            return

        if action == "scan":
            user_states[uid] = "waiting_for_receipt_photo"
            await event.answer()
            await event.respond("📸 Пришли фото чека или скриншот оплаты (KakaoPay / Toss / банк), и я добавлю расход (или /cancel).")
            return

        if action == "csv":
            period = arg or "month"
            raw = await asyncio.to_thread(export_expenses_csv_bytes, uid, period)
            buf = io.BytesIO(raw)
            buf.name = f"expenses_{period}_{datetime.date.today().isoformat()}.csv"
            await event.answer("Готовлю CSV...")
            await client.send_file(event.chat_id, buf, caption=f"📥 Расходы ({period}) в CSV")
            return
