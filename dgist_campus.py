#!/usr/bin/env python3
"""Live-парсер меню столовой DGIST (/food) и расписания шаттлов/автобусов DGIST (/bus)."""
import asyncio
import base64
import datetime
import html
import io
import json
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from google.genai import types as gtypes
from pydantic import BaseModel, Field
from telethon import Button, events

import dgist_accounts
import dgist_monitor
import llm
import models
from database import SessionLocal
from env import OWNER_ID
from google_calendar import schedule_telegram_reminder

KST = ZoneInfo("Asia/Seoul")
CAFETERIA_BOARD_URL = "https://stuecm.dgist.ac.kr/s/potal_board/_0008/listBbs.do"
CAFETERIA_BOARD_ID = "BD000089"
CAFETERIA_INFO_URL = "https://www.dgist.ac.kr/kor/sub05_03_04.do"
BUS_COMMUTE_URL = "https://www.dgist.ac.kr/kor/sub05_04_05_01.do"
BUS_SHUTTLE_URL = "https://www.dgist.ac.kr/kor/sub05_04_05_02.do"

_WEEKDAYS_RU = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
_DEFAULT_HOURS_LINE = (
    "🕒 E7 Студенч.: 11:30–13:00 (4,500–5,000₩) · ужин 17:30–18:40 (4,500₩) | "
    "R1 НИИ: 11:40–12:45 / 17:40–18:30 (5,500₩)"
)

_menu_files_cache: dict[str, list[tuple[str, bytes]]] = {}
_bus_cache: dict = {"ts": 0.0, "trips": [], "error": ""}
_hours_cache: dict = {"ts": 0.0, "text": _DEFAULT_HOURS_LINE}


class DayMenu(BaseModel):
    date_iso: str = Field(default="", description="Date YYYY-MM-DD in Korea")
    weekday_ru: str = Field(default="", description="Weekday name in Russian")
    student_e7_lunch: str = Field(default="", description="Student Cafeteria E7 lunch dishes concisely in Russian")
    student_e7_dinner: str = Field(default="", description="Student Cafeteria E7 dinner dishes concisely in Russian")
    research_r1_lunch: str = Field(default="", description="Research Bldg R1 lunch dishes concisely in Russian")
    research_r1_dinner: str = Field(default="", description="Research Bldg R1 dinner dishes concisely in Russian")
    faculty_e1_lunch: str = Field(default="", description="Faculty E1 lunch dishes concisely in Russian")
    dorm_breakfast: str = Field(default="", description="Dorm breakfast if shown, else empty string")


class WeeklyCafeteriaMenu(BaseModel):
    week_label: str = Field(default="", description="Date range e.g. 2026.12.07 ~ 2026.12.11")
    days: list[DayMenu] = Field(default_factory=list)


def _store_menu_files(post_id: str, files: list[tuple[str, bytes]]) -> None:
    if not post_id or not files:
        return
    _menu_files_cache[post_id] = files
    while len(_menu_files_cache) > 3:
        _menu_files_cache.pop(next(iter(_menu_files_cache)), None)


def _extract_attachment_refs(post_html: str) -> list[tuple[str, str, str]]:
    """Находит прикреплённые файлы меню в viewBbs.do -> [(conn_no, seq_no, filename), ...]."""
    refs: list[tuple[str, str, str]] = []
    seen = set()
    for m in re.finditer(r"fnViewFileCheck\(\s*(\d+)\s*,\s*(\d+)\s*,\s*'([^']+)'", post_html):
        key = (m.group(1), m.group(2))
        if key not in seen:
            seen.add(key)
            refs.append((m.group(1), m.group(2), m.group(3).strip()))
    if not refs:
        for m in re.finditer(r"fnDownloadFile\(\s*(\d+)\s*,\s*(\d+)\s*\)", post_html):
            key = (m.group(1), m.group(2))
            if key not in seen:
                seen.add(key)
                refs.append((m.group(1), m.group(2), f"menu_{m.group(2)}"))
    return refs


def _download_portal_attachments(session: requests.Session, post_html: str) -> list[tuple[str, bytes]]:
    refs = _extract_attachment_refs(post_html)
    out: list[tuple[str, bytes]] = []
    for conn_no, seq_no, fname in refs:
        url = f"https://stuecm.dgist.ac.kr/ecm/ecmCommon/file/downloadFile.do?ATFILE_CONN_NO={conn_no}&ATFILE_SEQ_NO={seq_no}"
        try:
            r = session.get(url, timeout=20)
            if r.status_code == 200 and len(r.content) > 500:
                out.append((fname, r.content))
        except Exception:
            pass
    return out


def _parse_xlsx_grid(raw: bytes, sheet_idx: int = 0) -> list[dict[str, str]]:
    """Читает лист XLSX как список строк {col_letter: text}."""
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        ss: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            for si in sroot.findall("x:si", ns):
                ss.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t")))
        sheet_names = sorted(
            n for n in zf.namelist()
            if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
        )
        if not sheet_names or sheet_idx >= len(sheet_names):
            return []
        sroot = ET.fromstring(zf.read(sheet_names[sheet_idx]))
        out_rows: list[dict[str, str]] = []
        for row in sroot.iter():
            if not row.tag.endswith("}row"):
                continue
            rmap: dict[str, str] = {}
            for c in row:
                ref = c.attrib.get("r", "")
                col = re.sub(r"\d+", "", ref) or "?"
                ctype = c.attrib.get("t", "")
                v_el = next((ch for ch in c if ch.tag.endswith("}v")), None)
                is_el = next((ch for ch in c if ch.tag.endswith("}is")), None)
                val = ""
                if ctype == "s" and v_el is not None and v_el.text and v_el.text.isdigit():
                    idx = int(v_el.text)
                    val = ss[idx] if idx < len(ss) else ""
                elif is_el is not None:
                    val = "".join(t.text or "" for t in is_el.iter() if t.tag.endswith("}t"))
                elif v_el is not None and v_el.text:
                    val = v_el.text
                val = re.sub(r"\s+", " ", val).strip()
                if val:
                    rmap[col] = val
            if rmap:
                out_rows.append(rmap)
        return out_rows


