#!/usr/bin/env python3
"""Academic Tools: Syllabus/Email Deadline Radar (/deadlines) и Research Paper Assistant для Base Lab (/paper)."""
import asyncio
import datetime
import html
import json
import re
import secrets
import traceback
import urllib.parse
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import requests
from google.auth.exceptions import RefreshError
from google.genai import types as gtypes
from pydantic import BaseModel, Field
from telethon import Button, events

import llm
import models
from database import SessionLocal
from google_calendar import create_calendar_event, get_gmail_client_for, load_user_creds, schedule_telegram_reminder
from timezone_helper import get_user_now

ARXIV_URL_RE = re.compile(r"https?://(?:www\.)?arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5}(?:v\d+)?)(?:\.pdf)?", re.I)
ARXIV_BARE_ID_RE = re.compile(r"\b(\d{4}\.\d{4,5}(?:v\d+)?)\b")

_deadline_batches: dict[str, dict] = {}
_arxiv_task = None


class ExtractedDeadline(BaseModel):
    title: str = Field(description="Concise title in Russian/English (e.g. 'HW #2: Maxwell Equations' or 'Midterm Exam')")
    course: str = Field(default="", description="Course code or name if mentioned, else ''")
    due_iso: str = Field(description="Due datetime YYYY-MM-DDTHH:MM:SS in user's local timezone (use 23:59:00 if time omitted)")
    kind: str = Field(default="assignment", description="assignment|exam|quiz|project|presentation|other")
    is_important: bool = Field(default=False, description="True for exam, midterm, final, major project")
    notes: str = Field(default="", description="Very brief extra note if helpful")


class DeadlineBatch(BaseModel):
    deadlines: list[ExtractedDeadline] = Field(default_factory=list)


class PaperCard(BaseModel):
    title: str = Field(description="Exact paper title")
    authors: str = Field(default="", description="Short author list e.g. 'Kim et al.' or first 3 authors")
    year: str = Field(default="", description="Publication year")
    problem_ru: str = Field(description="1-2 concise sentences in Russian: what problem the paper solves")
    method_ru: str = Field(description="1-3 concise sentences in Russian: core method/architecture/idea")
    results_ru: str = Field(description="1-2 concise sentences in Russian: key metrics, findings, or speedups")
    limitations_ru: str = Field(default="", description="1 sentence in Russian on limitations/assumptions")
    takeaway_ru: str = Field(default="", description="1 actionable sentence in Russian on why this matters")
    tags: list[str] = Field(default_factory=list, description="2-4 short technical tags")
    bibtex: str = Field(default="", description="Clean valid BibTeX entry (@article or @inproceedings)")


class DigestSummaries(BaseModel):
    items: list[str] = Field(default_factory=list, description="Concise 1-sentence Russian summary per paper in exact order")


def _store_deadline_batch(uid: int, items: list[dict], source_label: str) -> str:
    bid = secrets.token_hex(4)
    _deadline_batches[bid] = {
        "batch_id": bid,
        "uid": int(uid),
        "items": items[:15],
        "source": source_label,
    }
    while len(_deadline_batches) > 60:
        _deadline_batches.pop(next(iter(_deadline_batches)), None)
    return bid


def format_deadline_batch_message(batch: dict) -> tuple[str, list]:
    items = batch.get("items") or []
    bid = batch["batch_id"]
    src = html.escape(batch.get("source") or "источник")
    lines = [f"📅 <b>Найденные дедлайны ({src}):</b>\n"]
    if not items:
        return "📭 Будущих дедлайнов не найдено.", []

    kind_icon = {
        "exam": "🔥",
        "quiz": "⚡",
        "project": "🧩",
        "presentation": "🎤",
        "assignment": "📝",
    }
    for idx, d in enumerate(items, 1):
        em = kind_icon.get(d.get("kind", "assignment"), "📌")
        course = f"[{html.escape(d['course'])}] " if d.get("course") else ""
        title = html.escape(d.get("title") or "Дедлайн")
        due_clean = (d.get("due_iso") or "").replace("T", " ")[:16]
        lines.append(f"{idx}. {em} <b>{course}{title}</b> — <code>{html.escape(due_clean)}</code>")

    lines.append("\n<i>Нажми кнопку, чтобы добавить в Google Календарь и поставить Telegram-напоминания.</i>")
    buttons = [[
        Button.inline(f"✅ В календарь ({len(items)} шт.)", f"acad:calall:{bid}".encode("utf-8")),
        Button.inline("❌ Отмена", f"acad:cancel:{bid}".encode("utf-8")),
    ]]
    return "\n".join(lines)[:3950], buttons


