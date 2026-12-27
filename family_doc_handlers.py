"""
family_doc_handlers.py
----------------------
Telethon-обработчики Студии документов для мамы / семьи:
- Управление доступом владельцем по @username: /addDocUser (/addMom), /delDocUser (/delMom), /listDocUsers (/listMom)
- Создание красивых PDF / Word документов с фото-референсами (1–10 фото) и голосом на казахском / русском
- Итеративные правки (кнопкой, реплаем на файл или естественным уточнением сразу после файла),
  смена формата PDF <-> Word в 1 клик, добавление страниц и откат (Undo).
"""

from __future__ import annotations

import asyncio
import datetime
import html
import io
import logging
import re
from typing import Any

from telethon import Button, events

from family_doc_studio import (
    add_family_doc_users,
    convert_document_format_sync,
    detect_language,
    detect_requested_format,
    detect_requested_pages,
    find_family_document_by_msg_sync,
    generate_document_sync,
    get_family_document_sync,
    get_latest_family_document_sync,
    is_family_doc_user,
    is_owner_id,
    list_family_doc_users,
    list_user_documents_sync,
    remove_family_doc_users,
    revise_document_sync,
    undo_document_revision_sync,
    update_family_document_sync,
)

logger = logging.getLogger(__name__)
_active_doc_jobs: set[int] = set()

_DOC_CREATION_TRIGGERS = (
    # Казахский
    "кроссворд", "сөзжұмбақ", "созжумбак", "жұмыс парағ", "сабақ жоспар", "қмж", "бжб", "тжб",
    "тапсырма", "мадақтама", "карточка", "кітапша", "шақыру", "тест ", "тестт", "оқыту үшін",
    "жасағым", "жасап бер", "құрастыр", "дайындап бер", "пдф", "ворд", "word", "docx", "pdf",
    # Русский / Английский
    "рабочий лист", "рабочие листы", "план урока", "конспект", "буклет", "грамот", "диплом",
    "сертификат", "анкет", "раскраск", "пропис", "реферат", "викторин", "задания для детей",
    "сделай документ", "создай документ", "сгенерируй документ", "сделай файл", "crossword", "worksheet",
)

_DOC_REVISION_TRIGGERS = (
    # Казахский
    "өзгерт", "ауыстыр", "түзет", "қос", "қосып", "алып таста", "өшір", "үлкейт", "кішірейт",
    "шрифт", "әріп", "түсін", "жауап", "бет ", "бетке", "тақырыб", "оңайлат", "қиындат",
    " ворд", " word", "docx", "pdf", "пдф", "қайта жаса", "сөзді",
    # Русский
    "исправ", "измен", "замен", "поменя", "убер", "удал", "добав", "увелич", "уменьш",
    "покрупнее", "помельче", "цвет", "ответ", "страниц", "заголов", "попроще", "посложнее",
    "переделай", "подправь", "слово", "пункт",
)


def looks_like_doc_studio_request(text: str) -> bool:
    low = f" {(text or '').strip().lower()} "
    return any(k in low for k in _DOC_CREATION_TRIGGERS)


def looks_like_doc_revision_text(text: str) -> bool:
    low = f" {(text or '').strip().lower()} "
    if len(low) > 450:
        return False
    return any(k in low for k in _DOC_REVISION_TRIGGERS)


def _is_pure_format_switch(text: str, current_fmt: str) -> str:
    """Если пользователь просит ТОЛЬКО перевести текущий файл в Word или PDF без правок текста."""
    low = (text or "").strip().lower()
    if len(low) > 60:
        return ""
    target = detect_requested_format(low, fallback="")
    if not target or target == current_fmt:
        return ""
    edit_words = ("өзгерт", "ауыстыр", "түзет", "қос", "алып", "исправ", "замен", "добав", "убер", "шрифт", "түс", "цвет")
    if any(w in low for w in edit_words):
        return ""
    return target