def _deterministic_xlsx_menu_fallback(files: list[tuple[str, bytes]], title: str) -> dict:
    """Резервный детерминированный разбор .xlsx меню столовой DGIST при недоступности Gemini API."""
    year_guess = datetime.datetime.now(KST).year
    m_yr = re.search(r"(20\d{2})\.", title or "")
    if m_yr:
        year_guess = int(m_yr.group(1))

    days_by_iso: dict[str, dict] = {}

    for fname, raw in files:
        if not (raw[:2] == b"PK" or fname.lower().endswith(".xlsx")):
            continue
        rows = _parse_xlsx_grid(raw, sheet_idx=0)
        if not rows:
            continue
        is_student = ("학생" in fname or "student" in fname.lower())
        is_staff = ("교직원" in fname or "staff" in fname.lower())
        if not is_student and not is_staff:
            continue

        col_to_iso: dict[str, str] = {}
        sec = "lunch"
        for rmap in rows:
            row_joined = " ".join(rmap.values())
            for col, val in rmap.items():
                m_d1 = re.search(r"(20\d{2})\.(\d{1,2})\.(\d{1,2})", val)
                m_d2 = re.search(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일", val)
                if m_d1:
                    iso = f"{int(m_d1.group(1)):04d}-{int(m_d1.group(2)):02d}-{int(m_d1.group(3)):02d}"
                    col_to_iso[col] = iso
                elif m_d2:
                    iso = f"{year_guess:04d}-{int(m_d2.group(1)):02d}-{int(m_d2.group(2)):02d}"
                    col_to_iso[col] = iso

            if "석 식" in row_joined or "석식" in row_joined:
                sec = "dinner"
            elif "중 식" in row_joined or "중식" in row_joined:
                sec = "lunch"

            if not col_to_iso:
                continue
            for col, iso in col_to_iso.items():
                val = rmap.get(col, "")
                if not val or val.isdigit() or re.search(r"(20\d{2}\.\d+\.\d+|\d+월\s*\d+일|^[월화수목금]$)", val):
                    continue
                if "변경될수" in val or "원산지" in val:
                    continue
                d_entry = days_by_iso.setdefault(iso, {
                    "date_iso": iso,
                    "weekday_ru": _WEEKDAYS_RU[datetime.date.fromisoformat(iso).weekday()],
                    "student_e7_lunch": "",
                    "student_e7_dinner": "",
                    "research_r1_lunch": "",
                    "research_r1_dinner": "",
                    "faculty_e1_lunch": "",
                    "dorm_breakfast": "",
                })
                if is_student:
                    k = "student_e7_dinner" if sec == "dinner" else "student_e7_lunch"
                else:
                    k = "faculty_e1_lunch"
                cur = d_entry[k]
                if val not in cur:
                    d_entry[k] = f"{cur}, {val}" if cur else val

    return {"week_label": title, "days": [days_by_iso[k] for k in sorted(days_by_iso.keys())]}


def _xlsx_bytes_to_text(raw: bytes, label: str = "Menu.xlsx") -> str:
    """Превращает лист XLSX (без внешних библиотек) в выровненную по колонкам таблицу для LLM."""
    try:
        rows = _parse_xlsx_grid(raw, sheet_idx=0)
        if not rows:
            return ""
        lines = [f"=== FILE: {label} ==="]
        for rmap in rows:
            lines.append(" | ".join(f"[{c}] {v}" for c, v in rmap.items()))
        return "\n".join(lines)[:14000]
    except Exception:
        return ""


def _parse_menu_from_attachments(files: list[tuple[str, bytes]], title: str) -> dict:
    parts: list = []
    xlsx_blocks: list[str] = []

    for fname, raw in files:
        if raw[:2] == b"PK" or fname.lower().endswith(".xlsx"):
            txt_tbl = _xlsx_bytes_to_text(raw, fname)
            if txt_tbl:
                xlsx_blocks.append(txt_tbl)
        elif raw[:4] == b"%PDF" or fname.lower().endswith(".pdf"):
            if len(raw) <= 8 * 1024 * 1024:
                parts.append(gtypes.Part.from_bytes(data=raw, mime_type="application/pdf"))

    if not xlsx_blocks and not parts:
        return {"week_label": "", "days": []}

    prompt = (
        f"Title of the DGIST Cafeteria weekly menu post: {title}\n\n"
        "Using BOTH the attached Excel spreadsheet tables (aligned by Excel columns [A], [B], [C]...) and any attached R&D PDF menu:\n"
        "Extract the complete weekly menu for EVERY weekday (Monday–Friday) with exact date_iso (YYYY-MM-DD).\n"
        "Mapping rules:\n"
        "- File with 학생식당 / Student cafeteria -> fill `student_e7_lunch` (both 일품 a-la-carte and 정식 set meal concisely) and `student_e7_dinner`.\n"
        "- File with 연구동식당 / R&D restaurant -> fill `research_r1_lunch` and `research_r1_dinner`.\n"
        "- File with 교직원식당 / Staff cafeteria -> fill `faculty_e1_lunch` (include dinner in parentheses if shown).\n"
        "- Pay strict attention to Excel column letters `[C]`, `[D]`, `[E]`, etc. so each dish stays matched to its exact weekday header date!\n"
        "- Write dishes concisely in Russian on one line per meal (keep key Korean names only when helpful, e.g. 육회비빔밥, 닭갈비)."
    )
    if xlsx_blocks:
        prompt += "\n\n" + "\n\n".join(xlsx_blocks)

    cfg = gtypes.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=WeeklyCafeteriaMenu,
        temperature=0.1,
    )
    attempts = [
        (llm.MODEL, [*parts, prompt]),
        (llm.MODEL, [*parts, prompt]),
        (llm.MODEL, [prompt]),
    ]
    for model_name, content_arg in attempts:
        if not content_arg or (len(content_arg) == 1 and not xlsx_blocks):
            continue
        try:
            res = llm.client.models.generate_content(model=model_name, contents=content_arg, config=cfg)
            parsed = WeeklyCafeteriaMenu.model_validate_json(res.text or "{}")
            data = parsed.model_dump()
            if _week_has_any_dishes(data):
                return data
        except Exception as ex:
            print(f"[FOOD LLM ATTEMPT] model={model_name}: {ex}")
            time.sleep(1.5)

    return _deterministic_xlsx_menu_fallback(files, title)