def _extract_deadlines_sync(
    uid: int,
    raw_text: str = "",
    pdf_bytes: bytes | None = None,
    source_label: str = "текст",
) -> list[dict]:
    if not llm.client:
        return []
    now_dt, tz_name, tz_offset = get_user_now(uid)
    now_str = now_dt.strftime(f"%Y-%m-%dT%H:%M:%S{tz_offset} (%A)")
    prompt = (
        f"Current local time: {now_str} (Timezone: {tz_name}).\n"
        f"Source: {source_label}.\n"
        "Extract ALL upcoming assignments, homework, lab reports, quizzes, exams, project milestones, and registration deadlines.\n"
        "Rules:\n"
        "- Format due_iso strictly as YYYY-MM-DDTHH:MM:SS (if exact time missing, use 23:59:00).\n"
        "- Skip dates strictly in the past relative to current local time unless year was obviously missing.\n"
        "- Keep titles crisp and clear (include course code if present)."
    )
    contents = []
    if pdf_bytes:
        contents.append(gtypes.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"))
    if raw_text:
        prompt += f"\n\nCONTENT:\n{raw_text[:28000]}"
    contents.append(prompt)

    cfg = gtypes.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=DeadlineBatch,
        temperature=0.1,
    )
    res = llm.client.models.generate_content(model=llm.MODEL, contents=contents, config=cfg)
    parsed = DeadlineBatch.model_validate_json(res.text or "{}")
    return [d.model_dump() for d in parsed.deadlines]


async def handle_deadlines_from_pdf(client, event, uid: int, pdf_bytes: bytes, filename: str = "syllabus.pdf"):
    st = await event.reply(f"📅 Ищу дедлайны и экзамены в «{html.escape(filename)}»...", parse_mode="html")
    try:
        items = await asyncio.to_thread(_extract_deadlines_sync, uid, "", pdf_bytes, filename)
        if not items:
            await st.edit("📭 В этом PDF не найдено предстоящих дедлайнов с точными датами.")
            return
        bid = _store_deadline_batch(uid, items, filename)
        txt, btns = format_deadline_batch_message(_deadline_batches[bid])
        await st.edit(txt, parse_mode="html", buttons=btns)
    except Exception as ex:
        await st.edit(f"❌ Ошибка разбора PDF: {html.escape(str(ex))}", parse_mode="html")


async def handle_deadlines_from_text(client, event, uid: int, text: str, source_label: str = "текст"):
    st = await event.reply("📅 Извлекаю дедлайны...")
    try:
        items = await asyncio.to_thread(_extract_deadlines_sync, uid, text, None, source_label)
        if not items:
            await st.edit("📭 Не удалось найти конкретные будущие дедлайны в этом тексте.")
            return
        bid = _store_deadline_batch(uid, items, source_label)
        txt, btns = format_deadline_batch_message(_deadline_batches[bid])
        await st.edit(txt, parse_mode="html", buttons=btns)
    except Exception as ex:
        await st.edit(f"❌ Ошибка извлечения: {html.escape(str(ex))}", parse_mode="html")


def _fetch_recent_deadline_emails_sync(uid: int) -> tuple[str | None, str]:
    gmail = get_gmail_client_for(uid)
    if not gmail:
        return None, "no_gmail"
    q = "newer_than:14d (deadline OR assignment OR homework OR exam OR quiz OR syllabus OR submission OR 마감 OR 과제 OR 시험 OR dgist)"
    res = gmail.users().messages().list(userId="me", q=q, maxResults=12).execute()
    msgs = res.get("messages") or []
    if not msgs:
        return "", "empty"
    blocks = []
    for m in msgs[:12]:
        detail = gmail.users().messages().get(
            userId="me",
            id=m["id"],
            format="metadata",
            metadataHeaders=["From", "Subject", "Date"],
        ).execute()
        hdrs = {h["name"]: h["value"] for h in (detail.get("payload", {}).get("headers") or [])}
        snip = (detail.get("snippet") or "")[:300]
        blocks.append(
            f"From: {hdrs.get('From', '')}\nDate: {hdrs.get('Date', '')}\nSubject: {hdrs.get('Subject', '')}\nSnippet: {snip}"
        )
    return "\n---\n".join(blocks), "ok"