def _msg_texts(lang: str) -> dict[str, str]:
    if lang == "kk":
        return {
            "busy": "⏳ Алдыңғы құжат әлі дайындалып жатыр, бірнеше секунд күте тұрыңыз...",
            "making_pdf": "🎨 Сіздің сұранысыңыз бойынша әдемі PDF дайындап жатырмын (10–25 сек)...",
            "making_docx": "📝 Сіздің сұранысыңыз бойынша Word (.docx) құжатын дайындап жатырмын...",
            "revising": "✏️ Өзгерістеріңізді құжатқа енгізіп, жаңартылған нұсқасын дайындап жатырмын...",
            "converting": "🔄 Құжат форматын ауыстырып жатырмын...",
            "undoing": "↩️ Алдыңғы нұсқасына қайтарып жатырмын...",
            "done_hint": "💡 <i>Бірдеңе ұнамаса немесе өзгерткіңіз келсе, төмендегі «✏️ Өзгерту» батырмасын басыңыз немесе осы файлға жауап (Reply) ретінде жаза/айта салыңыз!</i>",
            "btn_edit": "✏️ Өзгерту",
            "btn_to_docx": "📄 Word (.docx) қылу",
            "btn_to_pdf": "📕 PDF қылу",
            "btn_addpage": "➕ Тағы бет қосу",
            "btn_undo": "↩️ Артқа қайтару",
            "btn_new": "🆕 Жаңа құжат",
            "ask_edit": "✏️ Не өзгерту керек екенін жазыңыз немесе дауыстық хабарлама жіберіңіз (мысалы: <i>«3-ші сөзді ауыстыршы»</i>, <i>«шрифтін үлкейтші»</i>, <i>«жасыл түс қылшы»</i>):",
            "ask_new": "🎨 Қандай құжат, кроссворд немесе тапсырма жасау керек? Мәтінмен, дауыспен немесе үлгі фотомен жібере салыңыз!",
            "pages": "бет",
        }
    return {
        "busy": "⏳ Предыдущий документ ещё собирается, подождите пару секунд...",
        "making_pdf": "🎨 Создаю красивый PDF-документ по вашему запросу (10–25 сек)...",
        "making_docx": "📝 Создаю редактируемый Word (.docx) документ по вашему запросу...",
        "revising": "✏️ Вношу ваши правки внутрь документа и собираю обновлённый файл...",
        "converting": "🔄 Конвертирую документ в другой формат...",
        "undoing": "↩️ Возвращаю предыдущую версию документа...",
        "done_hint": "💡 <i>Если что-то хочется поменять — нажмите «✏️ Исправить» или просто ответьте (Reply) на этот файл текстом/голосом!</i>",
        "btn_edit": "✏️ Исправить",
        "btn_to_docx": "📄 В Word (.docx)",
        "btn_to_pdf": "📕 В PDF",
        "btn_addpage": "➕ Ещё страницу",
        "btn_undo": "↩️ Отменить правку",
        "btn_new": "🆕 Новый документ",
        "ask_edit": "✏️ Напишите или скажите голосом, что именно поправить в файле (например: <i>«замени 3-е слово»</i>, <i>«сделай шрифт крупнее»</i>, <i>«убери страницу с ответами»</i>):",
        "ask_new": "🎨 Какой документ, кроссворд или рабочий лист нужно сделать? Просто напишите, скажите голосом или пришлите фото-примеры!",
        "pages": "стр.",
    }


def _make_doc_buttons(doc: dict[str, Any]) -> list:
    lang = doc.get("language") or "kk"
    t = _msg_texts(lang)
    did = doc["doc_id"]
    cur_fmt = doc.get("current_format") or "pdf"
    other_fmt = "docx" if cur_fmt == "pdf" else "pdf"
    conv_lbl = t["btn_to_docx"] if other_fmt == "docx" else t["btn_to_pdf"]

    row1 = [
        Button.inline(t["btn_edit"], data=f"fdoc:edit:{did}".encode()),
        Button.inline(conv_lbl, data=f"fdoc:convert:{did}:{other_fmt}".encode()),
    ]
    row2 = [
        Button.inline(t["btn_addpage"], data=f"fdoc:addpage:{did}".encode()),
    ]
    if doc.get("prev_snapshot"):
        row2.append(Button.inline(t["btn_undo"], data=f"fdoc:undo:{did}".encode()))
    else:
        row2.append(Button.inline(t["btn_new"], data=b"fdoc:new"))
    return [row1, row2]