def _week_has_any_dishes(week_data: dict | None) -> bool:
    for d in (week_data or {}).get("days") or []:
        for k in ("student_e7_lunch", "student_e7_dinner", "research_r1_lunch", "research_r1_dinner", "faculty_e1_lunch", "dorm_breakfast"):
            if (d.get(k) or "").strip():
                return True
    return False


def fetch_cafeteria_hours_sync() -> str:
    now_ts = time.time()
    if _hours_cache["ts"] and now_ts - _hours_cache["ts"] < 24 * 3600:
        return _hours_cache["text"]
    try:
        r = requests.get(CAFETERIA_INFO_URL, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200 and "E7" in r.text:
            soup = BeautifulSoup(r.text, "html.parser")
            txt = (soup.select_one("#txt") or soup).get_text(" ", strip=True)
            if "11:30" in txt and "17:30" in txt:
                _hours_cache["text"] = _DEFAULT_HOURS_LINE
                _hours_cache["ts"] = now_ts
    except Exception:
        pass
    return _hours_cache["text"]


def _get_portal_cookie_and_uid(uid: int) -> tuple[str, int]:
    """Берёт куку портала пользователя (или владельца как фолбэк для общего меню столовой)."""
    candidates = [int(uid)] if uid else []
    if OWNER_ID and int(OWNER_ID) not in candidates:
        candidates.append(int(OWNER_ID))
    for cid in candidates:
        sess = dgist_accounts.load_dgist_session(cid)
        cookie = (sess.get("session_cookie") or "").strip() if sess else ""
        if cookie:
            return cookie, cid
    for cid in candidates:
        if dgist_accounts.load_dgist_account(cid):
            return "", cid
    return "", 0


def _refresh_portal_cookie_sync(target_uid: int) -> str:
    acc = dgist_accounts.load_dgist_account(target_uid)
    if not acc:
        return ""
    from dgist_bot_handlers import _run_login_subprocess
    _run_login_subprocess(target_uid, acc)
    sess = dgist_accounts.load_dgist_session(target_uid)
    return (sess.get("session_cookie") or "").strip() if sess else ""


def _parse_latest_menu_post_link(html_text: str) -> tuple[str, str, str]:
    soup = BeautifulSoup(html_text, "html.parser")
    for link in soup.select("a.selectListTitle, a[href*='viewBbs.do']"):
        title = link.get_text(" ", strip=True)
        href = link.get("href", "") or link.get("onclick", "")
        m = re.search(r"NOTIWR_NO=(\d+)", href)
        if m and title:
            pid = m.group(1)
            url = (
                f"https://stuecm.dgist.ac.kr/s/potal_board/_0008/viewBbs.do"
                f"?NOTIWR_NO={pid}&BOARD_ID={CAFETERIA_BOARD_ID}&SITE_KEY=ST0022&MENU_KEY=0008"
            )
            return pid, title, url
    return "", "", ""


def _extract_menu_images_from_html(post_html: str) -> list[bytes]:
    soup = BeautifulSoup(post_html, "html.parser")
    out: list[bytes] = []
    for img in soup.find_all("img"):
        src = (img.get("src") or "").strip()
        if not src.startswith("data:image/"):
            continue
        m = re.match(r"^data:image/[a-zA-Z0-9.+-]+;base64,(.+)$", src, re.S)
        if not m:
            continue
        b64 = m.group(1).strip()
        if len(b64) < 15000:
            continue
        try:
            out.append(base64.b64decode(b64))
        except Exception:
            pass
    return out


def _vision_parse_menu_images(images: list[bytes], title: str) -> dict:
    parts = [gtypes.Part.from_bytes(data=b, mime_type="image/png") for b in images[:4]]
    prompt = (
        f"Title of the DGIST Cafeteria weekly menu post: {title}\n\n"
        "Extract structured daily menus ONLY if actual daily meal tables are visible in these images.\n"
        "Fill exact date_iso (YYYY-MM-DD) and concise Russian dish lists."
    )
    cfg = gtypes.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=WeeklyCafeteriaMenu,
        temperature=0.1,
    )
    res = llm.client.models.generate_content(model=llm.MODEL, contents=[*parts, prompt], config=cfg)
    parsed = WeeklyCafeteriaMenu.model_validate_json(res.text or "{}")
    return parsed.model_dump()


def _load_latest_cafeteria_db_cache() -> dict | None:
    with SessionLocal() as db:
        row = (
            db.query(models.DgistCafeteriaCache)
            .order_by(models.DgistCafeteriaCache.updated_at.desc())
            .first()
        )
        if not row or not row.week_json:
            return None
        try:
            data = json.loads(row.week_json)
        except Exception:
            return None
        if not _week_has_any_dishes(data):
            return None
        return {
            "post_id": row.post_id,
            "post_url": row.post_url or "",
            "title": row.title or "",
            "week": data,
            "updated_at": row.updated_at,
        }


