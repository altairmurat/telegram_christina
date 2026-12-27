"""
family_doc_studio.py
--------------------
Персональная Студия документов для мамы / семьи (добавляемых владельцем по @username):
- Поддержка казахского (Ә, Ғ, Қ, Ң, Ө, Ұ, Ү, Һ, І), русского и английского языков без битых символов.
- Приём фото-референсов (1–10 фото) + текст или голосовое сообщение.
- Детерминированный движок 2D-сетки кроссвордов (без наложений букв, с нумерацией и листом ответов).
- Красивые многостраничные A4 PDF через Playwright Chromium (HTML5 + CSS3 + SVG + DejaVu Sans).
- Редактируемые Word-документы (.docx) через python-docx с таблицами, рамками, шрифтами и разрывами страниц.
- Итеративные точечные правки поверх уже созданного файла (v1 -> v2 -> v3), смена формата PDF <-> Word и откат (Undo).
"""

from __future__ import annotations

import datetime
import html
import io
import json
import logging
import os
import re
import secrets
from typing import Any, Literal

from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from sqlalchemy import or_

from database import SessionLocal, engine
from env import GEMINI_API_KEY, OWNER_ID
import models

logger = logging.getLogger(__name__)
_genai_client = (
    genai.Client(
        api_key=GEMINI_API_KEY,
        http_options=types.HttpOptions(
            timeout=30_000,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    if GEMINI_API_KEY
    else None
)
_tables_ready = False

MODEL_FALLBACKS = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
)

THEME_PALETTES: dict[str, dict[str, str]] = {
    "sky": {"primary": "#0284C7", "soft": "#E0F2FE", "accent": "#0369A1", "border": "#7DD3FC", "empty": "#E2E8F0"},
    "mint": {"primary": "#059669", "soft": "#D1FAE5", "accent": "#047857", "border": "#6EE7B7", "empty": "#E2E8F0"},
    "sunny": {"primary": "#D97706", "soft": "#FEF3C7", "accent": "#B45309", "border": "#FCD34D", "empty": "#E5E7EB"},
    "lavender": {"primary": "#7C3AED", "soft": "#EDE9FE", "accent": "#6D28D9", "border": "#C4B5FD", "empty": "#E5E7EB"},
    "coral": {"primary": "#E11D48", "soft": "#FFE4E6", "accent": "#BE123C", "border": "#FDA4AF", "empty": "#E5E7EB"},
}


def _ensure_tables() -> None:
    global _tables_ready
    if not _tables_ready:
        try:
            models.Base.metadata.create_all(bind=engine)
            _tables_ready = True
        except Exception:
            pass


def _models_to_try() -> list[str]:
    out: list[str] = []
    for m in ((os.getenv("DOC_STUDIO_MODEL") or "").strip(), (os.getenv("GEMINI_MODEL") or "").strip(), *MODEL_FALLBACKS):
        if m and m not in out:
            out.append(m)
    return out


def _gemini_generate_sync(contents: Any, system_instruction: str, schema_cls: type[BaseModel] | None = None, temperature: float = 0.25) -> Any:
    if not _genai_client:
        raise RuntimeError("GEMINI_API_KEY не настроен.")
    last_err: Exception | None = None
    for m in _models_to_try():
        try:
            cfg_kw: dict[str, Any] = {
                "system_instruction": system_instruction,
                "temperature": temperature,
            }
            if schema_cls is not None:
                cfg_kw["response_mime_type"] = "application/json"
                cfg_kw["response_schema"] = schema_cls
            resp = _genai_client.models.generate_content(
                model=m,
                contents=contents,
                config=types.GenerateContentConfig(**cfg_kw),
            )
            txt = (resp.text or "").strip()
            if schema_cls is not None:
                return schema_cls.model_validate_json(txt or "{}")
            return txt
        except Exception as exc:
            last_err = exc
            logger.warning("[DocStudio] model %s failed (%s), trying next...", m, exc)
    raise RuntimeError(f"Не удалось сгенерировать документ через Gemini: {last_err}")


# ============================================================================
# 1. Управление доступом по @username (для владельца бота)
# ============================================================================

def normalize_tg_username(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.strip()
    s = re.sub(r"^https?://t\.me/", "", s, flags=re.IGNORECASE)
    return s.lstrip("@").strip().lower()


def is_owner_id(user_id: int | None) -> bool:
    return bool(user_id and OWNER_ID and int(user_id) == int(OWNER_ID))


def is_family_doc_user(user_id: int | None, username: str | None = None) -> bool:
    if is_owner_id(user_id):
        return True
    try:
        _ensure_tables()
        uname = normalize_tg_username(username)
        with SessionLocal() as db:
            filters = []
            if user_id:
                filters.append(models.FamilyDocUser.telegram_user_id == int(user_id))
            if uname:
                filters.append(models.FamilyDocUser.username == uname)
            if not filters:
                return False
            row = db.query(models.FamilyDocUser).filter(or_(*filters)).first()
            if row:
                changed = False
                if user_id and not row.telegram_user_id:
                    row.telegram_user_id = int(user_id)
                    changed = True
                if uname and row.username != uname:
                    row.username = uname
                    changed = True
                if changed:
                    db.commit()
                return True
    except Exception as exc:
        logger.warning("[DocStudio] is_family_doc_user DB check failed: %s", exc)
    return False


def add_family_doc_users(raw_text: str) -> list[str]:
    _ensure_tables()
    tokens = [t for t in re.split(r"[\s,;]+", raw_text or "") if t.strip()]
    added: list[str] = []
    with SessionLocal() as db:
        for tok in tokens:
            if tok.isdigit():
                tid = int(tok)
                exists = db.query(models.FamilyDocUser).filter_by(telegram_user_id=tid).first()
                if not exists:
                    db.add(models.FamilyDocUser(telegram_user_id=tid))
                    added.append(f"ID:{tid}")
                continue
            uname = normalize_tg_username(tok)
            if not uname:
                continue
            exists = db.query(models.FamilyDocUser).filter_by(username=uname).first()
            if not exists:
                db.add(models.FamilyDocUser(username=uname))
                added.append(f"@{uname}")
        if added:
            db.commit()
    return added


def remove_family_doc_users(raw_text: str) -> tuple[list[str], list[str]]:
    _ensure_tables()
    tokens = [t for t in re.split(r"[\s,;]+", raw_text or "") if t.strip()]
    removed: list[str] = []
    not_found: list[str] = []
    with SessionLocal() as db:
        for tok in tokens:
            if tok.isdigit():
                row = db.query(models.FamilyDocUser).filter_by(telegram_user_id=int(tok)).first()
                if row:
                    db.delete(row)
                    removed.append(f"ID:{tok}")
                else:
                    not_found.append(f"ID:{tok}")
                continue
            uname = normalize_tg_username(tok)
            if not uname:
                continue
            row = db.query(models.FamilyDocUser).filter_by(username=uname).first()
            if row:
                db.delete(row)
                removed.append(f"@{uname}")
            else:
                not_found.append(f"@{uname}")
        if removed:
            db.commit()
    return removed, not_found


def list_family_doc_users() -> list[str]:
    _ensure_tables()
    out = ["👑 Владелец (всегда доступен)"]
    with SessionLocal() as db:
        rows = db.query(models.FamilyDocUser).order_by(models.FamilyDocUser.added_at.asc()).all()
        for r in rows:
            tag = f"@{r.username}" if r.username else f"ID:{r.telegram_user_id}"
            bound = f" (ID: {r.telegram_user_id})" if r.username and r.telegram_user_id else ""
            out.append(f"• {tag}{bound}")
    return out


# ============================================================================
# 2. DB-хелперы для документов и истории правок
# ============================================================================

def _doc_row_to_dict(row) -> dict[str, Any]:
    def _j(raw, default):
        if not raw:
            return default
        try:
            return json.loads(raw)
        except Exception:
            return default

    return {
        "doc_id": row.doc_id,
        "telegram_user_id": row.telegram_user_id,
        "chat_id": row.chat_id,
        "version": int(row.version or 1),
        "title": row.title or "Документ",
        "filename_base": row.filename_base or "document",
        "language": row.language or "kk",
        "doc_kind": row.doc_kind or "general",
        "current_format": row.current_format or "pdf",
        "page_count": int(row.page_count or 1),
        "source_html": row.source_html or "",
        "structured": _j(row.structured_json, None),
        "prev_snapshot": _j(row.prev_snapshot_json, None),
        "edit_history": _j(row.edit_history_json, []),
        "last_message_id": row.last_message_id,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def save_family_document_sync(
    *,
    uid: int,
    chat_id: int | None,
    title: str,
    filename_base: str,
    language: str,
    doc_kind: str,
    current_format: str,
    page_count: int,
    source_html: str = "",
    structured: dict | None = None,
    initial_prompt: str = "",
) -> dict[str, Any]:
    _ensure_tables()
    doc_id = secrets.token_hex(4)
    now = datetime.datetime.utcnow()
    with SessionLocal() as db:
        row = models.FamilyDocument(
            doc_id=doc_id,
            telegram_user_id=int(uid),
            chat_id=int(chat_id) if chat_id is not None else None,
            version=1,
            title=(title or "Документ")[:180],
            filename_base=_safe_filename_base(filename_base or title or "document"),
            language=language or "kk",
            doc_kind=doc_kind or "general",
            current_format=current_format or "pdf",
            page_count=max(1, int(page_count or 1)),
            source_html=source_html or "",
            structured_json=json.dumps(structured, ensure_ascii=False) if structured is not None else None,
            prev_snapshot_json=None,
            edit_history_json=json.dumps([{"v": 1, "note": (initial_prompt or "")[:300]}], ensure_ascii=False),
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return _doc_row_to_dict(row)


def update_family_document_sync(doc_id: str, **fields: Any) -> dict[str, Any] | None:
    _ensure_tables()
    with SessionLocal() as db:
        row = db.query(models.FamilyDocument).filter_by(doc_id=doc_id).first()
        if not row:
            return None
        for k, v in fields.items():
            if k == "structured":
                row.structured_json = json.dumps(v, ensure_ascii=False) if v is not None else None
            elif k == "prev_snapshot":
                row.prev_snapshot_json = json.dumps(v, ensure_ascii=False) if v is not None else None
            elif k == "edit_history":
                row.edit_history_json = json.dumps(v or [], ensure_ascii=False)
            elif hasattr(row, k):
                setattr(row, k, v)
        row.updated_at = datetime.datetime.utcnow()
        db.commit()
        db.refresh(row)
        return _doc_row_to_dict(row)


def get_family_document_sync(doc_id: str) -> dict[str, Any] | None:
    try:
        _ensure_tables()
        with SessionLocal() as db:
            row = db.query(models.FamilyDocument).filter_by(doc_id=doc_id).first()
            return _doc_row_to_dict(row) if row else None
    except Exception as exc:
        logger.warning("[DocStudio] get_family_document_sync failed: %s", exc)
        return None


def get_latest_family_document_sync(uid: int) -> dict[str, Any] | None:
    try:
        _ensure_tables()
        with SessionLocal() as db:
            row = (
                db.query(models.FamilyDocument)
                .filter_by(telegram_user_id=int(uid))
                .order_by(models.FamilyDocument.updated_at.desc())
                .first()
            )
            return _doc_row_to_dict(row) if row else None
    except Exception as exc:
        logger.warning("[DocStudio] get_latest_family_document_sync failed: %s", exc)
        return None


def find_family_document_by_msg_sync(uid: int, msg_id: int) -> dict[str, Any] | None:
    try:
        _ensure_tables()
        with SessionLocal() as db:
            row = (
                db.query(models.FamilyDocument)
                .filter_by(telegram_user_id=int(uid), last_message_id=int(msg_id))
                .first()
            )
            return _doc_row_to_dict(row) if row else None
    except Exception as exc:
        logger.warning("[DocStudio] find_family_document_by_msg_sync failed: %s", exc)
        return None


def list_user_documents_sync(uid: int, limit: int = 6) -> list[dict[str, Any]]:
    try:
        _ensure_tables()
        with SessionLocal() as db:
            rows = (
                db.query(models.FamilyDocument)
                .filter_by(telegram_user_id=int(uid))
                .order_by(models.FamilyDocument.updated_at.desc())
                .limit(limit)
                .all()
            )
            return [_doc_row_to_dict(r) for r in rows]
    except Exception as exc:
        logger.warning("[DocStudio] list_user_documents_sync failed: %s", exc)
        return []


# ============================================================================
# 3. Определение языка, типа документа, формата и количества страниц
# ============================================================================

_KK_CHARS = set("әғқңөұүһіӘҒҚҢӨҰҮҺІ")
_KK_WORDS = (
    "қазақ", "казах", "балалар", "оқыту", "жасағым", "жасап", "берші", "керек",
    "бет", "сөзжұмбақ", "тапсырма", "сабақ", "мектеп", "сынып", "жауап", "өзгерт",
    "қосып", "алып таста", "үлкен", "кіші", "әдемі", "қызықты",
)


def detect_language(text: str, default: str = "ru") -> str:
    s = (text or "").strip()
    if not s:
        return default
    if any(ch in _KK_CHARS for ch in s):
        return "kk"
    low = s.lower()
    if any(w in low for w in _KK_WORDS):
        return "kk"
    if re.search(r"[а-яёА-ЯЁ]", s):
        return "ru"
    return "en"


def detect_requested_format(text: str, fallback: str = "pdf") -> str:
    low = (text or "").lower()
    if re.search(r"\b(?:docx|ms\s*word|word|ворд\w*|докс\w*)\b", low):
        return "docx"
    if re.search(r"\b(?:pdf|пдф\w*|латех\w*|latex)\b", low):
        return "pdf"
    return fallback


def detect_requested_pages(text: str) -> int:
    m = re.search(r"\b(\d{1,2})\s*(?:бет|беттік|страниц|стр\.?|pages?|page)\b", text or "", re.I)
    if m:
        return max(1, min(12, int(m.group(1))))
    return 0


def is_crossword_request(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in ("кроссворд", "сөзжұмбақ", "созжумбак", "crossword"))


def _safe_filename_base(raw: str) -> str:
    s = re.sub(r"[^\w\-]+", "_", (raw or "document").strip(), flags=re.UNICODE).strip("_")
    return (s[:48] or "document")


# ============================================================================
# 4. Детерминированный 2D-генератор сетки кроссвордов (без коллизий букв!)
# ============================================================================

class CrosswordWordItem(BaseModel):
    word: str = Field(description="Single word without spaces/punctuation (e.g. 'КІТАП', 'МЕКТЕП', 'ҚАЛАМ'). 3 to 14 letters.")
    clue: str = Field(description="Clear, engaging, age-appropriate clue/riddle in the target language.")


class CrosswordPuzzleSpec(BaseModel):
    puzzle_title: str = Field(description="Title of this crossword puzzle in the target language.")
    subtitle: str = Field(default="", description="Short friendly instruction or theme subtitle.")
    words: list[CrosswordWordItem] = Field(description="10 to 16 intersecting words with clues in the target language. Prefer words sharing common vowels/letters so they intersect well.")


class CrosswordBookletSpec(BaseModel):
    title: str = Field(description="Overall document title in the target language.")
    filename_base: str = Field(description="Short clean filename without extension, e.g. 'qazaqsha_crossword'.")
    language: Literal["kk", "ru", "en"] = Field(default="kk")
    theme_color: Literal["sky", "mint", "sunny", "lavender", "coral"] = Field(default="sky")
    include_answer_key: bool = Field(default=True, description="Whether to append an Answer Key page at the end.")
    show_student_header: bool = Field(default=True, description="Show Name / Class / Date line for school kids.")
    puzzles: list[CrosswordPuzzleSpec] = Field(description="1 or more crossword puzzles (1 puzzle per main page).")
    change_summary: str = Field(default="", description="Short friendly note in the user's language describing what was created or changed.")


def _clean_crossword_word(raw: str) -> str:
    # Оставляем только буквы (включая казахские ӘҒҚҢӨҰҮҺІ и кириллицу/латиницу)
    letters = "".join(ch for ch in (raw or "").strip().upper() if ch.isalpha())
    return letters


def build_crossword_grid(words_list: list[dict[str, str]]) -> dict[str, Any]:
    """
    Строит математически корректную 2D-сетку кроссворда с пересечениями,
    нумерацией стартовых клеток (1, 2, 3...) и списками Across/Down.
    """
    cleaned: list[tuple[str, str]] = []
    seen_w: set[str] = set()
    for item in words_list:
        w = _clean_crossword_word(item.get("word", ""))
        clue = (item.get("clue") or "").strip()
        if len(w) < 2 or len(w) > 16 or w in seen_w or not clue:
            continue
        seen_w.add(w)
        cleaned.append((w, clue))

    if not cleaned:
        return {"rows": 1, "cols": 1, "cells": {}, "across": [], "down": [], "unplaced": []}

    # Сортируем от длинных слов к коротким — так сетка получается самой связной
    cleaned.sort(key=lambda x: len(x[0]), reverse=True)

    grid: dict[tuple[int, int], str] = {}
    placed: list[dict[str, Any]] = []  # {word, clue, r, c, dir: 'A'|'D'}

    def _can_place(word: str, r0: int, c0: int, direction: str) -> int:
        """Возвращает кол-во пересечений (>0) если слово можно поставить валидно, иначе -1."""
        dr, dc = (0, 1) if direction == "A" else (1, 0)
        # Клетка до начала и после конца слова должна быть пуста
        if (r0 - dr, c0 - dc) in grid or (r0 + dr * len(word), c0 + dc * len(word)) in grid:
            return -1

        intersections = 0
        for i, ch in enumerate(word):
            rr, cc = r0 + dr * i, c0 + dc * i
            existing = grid.get((rr, cc))
            if existing is not None:
                if existing != ch:
                    return -1
                # Проверяем, что не накладываемся вдоль того же направления
                if (rr - dr, cc - dc) in grid and i > 0 and grid.get((rr - dr, cc - dc)) == word[i - 1]:
                    # допустимо только если это не чужое слово в том же направлении
                    pass
                intersections += 1
            else:
                # У новой (пустой) клетки не должно быть боковых соседей, иначе склеятся случайные слова
                if direction == "A":
                    if (rr - 1, cc) in grid or (rr + 1, cc) in grid:
                        return -1
                else:
                    if (rr, cc - 1) in grid or (rr, cc + 1) in grid:
                        return -1

        # Запрещаем наложение двух слов в одном направлении
        for p in placed:
            if p["dir"] == direction:
                if direction == "A" and p["r"] == r0:
                    if not (c0 + len(word) < p["c"] or c0 > p["c"] + len(p["word"])):
                        return -1
                if direction == "D" and p["c"] == c0:
                    if not (r0 + len(word) < p["r"] or r0 > p["r"] + len(p["word"])):
                        return -1

        return intersections

    def _commit(word: str, clue: str, r0: int, c0: int, direction: str) -> None:
        dr, dc = (0, 1) if direction == "A" else (1, 0)
        for i, ch in enumerate(word):
            grid[(r0 + dr * i, c0 + dc * i)] = ch
        placed.append({"word": word, "clue": clue, "r": r0, "c": c0, "dir": direction})

    # Первое слово — горизонтально в (0, 0)
    w0, cl0 = cleaned[0]
    _commit(w0, cl0, 0, 0, "A")

    remaining = cleaned[1:]
    # До 2 проходов: слова, не вставшие сразу, часто находят пересечение после постановки следующих
    for _pass in range(2):
        still_left: list[tuple[str, str]] = []
        for word, clue in remaining:
            best_score = -10**9
            best_pos: tuple[int, int, str] | None = None
            cur_rs = [r for r, _ in grid]
            cur_cs = [c for _, c in grid]
            cur_h = max(cur_rs) - min(cur_rs) + 1
            cur_w = max(cur_cs) - min(cur_cs) + 1

            for (gr, gc), gch in list(grid.items()):
                for idx, ch in enumerate(word):
                    if ch != gch:
                        continue
                    for direction in ("A", "D"):
                        r0 = gr if direction == "A" else gr - idx
                        c0 = gc - idx if direction == "A" else gc
                        inter = _can_place(word, r0, c0, direction)
                        if inter <= 0:
                            continue
                        dr, dc = (0, 1) if direction == "A" else (1, 0)
                        r_end, c_end = r0 + dr * (len(word) - 1), c0 + dc * (len(word) - 1)
                        new_h = max(max(cur_rs), r0, r_end) - min(min(cur_rs), r0, r_end) + 1
                        new_w = max(max(cur_cs), c0, c_end) - min(min(cur_cs), c0, c_end) + 1
                        # Ограничиваем ширину/высоту до ~18 клеток для идеальной печати A4
                        if new_w > 18 or new_h > 18:
                            continue
                        area_delta = (new_h * new_w) - (cur_h * cur_w)
                        score = inter * 18 - area_delta
                        if score > best_score:
                            best_score = score
                            best_pos = (r0, c0, direction)

            if best_pos:
                _commit(word, clue, best_pos[0], best_pos[1], best_pos[2])
            else:
                still_left.append((word, clue))
        remaining = still_left
        if not remaining:
            break

    min_r = min(r for r, _ in grid)
    max_r = max(r for r, _ in grid)
    min_c = min(c for _, c in grid)
    max_c = max(c for _, c in grid)
    rows = max_r - min_r + 1
    cols = max_c - min_c + 1

    norm_cells: dict[str, str] = {}
    for (r, c), ch in grid.items():
        norm_cells[f"{r - min_r},{c - min_c}"] = ch

    # Смещаем координаты и нумеруем стартовые клетки в порядке чтения
    for p in placed:
        p["r"] -= min_r
        p["c"] -= min_c

    start_coords = sorted({(p["r"], p["c"]) for p in placed})
    coord_to_num = {coord: idx for idx, coord in enumerate(start_coords, start=1)}

    across: list[dict[str, Any]] = []
    down: list[dict[str, Any]] = []
    for p in placed:
        num = coord_to_num[(p["r"], p["c"])]
        entry = {"num": num, "word": p["word"], "clue": p["clue"], "r": p["r"], "c": p["c"], "len": len(p["word"])}
        if p["dir"] == "A":
            across.append(entry)
        else:
            down.append(entry)

    across.sort(key=lambda x: x["num"])
    down.sort(key=lambda x: x["num"])
    numbers_map = {f"{r},{c}": num for (r, c), num in coord_to_num.items()}

    return {
        "rows": rows,
        "cols": cols,
        "cells": norm_cells,
        "numbers": numbers_map,
        "across": across,
        "down": down,
        "unplaced": [w for w, _ in remaining],
    }


def _ui_labels_for_lang(lang: str) -> dict[str, str]:
    if lang == "kk":
        return {
            "name": "Аты-жөні:",
            "grade": "Сынып:",
            "date": "Күні:",
            "across": "Көлденеңінен (→)",
            "down": "Тігінен (↓)",
            "answers": "Жауаптар кілті",
            "answers_sub": "Мұғалімге / ата-анаға арналған тексеру парағы",
            "page": "Бет",
        }
    if lang == "en":
        return {
            "name": "Name:",
            "grade": "Class:",
            "date": "Date:",
            "across": "Across (→)",
            "down": "Down (↓)",
            "answers": "Answer Key",
            "answers_sub": "Teacher / Parent Verification Sheet",
            "page": "Page",
        }
    return {
        "name": "Имя:",
        "grade": "Класс:",
        "date": "Дата:",
        "across": "По горизонтали (→)",
        "down": "По вертикали (↓)",
        "answers": "Ответы",
        "answers_sub": "Лист проверки для учителя / родителей",
        "page": "Страница",
    }


def render_crossword_booklet_html(spec: dict[str, Any]) -> str:
    """Рендерит один или несколько кроссвордов + лист ответов в красивый печатный A4 HTML."""
    lang = spec.get("language") or "kk"
    lbl = _ui_labels_for_lang(lang)
    pal = THEME_PALETTES.get(spec.get("theme_color") or "sky", THEME_PALETTES["sky"])
    show_hdr = bool(spec.get("show_student_header", True))
    include_answers = bool(spec.get("include_answer_key", True))
    puzzles = spec.get("puzzles") or []

    built_puzzles: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for pz in puzzles:
        layout = pz.get("_layout") or build_crossword_grid(pz.get("words") or [])
        built_puzzles.append((pz, layout))

    def _grid_html(layout: dict[str, Any], reveal: bool = False) -> str:
        rows, cols = int(layout["rows"]), int(layout["cols"])
        cells = layout["cells"]
        nums = layout["numbers"]
        # Адаптивный размер клетки под A4 (ширина контента ~680px)
        cell_px = max(22, min(36, int(620 / max(cols, 8)), int(410 / max(rows, 8))))
        font_px = max(12, int(cell_px * 0.56))
        num_px = max(8, int(cell_px * 0.28))

        trs = []
        for r in range(rows):
            tds = []
            for c in range(cols):
                key = f"{r},{c}"
                if key in cells:
                    n = nums.get(key)
                    num_span = f'<span class="cn" style="font-size:{num_px}px">{n}</span>' if n else ""
                    ch = html.escape(cells[key]) if reveal else ""
                    tds.append(
                        f'<td class="cw-cell filled" style="width:{cell_px}px;height:{cell_px}px;font-size:{font_px}px">'
                        f'{num_span}<span class="cl">{ch}</span></td>'
                    )
                else:
                    tds.append(f'<td class="cw-cell empty" style="width:{cell_px}px;height:{cell_px}px"></td>')
            trs.append("<tr>" + "".join(tds) + "</tr>")
        return f'<table class="cw-grid" cellspacing="0" cellpadding="0">{"".join(trs)}</table>'

    pages_html: list[str] = []
    total_pages = len(built_puzzles) + (1 if include_answers else 0)

    for idx, (pz, layout) in enumerate(built_puzzles, start=1):
        pz_title = html.escape(pz.get("puzzle_title") or spec.get("title") or "Кроссворд")
        pz_sub = html.escape(pz.get("subtitle") or "")
        student_bar = ""
        if show_hdr:
            student_bar = (
                f'<div class="student-bar">'
                f'<span><b>{lbl["name"]}</b> ___________________________</span>'
                f'<span><b>{lbl["grade"]}</b> ________</span>'
                f'<span><b>{lbl["date"]}</b> ____________</span>'
                f'</div>'
            )

        across_li = "".join(
            f'<li><b>{a["num"]}.</b> {html.escape(a["clue"])} <span class="wlen">({a["len"]})</span></li>'
            for a in layout["across"]
        )
        down_li = "".join(
            f'<li><b>{d["num"]}.</b> {html.escape(d["clue"])} <span class="wlen">({d["len"]})</span></li>'
            for d in layout["down"]
        )

        pages_html.append(
            f'<section class="page">'
            f'  <div class="header-banner">'
            f'    <div class="h-icon">✏️</div>'
            f'    <div><h1>{pz_title}</h1>'
            + (f'<p class="sub">{pz_sub}</p>' if pz_sub else "")
            + f'    </div>'
            f'  </div>'
            f'  {student_bar}'
            f'  <div class="grid-wrap">{_grid_html(layout, reveal=False)}</div>'
            f'  <div class="clues-grid">'
            f'    <div class="clue-box"><h3>{lbl["across"]}</h3><ul>{across_li}</ul></div>'
            f'    <div class="clue-box"><h3>{lbl["down"]}</h3><ul>{down_li}</ul></div>'
            f'  </div>'
            f'  <div class="page-foot">{lbl["page"]} {idx} / {total_pages}</div>'
            f'</section>'
        )

    if include_answers and built_puzzles:
        ans_blocks = []
        for idx, (pz, layout) in enumerate(built_puzzles, start=1):
            pz_title = html.escape(pz.get("puzzle_title") or f"#{idx}")
            ans_blocks.append(
                f'<div class="ans-item">'
                f'  <h3>{idx}. {pz_title}</h3>'
                f'  <div class="grid-wrap small">{_grid_html(layout, reveal=True)}</div>'
                f'</div>'
            )
        pages_html.append(
            f'<section class="page">'
            f'  <div class="header-banner ans">'
            f'    <div class="h-icon">✅</div>'
            f'    <div><h1>{lbl["answers"]}</h1><p class="sub">{lbl["answers_sub"]}</p></div>'
            f'  </div>'
            f'  {"".join(ans_blocks)}'
            f'  <div class="page-foot">{lbl["page"]} {total_pages} / {total_pages}</div>'
            f'</section>'
        )

    return f"""<!DOCTYPE html>
<html lang="{html.escape(lang)}">
<head>
<meta charset="UTF-8">
<style>
  @page {{ size: A4; margin: 0; }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 0;
    font-family: "DejaVu Sans", "Liberation Sans", "Segoe UI", Arial, sans-serif;
    color: #1E293B;
    background: #FFFFFF;
  }}
  .page {{
    width: 210mm;
    min-height: 296mm;
    padding: 13mm 14mm 15mm 14mm;
    position: relative;
    page-break-after: always;
    display: flex;
    flex-direction: column;
  }}
  .page:last-child {{ page-break-after: auto; }}
  .header-banner {{
    display: flex;
    align-items: center;
    gap: 12px;
    background: {pal["soft"]};
    border: 2px solid {pal["border"]};
    border-radius: 14px;
    padding: 10px 16px;
    margin-bottom: 10px;
  }}
  .h-icon {{
    font-size: 26px;
    width: 44px; height: 44px;
    border-radius: 12px;
    background: #FFFFFF;
    display: flex; align-items: center; justify-content: center;
    border: 1.5px solid {pal["border"]};
    flex-shrink: 0;
  }}
  h1 {{ margin: 0; font-size: 19px; color: {pal["accent"]}; line-height: 1.25; }}
  .sub {{ margin: 3px 0 0; font-size: 12px; color: #475569; }}
  .student-bar {{
    display: flex; justify-content: space-between; gap: 10px;
    font-size: 11.5px; color: #334155;
    margin: 2px 2px 12px; padding-bottom: 6px;
    border-bottom: 1px dashed #CBD5E1;
  }}
  .grid-wrap {{
    display: flex; justify-content: center; align-items: center;
    margin: 4px 0 14px;
  }}
  .cw-grid {{ border-collapse: collapse; }}
  .cw-cell {{
    position: relative; text-align: center; vertical-align: middle;
    padding: 0;
  }}
  .cw-cell.filled {{
    background: #FFFFFF;
    border: 1.8px solid {pal["accent"]};
    font-weight: 700;
    color: #0F172A;
  }}
  .cw-cell.empty {{
    background: transparent;
    border: none;
  }}
  .cw-cell .cn {{
    position: absolute; top: 1px; left: 2.5px;
    font-weight: 700; color: {pal["primary"]}; line-height: 1;
  }}
  .clues-grid {{
    display: grid; grid-template-columns: 1fr 1fr; gap: 12px;
    margin-top: 2px;
  }}
  .clue-box {{
    background: #F8FAFC;
    border: 1.5px solid #E2E8F0;
    border-radius: 12px;
    padding: 10px 12px;
  }}
  .clue-box h3 {{
    margin: 0 0 7px; font-size: 13px; color: {pal["accent"]};
    border-bottom: 1.5px solid {pal["border"]}; padding-bottom: 4px;
  }}
  .clue-box ul {{
    list-style: none; margin: 0; padding: 0;
    font-size: 11.5px; line-height: 1.48;
  }}
  .clue-box li {{ margin-bottom: 5px; }}
  .wlen {{ color: #64748B; font-size: 10.5px; }}
  .ans-item {{ margin-bottom: 16px; }}
  .ans-item h3 {{ margin: 0 0 6px; font-size: 13.5px; color: {pal["accent"]}; }}
  .page-foot {{
    position: absolute; bottom: 8mm; right: 14mm;
    font-size: 10px; color: #94A3B8;
  }}
</style>
</head>
<body>
{"".join(pages_html)}
</body>
</html>"""


def render_crossword_booklet_docx(spec: dict[str, Any]) -> bytes:
    """Рендерит кроссворд(ы) + лист ответов в полностью редактируемый Word-документ (.docx)."""
    from docx import Document
    from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement, parse_xml
    from docx.oxml.ns import nsdecls, qn
    from docx.shared import Cm, Pt, RGBColor

    lang = spec.get("language") or "kk"
    lbl = _ui_labels_for_lang(lang)
    pal = THEME_PALETTES.get(spec.get("theme_color") or "sky", THEME_PALETTES["sky"])
    accent_hex = pal["accent"].lstrip("#")
    accent_rgb = RGBColor.from_string(accent_hex)
    include_answers = bool(spec.get("include_answer_key", True))
    show_hdr = bool(spec.get("show_student_header", True))
    puzzles = spec.get("puzzles") or []

    doc = Document()
    for sec in doc.sections:
        sec.page_width = Cm(21.0)
        sec.page_height = Cm(29.7)
        sec.top_margin = Cm(1.4)
        sec.bottom_margin = Cm(1.4)
        sec.left_margin = Cm(1.5)
        sec.right_margin = Cm(1.5)

    style = doc.styles["Normal"]
    style.font.name = "DejaVu Sans"
    style.font.size = Pt(10.5)

    def _set_cell_border(cell, color_hex: str | None) -> None:
        tcPr = cell._tc.get_or_add_tcPr()
        tcBorders = OxmlElement("w:tcBorders")
        for edge in ("top", "left", "bottom", "right"):
            el = OxmlElement(f"w:{edge}")
            if color_hex:
                el.set(qn("w:val"), "single")
                el.set(qn("w:sz"), "8")
                el.set(qn("w:space"), "0")
                el.set(qn("w:color"), color_hex)
            else:
                el.set(qn("w:val"), "nil")
            tcBorders.append(el)
        tcPr.append(tcBorders)

    def _add_grid_table(layout: dict[str, Any], reveal: bool) -> None:
        rows, cols = int(layout["rows"]), int(layout["cols"])
        cells = layout["cells"]
        nums = layout["numbers"]
        cell_cm = max(0.65, min(1.05, 16.5 / max(cols, 8)))
        tbl = doc.add_table(rows=rows, cols=cols)
        tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        tbl.autofit = False
        for r in range(rows):
            row_obj = tbl.rows[r]
            trPr = row_obj._tr.get_or_add_trPr()
            trHeight = OxmlElement("w:trHeight")
            trHeight.set(qn("w:val"), str(int(cell_cm * 567)))
            trHeight.set(qn("w:hRule"), "exact")
            trPr.append(trHeight)
            for c in range(cols):
                cell = row_obj.cells[c]
                cell.width = Cm(cell_cm)
                cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
                key = f"{r},{c}"
                p = cell.paragraphs[0]
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                p.paragraph_format.space_before = Pt(0)
                p.paragraph_format.space_after = Pt(0)
                if key in cells:
                    _set_cell_border(cell, accent_hex)
                    n = nums.get(key)
                    if n:
                        rn = p.add_run(f"{n}")
                        rn.font.size = Pt(6.5)
                        rn.font.superscript = True
                        rn.font.bold = True
                        rn.font.color.rgb = accent_rgb
                    if reveal:
                        rl = p.add_run(cells[key])
                        rl.font.size = Pt(11)
                        rl.font.bold = True
                else:
                    _set_cell_border(cell, None)
                    shading = parse_xml(f'<w:shd {nsdecls("w")} w:fill="F1F5F9"/>')
                    cell._tc.get_or_add_tcPr().append(shading)

    built = [(pz, pz.get("_layout") or build_crossword_grid(pz.get("words") or [])) for pz in puzzles]

    for idx, (pz, layout) in enumerate(built):
        if idx > 0:
            doc.add_page_break()
        h = doc.add_heading(pz.get("puzzle_title") or spec.get("title") or "Кроссворд", level=1)
        for run in h.runs:
            run.font.name = "DejaVu Sans"
            run.font.color.rgb = accent_rgb
        if pz.get("subtitle"):
            sp = doc.add_paragraph(pz["subtitle"])
            sp.paragraph_format.space_after = Pt(4)
        if show_hdr:
            hp = doc.add_paragraph(f"{lbl['name']} _____________________   {lbl['grade']} ______   {lbl['date']} __________")
            hp.paragraph_format.space_after = Pt(8)

        _add_grid_table(layout, reveal=False)
        doc.add_paragraph("")

        for heading_txt, items in ((lbl["across"], layout["across"]), (lbl["down"], layout["down"])):
            sh = doc.add_heading(heading_txt, level=2)
            for run in sh.runs:
                run.font.name = "DejaVu Sans"
                run.font.size = Pt(12)
                run.font.color.rgb = accent_rgb
            for it in items:
                cp = doc.add_paragraph()
                cp.paragraph_format.space_after = Pt(3)
                r1 = cp.add_run(f"{it['num']}. ")
                r1.bold = True
                cp.add_run(f"{it['clue']} ({it['len']})")

    if include_answers and built:
        doc.add_page_break()
        ah = doc.add_heading(lbl["answers"], level=1)
        for run in ah.runs:
            run.font.name = "DejaVu Sans"
            run.font.color.rgb = accent_rgb
        for idx, (pz, layout) in enumerate(built, start=1):
            sh = doc.add_heading(f"{idx}. {pz.get('puzzle_title') or ''}", level=2)
            for run in sh.runs:
                run.font.name = "DejaVu Sans"
            _add_grid_table(layout, reveal=True)
            doc.add_paragraph("")

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ============================================================================
# 5. Универсальный генератор Word (.docx) и многостраничного PDF (Playwright)
# ============================================================================

class WordTableData(BaseModel):
    headers: list[str] = Field(default_factory=list)
    rows: list[list[str]] = Field(default_factory=list)


class WordBlock(BaseModel):
    kind: Literal["heading", "paragraph", "bullets", "numbered", "table", "callout", "writing_lines", "page_break"]
    text: str = Field(default="", description="Text for heading, paragraph, or callout.")
    level: int = Field(default=2, description="Heading level 1-3 if kind == 'heading'.")
    items: list[str] = Field(default_factory=list, description="List items for bullets/numbered.")
    table: WordTableData | None = Field(default=None, description="Table data when kind == 'table'.")
    lines_count: int = Field(default=3, description="Number of blank writing lines when kind == 'writing_lines'.")


class WordDocumentSpec(BaseModel):
    title: str = Field(description="Document title in the target language.")
    subtitle: str = Field(default="", description="Optional subtitle or grade/subject info.")
    filename_base: str = Field(description="Short clean filename without extension.")
    language: Literal["kk", "ru", "en"] = Field(default="kk")
    theme_color: Literal["sky", "mint", "sunny", "lavender", "coral"] = Field(default="sky")
    page_count_estimate: int = Field(default=1)
    blocks: list[WordBlock] = Field(description="Ordered rich document blocks.")
    change_summary: str = Field(default="", description="Short friendly note in the user's language about what was created or changed.")


class HtmlDocumentOutput(BaseModel):
    title: str = Field(description="Concise document title in the user's language.")
    filename_base: str = Field(description="Short clean filename without extension.")
    language: Literal["kk", "ru", "en"] = Field(default="kk")
    page_count: int = Field(default=1, description="Number of A4 pages in the HTML.")
    html_document: str = Field(description="Complete, self-contained, print-ready A4 HTML5+CSS3 document starting with <!DOCTYPE html>.")
    change_summary: str = Field(default="", description="Short friendly note in the user's language explaining what was created or changed.")


def render_word_spec_to_docx(spec: dict[str, Any]) -> bytes:
    """Рендерит структурированный WordDocumentSpec в аккуратный A4 .docx."""
    from docx import Document
    from docx.oxml import OxmlElement, parse_xml
    from docx.oxml.ns import nsdecls, qn
    from docx.shared import Cm, Pt, RGBColor

    pal = THEME_PALETTES.get(spec.get("theme_color") or "sky", THEME_PALETTES["sky"])
    accent_hex = pal["accent"].lstrip("#")
    soft_hex = pal["soft"].lstrip("#")
    accent_rgb = RGBColor.from_string(accent_hex)

    doc = Document()
    for sec in doc.sections:
        sec.page_width = Cm(21.0)
        sec.page_height = Cm(29.7)
        sec.top_margin = Cm(1.8)
        sec.bottom_margin = Cm(1.8)
        sec.left_margin = Cm(1.8)
        sec.right_margin = Cm(1.8)

    style = doc.styles["Normal"]
    style.font.name = "DejaVu Sans"
    style.font.size = Pt(11)

    h0 = doc.add_heading(spec.get("title") or "Документ", level=0)
    for r in h0.runs:
        r.font.name = "DejaVu Sans"
        r.font.color.rgb = accent_rgb
    if spec.get("subtitle"):
        sp = doc.add_paragraph(spec["subtitle"])
        sp.paragraph_format.space_after = Pt(8)
        for r in sp.runs:
            r.italic = True

    def _style_table_borders(tbl) -> None:
        tblPr = tbl._tbl.tblPr
        borders = parse_xml(
            f'<w:tblBorders {nsdecls("w")}>'
            f'<w:top w:val="single" w:sz="6" w:space="0" w:color="CBD5E1"/>'
            f'<w:left w:val="single" w:sz="6" w:space="0" w:color="CBD5E1"/>'
            f'<w:bottom w:val="single" w:sz="6" w:space="0" w:color="CBD5E1"/>'
            f'<w:right w:val="single" w:sz="6" w:space="0" w:color="CBD5E1"/>'
            f'<w:insideH w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
            f'<w:insideV w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
            f'</w:tblBorders>'
        )
        tblPr.append(borders)

    for blk in (spec.get("blocks") or []):
        kind = blk.get("kind") or "paragraph"
        if kind == "page_break":
            doc.add_page_break()
        elif kind == "heading":
            lvl = max(1, min(3, int(blk.get("level") or 2)))
            hh = doc.add_heading(blk.get("text") or "", level=lvl)
            for r in hh.runs:
                r.font.name = "DejaVu Sans"
                r.font.color.rgb = accent_rgb
        elif kind == "paragraph":
            p = doc.add_paragraph(blk.get("text") or "")
            p.paragraph_format.space_after = Pt(6)
        elif kind == "bullets":
            for it in (blk.get("items") or []):
                p = doc.add_paragraph(it, style="List Bullet")
                p.paragraph_format.space_after = Pt(3)
        elif kind == "numbered":
            for it in (blk.get("items") or []):
                p = doc.add_paragraph(it, style="List Number")
                p.paragraph_format.space_after = Pt(3)
        elif kind == "callout":
            tbl = doc.add_table(rows=1, cols=1)
            cell = tbl.rows[0].cells[0]
            cell._tc.get_or_add_tcPr().append(parse_xml(f'<w:shd {nsdecls("w")} w:fill="{soft_hex}"/>'))
            _style_table_borders(tbl)
            p = cell.paragraphs[0]
            p.paragraph_format.space_before = Pt(4)
            p.paragraph_format.space_after = Pt(4)
            r = p.add_run(blk.get("text") or "")
            r.font.name = "DejaVu Sans"
            doc.add_paragraph("")
        elif kind == "writing_lines":
            cnt = max(1, min(15, int(blk.get("lines_count") or 3)))
            for _ in range(cnt):
                lp = doc.add_paragraph("________________________________________________________________________")
                lp.paragraph_format.space_after = Pt(6)
        elif kind == "table" and isinstance(blk.get("table"), dict):
            tdata = blk["table"]
            headers = tdata.get("headers") or []
            rows = tdata.get("rows") or []
            ncols = max(len(headers), max((len(r) for r in rows), default=0))
            if ncols > 0:
                total_r = (1 if headers else 0) + len(rows)
                tbl = doc.add_table(rows=total_r, cols=ncols)
                _style_table_borders(tbl)
                r_offset = 0
                if headers:
                    for c_idx in range(ncols):
                        cell = tbl.rows[0].cells[c_idx]
                        cell._tc.get_or_add_tcPr().append(parse_xml(f'<w:shd {nsdecls("w")} w:fill="{soft_hex}"/>'))
                        p = cell.paragraphs[0]
                        run = p.add_run(str(headers[c_idx]) if c_idx < len(headers) else "")
                        run.bold = True
                        run.font.color.rgb = accent_rgb
                    r_offset = 1
                for r_idx, r_vals in enumerate(rows):
                    for c_idx in range(ncols):
                        val = str(r_vals[c_idx]) if c_idx < len(r_vals) else ""
                        tbl.rows[r_offset + r_idx].cells[c_idx].text = val
                doc.add_paragraph("")

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def render_html_to_pdf_sync(html_content: str) -> bytes:
    """Рендерит самодостаточный HTML5+CSS3 документ в идеальный A4 PDF через headless Chromium (Playwright)."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--no-zygote",
            ],
        )
        try:
            page = browser.new_page(viewport={"width": 794, "height": 1123})
            page.set_content(html_content, wait_until="load", timeout=25000)
            pdf_bytes = page.pdf(
                format="A4",
                print_background=True,
                prefer_css_page_size=True,
                margin={"top": "0mm", "right": "0mm", "bottom": "0mm", "left": "0mm"},
            )
            return pdf_bytes
        finally:
            browser.close()


# ============================================================================
# 6. Промпты и функции генерации, точечных правок, конвертации и отката
# ============================================================================

HTML_DOC_SYSTEM_PROMPT = """You are an elite educational & publication designer creating gorgeous, print-ready A4 documents in HTML5 + CSS3 (which will be rendered to PDF via Chromium).

CRITICAL RULES:
1. Language: Write 100% of the content in the SAME language as the user's request. For Kazakh (қазақша), use impeccable literary Kazakh with exact Kazakh letters (Ә, Ғ, Қ, Ң, Ө, Ұ, Ү, Һ, І — NEVER replace them with Russian letters!).
2. Typography: ALWAYS use local system font stack `font-family: "DejaVu Sans", "Liberation Sans", "Segoe UI", Arial, sans-serif;` (do NOT rely on external Google Fonts links or external image URLs that might fail offline).
3. Print A4 Layout:
   - Set `@page { size: A4; margin: 0; }`
   - Wrap EACH page in `<section class="page">` with `width: 210mm; min-height: 296mm; padding: 14mm 15mm; position: relative; page-break-after: always; box-sizing: border-box;` and `.page:last-child { page-break-after: auto; }`.
   - Respect the exact page count requested by the user (if not specified, choose a natural thorough length of 1-3 well-filled pages, never sparse empty pages!).
4. Visual Beauty & Kid/Teacher Craftsmanship:
   - If reference photos are provided, closely match their visual style, layout structure, color mood, exercise types, age appropriateness, and level of detail — while creating 100% original content for the user's topic!
   - Use clean CSS grids, rounded cards, tasteful pastel headers, crisp tables, checkboxes, fill-in-the-blank lines, badges, and crisp inline `<svg>` decorations/icons where helpful.
   - Include an Answer Key (Жауаптар / Ответы) on the final page when generating tests, quizzes, or children's worksheets unless asked not to.
5. Output strictly valid JSON matching `HtmlDocumentOutput`."""


CROSSWORD_SYSTEM_PROMPT = """You are a master children's educator and puzzle creator fluent in Kazakh (қазақша), Russian, and English.
Design engaging, accurate, age-appropriate crossword puzzles (`CrosswordBookletSpec`).

CRITICAL RULES:
1. For Kazakh (қазақша), spell EVERY word with exact Kazakh Unicode letters (Ә, Ғ, Қ, Ң, Ө, Ұ, Ү, Һ, І). Never misspell Kazakh words.
2. Each `word` MUST be a single word (3 to 13 letters, NO spaces, NO hyphens, NO punctuation) and MUST share common letters/vowels with other words in the same puzzle so our 2D grid builder creates a rich, tightly intersecting crossword!
3. Make clues warm, clear, fun, and matched to the target age group (e.g., elementary school kids if asked for teaching children).
4. If reference photos are provided, match their educational level, theme, visual color mood (`sky`, `mint`, `sunny`, `lavender`, `coral`), and style!
5. Provide 10-14 words per puzzle. If the user asks for N pages (e.g. 3 pages), create multiple themed puzzles (e.g. N-1 puzzle pages + 1 Answer Key page, or N puzzles + Answer Key)."""


WORD_DOC_SYSTEM_PROMPT = """You are a master teacher and document author creating clean, rich, structured Microsoft Word (.docx) documents (`WordDocumentSpec`) in Kazakh (қазақша), Russian, or English.
1. Use impeccable spelling (exact Kazakh letters Ә, Ғ, Қ, Ң, Ө, Ұ, Ү, Һ, І when in Kazakh).
2. Structure the document cleanly with `heading`, `paragraph`, `bullets`, `numbered`, `table`, `callout`, `writing_lines`, and `page_break` blocks.
3. If reference photos are attached, mirror their structure, exercise types, and educational tone.
4. Respect requested page count using `page_break` blocks cleanly."""


def _build_multimodal_contents(text_prompt: str, ref_images: list[bytes] | None = None) -> list[Any]:
    parts: list[Any] = []
    for raw in (ref_images or [])[:8]:
        if raw:
            parts.append(types.Part.from_bytes(data=raw, mime_type="image/jpeg"))
    parts.append(types.Part.from_text(text=text_prompt))
    return parts


def generate_document_sync(
    *,
    uid: int,
    chat_id: int | None,
    prompt_text: str,
    ref_images: list[bytes] | None = None,
    preferred_format: str = "",
    requested_pages: int = 0,
) -> tuple[bytes, str, str, dict[str, Any]]:
    """
    Генерирует документ с нуля (с учётом фото-референсов, языка, формата PDF/Word и кол-ва страниц).
    Возвращает `(file_bytes, filename, friendly_summary, saved_doc_dict)`.
    """
    lang = detect_language(prompt_text)
    fmt = preferred_format or detect_requested_format(prompt_text, fallback="pdf")
    pages = requested_pages or detect_requested_pages(prompt_text)
    is_cw = is_crossword_request(prompt_text)

    img_note = (
        f"\nAttached {len(ref_images)} reference photo(s): carefully study their visual layout, colors, style, "
        f"difficulty level, and structure, and create an original high-quality document inspired by them."
        if ref_images
        else ""
    )
    pages_note = f"\nTarget page count: {pages} page(s)." if pages > 0 else ""

    if is_cw:
        user_p = (
            f"User request (language={lang}): {prompt_text}{img_note}{pages_note}\n"
            f"Generate a complete CrosswordBookletSpec in language={lang}."
        )
        spec_obj: CrosswordBookletSpec = _gemini_generate_sync(
            _build_multimodal_contents(user_p, ref_images),
            CROSSWORD_SYSTEM_PROMPT,
            schema_cls=CrosswordBookletSpec,
            temperature=0.3,
        )
        spec = spec_obj.model_dump()
        for pz in spec["puzzles"]:
            pz["_layout"] = build_crossword_grid(pz.get("words") or [])

        html_src = render_crossword_booklet_html(spec)
        if fmt == "docx":
            file_bytes = render_crossword_booklet_docx(spec)
        else:
            file_bytes = render_html_to_pdf_sync(html_src)

        total_pages = len(spec["puzzles"]) + (1 if spec.get("include_answer_key", True) else 0)
        doc_rec = save_family_document_sync(
            uid=uid,
            chat_id=chat_id,
            title=spec.get("title") or "Кроссворд",
            filename_base=spec.get("filename_base") or "crossword",
            language=spec.get("language") or lang,
            doc_kind="crossword",
            current_format=fmt,
            page_count=total_pages,
            source_html=html_src,
            structured=spec,
            initial_prompt=prompt_text,
        )
        ext = "docx" if fmt == "docx" else "pdf"
        fname = f"{doc_rec['filename_base']}_v1.{ext}"
        summary = spec.get("change_summary") or doc_rec["title"]
        return file_bytes, fname, summary, doc_rec

    if fmt == "docx":
        user_p = (
            f"User request (language={lang}): {prompt_text}{img_note}{pages_note}\n"
            f"Generate a complete, detailed WordDocumentSpec in language={lang}."
        )
        wspec_obj: WordDocumentSpec = _gemini_generate_sync(
            _build_multimodal_contents(user_p, ref_images),
            WORD_DOC_SYSTEM_PROMPT,
            schema_cls=WordDocumentSpec,
            temperature=0.25,
        )
        wspec = wspec_obj.model_dump()
        file_bytes = render_word_spec_to_docx(wspec)
        doc_rec = save_family_document_sync(
            uid=uid,
            chat_id=chat_id,
            title=wspec.get("title") or "Документ",
            filename_base=wspec.get("filename_base") or "document",
            language=wspec.get("language") or lang,
            doc_kind="general",
            current_format="docx",
            page_count=max(1, int(wspec.get("page_count_estimate") or pages or 1)),
            source_html="",
            structured=wspec,
            initial_prompt=prompt_text,
        )
        fname = f"{doc_rec['filename_base']}_v1.docx"
        summary = wspec.get("change_summary") or doc_rec["title"]
        return file_bytes, fname, summary, doc_rec

    # Default: Print-grade multi-page A4 HTML -> Playwright PDF
    user_p = (
        f"User request (language={lang}): {prompt_text}{img_note}{pages_note}\n"
        f"Create a gorgeous, complete, ready-to-print A4 HTML5+CSS3 document in language={lang}."
    )
    hobj: HtmlDocumentOutput = _gemini_generate_sync(
        _build_multimodal_contents(user_p, ref_images),
        HTML_DOC_SYSTEM_PROMPT,
        schema_cls=HtmlDocumentOutput,
        temperature=0.25,
    )
    file_bytes = render_html_to_pdf_sync(hobj.html_document)
    doc_rec = save_family_document_sync(
        uid=uid,
        chat_id=chat_id,
        title=hobj.title or "Документ",
        filename_base=hobj.filename_base or "document",
        language=hobj.language or lang,
        doc_kind="general",
        current_format="pdf",
        page_count=max(1, int(hobj.page_count or pages or 1)),
        source_html=hobj.html_document,
        structured=None,
        initial_prompt=prompt_text,
    )
    fname = f"{doc_rec['filename_base']}_v1.pdf"
    summary = hobj.change_summary or doc_rec["title"]
    return file_bytes, fname, summary, doc_rec


def revise_document_sync(
    *,
    doc_id: str,
    revision_request: str,
    ref_images: list[bytes] | None = None,
) -> tuple[bytes, str, str, dict[str, Any]]:
    """
    Вносит точечные правки в УЖЕ созданный документ (сохраняя всё остальное и предыдущую версию для Undo).
    """
    doc = get_family_document_sync(doc_id)
    if not doc:
        raise ValueError("Документ не найден.")

    lang = doc.get("language") or detect_language(revision_request)
    # Проверяем, не попросила ли пользовательница заодно сменить формат (PDF <-> Word)
    req_fmt = detect_requested_format(revision_request, fallback=doc["current_format"])

    # Сохраняем снапшот предыдущей версии для кнопки Undo
    prev_snap = {
        "version": doc["version"],
        "title": doc["title"],
        "doc_kind": doc["doc_kind"],
        "current_format": doc["current_format"],
        "page_count": doc["page_count"],
        "source_html": doc["source_html"],
        "structured": doc["structured"],
    }
    new_ver = int(doc["version"]) + 1
    hist = list(doc.get("edit_history") or [])
    hist.append({"v": new_ver, "note": revision_request[:300]})

    if doc["doc_kind"] == "crossword" and isinstance(doc.get("structured"), dict):
        # Убираем внутренний `_layout` перед отправкой в Gemini, чтобы JSON был компактным
        clean_spec = json.loads(json.dumps(doc["structured"], ensure_ascii=False))
        for pz in clean_spec.get("puzzles") or []:
            pz.pop("_layout", None)

        edit_prompt = (
            f"EXISTING CROSSWORD SPEC (JSON):\n{json.dumps(clean_spec, ensure_ascii=False)}\n\n"
            f"USER'S REVISION REQUEST (language={lang}):\n\"{revision_request}\"\n\n"
            "Apply ONLY the requested changes cleanly (keep all untouched words, clues, and settings intact!). "
            "Write `change_summary` in the user's language briefly explaining what was changed."
        )
        updated_obj: CrosswordBookletSpec = _gemini_generate_sync(
            _build_multimodal_contents(edit_prompt, ref_images),
            CROSSWORD_SYSTEM_PROMPT,
            schema_cls=CrosswordBookletSpec,
            temperature=0.2,
        )
        spec = updated_obj.model_dump()
        for pz in spec["puzzles"]:
            pz["_layout"] = build_crossword_grid(pz.get("words") or [])

        html_src = render_crossword_booklet_html(spec)
        file_bytes = render_crossword_booklet_docx(spec) if req_fmt == "docx" else render_html_to_pdf_sync(html_src)
        total_pages = len(spec["puzzles"]) + (1 if spec.get("include_answer_key", True) else 0)

        updated_doc = update_family_document_sync(
            doc_id,
            version=new_ver,
            title=spec.get("title") or doc["title"],
            current_format=req_fmt,
            page_count=total_pages,
            source_html=html_src,
            structured=spec,
            prev_snapshot=prev_snap,
            edit_history=hist,
        )
        ext = "docx" if req_fmt == "docx" else "pdf"
        fname = f"{updated_doc['filename_base']}_v{new_ver}.{ext}"
        return file_bytes, fname, (spec.get("change_summary") or ""), updated_doc

    if req_fmt == "docx" and isinstance(doc.get("structured"), dict):
        edit_prompt = (
            f"EXISTING WORD DOCUMENT SPEC (JSON):\n{json.dumps(doc['structured'], ensure_ascii=False)}\n\n"
            f"USER'S REVISION REQUEST (language={lang}):\n\"{revision_request}\"\n\n"
            "Modify ONLY what the user asked for, preserving the rest of the document cleanly. "
            "Write `change_summary` in the user's language."
        )
        wobj: WordDocumentSpec = _gemini_generate_sync(
            _build_multimodal_contents(edit_prompt, ref_images),
            WORD_DOC_SYSTEM_PROMPT,
            schema_cls=WordDocumentSpec,
            temperature=0.2,
        )
        wspec = wobj.model_dump()
        file_bytes = render_word_spec_to_docx(wspec)
        updated_doc = update_family_document_sync(
            doc_id,
            version=new_ver,
            title=wspec.get("title") or doc["title"],
            current_format="docx",
            page_count=max(1, int(wspec.get("page_count_estimate") or doc["page_count"])),
            structured=wspec,
            prev_snapshot=prev_snap,
            edit_history=hist,
        )
        fname = f"{updated_doc['filename_base']}_v{new_ver}.docx"
        return file_bytes, fname, (wspec.get("change_summary") or ""), updated_doc

    # Surgical HTML edit for PDF (или конвертация DOCX -> HTML PDF при запросе)
    base_source = doc.get("source_html") or json.dumps(doc.get("structured") or {}, ensure_ascii=False)
    edit_prompt = (
        f"EXISTING DOCUMENT SOURCE:\n{base_source[:45000]}\n\n"
        f"USER'S REVISION REQUEST (language={lang}):\n\"{revision_request}\"\n\n"
        "Apply ONLY the user's requested edits cleanly while keeping all unchanged pages, styling, and content intact! "
        "Ensure valid A4 print HTML5+CSS3. Write `change_summary` in the user's language."
    )
    hobj: HtmlDocumentOutput = _gemini_generate_sync(
        _build_multimodal_contents(edit_prompt, ref_images),
        HTML_DOC_SYSTEM_PROMPT,
        schema_cls=HtmlDocumentOutput,
        temperature=0.2,
    )
    if req_fmt == "docx":
        # Если пользователь попросил и правку, и Word одновременно — конвертируем обновлённый HTML в WordDocumentSpec
        conv_p = (
            f"Convert this HTML document faithfully into a clean WordDocumentSpec (language={lang}):\n"
            f"{hobj.html_document[:35000]}"
        )
        wobj: WordDocumentSpec = _gemini_generate_sync(conv_p, WORD_DOC_SYSTEM_PROMPT, schema_cls=WordDocumentSpec, temperature=0.1)
        wspec = wobj.model_dump()
        file_bytes = render_word_spec_to_docx(wspec)
        updated_doc = update_family_document_sync(
            doc_id,
            version=new_ver,
            title=hobj.title or doc["title"],
            current_format="docx",
            page_count=max(1, int(hobj.page_count or doc["page_count"])),
            source_html=hobj.html_document,
            structured=wspec,
            prev_snapshot=prev_snap,
            edit_history=hist,
        )
        fname = f"{updated_doc['filename_base']}_v{new_ver}.docx"
        return file_bytes, fname, (hobj.change_summary or ""), updated_doc

    file_bytes = render_html_to_pdf_sync(hobj.html_document)
    updated_doc = update_family_document_sync(
        doc_id,
        version=new_ver,
        title=hobj.title or doc["title"],
        current_format="pdf",
        page_count=max(1, int(hobj.page_count or doc["page_count"])),
        source_html=hobj.html_document,
        prev_snapshot=prev_snap,
        edit_history=hist,
    )
    fname = f"{updated_doc['filename_base']}_v{new_ver}.pdf"
    return file_bytes, fname, (hobj.change_summary or ""), updated_doc


def convert_document_format_sync(doc_id: str, target_format: Literal["pdf", "docx"]) -> tuple[bytes, str, dict[str, Any]]:
    """Переключает формат уже готового документа (PDF <-> Word .docx) без потери содержания."""
    doc = get_family_document_sync(doc_id)
    if not doc:
        raise ValueError("Документ не найден.")

    lang = doc.get("language") or "kk"
    ver = int(doc.get("version") or 1)

    if doc["doc_kind"] == "crossword" and isinstance(doc.get("structured"), dict):
        spec = doc["structured"]
        if target_format == "docx":
            data = render_crossword_booklet_docx(spec)
        else:
            html_src = doc.get("source_html") or render_crossword_booklet_html(spec)
            data = render_html_to_pdf_sync(html_src)
        updated = update_family_document_sync(doc_id, current_format=target_format)
        return data, f"{updated['filename_base']}_v{ver}.{target_format}", updated

    if target_format == "docx":
        if isinstance(doc.get("structured"), dict) and doc["structured"].get("blocks"):
            data = render_word_spec_to_docx(doc["structured"])
            updated = update_family_document_sync(doc_id, current_format="docx")
            return data, f"{updated['filename_base']}_v{ver}.docx", updated
        conv_p = (
            f"Convert this HTML document faithfully into a structured WordDocumentSpec (language={lang}), "
            f"preserving ALL titles, paragraphs, lists, tables, and page breaks:\n{(doc.get('source_html') or '')[:40000]}"
        )
        wobj: WordDocumentSpec = _gemini_generate_sync(conv_p, WORD_DOC_SYSTEM_PROMPT, schema_cls=WordDocumentSpec, temperature=0.1)
        wspec = wobj.model_dump()
        data = render_word_spec_to_docx(wspec)
        updated = update_family_document_sync(doc_id, current_format="docx", structured=wspec)
        return data, f"{updated['filename_base']}_v{ver}.docx", updated

    # target_format == "pdf"
    if doc.get("source_html"):
        data = render_html_to_pdf_sync(doc["source_html"])
        updated = update_family_document_sync(doc_id, current_format="pdf")
        return data, f"{updated['filename_base']}_v{ver}.pdf", updated

    conv_p = (
        f"Convert this structured WordDocumentSpec into a gorgeous print-ready A4 HTML5+CSS3 document (language={lang}):\n"
        f"{json.dumps(doc.get('structured') or {}, ensure_ascii=False)[:35000]}"
    )
    hobj: HtmlDocumentOutput = _gemini_generate_sync(conv_p, HTML_DOC_SYSTEM_PROMPT, schema_cls=HtmlDocumentOutput, temperature=0.15)
    data = render_html_to_pdf_sync(hobj.html_document)
    updated = update_family_document_sync(doc_id, current_format="pdf", source_html=hobj.html_document)
    return data, f"{updated['filename_base']}_v{ver}.pdf", updated


def undo_document_revision_sync(doc_id: str) -> tuple[bytes, str, dict[str, Any]]:
    """Откатывает документ к предыдущей версии из prev_snapshot."""
    doc = get_family_document_sync(doc_id)
    if not doc or not isinstance(doc.get("prev_snapshot"), dict):
        raise ValueError("Нет предыдущей версии для отката.")
    snap = doc["prev_snapshot"]
    fmt = snap.get("current_format") or "pdf"
    ver = int(snap.get("version") or 1)

    if snap.get("doc_kind") == "crossword" and isinstance(snap.get("structured"), dict):
        data = render_crossword_booklet_docx(snap["structured"]) if fmt == "docx" else render_html_to_pdf_sync(snap["source_html"])
    elif fmt == "docx" and isinstance(snap.get("structured"), dict):
        data = render_word_spec_to_docx(snap["structured"])
    else:
        data = render_html_to_pdf_sync(snap.get("source_html") or "")

    restored = update_family_document_sync(
        doc_id,
        version=ver,
        title=snap.get("title") or doc["title"],
        doc_kind=snap.get("doc_kind") or doc["doc_kind"],
        current_format=fmt,
        page_count=int(snap.get("page_count") or 1),
        source_html=snap.get("source_html") or "",
        structured=snap.get("structured"),
        prev_snapshot=None,
    )
    return data, f"{restored['filename_base']}_v{ver}.{fmt}", restored