async def _send_doc_file(
    client,
    chat_id: int,
    file_bytes: bytes,
    filename: str,
    doc: dict[str, Any],
    summary: str = "",
    reply_to: int | None = None,
):
    lang = doc.get("language") or "kk"
    t = _msg_texts(lang)
    ver = int(doc.get("version") or 1)
    pages = int(doc.get("page_count") or 1)
    title_safe = html.escape(doc.get("title") or filename)
    sum_line = f"\n📝 {html.escape(summary[:280])}" if summary and summary.strip() != (doc.get("title") or "").strip() else ""
    caption = (
        f"✅ <b>{title_safe}</b> (v{ver} · {pages} {t['pages']}){sum_line}\n\n"
        f"{t['done_hint']}"
    )

    fobj = io.BytesIO(file_bytes)
    fobj.name = filename
    sent = await client.send_file(
        chat_id,
        fobj,
        caption=caption,
        parse_mode="html",
        buttons=_make_doc_buttons(doc),
        reply_to=reply_to,
    )
    if sent and getattr(sent, "id", None):
        await asyncio.to_thread(update_family_document_sync, doc["doc_id"], last_message_id=int(sent.id))
    return sent


# ============================================================================
# Публичные точки входа для main.py (создание, фото-референсы, реплаи, правки)
# ============================================================================

async def run_doc_studio_create(
    client,
    event,
    uid: int,
    prompt_text: str,
    ref_images: list[bytes] | None = None,
    preferred_format: str = "",
    requested_pages: int = 0,
):
    lang = detect_language(prompt_text)
    t = _msg_texts(lang)
    if uid in _active_doc_jobs:
        await event.reply(t["busy"])
        return

    fmt = preferred_format or detect_requested_format(prompt_text, fallback="pdf")
    status = await event.reply(t["making_docx"] if fmt == "docx" else t["making_pdf"])
    _active_doc_jobs.add(uid)
    try:
        file_bytes, fname, summary, doc = await asyncio.to_thread(
            generate_document_sync,
            uid=uid,
            chat_id=event.chat_id,
            prompt_text=prompt_text,
            ref_images=ref_images,
            preferred_format=fmt,
            requested_pages=requested_pages or detect_requested_pages(prompt_text),
        )
        await _send_doc_file(client, event.chat_id, file_bytes, fname, doc, summary=summary, reply_to=event.id)
        try:
            await status.delete()
        except Exception:
            pass
    except Exception as ex:
        logger.exception("[DocStudio] create error: %s", ex)
        await status.edit(f"❌ Ошибка создания документа: <code>{html.escape(str(ex)[:350])}</code>", parse_mode="html")
    finally:
        _active_doc_jobs.discard(uid)


async def run_doc_studio_revise(
    client,
    event,
    uid: int,
    doc_id: str,
    revision_text: str,
    ref_images: list[bytes] | None = None,
):
    doc = await asyncio.to_thread(get_family_document_sync, doc_id)
    if not doc:
        await event.reply("⚠️ Документ не найден.")
        return

    lang = doc.get("language") or detect_language(revision_text)
    t = _msg_texts(lang)
    if uid in _active_doc_jobs:
        await event.reply(t["busy"])
        return

    pure_fmt = _is_pure_format_switch(revision_text, doc.get("current_format") or "pdf") if not ref_images else ""
    status = await event.reply(t["converting"] if pure_fmt else t["revising"])
    _active_doc_jobs.add(uid)
    try:
        if pure_fmt:
            file_bytes, fname, updated_doc = await asyncio.to_thread(convert_document_format_sync, doc_id, pure_fmt)
            summary = ""
        else:
            file_bytes, fname, summary, updated_doc = await asyncio.to_thread(
                revise_document_sync,
                doc_id=doc_id,
                revision_request=revision_text,
                ref_images=ref_images,
            )
        await _send_doc_file(client, event.chat_id, file_bytes, fname, updated_doc, summary=summary, reply_to=event.id)
        try:
            await status.delete()
        except Exception:
            pass
    except Exception as ex:
        logger.exception("[DocStudio] revise error: %s", ex)
        await status.edit(f"❌ Ошибка при обновлении файла: <code>{html.escape(str(ex)[:350])}</code>", parse_mode="html")
    finally:
        _active_doc_jobs.discard(uid)