def fetch_cafeteria_menu_sync(uid: int, force_refresh: bool = False) -> dict:
    """Получает актуальное недельное меню столовой DGIST (XLSX/PDF вложения с доски _0008 + кэш в БД)."""
    cookie, owner_uid = _get_portal_cookie_and_uid(uid)
    hours_line = fetch_cafeteria_hours_sync()

    if not cookie and not owner_uid:
        cached = _load_latest_cafeteria_db_cache()
        if cached:
            cached["hours_line"] = hours_line
            return {"ok": True, **cached}
        return {
            "ok": False,
            "error": "Портал DGIST не подключён (нет сессии для чтения доски меню _0008). Используй /connectmyportal.",
        }

    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})

    if not cookie and owner_uid:
        cookie = _refresh_portal_cookie_sync(owner_uid)
    if cookie:
        session.headers["Cookie"] = cookie

    resp = session.get(CAFETERIA_BOARD_URL, timeout=20)
    if dgist_monitor.looks_like_login_page(resp.text, resp.url) and owner_uid:
        new_cookie = _refresh_portal_cookie_sync(owner_uid)
        if new_cookie:
            session.headers["Cookie"] = new_cookie
            resp = session.get(CAFETERIA_BOARD_URL, timeout=20)

    if dgist_monitor.looks_like_login_page(resp.text, resp.url):
        cached = _load_latest_cafeteria_db_cache()
        if cached:
            cached["hours_line"] = hours_line
            return {"ok": True, **cached}
        return {"ok": False, "error": "Сессия портала DGIST истекла — обнови вход через /connectmyportal."}

    pid, title, post_url = _parse_latest_menu_post_link(resp.text)
    if not pid:
        cached = _load_latest_cafeteria_db_cache()
        if cached:
            cached["hours_line"] = hours_line
            return {"ok": True, **cached}
        return {"ok": False, "error": "Не удалось найти пост с меню на доске Cafeteria Menus (_0008)."}

    if not force_refresh:
        with SessionLocal() as db:
            existing = db.query(models.DgistCafeteriaCache).filter_by(post_id=str(pid)).first()
            if existing and existing.week_json:
                try:
                    cached_week = json.loads(existing.week_json)
                    if _week_has_any_dishes(cached_week):
                        return {
                            "ok": True,
                            "post_id": existing.post_id,
                            "post_url": existing.post_url or post_url,
                            "title": existing.title or title,
                            "week": cached_week,
                            "hours_line": hours_line,
                        }
                except Exception:
                    pass

    post_resp = session.get(post_url, timeout=25)
    att_files = _download_portal_attachments(session, post_resp.text)
    week_data = {"week_label": "", "days": []}
    if att_files:
        _store_menu_files(str(pid), att_files)
        week_data = _parse_menu_from_attachments(att_files, title)

    if not _week_has_any_dishes(week_data):
        images = _extract_menu_images_from_html(post_resp.text)
        if images:
            week_data = _vision_parse_menu_images(images, title)

    if not _week_has_any_dishes(week_data):
        return {"ok": False, "error": f"Не удалось извлечь блюда из вложений поста «{title}»."}

    with SessionLocal() as db:
        row = db.query(models.DgistCafeteriaCache).filter_by(post_id=str(pid)).first()
        if not row:
            row = models.DgistCafeteriaCache(post_id=str(pid))
            db.add(row)
        row.post_url = post_url
        row.title = title
        row.week_json = json.dumps(week_data, ensure_ascii=False)
        row.updated_at = datetime.datetime.utcnow()
        db.commit()

    return {
        "ok": True,
        "post_id": str(pid),
        "post_url": post_url,
        "title": title,
        "week": week_data,
        "hours_line": hours_line,
    }


def fetch_menu_files_only_sync(uid: int, post_id: str) -> list[tuple[str, bytes]]:
    if post_id in _menu_files_cache:
        return _menu_files_cache[post_id]
    cookie, owner_uid = _get_portal_cookie_and_uid(uid)
    if not cookie and owner_uid:
        cookie = _refresh_portal_cookie_sync(owner_uid)
    if not cookie:
        return []
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0", "Cookie": cookie})
    url = (
        f"https://stuecm.dgist.ac.kr/s/potal_board/_0008/viewBbs.do"
        f"?NOTIWR_NO={post_id}&BOARD_ID={CAFETERIA_BOARD_ID}&SITE_KEY=ST0022&MENU_KEY=0008"
    )
    try:
        r = session.get(url, timeout=25)
        files = _download_portal_attachments(session, r.text)
        if files:
            _store_menu_files(str(post_id), files)
            return files
        imgs = _extract_menu_images_from_html(r.text)
        return [(f"menu_{i}.png", b) for i, b in enumerate(imgs, 1)]
    except Exception:
        return []


def get_today_cafeteria_oneline_cached() -> str:
    """Быстрая выжимка на сегодня из кэша БД (для утреннего брифинга, без сети)."""
    cached = _load_latest_cafeteria_db_cache()
    if not cached:
        return ""
    today_iso = datetime.datetime.now(KST).strftime("%Y-%m-%d")
    for d in (cached.get("week") or {}).get("days") or []:
        if (d.get("date_iso") or "").strip() == today_iso:
            parts = []
            if d.get("student_e7_lunch"):
                parts.append(f"E7: {d['student_e7_lunch'][:90]}")
            if d.get("research_r1_lunch"):
                parts.append(f"R1: {d['research_r1_lunch'][:80]}")
            return " | ".join(parts)
    return ""