async def scan_gmail_for_deadlines(client, event, uid: int):
    st = await event.reply("📬 Сканирую свежие письма в Gmail на дедлайны...")
    try:
        raw_mail, status = await asyncio.to_thread(_fetch_recent_deadline_emails_sync, uid)
        if status == "no_gmail":
            await st.edit("📅 Сначала подключи Google (Gmail + Календарь) через /connectgoogle.")
            return
        if status == "empty" or not raw_mail:
            await st.edit("📭 За последние 14 дней не найдено писем с учебными дедлайнами.")
            return
        items = await asyncio.to_thread(_extract_deadlines_sync, uid, raw_mail, None, "Gmail (14 дней)")
        if not items:
            await st.edit("📭 Письма проверены — предстоящих дедлайнов с точными датами не найдено.")
            return
        bid = _store_deadline_batch(uid, items, "Gmail")
        txt, btns = format_deadline_batch_message(_deadline_batches[bid])
        await st.edit(txt, parse_mode="html", buttons=btns)
    except Exception as ex:
        await st.edit(f"❌ Ошибка сканирования Gmail: {html.escape(str(ex))}", parse_mode="html")


def _create_batch_events_sync(uid: int, batch: dict) -> tuple[int, str]:
    creds = load_user_creds(uid)
    if not creds:
        return 0, "no_google"
    _, tz_name, _ = get_user_now(uid)
    added = 0
    for d in batch.get("items") or []:
        due_iso = (d.get("due_iso") or "").strip()
        if not due_iso:
            continue
        course = f"[{d['course']}] " if d.get("course") else ""
        title = f"{course}{d.get('title') or 'Deadline'}"
        is_imp = bool(d.get("is_important"))
        rem_mins = [120, 1440] if is_imp else [1440]
        try:
            ev = create_calendar_event(
                creds=creds,
                summary=title,
                start_iso=due_iso,
                description=d.get("notes") or f"Источник: {batch.get('source', 'DGIST')}",
                is_important=is_imp,
                reminder_minutes=rem_mins,
                tz_name=tz_name,
            )
            schedule_telegram_reminder(
                telegram_user_id=uid,
                title=title,
                start_iso=due_iso,
                is_important=is_imp,
                event_id=ev.get("id"),
                minutes_before=1440,
                tz_name=tz_name,
            )
            if is_imp:
                schedule_telegram_reminder(
                    telegram_user_id=uid,
                    title=title,
                    start_iso=due_iso,
                    is_important=True,
                    event_id=ev.get("id"),
                    minutes_before=120,
                    tz_name=tz_name,
                )
            added += 1
        except RefreshError:
            raise
        except Exception as ex:
            err_l = str(ex).lower()
            if any(k in err_l for k in ("disabled", "not been used", "accessnotconfigured", "invalid_grant", "insufficient", "401", "unauthorized")):
                raise
            print(f"[DEADLINES] skip event {title!r} ({due_iso}): {ex}")
    return added, "ok"


# ==================== RESEARCH PAPER ASSISTANT (/paper) ====================

def parse_arxiv_atom_xml(xml_text: str) -> list[dict]:
    ns = {"a": "http://www.w3.org/2005/Atom"}
    root = ET.fromstring(xml_text)
    papers = []
    for entry in root.findall("a:entry", ns):
        id_raw = (entry.findtext("a:id", default="", namespaces=ns) or "").strip()
        m_id = re.search(r"/abs/([^/]+)$", id_raw)
        arxiv_id = m_id.group(1) if m_id else id_raw
        title = re.sub(r"\s+", " ", entry.findtext("a:title", default="", namespaces=ns)).strip()
        summary = re.sub(r"\s+", " ", entry.findtext("a:summary", default="", namespaces=ns)).strip()
        pub = (entry.findtext("a:published", default="", namespaces=ns) or "").strip()
        year = pub[:4] if len(pub) >= 4 else ""
        authors = [
            re.sub(r"\s+", " ", (au.findtext("a:name", default="", namespaces=ns) or "")).strip()
            for au in entry.findall("a:author", ns)
        ]
        authors = [a for a in authors if a]
        pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"
        for link in entry.findall("a:link", ns):
            if link.get("title") == "pdf" and link.get("href"):
                pdf_url = link.get("href")
                break
        if title:
            papers.append({
                "arxiv_id": arxiv_id,
                "title": title,
                "authors": ", ".join(authors[:5]) + (" et al." if len(authors) > 5 else ""),
                "year": year,
                "abstract": summary,
                "abs_url": f"https://arxiv.org/abs/{arxiv_id}",
                "pdf_url": pdf_url,
            })
    return papers