async def try_handle_photo_batch_for_doc_studio(
    client,
    event,
    uid: int,
    sender,
    msgs: list,
    prompt_txt: str,
    user_states: dict,
) -> bool:
    """Перехватывает отправку 1–10 фото с подписью/голосом от мамы (или владельца) для генерации PDF/Word."""
    uname = getattr(sender, "username", None) if sender else None
    if not await asyncio.to_thread(is_family_doc_user, uid, uname):
        return False

    state = user_states.get(uid)
    is_editing_doc = isinstance(state, tuple) and len(state) >= 2 and state[0] == "waiting_for_doc_edit"

    if not is_editing_doc and not looks_like_doc_studio_request(prompt_txt):
        return False

    raw_images: list[bytes] = []
    for m in msgs[:8]:
        try:
            b = await m.download_media(file=bytes)
            if b:
                raw_images.append(b)
        except Exception:
            pass

    if is_editing_doc:
        doc_id = state[1]
        user_states.pop(uid, None)
        await run_doc_studio_revise(client, event, uid, doc_id, prompt_txt, ref_images=raw_images)
        return True

    await run_doc_studio_create(client, event, uid, prompt_txt, ref_images=raw_images)
    return True


async def try_handle_doc_reply_or_followup(client, event, uid: int, sender, text: str) -> bool:
    """
    Обрабатывает:
    1) Прямой Reply на отправленный Кристиной PDF/Word документ -> мгновенная правка/конвертация.
    2) Естественное уточнение в течение 25 минут после выдачи файла («3-ші сөзді ауыстыршы», «сделай шрифт крупнее»).
    """
    uname = getattr(sender, "username", None) if sender else None
    if not await asyncio.to_thread(is_family_doc_user, uid, uname):
        return False

    clean = (text or "").strip()
    if not clean or clean.startswith("/"):
        return False

    # 1. Прямой реплай на сообщение с документом
    if getattr(event, "is_reply", False):
        try:
            rmsg = await event.get_reply_message()
            if rmsg:
                replied_doc = await asyncio.to_thread(find_family_document_by_msg_sync, uid, int(rmsg.id))
                if replied_doc:
                    await run_doc_studio_revise(client, event, uid, replied_doc["doc_id"], clean)
                    return True
        except Exception:
            pass

    # 2. Недавний документ (< 25 мин) + явная просьба что-то подправить или сменить формат
    # Сначала проверяем текст без похода в БД, чтобы обычные сообщения («привет», «как дела») не трогали Postgres
    if not looks_like_doc_revision_text(clean):
        return False
    low = clean.lower()
    if any(k in low for k in ("жаңа ", "новый ", "новую ", "новое ", "другой ", "басқа тақырып")):
        return False
    try:
        latest = await asyncio.to_thread(get_latest_family_document_sync, uid)
    except Exception:
        return False
    if latest and latest.get("updated_at"):
        age_sec = (datetime.datetime.utcnow() - latest["updated_at"]).total_seconds()
        if age_sec <= 25 * 60:
            await run_doc_studio_revise(client, event, uid, latest["doc_id"], clean)
            return True

    return False