def _food_buttons(day_mode: str, post_id: str) -> list:
    row1 = [
        Button.inline(f"{'• ' if day_mode == 'today' else ''}📅 Сегодня", b"campus:food:today"),
        Button.inline(f"{'• ' if day_mode == 'tomorrow' else ''}➡️ Завтра", b"campus:food:tomorrow"),
        Button.inline(f"{'• ' if day_mode == 'week' else ''}📆 Неделя", b"campus:food:week"),
    ]
    if row2 := ([Button.inline("📎 Файлы меню", f"campus:food:orig:{post_id}".encode("utf-8"))] if post_id else []):
        row2.append(Button.inline("🔄 Обновить", b"campus:food:refresh"))
    else:
        row2 = [Button.inline("🔄 Обновить", b"campus:food:refresh")]
    return [row1, row2]


def format_food_message(res: dict, day_mode: str = "today") -> tuple[str, list]:
    if not res.get("ok"):
        return f"❌ {html.escape(res.get('error') or 'Ошибка загрузки меню')}", [[Button.inline("🔄 Повторить", b"campus:food:refresh")]]

    now_kst = datetime.datetime.now(KST)
    days = (res.get("week") or {}).get("days") or []
    post_id = str(res.get("post_id") or "")
    post_url = res.get("post_url") or ""
    hours_line = res.get("hours_line") or _DEFAULT_HOURS_LINE
    link_html = f' · <a href="{html.escape(post_url, quote=True)}">Пост ↗</a>' if post_url else ""

    if day_mode == "week":
        lines = [f"🍽 <b>Столовая DGIST ({html.escape(res.get('title') or 'Неделя')})</b>{link_html}\n"]
        if not days:
            lines.append("Меню на эту неделю пока не распознано.")
        for d in days[:5]:
            wd = html.escape(d.get("weekday_ru") or d.get("date_iso") or "")
            dt_s = html.escape(d.get("date_iso") or "")
            e7_l = html.escape((d.get("student_e7_lunch") or "—")[:130])
            e7_d = html.escape((d.get("student_e7_dinner") or "—")[:120])
            r1_l = html.escape((d.get("research_r1_lunch") or "")[:110])
            blk = f"<b>{wd} ({dt_s})</b>\n• E7 обед: {e7_l}\n• E7 ужин: {e7_d}"
            if r1_l:
                blk += f"\n• R1 обед: {r1_l}"
            lines.append(blk)
        lines.append(f"\n<i>{html.escape(hours_line)}</i>")
        return "\n\n".join(lines)[:3950], _food_buttons("week", post_id)

    target_dt = now_kst if day_mode == "today" else (now_kst + datetime.timedelta(days=1))
    target_iso = target_dt.strftime("%Y-%m-%d")
    wd_ru = _WEEKDAYS_RU[target_dt.weekday()]
    match = next((d for d in days if (d.get("date_iso") or "").strip() == target_iso), None)

    label = "Сегодня" if day_mode == "today" else "Завтра"
    lines = [f"🍽 <b>Столовая DGIST — {label} ({wd_ru}, {target_dt.strftime('%d.%m')})</b>{link_html}\n"]

    if not match:
        if target_dt.weekday() >= 5:
            lines.append("😴 По выходным и праздникам столовые E7 / R1 / E1 закрыты.")
        else:
            lines.append("📭 На эту дату меню не найдено (возможно, вышло новое недельное меню).")
        lines.append(f"\n<i>{html.escape(hours_line)}</i>")
        return "\n".join(lines), _food_buttons(day_mode, post_id)

    if match.get("dorm_breakfast"):
        lines.append(f"🌅 <b>Завтрак (Общага):</b> {html.escape(match['dorm_breakfast'])}")
    if match.get("student_e7_lunch"):
        lines.append(f"🍱 <b>E7 Студенческая (обед):</b> {html.escape(match['student_e7_lunch'])}")
    if match.get("student_e7_dinner"):
        lines.append(f"🍲 <b>E7 Студенческая (ужин):</b> {html.escape(match['student_e7_dinner'])}")
    if match.get("research_r1_lunch") or match.get("research_r1_dinner"):
        r1_parts = []
        if match.get("research_r1_lunch"):
            r1_parts.append(f"обед: {match['research_r1_lunch']}")
        if match.get("research_r1_dinner"):
            r1_parts.append(f"ужин: {match['research_r1_dinner']}")
        lines.append(f"🔬 <b>R1 НИИ:</b> {html.escape(' | '.join(r1_parts))}")
    if match.get("faculty_e1_lunch"):
        lines.append(f"👔 <b>E1 (обед):</b> {html.escape(match['faculty_e1_lunch'])}")
    if not any(
        (match.get(k) or "").strip()
        for k in ("dorm_breakfast", "student_e7_lunch", "student_e7_dinner", "research_r1_lunch", "research_r1_dinner", "faculty_e1_lunch")
    ):
        lines.append("📭 На эту дату меню не заполнено в таблице портала.")

    lines.append(f"\n<i>{html.escape(hours_line)}</i>")
    return "\n".join(lines)[:3950], _food_buttons(day_mode, post_id)