def _analyze_paper_sync(pdf_bytes: bytes | None = None, meta: dict | None = None, fallback_name: str = "") -> dict:
    parts = []
    if pdf_bytes:
        parts.append(gtypes.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"))
    meta_block = ""
    if meta:
        meta_block = (
            f"Title: {meta.get('title', '')}\n"
            f"Authors: {meta.get('authors', '')}\n"
            f"Year: {meta.get('year', '')}\n"
            f"arXiv URL: {meta.get('abs_url', '')}\n"
            f"Abstract: {meta.get('abstract', '')}\n\n"
        )
    elif fallback_name:
        meta_block = f"Filename: {fallback_name}\n\n"

    prompt = (
        f"{meta_block}"
        "Analyze this research paper for a lab researcher.\n"
        "Return crisp Russian summaries (Problem, Method, Results, Limitations, Takeaway) + 2-4 tags + a valid BibTeX entry."
    )
    parts.append(prompt)
    cfg = gtypes.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=PaperCard,
        temperature=0.15,
    )
    res = llm.client.models.generate_content(model=llm.MODEL, contents=parts, config=cfg)
    parsed = PaperCard.model_validate_json(res.text or "{}")
    d = parsed.model_dump()
    if meta:
        if not d.get("title") and meta.get("title"):
            d["title"] = meta["title"]
        if not d.get("authors") and meta.get("authors"):
            d["authors"] = meta["authors"]
        if not d.get("year") and meta.get("year"):
            d["year"] = meta["year"]
    return d


def save_research_paper_sync(
    uid: int,
    card: dict,
    arxiv_id: str = "",
    url: str = "",
) -> int:
    with SessionLocal() as db:
        row = None
        if arxiv_id:
            row = (
                db.query(models.ResearchPaper)
                .filter_by(telegram_user_id=int(uid), arxiv_id=str(arxiv_id))
                .first()
            )
        if not row:
            row = models.ResearchPaper(
                telegram_user_id=int(uid),
                arxiv_id=arxiv_id or None,
                created_at=datetime.datetime.utcnow(),
            )
            db.add(row)
        row.title = (card.get("title") or "Untitled Paper")[:300]
        row.authors = (card.get("authors") or "")[:300]
        row.year = (card.get("year") or "")[:16]
        row.url = url or (f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else "")
        row.summary_json = json.dumps(card, ensure_ascii=False)
        row.bibtex = card.get("bibtex") or ""
        db.commit()
        db.refresh(row)
        return int(row.id)


def list_research_papers_sync(uid: int, query: str = "", page: int = 0, per_page: int = 6) -> tuple[list[dict], int]:
    with SessionLocal() as db:
        q = db.query(models.ResearchPaper).filter_by(telegram_user_id=int(uid))
        if query:
            like = f"%{query.strip()}%"
            q = q.filter(models.ResearchPaper.title.ilike(like) | models.ResearchPaper.authors.ilike(like))
        total = q.count()
        rows = q.order_by(models.ResearchPaper.created_at.desc()).offset(page * per_page).limit(per_page).all()
        items = [
            {
                "id": r.id,
                "arxiv_id": r.arxiv_id or "",
                "title": r.title,
                "authors": r.authors or "",
                "year": r.year or "",
                "url": r.url or "",
                "card": json.loads(r.summary_json) if r.summary_json else {},
                "bibtex": r.bibtex or "",
            }
            for r in rows
        ]
        return items, total


def get_research_paper_sync(uid: int, paper_id: int) -> dict | None:
    with SessionLocal() as db:
        r = db.query(models.ResearchPaper).filter_by(id=int(paper_id), telegram_user_id=int(uid)).first()
        if not r:
            return None
        return {
            "id": r.id,
            "arxiv_id": r.arxiv_id or "",
            "title": r.title,
            "authors": r.authors or "",
            "year": r.year or "",
            "url": r.url or "",
            "card": json.loads(r.summary_json) if r.summary_json else {},
            "bibtex": r.bibtex or "",
        }


def delete_research_paper_sync(uid: int, paper_id: int) -> bool:
    with SessionLocal() as db:
        r = db.query(models.ResearchPaper).filter_by(id=int(paper_id), telegram_user_id=int(uid)).first()
        if not r:
            return False
        db.delete(r)
        db.commit()
        return True