async def handle_family_doc_conversation_step(client, event, uid: int, state, user_states: dict) -> bool:
    if not state:
        return False

    # 1. Команды владельца (добавление / удаление пользователей по @username)
    if state == "waiting_for_add_doc_user" and is_owner_id(uid) and event.text:
        user_states.pop(uid, None)
        added = await asyncio.to_thread(add_family_doc_users, event.text)
        all_users = await asyncio.to_thread(list_family_doc_users)
        await event.reply(
            f"✅ Добавлены в Студию документов: <b>{html.escape(', '.join(added) if added else 'никто')}</b>\n\n"
            f"📋 <b>Доступ открыт для:</b>\n" + "\n".join(html.escape(u) for u in all_users),
            parse_mode="html",
        )
        return True

    if state == "waiting_for_del_doc_user" and is_owner_id(uid) and event.text:
        user_states.pop(uid, None)
        removed, not_found = await asyncio.to_thread(remove_family_doc_users, event.text)
        all_users = await asyncio.to_thread(list_family_doc_users)
        parts = []
        if removed:
            parts.append(f"🗑 Удалены: <b>{html.escape(', '.join(removed))}</b>")
        if not_found:
            parts.append(f"⚠️ Не найдены: {html.escape(', '.join(not_found))}")
        parts.append("\n📋 <b>Текущий список:</b>\n" + "\n".join(html.escape(u) for u in all_users))
        await event.reply("\n".join(parts), parse_mode="html")
        return True

    # 2. Диалог создания / правки документа (текст или голосовое!)
    is_new = state == "waiting_for_doc_new_prompt"
    is_edit = isinstance(state, tuple) and len(state) >= 2 and state[0] == "waiting_for_doc_edit"
    if not is_new and not is_edit:
        return False

    # Если прислали фото без текста, дадим основному хендлеру фото собрать батч и передать в try_handle_photo_batch_for_doc_studio
    if event.photo:
        return False

    txt = ""
    if event.text:
        txt = event.text.strip()
    elif event.message and event.message.voice:
        from llm import transcribe_voice
        vb = await event.message.download_media(file=bytes)
        if vb:
            txt = (await transcribe_voice(vb)).strip()

    if not txt:
        return False

    user_states.pop(uid, None)
    if is_new:
        await run_doc_studio_create(client, event, uid, txt)
        return True

    doc_id = state[1]
    await run_doc_studio_revise(client, event, uid, doc_id, txt)
    return True