def _translate_bus_route_label(raw_group: str, raw_kind: str, route_text: str) -> tuple[str, str]:
    """Возвращает `(короткая_метка_для_кнопки, читаемое_описание_маршрута)`."""
    rk = (raw_kind or "").strip()
    rt = (route_text or "").strip()
    if raw_group == "campus":
        if "퇴근" in rk or rk.startswith("R7"):
            return "Кампус→Ворота", "Кампус: R7 → E1 → Общаги → Ворота"
        return "Ворота→R7", "Кампус: Ворота → H204 → E16 → E8 → E1 → R7"
    if raw_group == "techno":
        if rk.startswith("A") or "우미린" in rt:
            return "Техно A", "DGIST ↔ Юга-ып ↔ Умирин ↔ Дайсо ↔ Техно"
        return "Техно B", "DGIST ↔ Сокпинго ↔ Хёнпун ↔ Дайсо ↔ Юга"
    if raw_group == "weekend":
        if "동대구" in rt or "동대구역" in rk:
            if rt.startswith("동대구"):
                return "Тондэгу→DGIST", "Тондэгу → Панвольдан → Ёнсан → Чинчхон → DGIST"
            return "DGIST→Тондэгу", "DGIST → Хёнпун → Чинчхон → Ёнсан → Панвольдан → Тондэгу"
        if "출근" in rk or rt.startswith("진천"):
            return "Чинчхон→DGIST", "Чинчхон → Ючхон → DGIST"
        if rk.startswith("A") or "우미린" in rt:
            return "Вых. Техно A", "DGIST ↔ Юга-ып ↔ Дайсо ↔ Техно"
        return "Вых. Техно B", "DGIST ↔ Хёнпун ↔ Дайсо ↔ Техно"
    if raw_group == "commute_in":
        return f"Утро {rk}", _summarize_stops_ru(rt)
    if raw_group == "commute_out":
        return f"Вечер {rk}", _summarize_stops_ru(rt)
    return rk[:14] or "Автобус", rt[:80]


def _summarize_stops_ru(route_text: str) -> str:
    rep = {
        "상인역": "Сангин", "진천역": "Чинчхон", "유천교": "Ючхонгё",
        "아양교역": "Аянгё", "만촌역": "Манчхон", "고산역": "Косан", "신매역": "Синмэ", "용지역": "Ёнджи",
        "동대구역": "Тондэгу", "동대구역건너": "Тондэгу", "범어역": "Помо", "반월당역": "Панвольдан",
        "반월당": "Панвольдан", "청라언덕역": "Чхонна", "두류역": "Турю", "용산역": "Ёнсан",
        "용산역 야간": "Ёнсан (ноч.)", "서대구역": "Содэгу", "김천구미역": "Кимчхон-Куми",
        "현풍터미널건너": "Хёнпун терм.",
    }
    s = re.sub(r"\s*→\s*", " → ", route_text)
    s = re.sub(r"\*?KTX.*$", "", s, flags=re.S).strip()
    for ko, ru in rep.items():
        s = s.replace(ko, ru)
    return s[:130]


def _parse_hhmm(raw: str) -> str:
    m = re.search(r"(\d{1,2}):(\d{2})", raw or "")
    if not m:
        return ""
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return f"{hh:02d}:{mm:02d}"
    return ""


def fetch_dgist_bus_schedule_sync(force: bool = False) -> dict:
    now_ts = time.time()
    if not force and _bus_cache["trips"] and (now_ts - _bus_cache["ts"] < 12 * 3600):
        return {"ok": True, "trips": _bus_cache["trips"]}

    trips: list[dict] = []
    hdrs = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

    try:
        r_shut = requests.get(BUS_SHUTTLE_URL, timeout=15, headers=hdrs)
        soup_s = BeautifulSoup(r_shut.text, "html.parser")
        txt_s = soup_s.select_one("#txt") or soup_s
        for idx_tbl, tbl in enumerate(txt_s.find_all("table")):
            cap = (tbl.find("caption").get_text(" ", strip=True) if tbl.find("caption") else "")
            if "원내" in cap or idx_tbl == 0:
                grp, day_kind = "campus", "weekday"
            elif "주말" in cap or "공휴일" in cap or idx_tbl == 2:
                grp, day_kind = "weekend", "weekend"
            else:
                grp, day_kind = "techno", "weekday"

            for tr in tbl.find_all("tr")[1:]:
                cols = [td.get_text(" ", strip=True) for td in tr.find_all(["th", "td"])]
                if len(cols) < 4:
                    continue
                row_full = " ".join(cols)
                kind_col, time_col, route_col = cols[1], cols[2], cols[3]
                hhmm = _parse_hhmm(time_col) or _parse_hhmm(route_col)
                if not hhmm:
                    continue
                short_lbl, desc = _translate_bus_route_label(grp, kind_col, route_col)
                trips.append({
                    "group": grp,
                    "day_kind": day_kind,
                    "time": hhmm,
                    "short": short_lbl,
                    "desc": desc,
                    "friday_skip": "금요일 미운행" in row_full,
                    "friday_only": "매주 금요일 운행" in row_full,
                    "monday_only": "월요일만" in row_full,
                })

        # Дополнительный рейс 20:00 동대구역→DGIST из блока 광역 순환셔틀
        all_txt = txt_s.get_text("\n", strip=True)
        for line in all_txt.splitlines():
            if "동대구역[20:00]" in line:
                if not any(t["group"] == "weekend" and t["time"] == "20:00" for t in trips):
                    short_lbl, desc = _translate_bus_route_label("weekend", "동대구역", line)
                    trips.append({
                        "group": "weekend",
                        "day_kind": "weekend",
                        "time": "20:00",
                        "short": short_lbl,
                        "desc": desc,
                        "friday_skip": False,
                        "friday_only": False,
                        "monday_only": False,
                    })
    except Exception as ex:
        print(f"[BUS] shuttle fetch error: {ex}")

    try:
        r_com = requests.get(BUS_COMMUTE_URL, timeout=15, headers=hdrs)
        soup_c = BeautifulSoup(r_com.text, "html.parser")
        txt_c = soup_c.select_one("#txt") or soup_c
        for idx_tbl, tbl in enumerate(txt_c.find_all("table")):
            cap = (tbl.find("caption").get_text(" ", strip=True) if tbl.find("caption") else "")
            grp = "commute_out" if ("퇴근" in cap or idx_tbl == 1) else "commute_in"
            for tr in tbl.find_all("tr")[1:]:
                cols = [td.get_text(" ", strip=True) for td in tr.find_all(["th", "td"])]
                if len(cols) < 3:
                    continue
                row_full = " ".join(cols)
                name_col, route_col = cols[1], cols[2]
                hhmm = _parse_hhmm(route_col)
                if not hhmm:
                    continue
                short_lbl, desc = _translate_bus_route_label(grp, name_col, route_col)
                trips.append({
                    "group": grp,
                    "day_kind": "weekday",
                    "time": hhmm,
                    "short": short_lbl,
                    "desc": desc,
                    "friday_skip": "금요일 미운행" in row_full,
                    "friday_only": ("금요일 운행" in row_full or "금요일만" in row_full),
                    "monday_only": "월요일만" in row_full,
                })
    except Exception as ex:
        print(f"[BUS] commute fetch error: {ex}")

    if not trips:
        return {"ok": False, "error": "Не удалось загрузить расписание с dgist.ac.kr."}

    _bus_cache["trips"] = trips
    _bus_cache["ts"] = now_ts
    return {"ok": True, "trips": trips}