def format_paper_card_html(paper_id: int, card: dict, url: str = "") -> tuple[str, list]:
    title = html.escape(card.get("title") or "Научная статья")
    authors = html.escape(card.get("authors") or "")
    year = html.escape(card.get("year") or "")
    link = f' · <a href="{html.escape(url, quote=True)}">arXiv ↗</a>' if url else ""
    meta_line = " · ".join(x for x in (authors, year) if x)
    tags_s = " ".join(f"<code>#{html.escape(str(t))}</code>" for t in (card.get("tags") or [])[:4])

    lines = [f"📄 <b>{title}</b>{link}"]
    if meta_line:
        lines.append(f"<i>{meta_line}</i>")
    if tags_s:
        lines.append(tags_s)
    lines.append("")
    if card.get("problem_ru"):
        lines.append(f"🎯 <b>Проблема:</b> {html.escape(card['problem_ru'])}")
    if card.get("method_ru"):
        lines.append(f"⚙️ <b>Метод:</b> {html.escape(card['method_ru'])}")
    if card.get("results_ru"):
        lines.append(f"📊 <b>Результаты:</b> {html.escape(card['results_ru'])}")
    if card.get("limitations_ru"):
        lines.append(f"⚠️ <b>Ограничения:</b> {html.escape(card['limitations_ru'])}")
    if card.get("takeaway_ru"):
        lines.append(f"💡 <b>Вывод:</b> {html.escape(card['takeaway_ru'])}")

    buttons = [[
        Button.inline("📚 BibTeX", f"acad:bib:{paper_id}".encode("utf-8")),
        Button.inline("📂 Библиотека", b"acad:lib:0"),
        Button.inline("🗑", f"acad:pdel:{paper_id}".encode("utf-8")),
    ]]
    return "\n".join(lines)[:3950], buttons