def register_family_doc_handlers(client, user_states: dict) -> None:
    """Регистрирует /addDocUser, /delDocUser, /listDocUsers, /doc и callback-кнопки fdoc:*."""

    @client.on(events.NewMessage(pattern=r"(?i)^/(addDocUser|addMom|addFamily)(@\w+)?(?:\s+([\s\S]*))?$"))
    async def add_doc_user_cmd(e):
        if not is_owner_id(e.sender_id):
            return await e.reply("⛔ Эта команда доступна только владельцу бота.")
        arg = (e.pattern_match.group(3) or "").strip()
        if arg:
            added = await asyncio.to_thread(add_family_doc_users, arg)
            all_u = await asyncio.to_thread(list_family_doc_users)
            await e.reply(
                f"✅ Добавлены в Студию документов (PDF / Word / кроссворды): <b>{html.escape(', '.join(added) if added else 'никто')}</b>\n\n"
                f"📋 <b>Текущий список:</b>\n" + "\n".join(html.escape(u) for u in all_u),
                parse_mode="html",
            )
        else:
            user_states[e.sender_id] = "waiting_for_add_doc_user"
            all_u = await asyncio.to_thread(list_family_doc_users)
            await e.reply(
                "👩‍🏫 <b>Добавление доступа в Студию документов</b>\n\n"
                "📋 <b>Сейчас доступ есть у:</b>\n" + "\n".join(html.escape(u) for u in all_u) + "\n\n"
                "Пришли <code>@username</code> (или несколько через пробел), кому открыть доступ (или /cancel):",
                parse_mode="html",
            )

    @client.on(events.NewMessage(pattern=r"(?i)^/(delDocUser|delMom|delFamily)(@\w+)?(?:\s+([\s\S]*))?$"))
    async def del_doc_user_cmd(e):
        if not is_owner_id(e.sender_id):
            return await e.reply("⛔ Эта команда доступна только владельцу бота.")
        arg = (e.pattern_match.group(3) or "").strip()
        if arg:
            removed, not_found = await asyncio.to_thread(remove_family_doc_users, arg)
            all_u = await asyncio.to_thread(list_family_doc_users)
            parts = []
            if removed:
                parts.append(f"🗑 Удалены: <b>{html.escape(', '.join(removed))}</b>")
            if not_found:
                parts.append(f"⚠️ Не найдены: {html.escape(', '.join(not_found))}")
            parts.append("\n📋 <b>Текущий список:</b>\n" + "\n".join(html.escape(u) for u in all_u))
            await e.reply("\n".join(parts), parse_mode="html")
        else:
            user_states[e.sender_id] = "waiting_for_del_doc_user"
            all_u = await asyncio.to_thread(list_family_doc_users)
            await e.reply(
                "📋 <b>Сейчас доступ есть у:</b>\n" + "\n".join(html.escape(u) for u in all_u) + "\n\n"
                "Напиши <code>@username</code>, кого удалить (или /cancel):",
                parse_mode="html",
            )

    @client.on(events.NewMessage(pattern=r"(?i)^/(listDocUsers|listMom|listFamily)(@\w+)?(\s|$)"))
    async def list_doc_users_cmd(e):
        if not is_owner_id(e.sender_id):
            return await e.reply("⛔ Эта команда доступна только владельцу бота.")
        all_u = await asyncio.to_thread(list_family_doc_users)
        await e.reply(
            "👩‍🏫 <b>Пользователи Студии документов (PDF / Word / кроссворды):</b>\n"
            + "\n".join(html.escape(u) for u in all_u),
            parse_mode="html",
        )

    @client.on(events.NewMessage(pattern=r"(?i)^/(doc|studio|create)(@\w+)?(?:\s+([\s\S]*))?$"))
    async def doc_studio_cmd(e):
        sender = await e.get_sender()
        uname = getattr(sender, "username", None) if sender else None
        if not await asyncio.to_thread(is_family_doc_user, e.sender_id, uname):
            return await e.reply("⛔ Эта функция доступна только приглашённым пользователям.")
        arg = (e.pattern_match.group(3) or "").strip()
        if arg:
            await run_doc_studio_create(client, e, e.sender_id, arg)
            return

        recent = await asyncio.to_thread(list_user_documents_sync, e.sender_id, 4)
        lines = [
            "📚 <b>Құжаттар студиясы / Студия документов (PDF &amp; Word)</b>",
            "",
            "• 🇰🇿 <i>Қазақша немесе орысша жаза салыңыз (немесе дауыспен айтыңыз / үлгі фото жіберіңіз)</i> — кроссворд, жұмыс парағы, тест, сабақ жоспары (ҚМЖ/БЖБ) дайындап беремін.",
            "• ✏️ <i>Ұнамаған жерін түзету үшін</i> — файлға <b>Reply</b> жасап жазыңыз немесе <b>«✏️ Өзгерту»</b> батырмасын басыңыз.",
        ]
        if recent:
            lines.append("\n<b>Соңғы файлдар / Недавние:</b>")
            for r in recent:
                lines.append(
                    f"• <b>{html.escape(r['title'][:55])}</b> (v{r['version']} · {r['current_format'].upper()})"
                )
        btns = [
            [Button.inline("🆕 Жаңа құжат / Новый", data=b"fdoc:new")],
        ]
        if recent:
            btns.append([Button.inline(f"✏️ Соңғысын өзгерту ({recent[0]['title'][:20]})", data=f"fdoc:edit:{recent[0]['doc_id']}".encode())])
        await e.reply("\n".join(lines), parse_mode="html", buttons=btns)

    @client.on(events.CallbackQuery(pattern=rb"^fdoc:"))
    async def on_fdoc_callback(event):
        uid = event.sender_id
        sender = await event.get_sender()
        uname = getattr(sender, "username", None) if sender else None
        if not await asyncio.to_thread(is_family_doc_user, uid, uname):
            return await event.answer("⛔ Нет доступа.", alert=True)

        parts = event.data.decode("utf-8", errors="ignore").split(":")
        action = parts[1] if len(parts) > 1 else ""
        doc_id = parts[2] if len(parts) > 2 else ""

        if action == "new":
            user_states[uid] = "waiting_for_doc_new_prompt"
            await event.answer()
            await event.respond(
                "🎨 Қандай құжат, кроссворд немесе тапсырма жасайық? "
                "Мәтінмен, дауыспен немесе үлгі фотомен жібере салыңыз!\n"
                "<i>(Или напишите на русском, какой PDF / Word документ нужен)</i>",
                parse_mode="html",
            )
            return

        doc = await asyncio.to_thread(get_family_document_sync, doc_id)
        if not doc or int(doc["telegram_user_id"]) != int(uid):
            return await event.answer("⚠️ Құжат табылмады / Документ не найден.", alert=True)

        lang = doc.get("language") or "kk"
        t = _msg_texts(lang)

        if action == "edit":
            user_states[uid] = ("waiting_for_doc_edit", doc_id)
            await event.answer()
            await event.respond(t["ask_edit"], parse_mode="html")
            return

        if action == "convert" and len(parts) >= 4:
            target_fmt = "docx" if parts[3] == "docx" else "pdf"
            if uid in _active_doc_jobs:
                return await event.answer(t["busy"], alert=True)
            await event.answer(t["converting"])
            st = await event.respond(t["converting"])
            _active_doc_jobs.add(uid)
            try:
                data, fname, updated = await asyncio.to_thread(convert_document_format_sync, doc_id, target_fmt)
                await _send_doc_file(client, event.chat_id, data, fname, updated)
                try:
                    await st.delete()
                except Exception:
                    pass
            except Exception as ex:
                await st.edit(f"❌ Ошибка конвертации: <code>{html.escape(str(ex)[:300])}</code>", parse_mode="html")
            finally:
                _active_doc_jobs.discard(uid)
            return

        if action == "addpage":
            if uid in _active_doc_jobs:
                return await event.answer(t["busy"], alert=True)
            await event.answer()
            add_req = (
                "Осы стильде тағы 1 жаңа бет (жаңа тапсырмалар немесе жаңа кроссворд) қос, алдыңғы беттерді сақтап қал."
                if lang == "kk"
                else "Добавь ещё 1 новую страницу заданий/контента в том же стиле, полностью сохранив предыдущие страницы."
            )
            st = await event.respond(t["revising"])
            _active_doc_jobs.add(uid)
            try:
                data, fname, summary, updated = await asyncio.to_thread(
                    revise_document_sync, doc_id=doc_id, revision_request=add_req
                )
                await _send_doc_file(client, event.chat_id, data, fname, updated, summary=summary)
                try:
                    await st.delete()
                except Exception:
                    pass
            except Exception as ex:
                await st.edit(f"❌ Ошибка: <code>{html.escape(str(ex)[:300])}</code>", parse_mode="html")
            finally:
                _active_doc_jobs.discard(uid)
            return

        if action == "undo":
            if not doc.get("prev_snapshot"):
                return await event.answer("Алдыңғы нұсқа жоқ / Нет предыдущей версии.", alert=True)
            await event.answer(t["undoing"])
            st = await event.respond(t["undoing"])
            try:
                data, fname, restored = await asyncio.to_thread(undo_document_revision_sync, doc_id)
                await _send_doc_file(client, event.chat_id, data, fname, restored)
                try:
                    await st.delete()
                except Exception:
                    pass
            except Exception as ex:
                await st.edit(f"❌ Ошибка отката: <code>{html.escape(str(ex)[:300])}</code>", parse_mode="html")
            return