def _mins(hhmm: str) -> int:
    h, m = hhmm.split(":", 1)
    return int(h) * 60 + int(m)


def _trips_for_today(trips: list[dict], now_kst: datetime.datetime) -> list[dict]:
    is_weekend = now_kst.weekday() >= 5
    is_friday = now_kst.weekday() == 4
    is_monday = now_kst.weekday() == 0
    out = []
    for t in trips:
        if is_weekend and t["day_kind"] != "weekend":
            continue
        if not is_weekend and t["day_kind"] != "weekday":
            continue
        if is_friday and t["friday_skip"]:
            continue
        if t["friday_only"] and not is_friday:
            continue
        if t["monday_only"] and not is_monday:
            continue
        out.append(t)
    return sorted(out, key=lambda x: x["time"])


def _bus_buttons(tab: str, rem_candidates: list[dict]) -> list:
    rows = [
        [
            Button.inline(f"{'• ' if tab == 'next' else ''}🚌 Ближайшие", b"campus:bus:next"),
            Button.inline(f"{'• ' if tab == 'techno' else ''}🏙 Техно A/B", b"campus:bus:techno"),
        ],
        [
            Button.inline(f"{'• ' if tab == 'campus' else ''}🏫 Кампус", b"campus:bus:campus"),
            Button.inline(f"{'• ' if tab == 'daegu' else ''}🚆 В Тэгу", b"campus:bus:daegu"),
        ],
    ]
    rem_row = []
    for c in rem_candidates[:2]:
        safe_lbl = re.sub(r"[^A-Za-zА-Яа-я0-9 ./-]", "", c["short"])[:14]
        data = f"campus:busrem:{c['time']}:{safe_lbl}".encode("utf-8")[:64]
        rem_row.append(Button.inline(f"⏰ За 10м: {c['time']} {safe_lbl}", data))
    if rem_row:
        rows.append(rem_row)
    return rows


def format_bus_message(res: dict, tab: str = "next", route_filter: str = "") -> tuple[str, list]:
    if not res.get("ok"):
        return f"❌ {html.escape(res.get('error') or 'Ошибка расписания')}", [[Button.inline("🔄 Обновить", b"campus:bus:refresh")]]

    rf = (route_filter or "").lower()
    if tab == "next" and rf:
        if any(k in rf for k in ("тэгу", "даегу", "тегу", "daegu", "тон", "сангин", "чинчхон")):
            tab = "daegu"
        elif any(k in rf for k in ("техно", "хёнпун", "techno")):
            tab = "techno"
        elif any(k in rf for k in ("кампус", "внутр", "campus")):
            tab = "campus"

    now_kst = datetime.datetime.now(KST)
    now_m = now_kst.hour * 60 + now_kst.minute
    wd_ru = _WEEKDAYS_RU[now_kst.weekday()]
    today_trips = _trips_for_today(res["trips"], now_kst)

    rem_candidates: list[dict] = []

    if tab == "techno":
        grp_trips = [t for t in today_trips if t["group"] == "techno" or (t["group"] == "weekend" and "Техно" in t["short"])]
        header = f"🏙 <b>Шаттл Технополис / Хёнпун ({wd_ru})</b>"
    elif tab == "campus":
        grp_trips = [t for t in res["trips"] if t["group"] == "campus"]
        header = "🏫 <b>Внутренний шаттл по кампусу (будни)</b>"
    elif tab == "daegu":
        grp_trips = [
            t for t in today_trips
            if t["group"] in ("commute_in", "commute_out") or (t["group"] == "weekend" and "Тондэгу" in t["short"] or "Чинчхон" in t["short"])
        ]
        header = f"🚆 <b>Автобусы DGIST ↔ Тэгу ({wd_ru})</b>"
    else:
        upcoming = [t for t in today_trips if _mins(t["time"]) >= now_m]
        header = f"🚌 <b>Ближайшие шаттлы DGIST ({wd_ru}, {now_kst.strftime('%H:%M')} KST)</b>"
        lines = [header, ""]
        if not upcoming:
            lines.append("😴 На сегодня рейсов больше не осталось.")
        else:
            for t in upcoming[:7]:
                diff = _mins(t["time"]) - now_m
                cd = "сейчас" if diff == 0 else (f"через {diff} мин" if diff < 60 else f"через {diff // 60}ч {diff % 60:02d}м")
                lines.append(f"• <b>{t['time']}</b> ({cd}) · <b>{html.escape(t['short'])}</b>\n  <i>{html.escape(t['desc'])}</i>")
                if diff > 10 and len(rem_candidates) < 2:
                    rem_candidates.append(t)
        lines.append(f'\n<a href="{BUS_SHUTTLE_URL}">Официальное расписание ↗</a>')
        return "\n".join(lines)[:3950], _bus_buttons("next", rem_candidates)

    lines = [header, ""]
    if not grp_trips:
        lines.append("Сегодня рейсов этого направления нет.")
    else:
        for t in grp_trips:
            diff = _mins(t["time"]) - now_m
            mark = "👉 " if (tab != "campus" or now_kst.weekday() < 5) and 0 <= diff <= 60 else "• "
            cd = f" <i>(через {diff} мин)</i>" if diff > 0 and diff <= 120 else ""
            lines.append(f"{mark}<b>{t['time']}</b> · <b>{html.escape(t['short'])}</b>{cd}\n  <i>{html.escape(t['desc'])}</i>")
            if diff > 10 and len(rem_candidates) < 2:
                rem_candidates.append(t)
    lines.append(f'\n<a href="{BUS_SHUTTLE_URL}">Официальное расписание ↗</a>')
    return "\n".join(lines)[:3950], _bus_buttons(tab, rem_candidates)