def format_paper_library_html(uid: int, query: str = "", page: int = 0) -> tuple[str, list]:
    per_page = 6
    items, total = list_research_papers_sync(uid, query=query, page=page, per_page=per_page)
    if total == 0:
        return (
            "📚 <b>Библиотека статей пуста</b>\n\n"
            "Скинь ссылку на <code>arxiv.org/abs/...</code> или PDF статьи с командой <code>/paper</code> — "
            "я сделаю выжимку и сохраню BibTeX.\n"
            "Подписка на свежие статьи: <code>/paper watch LLM, robotics, sensors</code>",
            [],
        )

    total_pages = max(1, (total + per_page - 1) // per_page)
    lines = [f"📚 <b>Сохранённые статьи ({total})</b> · стр. {page + 1}/{total_pages}\n"]
    view_row = []
    for idx, p in enumerate(items, 1):
        num = page * per_page + idx
        yr = f" ({html.escape(p['year'])})" if p.get("year") else ""
        lines.append(f"<b>#{num}</b> {html.escape(p['title'][:85])}{yr}")
        view_row.append(Button.inline(f"#{num}", f"acad:pview:{p['id']}".encode("utf-8")))

    lines.append("\n<i>Свежие статьи по твоим ключам: /paper digest</i>")
    buttons = []
    if view_row:
        buttons.append(view_row)
    if total_pages > 1:
        buttons.append([
            Button.inline("⬅️", f"acad:lib:{(page - 1) % total_pages}".encode("utf-8")),
            Button.inline(f"{page + 1}/{total_pages}", b"acad:noop"),
            Button.inline("➡️", f"acad:lib:{(page + 1) % total_pages}".encode("utf-8")),
        ])
    return "\n".join(lines)[:3950], buttons


def _fetch_and_process_arxiv_sync(uid: int, arxiv_id: str) -> tuple[int, dict, str]:
    api_url = f"https://export.arxiv.org/api/query?id_list={urllib.parse.quote(arxiv_id)}"
    r = requests.get(api_url, timeout=15, headers={"User-Agent": "ChristinaBot/1.0"})
    r.raise_for_status()
    parsed_list = parse_arxiv_atom_xml(r.text)
    if not parsed_list:
        raise ValueError(f"Статья {arxiv_id} не найдена на arXiv.")
    meta = parsed_list[0]
    pdf_bytes = None
    try:
        r_pdf = requests.get(meta["pdf_url"], timeout=25, headers={"User-Agent": "ChristinaBot/1.0"}, stream=True)
        if r_pdf.status_code == 200:
            cl = int(r_pdf.headers.get("Content-Length") or 0)
            if cl <= 12 * 1024 * 1024:
                buf = r_pdf.content
                if len(buf) <= 12 * 1024 * 1024 and buf[:4] == b"%PDF":
                    pdf_bytes = buf
    except Exception:
        pdf_bytes = None
    card = _analyze_paper_sync(pdf_bytes=pdf_bytes, meta=meta)
    pid = save_research_paper_sync(uid, card, arxiv_id=meta["arxiv_id"], url=meta["abs_url"])
    return pid, card, meta["abs_url"]


async def handle_arxiv_url(client, event, uid: int, arxiv_id_or_url: str):
    m = ARXIV_URL_RE.search(arxiv_id_or_url) or ARXIV_BARE_ID_RE.search(arxiv_id_or_url)
    if not m:
        await event.reply("⚠️ Не удалось распознать ID статьи arXiv (пример: <code>https://arxiv.org/abs/2401.00001</code>).", parse_mode="html")
        return
    arxiv_id = m.group(1)
    st = await event.reply(f"🧠 Загружаю и разбираю статью <code>arXiv:{html.escape(arxiv_id)}</code>...", parse_mode="html")
    try:
        pid, card, abs_url = await asyncio.to_thread(_fetch_and_process_arxiv_sync, uid, arxiv_id)
        txt, btns = format_paper_card_html(pid, card, abs_url)
        await st.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
    except Exception as ex:
        await st.edit(f"❌ Ошибка разбора статьи: {html.escape(str(ex))}", parse_mode="html")


async def handle_paper_pdf(client, event, uid: int, pdf_bytes: bytes, filename: str = "paper.pdf"):
    st = await event.reply(f"🧠 Анализирую статью «{html.escape(filename)}» и готовлю BibTeX...", parse_mode="html")
    try:
        card = await asyncio.to_thread(_analyze_paper_sync, pdf_bytes, None, filename)
        pid = await asyncio.to_thread(save_research_paper_sync, uid, card, "", "")
        txt, btns = format_paper_card_html(pid, card, "")
        await st.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
    except Exception as ex:
        await st.edit(f"❌ Ошибка разбора статьи: {html.escape(str(ex))}", parse_mode="html")


def set_arxiv_keywords_sync(uid: int, keywords: list[str]) -> list[str]:
    clean = [k.strip() for k in keywords if k.strip()][:8]
    with SessionLocal() as db:
        row = db.query(models.UserFeaturePref).filter_by(telegram_user_id=int(uid)).first()
        if not row:
            row = models.UserFeaturePref(telegram_user_id=int(uid))
            db.add(row)
        row.arxiv_keywords_json = json.dumps(clean, ensure_ascii=False)
        row.updated_at = datetime.datetime.utcnow()
        db.commit()
    return clean


def get_arxiv_keywords_sync(uid: int) -> list[str]:
    with SessionLocal() as db:
        row = db.query(models.UserFeaturePref).filter_by(telegram_user_id=int(uid)).first()
        if not row or not row.arxiv_keywords_json:
            return []
        try:
            data = json.loads(row.arxiv_keywords_json)
            return [str(x) for x in data if x] if isinstance(data, list) else []
        except Exception:
            return []


def fetch_arxiv_digest_sync(keywords: list[str], max_results: int = 5) -> tuple[list[dict], list[str]]:
    terms = [f'all:"{k.strip()}"' for k in keywords if k.strip()][:5]
    if not terms:
        return [], []
    query = urllib.parse.quote(" OR ".join(terms))
    url = f"https://export.arxiv.org/api/query?search_query={query}&sortBy=submittedDate&sortOrder=descending&max_results={max_results}"
    r = requests.get(url, timeout=15, headers={"User-Agent": "ChristinaBot/1.0"})
    r.raise_for_status()
    papers = parse_arxiv_atom_xml(r.text)
    if not papers or not llm.client:
        return papers, [p["abstract"][:140] for p in papers]

    prompt = "For each paper below return ONE crisp sentence in Russian explaining its core contribution:\n\n"
    for i, p in enumerate(papers, 1):
        prompt += f"{i}. {p['title']}\nAbstract: {p['abstract'][:500]}\n\n"
    cfg = gtypes.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=DigestSummaries,
        temperature=0.2,
    )
    res = llm.client.models.generate_content(model=llm.MODEL, contents=prompt, config=cfg)
    parsed = DigestSummaries.model_validate_json(res.text or "{}")
    sums = list(parsed.items)
    while len(sums) < len(papers):
        sums.append(papers[len(sums)]["abstract"][:140])
    return papers, sums


def format_arxiv_digest_html(keywords: list[str], papers: list[dict], summaries: list[str]) -> tuple[str, list]:
    kw_str = html.escape(", ".join(keywords))
    if not papers:
        return f"📭 По запросам <code>{kw_str}</code> новых статей на arXiv не найдено.", []
    lines = [f"🔬 <b>Свежее с arXiv</b> (<code>{kw_str}</code>):\n"]
    btns_row = []
    for idx, (p, sm) in enumerate(zip(papers, summaries), 1):
        url_safe = html.escape(p["abs_url"], quote=True)
        lines.append(
            f"<b>{idx}.</b> <a href=\"{url_safe}\">{html.escape(p['title'])}</a> <i>({html.escape(p.get('year', ''))})</i>\n"
            f"   {html.escape(sm)}"
        )
        btns_row.append(Button.inline(f"🧠 #{idx}", f"acad:arxiv:{p['arxiv_id']}".encode("utf-8")[:64]))
    buttons = [btns_row] if btns_row else []
    return "\n".join(lines)[:3950], buttons


async def run_paper_command(client, event, uid: int, arg: str = ""):
    raw = (arg or "").strip()
    low = raw.lower()
    if not raw or low == "list":
        txt, btns = await asyncio.to_thread(format_paper_library_html, uid, "", 0)
        await event.reply(txt, parse_mode="html", buttons=btns, link_preview=False)
        return

    if low.startswith("watch "):
        tail = raw[6:].strip()
        if tail.lower() in ("off", "stop", "выкл"):
            await asyncio.to_thread(set_arxiv_keywords_sync, uid, [])
            await event.reply("🔕 Еженедельный arXiv-дайджест выключен.")
            return
        kws = [k.strip() for k in re.split(r"[,;]+", tail) if k.strip()]
        saved = await asyncio.to_thread(set_arxiv_keywords_sync, uid, kws)
        st = await event.reply(f"🔔 Подписка arXiv настроена (<code>{html.escape(', '.join(saved))}</code>). Проверяю свежие статьи...", parse_mode="html")
        papers, sums = await asyncio.to_thread(fetch_arxiv_digest_sync, saved, 5)
        txt, btns = format_arxiv_digest_html(saved, papers, sums)
        await st.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
        return

    if low.startswith("digest") or low.startswith("search "):
        custom = raw[7:].strip() if low.startswith("search ") else ""
        kws = [k.strip() for k in re.split(r"[,;]+", custom) if k.strip()] if custom else await asyncio.to_thread(get_arxiv_keywords_sync, uid)
        if not kws:
            await event.reply("Сначала задай темы для Base Lab: <code>/paper watch diffusion, molecular design, GNN</code>", parse_mode="html")
            return
        st = await event.reply("🔬 Ищу свежие статьи на arXiv...")
        papers, sums = await asyncio.to_thread(fetch_arxiv_digest_sync, kws, 5)
        txt, btns = format_arxiv_digest_html(kws, papers, sums)
        await st.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
        return

    if ARXIV_URL_RE.search(raw) or ARXIV_BARE_ID_RE.search(raw):
        await handle_arxiv_url(client, event, uid, raw)
        return

    txt, btns = await asyncio.to_thread(format_paper_library_html, uid, raw, 0)
    await event.reply(txt, parse_mode="html", buttons=btns, link_preview=False)


async def handle_academic_conversation_step(event, uid: int, state, user_states: dict) -> bool:
    if state != "waiting_for_deadlines_input":
        return False
    txt = (event.text or "").strip()
    if not txt:
        return False
    user_states.pop(uid, None)
    await handle_deadlines_from_text(event.client, event, uid, txt, source_label="ввод")
    return True


async def _arxiv_digest_loop(client):
    await asyncio.sleep(150)
    while True:
        try:
            def _due_users() -> list[tuple[int, list[str], str]]:
                with SessionLocal() as db:
                    rows = db.query(models.UserFeaturePref).all()
                    out = []
                    for r in rows:
                        if not r.arxiv_keywords_json:
                            continue
                        try:
                            kws = json.loads(r.arxiv_keywords_json)
                        except Exception:
                            kws = []
                        if not kws:
                            continue
                        now_dt, _, _ = get_user_now(r.telegram_user_id)
                        today_s = now_dt.strftime("%Y-%m-%d")
                        # Понедельник >= 10:00 по местному времени
                        if now_dt.weekday() == 0 and now_dt.hour >= 10 and r.last_arxiv_digest_date != today_s:
                            out.append((int(r.telegram_user_id), kws, today_s))
                    return out

            due = await asyncio.to_thread(_due_users)
            for uid, kws, today_s in due:
                try:
                    papers, sums = await asyncio.to_thread(fetch_arxiv_digest_sync, kws, 5)
                    txt, btns = format_arxiv_digest_html(kws, papers, sums)
                    await client.send_message(uid, txt, parse_mode="html", buttons=btns, link_preview=False)
                    def _mark(u=uid, d_s=today_s):
                        with SessionLocal() as db:
                            r = db.query(models.UserFeaturePref).filter_by(telegram_user_id=u).first()
                            if r:
                                r.last_arxiv_digest_date = d_s
                                db.commit()
                    await asyncio.to_thread(_mark)
                except Exception as ex:
                    print(f"[ARXIV LOOP] uid={uid}: {ex}")
        except Exception:
            traceback.print_exc()
        await asyncio.sleep(6 * 3600)