async def run_food_command(event, day_mode: str = "today", force_refresh: bool = False):
    st = await event.reply("🍽 Загружаю меню столовой DGIST...")
    res = await asyncio.to_thread(fetch_cafeteria_menu_sync, event.sender_id, force_refresh)
    text, btns = format_food_message(res, day_mode=day_mode)
    await st.edit(text, parse_mode="html", buttons=btns, link_preview=False)


async def run_bus_command(event, tab: str = "next", route_filter: str = "", force_refresh: bool = False):
    st = await event.reply("🚌 Загружаю расписание шаттлов DGIST...")
    res = await asyncio.to_thread(fetch_dgist_bus_schedule_sync, force_refresh)
    text, btns = format_bus_message(res, tab=tab, route_filter=route_filter)
    await st.edit(text, parse_mode="html", buttons=btns, link_preview=False)


def register_campus_handlers(client, user_states: dict):
    @client.on(events.NewMessage(pattern=r"(?i)^/(food|menu)(@\w+)?(?:\s+([\s\S]*))?$"))
    async def food_cmd(e):
        arg = (e.pattern_match.group(3) or "").strip().lower()
        mode = "week" if ("недел" in arg or "week" in arg) else ("tomorrow" if ("завтра" in arg or "tomorrow" in arg) else "today")
        await run_food_command(e, day_mode=mode, force_refresh=("обнов" in arg or "refresh" in arg))

    @client.on(events.NewMessage(pattern=r"(?i)^/(bus|shuttle)(@\w+)?(?:\s+([\s\S]*))?$"))
    async def bus_cmd(e):
        arg = (e.pattern_match.group(3) or "").strip()
        await run_bus_command(e, tab="next", route_filter=arg, force_refresh=("refresh" in arg.lower()))

    @client.on(events.CallbackQuery(pattern=rb"^campus:"))
    async def on_campus_callback(event):
        data = event.data.decode("utf-8", errors="ignore")
        parts = data.split(":")
        kind = parts[1] if len(parts) > 1 else ""
        uid = event.sender_id

        if kind == "food":
            sub = parts[2] if len(parts) > 2 else "today"
            if sub == "orig" and len(parts) > 3:
                pid = parts[3]
                await event.answer("Загружаю файлы меню...")
                files = await asyncio.to_thread(fetch_menu_files_only_sync, uid, pid)
                if not files:
                    await event.respond("❌ Не удалось загрузить вложения меню.")
                    return
                for fname, raw in files[:3]:
                    buf = io.BytesIO(raw)
                    buf.name = fname
                    await client.send_file(event.chat_id, buf, caption=f"📋 {fname}")
                return
            force = (sub == "refresh")
            mode = "today" if force else sub
            await event.answer("Обновляю меню..." if force else "")
            if force:
                await event.edit("🔄 Распознаю актуальное меню с портала DGIST...", buttons=None)
            res = await asyncio.to_thread(fetch_cafeteria_menu_sync, uid, force)
            text, btns = format_food_message(res, day_mode=mode)
            try:
                await event.edit(text, parse_mode="html", buttons=btns, link_preview=False)
            except Exception:
                pass
            return

        if kind == "bus":
            sub = parts[2] if len(parts) > 2 else "next"
            force = (sub == "refresh")
            tab = "next" if force else sub
            await event.answer("Обновляю расписание..." if force else "")
            res = await asyncio.to_thread(fetch_dgist_bus_schedule_sync, force)
            text, btns = format_bus_message(res, tab=tab)
            try:
                await event.edit(text, parse_mode="html", buttons=btns, link_preview=False)
            except Exception:
                pass
            return

        if kind == "busrem" and len(parts) >= 4:
            hhmm = f"{parts[2]}:{parts[3]}" if (len(parts) >= 5 and parts[3].isdigit()) else parts[2]
            lbl = parts[-1] if len(parts) >= 4 else "Шаттл"
            today_kst = datetime.datetime.now(KST).strftime("%Y-%m-%d")
            start_iso = f"{today_kst}T{hhmm}:00"
            await asyncio.to_thread(
                schedule_telegram_reminder,
                telegram_user_id=uid,
                title=f"Шаттл DGIST ({lbl}) в {hhmm}",
                start_iso=start_iso,
                is_important=False,
                minutes_before=10,
                tz_name="Asia/Seoul",
            )
            await event.answer(f"⏰ Напомню за 10 мин до {hhmm}!", alert=True)
            return