def register_academic_handlers(client, user_states: dict):
    global _arxiv_task

    @client.on(events.NewMessage(pattern=r"(?i)^/deadlines(@\w+)?(?:\s+([\s\S]*))?$"))
    async def deadlines_cmd(e):
        uid = e.sender_id
        arg = (e.pattern_match.group(2) or "").strip()
        if not arg or arg.lower() in ("gmail", "mail", "почта"):
            await scan_gmail_for_deadlines(client, e, uid)
        else:
            await handle_deadlines_from_text(client, e, uid, arg, source_label="текст")

    @client.on(events.NewMessage(pattern=r"(?i)^/paper(@\w+)?(?:\s+([\s\S]*))?$"))
    async def paper_cmd(e):
        arg = (e.pattern_match.group(2) or "").strip()
        await run_paper_command(client, e, e.sender_id, arg)

    @client.on(events.CallbackQuery(pattern=rb"^acad:"))
    async def on_academic_callback(event):
        data = event.data.decode("utf-8", errors="ignore")
        if data == "acad:noop":
            await event.answer()
            return
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        arg = parts[2] if len(parts) > 2 else ""
        uid = event.sender_id

        if action == "cancel":
            _deadline_batches.pop(arg, None)
            await event.answer("Отменено")
            await event.edit("❌ Импорт дедлайнов отменён.", buttons=None)
            return

        if action == "calall":
            batch = _deadline_batches.get(arg)
            if not batch or batch.get("uid") != uid:
                await event.answer("⚠️ Список устарел. Запусти /deadlines заново.", alert=True)
                return
            await event.answer("Добавляю в Google Календарь...")
            added, st = await asyncio.to_thread(_create_batch_events_sync, uid, batch)
            if st == "no_google":
                await event.respond("📅 Сначала подключи Google Календарь через /connectgoogle.")
                return
            _deadline_batches.pop(arg, None)
            await event.edit(
                f"✅ Добавила <b>{added}</b> дедлайн(ов) в Google Календарь и поставила Telegram-напоминания!",
                parse_mode="html",
                buttons=None,
            )
            return

        if action == "bib" and arg.isdigit():
            p = await asyncio.to_thread(get_research_paper_sync, uid, int(arg))
            if not p or not p.get("bibtex"):
                await event.answer("BibTeX не найден.", alert=True)
                return
            await event.answer()
            await event.respond(f"<pre>{html.escape(p['bibtex'])}</pre>", parse_mode="html")
            return

        if action == "pview" and arg.isdigit():
            p = await asyncio.to_thread(get_research_paper_sync, uid, int(arg))
            if not p:
                await event.answer("Статья не найдена.", alert=True)
                return
            txt, btns = format_paper_card_html(p["id"], p["card"], p["url"])
            await event.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
            await event.answer()
            return

        if action == "pdel" and arg.isdigit():
            ok = await asyncio.to_thread(delete_research_paper_sync, uid, int(arg))
            await event.answer("Удалено" if ok else "Не найдено")
            if ok:
                txt, btns = await asyncio.to_thread(format_paper_library_html, uid, "", 0)
                await event.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
            return

        if action == "lib":
            page = int(arg) if arg.isdigit() else 0
            txt, btns = await asyncio.to_thread(format_paper_library_html, uid, "", page)
            try:
                await event.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
            except Exception:
                pass
            await event.answer()
            return

        if action == "arxiv" and arg:
            await event.answer("Разбираю статью...")
            pid, card, abs_url = await asyncio.to_thread(_fetch_and_process_arxiv_sync, uid, arg)
            txt, btns = format_paper_card_html(pid, card, abs_url)
            await event.respond(txt, parse_mode="html", buttons=btns, link_preview=False)
            return

    if _arxiv_task is None or _arxiv_task.done():
        _arxiv_task = asyncio.create_task(_arxiv_digest_loop(client))
