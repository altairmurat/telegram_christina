import os, io, asyncio, base64, hashlib, hmac, html, secrets, json, re, time, urllib.parse, datetime
from collections import defaultdict
from email.message import EmailMessage
from fastapi import FastAPI, Header, HTTPException, Request as FastAPIRequest
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google.auth.exceptions import RefreshError
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from telethon import TelegramClient, events, Button, types, functions

from env import API_ID, API_HASH, BOT_TOKEN, GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, REDIRECT_URI, WEBAPP_URL
from database import SessionLocal, engine
import models
from llm import (
    ask_gemini, transcribe_voice, process_telegram_images, process_pdf_document,
    parse_user_intent, generate_email_text, generate_pdf_from_prompt,
    answer_with_group_context, detect_photo_video_intent,
    moderate_and_prepare_video_prompt
)
from dgist_bot_handlers import (
    register_dgist_handlers, handle_dgist_conversation_step,
    run_portal_check, remember_group_topic, is_active_group_topic
)
from event_registration import (
    register_event_handlers, handle_event_reg_conversation_step,
    scan_and_register_dinner_events, register_from_post_ref_or_url
)
from everytime_bot_handlers import (
    register_everytime_handlers, handle_everytime_conversation_step,
    run_everytime_command, handle_everytime_url_in_message
)
from group_memory import (
    record_group_message, search_group_messages, list_known_topics,
    format_messages_for_prompt, get_accessible_chat_ids_for_event
)
from google_calendar import (
    create_calendar_event, list_calendar_events, schedule_telegram_reminder,
    run_reminder_worker
)
from timezone_helper import (
    set_user_timezone, get_user_now,
    sync_google_calendar_timezone, resolve_timezone_name
)
from tg_formatter import safe_reply, safe_edit_message
from tts_helper import send_response_smart
from fal_video import (
    is_owner, is_video_admin, add_video_admins, remove_video_admins,
    list_video_admins, check_video_quota, record_video_generation,
    mark_generation_started, mark_generation_finished, _generate_video_fal_sync,
    check_hard_safety_filter, VIDEO_MODELS, DEFAULT_MODEL_KEY, DEFAULT_DURATION_SEC,
    set_admin_prefs, extract_hints_from_text
)
from agy_self_improve import execute_self_improvement_sync, rollback_github_branch
from instaswipe_handlers import (
    instaswipe_router, register_instaswipe_handlers,
    try_handle_instagram_file_upload, send_instaswipe_hub,
    handle_instaswipe_conversation_step
)

os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
app = FastAPI()
app.include_router(instaswipe_router)
client = TelegramClient('session_bot_korean', API_ID, API_HASH)

user_states, draft_cache, text_cache, pkce_store, video_job_cache = {}, {}, {}, {}, {}
BOT_USERNAME = ""  # заполняется в startup_event после client.start()
pending_photos, pending_captions, photo_tasks = defaultdict(list), {}, {}
pending_pdfs: dict[int, dict] = {}

# (chat_id получателя, message_id отправленного сообщения) -> sender_id автора /sendShak.
# ID сообщений уникальны только в пределах чата, поэтому ищем строго по паре (chat_id, message_id).
shak_cache: dict[tuple[int, int], int] = {}

# Ссылки на фоновые задачи, чтобы сборщик мусора не уничтожил их до завершения
_background_tasks: set[asyncio.Task] = set()

def spawn_background(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task

def record_shak_message(sender_id: int, recipient_chat_id: int, message_id: int):
    shak_cache[(recipient_chat_id, message_id)] = sender_id
    try:
        with SessionLocal() as db:
            db.add(models.ShakRelay(
                sender_id=sender_id,
                recipient_chat_id=recipient_chat_id,
                message_id=message_id,
                created_at=datetime.datetime.utcnow()
            ))
            db.commit()
    except Exception as ex:
        print(f"Error saving ShakRelay: {ex}")

def find_shak_sender(recipient_chat_id: int, message_id: int) -> int | None:
    if (recipient_chat_id, message_id) in shak_cache:
        return shak_cache[(recipient_chat_id, message_id)]
    try:
        with SessionLocal() as db:
            row = db.query(models.ShakRelay).filter_by(
                recipient_chat_id=recipient_chat_id,
                message_id=message_id
            ).first()
            if row:
                shak_cache[(recipient_chat_id, message_id)] = row.sender_id
                return row.sender_id
    except Exception as ex:
        print(f"Error finding ShakRelay: {ex}")
    return None

def find_recent_shak_sender_for_chat(chat_id: int) -> int | None:
    """Последний отправитель /sendShak, написавший именно в этот чат (только из кэша текущего процесса)."""
    owner = None
    for (cid, _mid), sid in shak_cache.items():
        if cid == chat_id:
            owner = sid
    return owner

def clear_shak_tracking_for_chat(chat_id: int):
    for k in [k for k in list(shak_cache.keys()) if k[0] == chat_id]:
        shak_cache.pop(k, None)
    try:
        with SessionLocal() as db:
            db.query(models.ShakRelay).filter_by(recipient_chat_id=chat_id).delete(synchronize_session=False)
            db.commit()
    except Exception as ex:
        print(f"Error clearing ShakRelay for chat {chat_id}: {ex}")

async def send_shak_message(event, sender_id: int, target_raw: str, text: str):
    target = target_raw.strip()
    if target.startswith("@"):
        target = target[1:]
    if target.isdigit() or (target.startswith("-") and target[1:].isdigit()):
        target = int(target)
    try:
        sent_msg = await client.send_message(target, text)
        record_shak_message(sender_id, sent_msg.chat_id, sent_msg.id)
        await event.reply(
            "✅ Сообщение отправлено!\n"
            "Когда пользователь ответит на него (Reply), его ответ сразу перешлётся тебе."
        )
    except Exception as ex:
        await event.reply(f"❌ Ошибка отправки: {ex}")

SCOPES = [
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.readonly"
]
CLIENT_CONFIG = {"web": {"client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
                         "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                         "token_uri": "https://oauth2.googleapis.com/token", "redirect_uris": [REDIRECT_URI]}}

def build_auth_url(user_id: int) -> str:
    flow = Flow.from_client_config(CLIENT_CONFIG, scopes=SCOPES, redirect_uri=REDIRECT_URI)
    ver = base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode()
    chal = base64.urlsafe_b64encode(hashlib.sha256(ver.encode()).digest()).rstrip(b"=").decode()
    # state = "<user_id>:<одноразовый nonce>": callback принимает только состояния, выданные ботом,
    # а несколько выданных ссылок не перетирают друг другу PKCE-verifier.
    state = f"{user_id}:{secrets.token_urlsafe(16)}"
    pkce_store[state] = ver
    url, _ = flow.authorization_url(access_type="offline", prompt="consent", state=state,
                                    code_challenge=chal, code_challenge_method="S256")
    return url

def delete_user_token(user_id: int):
    with SessionLocal() as db:
        acc = db.query(models.GoogleAccount).filter_by(telegram_user_id=user_id).first()
        if acc:
            acc.token_json = None
            db.commit()

def save_user_token(user_id: int, creds: Credentials):
    with SessionLocal() as db:
        acc = db.query(models.GoogleAccount).filter_by(telegram_user_id=user_id).first()
        if not acc:
            acc = models.GoogleAccount(telegram_user_id=user_id)
            db.add(acc)
        acc.token_json = creds.to_json()
        db.commit()

def load_user_creds(user_id: int) -> Credentials | None:
    with SessionLocal() as db:
        acc = db.query(models.GoogleAccount).filter_by(telegram_user_id=user_id).first()
        if not acc or not acc.token_json:
            return None
        creds = Credentials.from_authorized_user_info(json.loads(acc.token_json))
        if creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                acc.token_json = creds.to_json()
                db.commit()
            except RefreshError:
                delete_user_token(user_id)
                return None
        return creds

def get_gmail_client_for(user_id: int):
    creds = load_user_creds(user_id)
    return build("gmail", "v1", credentials=creds) if creds else None

@app.get("/gmail/callback")
async def gmail_callback(request: FastAPIRequest):
    try:
        state = request.query_params.get("state") or ""
        code_verifier = pkce_store.pop(state, None)
        if not code_verifier or not request.query_params.get("code"):
            return HTMLResponse("<h2>Ссылка авторизации устарела или недействительна. Запроси новую в боте через /connectgoogle.</h2>", status_code=400)
        user_id = int(state.split(":", 1)[0])
        flow = Flow.from_client_config(CLIENT_CONFIG, scopes=SCOPES, redirect_uri=REDIRECT_URI)
        flow.code_verifier = code_verifier
        await asyncio.to_thread(flow.fetch_token, code=request.query_params.get("code"))
        await asyncio.to_thread(save_user_token, user_id, flow.credentials)
        detected_tz = await asyncio.to_thread(sync_google_calendar_timezone, user_id, flow.credentials)
        tz_note = f"\n🌍 Часовой пояс календаря: **{detected_tz}** (настрой в любой момент через /tz)" if detected_tz else ""
        try: await client.send_message(user_id, f"✅ Google аккаунт (Календарь и Gmail) успешно подключён!{tz_note}\nМожешь просить меня записывать планы в календарь, напоминать о делах и писать письма.")
        except Exception: pass
        return HTMLResponse("<h2>Готово! Закрой эту вкладку и вернись в Telegram.</h2>")
    except Exception as e:
        print(f"Gmail OAuth callback error: {e}")
        return HTMLResponse(f"<h2>Ошибка: {html.escape(str(e))}</h2>", status_code=500)

def find_email_in_history(gmail, name: str) -> str | None:
    if not name or not name.strip(): return None
    first_name = name.strip().split()[0].lower()
    my_email = ""
    try: my_email = (gmail.users().getProfile(userId="me").execute().get("emailAddress") or "").lower()
    except Exception: pass
    try:
        res = gmail.users().messages().list(userId="me", q=f'"{name.strip()}"', maxResults=5).execute()
        for m in res.get("messages", []):
            msg = gmail.users().messages().get(userId="me", id=m["id"], format="metadata", metadataHeaders=["To", "From"]).execute()
            headers = {h["name"]: h["value"] for h in msg["payload"]["headers"]}
            for h in (headers.get("To", ""), headers.get("From", "")):
                if not h: continue
                if re.search(rf"\b{re.escape(first_name)}\b", h, re.IGNORECASE):
                    for em in re.findall(r"[\w.+-]+@[\w.-]+", h):
                        if em.lower() != my_email: return em
    except Exception: pass
    return None

def strip_bot_mentions(text: str | None) -> str:
    """Удаляет только упоминания бота (@bot_username), не трогая email адреса (например pr@dgist.ac.kr)."""
    if not text:
        return ""
    return re.sub(r"(?<![\w.+-])@\w+", "", text).strip()

def clean_email_address(raw: str | None) -> str:
    """Вытаскивает чистый валидный email без лишних пробелов, точек на конце и мусорных слов."""
    if not raw:
        return ""
    s = str(raw).strip()
    if s.lower() in ("none", "null", "undefined", "false"):
        return ""
    m = re.search(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", s)
    if not m:
        return ""
    return m.group(0).rstrip(".,;:!?'\"")

def create_gmail_draft(gmail, to: str, subject: str, body: str) -> str:
    clean_to = clean_email_address(to)
    if not clean_to:
        raise ValueError(f"Не указан корректный адрес получателя (email): '{to}'")
    msg = EmailMessage()
    msg['To'] = clean_to
    msg['Subject'] = (subject or "Без темы").strip()
    msg.set_content(body or "", charset='utf-8')
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    return gmail.users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()["id"]

def is_valid_webapp_url(url: str) -> bool:
    if not url: return False
    u = url.strip().lower()
    return u.startswith("https://") and "localhost" not in u and "127.0.0.1" not in u

def make_draft_keyboard(draft_id: str, message_id: int, user_id: int = 0):
    base_url = WEBAPP_URL.strip().rstrip("/")
    btns = [
        [Button.inline("✅ Отправить", f"send:{draft_id}"), Button.inline("❌ Отмена", f"cancel:{draft_id}")]
    ]
    if is_valid_webapp_url(base_url):
        q = f"draft_id={urllib.parse.quote(draft_id)}&message_id={message_id}" + (f"&user_id={user_id}" if user_id else "")
        btns.append([types.KeyboardButtonWebView("✏️ Изменить текст", f"{base_url}/webapp?{q}")])
    else:
        btns.append([Button.inline("✏️ Изменить текст", f"edit:{draft_id}:{message_id}")])
    return btns

async def apply_draft_update(draft_id: str, new_text: str, user_id: int, message_id: int = 0):
    text_cache[draft_id] = new_text
    uid = user_id or draft_cache.get(draft_id)
    gmail = await asyncio.to_thread(get_gmail_client_for, uid) if uid else None
    to_val, subj_val = "", "Без темы"
    if gmail:
        try:
            info = await asyncio.to_thread(gmail.users().drafts().get(userId="me", id=draft_id, format="full").execute)
            hdrs = info.get("message", {}).get("payload", {}).get("headers", [])
            to_val = next((h["value"] for h in hdrs if h.get("name", "").lower() == "to"), "")
            subj_val = next((h["value"] for h in hdrs if h.get("name", "").lower() == "subject"), "Без темы")
            msg = EmailMessage()
            clean_to = clean_email_address(to_val)
            if clean_to:
                msg['To'] = clean_to
            msg['Subject'] = subj_val
            msg.set_content(new_text, charset='utf-8')
            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
            await asyncio.to_thread(gmail.users().drafts().update(userId="me", id=draft_id, body={"message": {"raw": raw}}).execute)
        except Exception as e: print(f"Update draft error: {e}")
    if message_id != 0 and uid:
        try:
            btn = make_draft_keyboard(draft_id, message_id, uid)
            await client.edit_message(uid, message_id, f"📧 Черновик для {to_val}\n\nТема: {subj_val}\n\n{new_text}", buttons=btn)
        except Exception as e: print(f"Edit msg error: {e}")

async def send_draft_to_telegram(event, gmail, user_id: int, to: str, name: str, topic: str, s_name: str):
    clean_to = clean_email_address(to)
    if not clean_to:
        await safe_reply(event, f"⚠️ Не удалось определить корректный адрес почты ({to or 'не указан'}).")
        return
    subj, body = await generate_email_text(topic, name or clean_to, s_name)
    draft_id = await asyncio.to_thread(create_gmail_draft, gmail, clean_to, subj, body)
    draft_cache[draft_id], text_cache[draft_id] = user_id, body
    target_label = f"{name} ({clean_to})" if (name and name != clean_to) else clean_to
    txt = f"📧 Черновик для {target_label}\n\nТема: {subj}\n\n{body}"
    msg = await safe_reply(event, txt)
    try:
        await msg.edit(txt, buttons=make_draft_keyboard(draft_id, msg.id, user_id))
    except Exception:
        fallback_btns = [
            [Button.inline("✅ Отправить", f"send:{draft_id}"), Button.inline("❌ Отмена", f"cancel:{draft_id}")],
            [Button.inline("✏️ Изменить текст", f"edit:{draft_id}:{msg.id}")]
        ]
        await msg.edit(txt, buttons=fallback_btns)

def format_video_admin_panel(job: dict) -> str:
    m_key = job["model"]
    dur = job["duration"]
    m_info = VIDEO_MODELS.get(m_key, VIDEO_MODELS[DEFAULT_MODEL_KEY])
    mode_str = "📸 Фото → Видео" if job.get("image_bytes") else "📝 Текст → Видео"
    return (
        f"🎬 **Панель генерации видео (Режим Админа)**\n"
        f"🔹 **Тип:** {mode_str}\n"
        f"🔹 **Сюжет:** _{job['prompt_en'][:220]}_\n\n"
        f"🤖 **Модель:** **{m_info['title']}** ({m_info['price_hint']})\n"
        f"⏱ **Длительность:** **{dur} сек**\n\n"
        f"Выбери модель и время (секунды) ниже, затем нажми **«🚀 Сгенерировать»**:"
    )

def make_video_admin_keyboard(job_id: str, model_key: str, duration_sec: int):
    model_keys = list(VIDEO_MODELS.keys())
    rows = []
    # Кнопки выбора модели (по 2 в ряд)
    for i in range(0, len(model_keys), 2):
        row = []
        for mk in model_keys[i:i + 2]:
            short_lbl = VIDEO_MODELS[mk]["short"]
            prefix = "✅ " if mk == model_key else ""
            row.append(Button.inline(f"{prefix}{short_lbl}", f"vmod:{job_id}:{mk}"))
        rows.append(row)

    # Кнопки выбора длительности (секунды), поддерживаемые выбранной моделью
    allowed_durs = VIDEO_MODELS.get(model_key, VIDEO_MODELS[DEFAULT_MODEL_KEY])["durations"]
    dur_row = []
    for d in allowed_durs:
        prefix = "✅ " if int(d) == int(duration_sec) else ""
        dur_row.append(Button.inline(f"{prefix}{d} сек", f"vdur:{job_id}:{d}"))
    rows.append(dur_row)

    # Кнопки запуска и отмены
    rows.append([
        Button.inline("🚀 Сгенерировать видео", f"vrun:{job_id}"),
        Button.inline("❌ Отмена", f"vcancel:{job_id}"),
    ])
    return rows

async def handle_video_generation(
    event,
    user_id: int,
    username: str | None,
    user_text: str,
    prompt_en: str = "",
    image_bytes: bytes | None = None
):
    # 1. Быстрая жёсткая проверка текста по чёрному списку до любых запросов
    safe_txt, block_msg = check_hard_safety_filter(user_text)
    if not safe_txt:
        await event.reply(block_msg)
        return
    safe_en, block_msg_en = check_hard_safety_filter(prompt_en)
    if not safe_en:
        await event.reply(block_msg_en)
        return

    # 2. Проверка прав админа и суточного лимита
    is_adm = await asyncio.to_thread(is_video_admin, user_id, username)
    allowed, err_msg = await asyncio.to_thread(check_video_quota, user_id, username)
    if not allowed:
        await event.reply(err_msg)
        return

    status = await event.reply(
        "🎬 Подготавливаю панель генерации..." if is_adm
        else "🎬 Проверяю запрос и генерирую 1-секундное видео (~15–35 секунд)..."
    )

    try:
        # 3. ИИ-модерация безопасности идеи и прикреплённого фото (если есть) до отправки в fal.ai
        is_safe, final_prompt_en, reject_reason = await moderate_and_prepare_video_prompt(
            user_text, prompt_en, image_bytes=image_bytes
        )
        if not is_safe:
            await status.edit(reject_reason)
            return

        # Повторная проверка итогового промпта по стоп-словам
        safe_final, block_final = check_hard_safety_filter(final_prompt_en)
        if not safe_final:
            await status.edit(block_final)
            return

        # 4А. Если это АДМИН — открываем интерактивное меню выбора модели и секунд
        if is_adm:
            m_hint, d_hint = extract_hints_from_text(user_text)
            prefs = set_admin_prefs(user_id, m_hint, d_hint)
            job_id = secrets.token_hex(4)
            job = {
                "user_id": user_id,
                "username": username,
                "chat_id": event.chat_id,
                "reply_to": event.id,
                "user_text": user_text,
                "prompt_en": final_prompt_en,
                "image_bytes": image_bytes,
                "model": prefs["model"],
                "duration": prefs["duration"],
            }
            video_job_cache[job_id] = job
            panel_txt = format_video_admin_panel(job)
            kb = make_video_admin_keyboard(job_id, job["model"], job["duration"])
            await status.edit(panel_txt, buttons=kb)
            return

        # 4Б. Если это ОБЫЧНЫЙ ПОЛЬЗОВАТЕЛЬ — строго 1 секунда на самой слабой модели без выбора
        mark_generation_started(user_id)
        try:
            vid_bytes = await asyncio.to_thread(
                _generate_video_fal_sync,
                final_prompt_en,
                image_bytes,
                DEFAULT_MODEL_KEY,
                DEFAULT_DURATION_SEC,
                False,
            )
            await asyncio.to_thread(record_video_generation, user_id, username, user_text)

            vid_file = io.BytesIO(vid_bytes)
            vid_file.name = "video.mp4"
            await client.send_file(
                event.chat_id,
                vid_file,
                caption="🎬 Готово! Вот твоё видео.",
                reply_to=event.id,
                supports_streaming=True,
            )
            await status.delete()
        finally:
            mark_generation_finished(user_id)
    except Exception as ex:
        await status.edit(f"❌ Не удалось сгенерировать видео: {ex}")

def _is_calendar_api_disabled_error(err_str: str) -> bool:
    return "disabled" in err_str or "not been used in project" in err_str or "accessnotconfigured" in err_str

CALENDAR_API_DISABLED_TEXT = (
    "❌ **Google Calendar API не включён в твоём Google Cloud!**\n\n"
    "Перейди по ссылке и нажми кнопку **«Включить» (Enable)**:\n"
    "👉 https://console.cloud.google.com/apis/library/calendar-json.googleapis.com\n\n"
)

async def show_calendar_events(event, user_id: int, creds):
    """Выводит ближайшие события Google Календаря (общая логика для /calendar и запроса «что у меня по планам?»)."""
    status_list = await event.reply("📅 Загружаю события из Google Календаря...")
    try:
        events_list = await asyncio.to_thread(list_calendar_events, creds, 10)
        if not events_list:
            await status_list.edit("📅 На ближайшее время событий в твоём Google Календаре не найдено.")
            return
        lines = ["📅 **Твои ближайшие планы в Google Календаре:**\n"]
        for idx, ev in enumerate(events_list, 1):
            badge = "🔥 [Важно] " if ev.get("is_important") else ""
            st = ev.get("start") or ""
            if "T" in st:
                d_part, t_part = st.split("T", 1)
                st_clean = f"{d_part[5:]} в {t_part[:5]}"
            else:
                st_clean = st
            lines.append(f"{idx}. {badge}**{ev.get('summary') or 'Без названия'}** — {st_clean}")
            if ev.get("link"):
                lines.append(f"   🔗 [Открыть]({ev['link']})")
        await status_list.edit("\n".join(lines), link_preview=False)
    except Exception as ex:
        err_str = str(ex).lower()
        if _is_calendar_api_disabled_error(err_str):
            await status_list.edit(CALENDAR_API_DISABLED_TEXT + "После включения просто нажми /calendar снова (переподключать не нужно)!")
        elif "insufficient" in err_str or "invalid_grant" in err_str:
            await asyncio.to_thread(delete_user_token, user_id)
            await status_list.edit(f"⚠️ Нужно обновить доступ к Google Календарю: {build_auth_url(user_id)}")
        else:
            await status_list.edit(f"❌ Ошибка получения событий: {ex}")

async def try_handle_email_intent(event, user_id: int, text: str) -> bool:
    if await handle_everytime_url_in_message(event, text):
        return True
    m_gf = re.search(r"https?://(?:docs\.google\.com/forms/[^\s<>\"')\]}]+|forms\.gle/[^\s<>\"')\]}]+)", text or "", re.I)
    if m_gf:
        await register_from_post_ref_or_url(client, event, user_id, user_states, form_url=m_gf.group(0).rstrip(".,;:!?"))
        return True
    intent = await parse_user_intent(text, user_id=user_id)
    if intent.is_instagram and intent.instagram_action != "query":
        await send_instaswipe_hub(client, event, user_id, user_states)
        return True

    if intent.is_event_register:
        if intent.event_scan_dinner and not intent.event_form_url and not intent.event_post_ref:
            await scan_and_register_dinner_events(client, event, user_id, user_states)
        else:
            await register_from_post_ref_or_url(
                client, event, user_id, user_states,
                post_ref=intent.event_post_ref or text,
                form_url=intent.event_form_url,
            )
        return True

    if intent.is_video:
        sender = await event.get_sender()
        uname = getattr(sender, "username", None) if sender else None
        await handle_video_generation(event, user_id, uname, text, prompt_en=intent.video_prompt_en)
        return True

    if intent.is_portal:
        if not is_owner(user_id):
            await event.reply("⛔ Проверка и парсинг портала DGIST доступны только создателю бота.")
            return True
        await run_portal_check(event)
        return True

    if intent.is_everytime:
        q = (intent.everytime_query or "").strip()
        await run_everytime_command(event, mode="custom" if q else "keywords", custom_query=q)
        return True

    if intent.is_group_query:
        allowed_cids = await get_accessible_chat_ids_for_event(client, event)
        if not allowed_cids:
            await event.reply(
                "⛔ У тебя нет доступа к топикам и сообщениям закрытых групп, в которых ты не состоишь."
            )
            return True

        msgs = await asyncio.to_thread(
            search_group_messages,
            query=intent.group_search_query or text,
            topic_name=intent.group_topic_name,
            chat_id=allowed_cids,
            limit=30
        )
        if not msgs and intent.group_topic_name:
            # Если по конкретному названию не нашлось, берем последние сообщения только из доступных пользователю групп
            msgs = await asyncio.to_thread(search_group_messages, chat_id=allowed_cids, limit=25)

        if not msgs:
            known = await asyncio.to_thread(list_known_topics, allowed_cids)
            if not known:
                await event.reply(
                    "🔍 Я пока не сохранила сообщений из доступных тебе групп."
                )
            else:
                top_names = ", ".join([f"«{t['topic_title']}»" for t in known])
                await event.reply(
                    f"🔍 Я не нашла сообщений по этому вопросу.\n"
                    f"Доступные тебе топики в группе: {top_names}."
                )
            return True

        ctx = format_messages_for_prompt(msgs)
        ans = await answer_with_group_context(text, ctx, user_id=user_id)
        await send_response_smart(client, event, ans)
        return True

    if intent.is_pdf:
        status = await event.reply("📄 Генерирую PDF-файл, подожди пару секунд...")
        try:
            pdf_prompt = text
            if "групп" in text.lower() or "топик" in text.lower() or intent.group_topic_name:
                allowed_cids = await get_accessible_chat_ids_for_event(client, event)
                msgs = await asyncio.to_thread(search_group_messages, topic_name=intent.group_topic_name, chat_id=allowed_cids, limit=20) if allowed_cids else []
                if msgs:
                    pdf_prompt += f"\n\nДанные из сообщений группы:\n{format_messages_for_prompt(msgs)}"
            pdf_bytes = await generate_pdf_from_prompt(pdf_prompt, user_id=user_id)
            fname = (intent.pdf_filename or "document.pdf").strip()
            if not fname.lower().endswith(".pdf"): fname += ".pdf"
            pdf_file = io.BytesIO(pdf_bytes)
            pdf_file.name = fname
            await client.send_file(event.chat_id, pdf_file, caption=f"✅ Готово! Документ: **{fname}**", reply_to=event.id)
            await status.delete()
        except Exception as ex:
            await status.edit(f"❌ Не удалось сгенерировать PDF: {ex}")
        return True

    if intent.is_calendar:
        creds = await asyncio.to_thread(load_user_creds, user_id)
        if not creds:
            await event.reply(
                f"📅 Для работы с Google Календарём сначала подключи Google аккаунт:\n{build_auth_url(user_id)}"
            )
            return True

        if intent.calendar_action == "list":
            await show_calendar_events(event, user_id, creds)
            return True

        # calendar_action == "create"
        summary = intent.calendar_summary or "Новая задача"
        start_iso = intent.calendar_start_iso
        now_dt, tz_name, offset_str = get_user_now(user_id)
        if not start_iso:
            start_iso = (now_dt + datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:00:00")

        # Определяем, просит ли пользователь прямое напоминание к конкретному моменту ("напомни через 30 минут", "напомни в 23:30")
        low_txt = text.lower()
        is_direct_reminder = (
            (intent.reminder_minutes is not None and 0 in intent.reminder_minutes)
            or ("через " in low_txt and "за " not in low_txt)
            or ("напомни" in low_txt and "за " not in low_txt and not intent.is_important)
        )
        if is_direct_reminder:
            mins_before = 0
            cal_rem_list = [0]
        else:
            mins_before = 30 if intent.is_important else 15
            cal_rem_list = intent.reminder_minutes or [mins_before]

        status_msg = await event.reply("📅 Записываю событие в Google Календарь...")
        try:
            created_event = await asyncio.to_thread(
                create_calendar_event,
                creds,
                summary,
                start_iso,
                intent.calendar_end_iso,
                intent.calendar_description,
                intent.is_important,
                cal_rem_list,
                tz_name
            )
            event_link = created_event.get("htmlLink", "")

            # Планируем прямое напоминание в Telegram
            await asyncio.to_thread(
                schedule_telegram_reminder,
                telegram_user_id=user_id,
                title=summary,
                start_iso=start_iso,
                is_important=intent.is_important,
                event_id=created_event.get("id"),
                minutes_before=mins_before,
                tz_name=tz_name
            )

            priority_str = "🔥 **Очень важно (Высокий приоритет)**" if intent.is_important else "Обычный"
            clean_iso = start_iso.split("+")[0].split("Z")[0]
            time_display = clean_iso.replace("T", " в ")[:18]
            hh_mm = clean_iso.split("T")[1][:5] if "T" in clean_iso else time_display

            if mins_before == 0:
                remind_line = f"ровно в **{hh_mm}** (push + сообщение в Telegram)"
            elif intent.is_important:
                remind_line = f"за 10, 30 и 60 мин (email + push) + в Telegram за {mins_before} мин"
            else:
                remind_line = f"за {mins_before} мин (push) + в Telegram за {mins_before} мин"

            resp_text = (
                f"✅ **Событие добавлено в Google Календарь!**\n\n"
                f"📌 **Задача:** {summary}\n"
                f"🕒 **Время:** {time_display}\n"
                f"⚡ **Приоритет:** {priority_str}\n"
                f"🔔 **Напоминания:** {remind_line}"
            )
            btns = []
            if event_link:
                btns.append([Button.url("📅 Открыть в Календаре", event_link)])
            await status_msg.edit(resp_text, buttons=btns if btns else None, link_preview=False)
        except Exception as ex:
            err_str = str(ex).lower()
            if _is_calendar_api_disabled_error(err_str):
                await status_msg.edit(
                    CALENDAR_API_DISABLED_TEXT
                    + "После включения просто напиши мне свои планы ещё раз (аккаунт заново подключать не нужно)!"
                )
            elif "insufficient" in err_str or "invalid_grant" in err_str:
                delete_user_token(user_id)
                await status_msg.edit(f"⚠️ Нужно обновить доступ к Google Календарю: {build_auth_url(user_id)}")
            else:
                await status_msg.edit(f"❌ Ошибка добавления в календарь: {ex}")
        return True

    if not intent.is_email: return False
    gmail = await asyncio.to_thread(get_gmail_client_for, user_id)
    if not gmail:
        await event.reply(f"Сначала подключи Gmail: {build_auth_url(user_id)}")
        return True
    try:
        topic_text = intent.topic
        if "групп" in text.lower() or "топик" in text.lower() or intent.group_topic_name:
            allowed_cids = await get_accessible_chat_ids_for_event(client, event)
            msgs = await asyncio.to_thread(search_group_messages, topic_name=intent.group_topic_name, chat_id=allowed_cids, limit=15) if allowed_cids else []
            if msgs:
                topic_text += f"\n\nДанные из группы:\n{format_messages_for_prompt(msgs)}"
        # Сначала ищем прямой email прямо в тексте запроса или в структурированном выводе Gemini
        explicit_em = clean_email_address(text)
        intent_em = clean_email_address(intent.recipient_email)
        em = explicit_em or intent_em

        # Если явного email нет, пробуем найти контакт в истории отправленных/полученных писем
        if not em and intent.recipient_name:
            candidate = await asyncio.to_thread(find_email_in_history, gmail, intent.recipient_name)
            em = clean_email_address(candidate)

        if not em:
            target_name = intent.recipient_name or "получателя"
            user_states[user_id] = ("waiting_for_manual_email", target_name, topic_text, intent.sender_name)
            await event.reply(f"Не нашла email для {target_name}. Пришли его почту одним сообщением (или /cancel):")
            return True

        rec_name = intent.recipient_name if (intent.recipient_name and intent.recipient_name != em) else em
        await send_draft_to_telegram(event, gmail, user_id, em, rec_name, topic_text, intent.sender_name)
    except RefreshError:
        delete_user_token(user_id)
        await safe_reply(event, f"⚠️ Токен Gmail истёк: {build_auth_url(user_id)}")
    except Exception as ex:
        err_text = str(ex)
        if "Invalid To header" in err_text:
            await safe_reply(event, "❌ Неверный формат адреса получателя (email). Проверь правильность адреса почты.")
        else:
            await safe_reply(event, f"❌ Ошибка при создании черновика: {ex}")
    return True

@client.on(events.CallbackQuery)
async def on_callback(event):
    data = event.data.decode("utf-8", errors="ignore")
    if ":" not in data: return
    parts = data.split(":")
    action, arg1 = parts[0], parts[1] if len(parts) > 1 else ""

    # Кнопки пагинации журналов DGIST, Everytime, автоподачи на лекции и InstaSwipe обрабатываются в своих модулях
    if action in ("dgmag", "etmag", "evreg", "igvault"):
        return

    # Выбор часового пояса
    if action == "settz":
        target_tz = arg1
        await asyncio.to_thread(set_user_timezone, event.sender_id, target_tz)
        panel_txt, panel_btns = format_timezone_panel(event.sender_id)
        try:
            await event.edit(f"✅ **Часовой пояс успешно сохранён!**\n\n{panel_txt}", buttons=panel_btns)
        except Exception:
            pass
        await event.answer("Часовой пояс обновлен!")
        return

    # Кнопки Antigravity (выход из режима и откат коммита)
    if action == "agyexit":
        if not is_owner(event.sender_id):
            return await event.answer("⛔ Доступно только владельцу бота.", alert=True)
        user_states.pop(event.sender_id, None)
        await event.answer("Режим Antigravity выключен")
        return await event.edit("🔌 **Режим Antigravity выключен.** Я снова в обычном режиме!", buttons=None)

    if action == "agyrb":
        if not is_owner(event.sender_id):
            return await event.answer("⛔ Доступно только владельцу бота.", alert=True)
        target_sha = arg1
        await event.edit(f"⏪ **Откатываю изменения в GitHub к коммиту `{target_sha[:7]}`...**", buttons=None)
        try:
            rb_res = await asyncio.to_thread(rollback_github_branch, target_sha)
            new_sha = rb_res["new_commit_sha"]
            await event.edit(
                f"✅ **Откат успешно выполнен и запушен в GitHub!**\n"
                f"🔗 Возвращено состояние коммита `{target_sha[:7]}` (новый коммит: `{new_sha[:7]}`).\n"
                f"⏳ Render автоматически перезапустит бота через ~1–2 минуты."
            )
        except Exception as ex:
            await event.edit(f"❌ Ошибка при откате коммита: {ex}")
        return

    # Обработка кнопок админ-панели генерации видео
    if action in ("vmod", "vdur", "vrun", "vcancel"):
        job_id = arg1
        job = video_job_cache.get(job_id)
        if not job:
            return await event.answer("⚠️ Эта панель устарела или уже запущена.", alert=True)

        sender = await event.get_sender()
        uname = getattr(sender, "username", None) if sender else None
        is_adm = await asyncio.to_thread(is_video_admin, event.sender_id, uname)
        if not is_adm:
            return await event.answer("⛔ Выбор модели и длительности доступен только админам!", alert=True)

        if action == "vcancel":
            video_job_cache.pop(job_id, None)
            return await event.edit("❌ Генерация видео отменена.", buttons=None)

        if action == "vmod" and len(parts) > 2:
            new_model = parts[2]
            prefs = set_admin_prefs(event.sender_id, model_key=new_model)
            job["model"] = prefs["model"]
            job["duration"] = prefs["duration"]
            return await event.edit(
                format_video_admin_panel(job),
                buttons=make_video_admin_keyboard(job_id, job["model"], job["duration"])
            )

        if action == "vdur" and len(parts) > 2 and parts[2].isdigit():
            new_dur = int(parts[2])
            prefs = set_admin_prefs(event.sender_id, duration=new_dur)
            job["duration"] = prefs["duration"]
            return await event.edit(
                format_video_admin_panel(job),
                buttons=make_video_admin_keyboard(job_id, job["model"], job["duration"])
            )

        if action == "vrun":
            video_job_cache.pop(job_id, None)
            m_key = job["model"]
            dur = job["duration"]
            m_title = VIDEO_MODELS.get(m_key, VIDEO_MODELS[DEFAULT_MODEL_KEY])["short"]
            mark_generation_started(job["user_id"])
            await event.edit(
                f"🎬 **Генерирую видео...**\n"
                f"🤖 Модель: **{m_title}**\n"
                f"⏱ Длительность: **{dur} сек**\n\n"
                f"⏳ Подожди немного (~15–60 секунд)...",
                buttons=None
            )
            try:
                vid_bytes = await asyncio.to_thread(
                    _generate_video_fal_sync,
                    job["prompt_en"],
                    job.get("image_bytes"),
                    m_key,
                    dur,
                    True,
                )
                await asyncio.to_thread(
                    record_video_generation,
                    job["user_id"],
                    job.get("username"),
                    job["user_text"]
                )
                vid_file = io.BytesIO(vid_bytes)
                vid_file.name = "video.mp4"
                await client.send_file(
                    job["chat_id"],
                    vid_file,
                    caption=f"🎬 Готово! (**{m_title}**, **{dur} сек**)",
                    reply_to=job["reply_to"],
                    supports_streaming=True,
                )
                await event.delete()
            except Exception as ex:
                await event.edit(f"❌ Не удалось сгенерировать видео: {ex}", buttons=None)
            finally:
                mark_generation_finished(job["user_id"])
            return

    if action not in ("send", "cancel", "edit"):
        return
    draft_id = arg1
    msg_id = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else (event.message_id or 0)
    owner_id = draft_cache.get(draft_id)
    if owner_id is not None and owner_id != event.sender_id:
        return await event.answer("⛔ Это не твой черновик.", alert=True)
    uid = event.sender_id
    if action == "edit":
        user_states[uid] = ("waiting_for_draft_text", draft_id, msg_id)
        return await event.respond("✏️ Пришли новый текст для этого письма (или напиши /cancel):")
    gmail = await asyncio.to_thread(get_gmail_client_for, uid) if uid else None
    if not gmail:
        return await event.edit(f"❌ Gmail не подключён. Авторизуйся: {build_auth_url(uid)}")
    try:
        if action == "send":
            await asyncio.to_thread(gmail.users().drafts().send(userId="me", body={"id": draft_id}).execute)
            await event.edit("✅ Отправлено")
        elif action == "cancel":
            await asyncio.to_thread(gmail.users().drafts().delete(userId="me", id=draft_id).execute)
            await event.edit("❌ Отменено")
    except Exception as e:
        await event.edit("⚠️ Черновик уже отправлен или удалён." if "404" in str(e) else f"Ошибка: {e}")
    finally:
        if action in ("send", "cancel"):
            draft_cache.pop(draft_id, None)
            text_cache.pop(draft_id, None)

@app.on_event("startup")
async def startup_event():
    try: models.Base.metadata.create_all(bind=engine)
    except Exception as e: print(f"DB init error: {e}")
    register_dgist_handlers(client, user_states)
    register_event_handlers(client, user_states)
    register_instaswipe_handlers(client, user_states)
    register_everytime_handlers(client, user_states)
    await client.start(bot_token=BOT_TOKEN)
    global BOT_USERNAME
    try:
        me = await client.get_me()
        BOT_USERNAME = (getattr(me, "username", "") or "").lower()
    except Exception as e:
        print(f"get_me error: {e}")
    spawn_background(run_reminder_worker(client))
    try:
        await client(functions.bots.SetBotCommandsRequest(
            scope=types.BotCommandScopeDefault(),
            lang_code="",
            commands=[
                types.BotCommand("help", "Все возможности и команды"),
                types.BotCommand("dinner", "Найти лекции с бесплатным ужином и подать заявку"),
                types.BotCommand("register", "Автозаполнение формы Google Forms или поста DGIST"),
                types.BotCommand("myprofile", "Мои данные для автозаполнения форм"),
                types.BotCommand("insta", "InstaSwipe: чекер невзаимных подписок + Tinder Mini App"),
                types.BotCommand("connectig", "Подключить облачную авто-отписку Instagram (sessionid)"),
                types.BotCommand("everytime", "Журнал постов DGIST Everytime с переводом"),
                types.BotCommand("etkeywords", "Ключевые слова для фильтра Everytime"),
                types.BotCommand("connecteverytime", "Подключить DGIST Everytime"),
                types.BotCommand("checkportal", "Проверить объявления DGIST (Owner)"),
                types.BotCommand("connectmyportal", "Подключить портал DGIST"),
                types.BotCommand("disconnectportal", "Отключить портал DGIST"),
                types.BotCommand("calendar", "Ближайшие планы в Google Календаре"),
                types.BotCommand("timezone", "Настроить часовой пояс (Корея, Казахстан, РФ и др.)"),
                types.BotCommand("connectgoogle", "Подключить Google (Календарь и Gmail)"),
                types.BotCommand("topics", "Список отслеживаемых топиков"),
                types.BotCommand("antigravity", "Режим самоулучшения Antigravity (Owner)"),
                types.BotCommand("cancel", "Отменить действие"),
            ]
        ))
    except Exception as e:
        print(f"Set commands error: {e}")
    spawn_background(client.run_until_disconnected())

@app.on_event("shutdown")
async def shutdown_event():
    await client.disconnect()

@app.get("/")
async def ping(): return {"status": "ok"}

def save_communication(username, usermessage):
    with SessionLocal() as db:
        db.add(models.Communication(username=username, usermessage=usermessage))
        db.commit()

class EditDraftModel(BaseModel):
    message_id: int = 0
    draft_id: str
    new_text: str

def verify_webapp_init_data(init_data: str | None, max_age_sec: int = 24 * 3600) -> int | None:
    """Строго проверяет подпись Telegram.WebApp.initData (HMAC от BOT_TOKEN) и возвращает user_id или None."""
    if not init_data or not BOT_TOKEN:
        return None
    parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        return None
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    calculated = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        return None
    try:
        if max_age_sec and time.time() - int(parsed.get("auth_date") or 0) > max_age_sec:
            return None
        return int(json.loads(parsed.get("user") or "{}").get("id") or 0) or None
    except Exception:
        return None

def _authorize_draft_access(draft_id: str, init_data: str | None) -> int:
    """Пускает к черновику только его владельца, подтверждённого подписью Telegram Mini App."""
    uid = verify_webapp_init_data(init_data)
    if not uid:
        raise HTTPException(status_code=401, detail="Invalid Telegram WebApp initData")
    owner = draft_cache.get(draft_id)
    if owner is None or int(owner) != uid:
        raise HTTPException(status_code=403, detail="Draft not found or access denied")
    return uid

@app.get("/get-text")
async def get_text(draft_id: str, x_telegram_init_data: str | None = Header(default=None)):
    _authorize_draft_access(draft_id, x_telegram_init_data)
    return {"text": text_cache.get(draft_id, "Текст не найден или устарел")}

WEBAPP_HTML = """<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<script src="https://telegram.org/js/telegram-web-app.js"></script><style>
*{box-sizing:border-box}
html,body{height:100%}
body{font-family:-apple-system,system-ui,"Segoe UI",Roboto,sans-serif;margin:0;padding:16px 16px calc(16px + env(safe-area-inset-bottom));display:flex;flex-direction:column;gap:12px;background:var(--tg-theme-bg-color,#fff);color:var(--tg-theme-text-color,#000)}
h3{margin:0;font-size:17px;font-weight:600}
textarea{width:100%;flex:1;min-height:200px;padding:12px;border-radius:12px;border:1px solid var(--tg-theme-hint-color,#ccc);background:var(--tg-theme-secondary-bg-color,#f4f4f5);color:inherit;font:inherit;font-size:15px;line-height:1.45;resize:none;outline:none}
textarea:focus{border-color:var(--tg-theme-button-color,#2481cc)}
button{padding:14px;background:var(--tg-theme-button-color,#2481cc);color:var(--tg-theme-button-text-color,#fff);border:none;border-radius:12px;font-size:16px;font-weight:600;cursor:pointer}
button:disabled{opacity:.6}
</style></head><body><h3>✏️ Редактирование письма</h3><textarea id="t" placeholder="Загрузка…"></textarea><button id="b">Сохранить</button>
<script>
const tg=window.Telegram.WebApp;tg.ready();tg.expand();
const p=new URLSearchParams(location.search),did=p.get('draft_id')||"",mid=parseInt(p.get('message_id')||"0");
const hdrs={'X-Telegram-Init-Data':tg.initData||''};
fetch('/get-text?draft_id='+encodeURIComponent(did),{headers:hdrs}).then(r=>{if(!r.ok)throw new Error(r.status);return r.json();})
  .then(d=>document.getElementById('t').value=d.text)
  .catch(()=>{document.getElementById('t').placeholder='Не удалось загрузить черновик (открой редактор из Telegram).';});
document.getElementById('b').onclick=async(e)=>{
  const b=e.currentTarget;b.disabled=true;b.textContent='Сохраняю…';
  let ok=false;
  try{ok=(await fetch('/update-draft',{method:'POST',headers:{...hdrs,'Content-Type':'application/json'},body:JSON.stringify({message_id:mid,draft_id:did,new_text:document.getElementById('t').value})})).ok;}catch(_){}
  if(ok){tg.close();return;}
  b.disabled=false;b.textContent='Сохранить';
  (tg.showAlert?tg.showAlert.bind(tg):alert)('Не удалось сохранить черновик. Попробуй ещё раз.');
};
</script></body></html>"""

@app.get("/webapp", response_class=HTMLResponse)
async def get_webapp():
    # draft_id / message_id читаются скриптом из query-строки; сервер их в HTML не подставляет (нет XSS)
    return WEBAPP_HTML

@app.post("/update-draft")
async def update_draft(data: EditDraftModel, x_telegram_init_data: str | None = Header(default=None)):
    uid = _authorize_draft_access(data.draft_id, x_telegram_init_data)
    await apply_draft_update(data.draft_id, data.new_text, uid, data.message_id)
    return {"status": "success"}

HELP_TEXT = """🤖 **Что умеет Кристина:**

📌 **Команды:**
• /help — список возможностей
• /insta (/instaswipe) — чекер невзаимных подписок Instagram + Tinder Mini App (Zero-Knowledge AES-256)
• /connectig — подключить облачную авто-отписку/удаление подписчиков Instagram (через `sessionid`)
• /igexport — выгрузить корзину решений Instagram (`CSV` + `JSON`)
• /dinner — найти лекции с бесплатным ужином и подать заявку (Google Forms)
• /register — заполнить любую форму Google Forms или пост DGIST (#номер или ссылка)
• /myprofile — сохранённые личные данные для автозаполнения форм
• /version — версия сборки и статус синтеза речи (TTS)
• /testvoice — прислать тестовое голосовое сообщение от Кристины
• /everytime — журнал постов с DGIST Everytime (с переводом слово в слово)
• /etkeywords — ключевые слова для фильтрации Everytime
• /connecteverytime — подключить DGIST Everytime
• /checkportal — проверить объявления DGIST (Owner)
• /connectmyportal — подключить портал DGIST (Owner)
• /disconnectportal — отключить портал DGIST (Owner)
• /calendar — ближайшие планы в календаре
• /timezone (/tz) — настроить часовой пояс (Корея, Казахстан, Россия, Узбекистан и др.)
• /connectgoogle — подключить Google (Календарь и Gmail)
• /topics — список топиков в группе
• /cancel — отменить текущее действие

✨ **Возможности (просто напиши или скажи голосом):**
• 🔥 **InstaSwipe Vault (Instagram)** — скинь ZIP-архив или JSON-файлы выгрузки Instagram прямо в чат (или нажми /insta), открой Tinder Mini App для свайпов невзаимных/призраков/заявок, или спроси меня *«кто на меня не подписан в инсте?»*. Все данные хранятся с Zero-Knowledge шифрованием AES-256-GCM под анонимным Blind-ID!
• 🍽 **Автоподача на лекции с бесплатным ужином** — при проверке портала DGIST (или по команде /dinner / «запиши меня на пост #...») я сама нахожу Google Forms, заполняю твои данные, спрашиваю недостающие, присылаю предзаполненную ссылку на проверку и после твоего одобрения записываю тебя!
• 💬 **Ответы на любые вопросы** — просто напиши мне (в группе тегни через `@` или напиши *«Кристина, ...»*).
• 🇰🇷 **Парсер DGIST Everytime** — напиши *«чекни еверитайм»*, используй /everytime или скинь прямую ссылку `everytime.kr/393752/v/...`, и я выдам журнал постов по ключевым словам (`foreigner`, `외국인`, `201`, `기숙사`, `dormitory` и др.) с дословным переводом слово в слово и комментариями!
• 🎬 **Генерация видео** — напиши *«Сгенерируй видео на тему...»* или отправь фото с подписью *«Сгенерируй видео на...»*, и я создам короткий видеоролик (доступно 1 видео в день).
• 📅 **Google Календарь и напоминания** — напиши, например: *«Запиши в календарь: сегодня в 19:00 созвон, это оч важно, напомни»* или *«Что у меня по планам?»* — я добавлю событие в календарь, настрою push-уведомления и пришлю напоминание прямо в Telegram!
• 📂 **Поиск по топикам группы** — напиши *«Что писали в топике Important Announcements?»* или *«Найди в группе информацию про дедлайн»*.
• 🎓 **Объявления DGIST** — напиши *«чекни портал»* или *«что нового на портале»*, и я пришлю свежие новости в виде журнала.
• 📑 **Анализ PDF-файлов** — пришли мне любой PDF-документ (статью, лекцию, отчёт, задание), я спрошу, что с ним сделать (перевести, выделить главное, решить задачи) и запомню его в контексте диалога!
• 📄 **Создание PDF-файлов** — напиши, например, *«Сделай мне пдф по электродинамике»*, и я сгенерирую готовый PDF по нужной теме.
• 📸 **Работа с фото (до 10 штук)** — отправь от 1 до 10 картинок с вопросом, и я разберу их все сразу.
• 🎙 **Голосовые сообщения** — отправь войс, и я запишу план в календарь, отвечу на вопрос, сделаю PDF или подготовлю письмо.
• 📧 **Отправка Email** — напиши *«Напиши письмо профессору Киму о встрече»*, и я создам готовый черновик с кнопками отправки и редактирования."""

@client.on(events.NewMessage(pattern=r'^/start(@\w+)?(\s|$)'))
async def start_msg(e):
    remember_group_topic(e)
    await e.reply('Привет! Я Кристина — твой личный ассистент.\nНажми /help, чтобы посмотреть все мои команды и возможности!')

@client.on(events.NewMessage(pattern=r'^/help(@\w+)?(\s|$)'))
async def help_msg(e):
    remember_group_topic(e)
    await e.reply(HELP_TEXT)

@client.on(events.NewMessage(pattern=r'^/(version|diagnose|voiceinfo)(@\w+)?(\s|$)'))
async def version_msg(e):
    remember_group_topic(e)
    msg = await e.reply("🔍 Проверяю версию сборки и состояние голосового движка...")
    try:
        from version import COMMIT_SHA, COMMIT_DATE, COMMIT_MESSAGE
        v_info = f"<code>{COMMIT_SHA[:7]}</code> ({COMMIT_DATE})\n📝 <i>{COMMIT_MESSAGE}</i>"
    except Exception:
        v_info = "Локальная / неопределённая сборка"

    from tts_helper import PRIMARY_GEMINI_VOICE, GEMINI_TTS_MODEL, _sync_call_gemini_tts
    import time
    t0 = time.time()
    try:
        sample = await asyncio.to_thread(_sync_call_gemini_tts, "Привет, это проверка звука!", PRIMARY_GEMINI_VOICE)
        dur = round(time.time() - t0, 2)
        if sample and len(sample) > 500:
            tts_status = f"✅ <b>Работает отлично</b> ({len(sample)} байт, {dur} сек)\n🎙 Модель: <code>{GEMINI_TTS_MODEL}</code> | Голос: <b>{PRIMARY_GEMINI_VOICE}</b>"
        else:
            tts_status = "⚠️ Gemini TTS вернул пустой аудиопоток (откат на Edge TTS Svetlana)"
    except Exception as ex:
        tts_status = f"❌ <b>Ошибка Gemini TTS:</b> <code>{html.escape(str(ex))}</code>\n⚠️ Работает резервный голос Edge TTS (Svetlana)"

    report = (
        f"🤖 <b>Статус Кристины</b>\n\n"
        f"📦 <b>Версия сборки:</b>\n{v_info}\n\n"
        f"🗣 <b>Состояние TTS (Синтез речи):</b>\n{tts_status}\n\n"
        f"💡 Напиши /testvoice, чтобы послушать живое голосовое сообщение от Кристины."
    )
    await msg.edit(report, parse_mode="html")

@client.on(events.NewMessage(pattern=r'^/testvoice(@\w+)?(\s|$)'))
async def testvoice_msg(e):
    remember_group_topic(e)
    msg = await e.reply("🎙 Генерирую тестовое голосовое сообщение...")
    from tts_helper import generate_gemini_voice_bytes, generate_edge_voice_bytes, PRIMARY_GEMINI_VOICE, GEMINI_TTS_MODEL
    gemini_audio = await generate_gemini_voice_bytes("Привет! Это я, Кристина. Теперь я разговариваю естественным живым голосом без роботизированного тона!")
    if gemini_audio:
        buf = io.BytesIO(gemini_audio)
        buf.name = "voice.ogg"
        await client.send_file(
            e.chat_id,
            buf,
            voice_note=True,
            reply_to=e.id,
            caption=f"✨ Голос сгенерирован через Google Gemini TTS ({GEMINI_TTS_MODEL}, голос: {PRIMARY_GEMINI_VOICE})"
        )
        try: await msg.delete()
        except Exception: pass
    else:
        edge_audio = await generate_edge_voice_bytes("Привет! Это резервный голос Edge TTS.")
        if edge_audio:
            buf = io.BytesIO(edge_audio)
            buf.name = "voice.ogg"
            await client.send_file(
                e.chat_id,
                buf,
                voice_note=True,
                reply_to=e.id,
                caption="⚠️ Gemini TTS недоступен, использован резервный Edge TTS Svetlana"
            )
            try: await msg.delete()
            except Exception: pass
        else:
            await msg.edit("❌ Не удалось сгенерировать аудио.")

@client.on(events.NewMessage(pattern=r'^/topics(@\w+)?(\s|$)'))
async def show_topics(e):
    allowed_cids = await get_accessible_chat_ids_for_event(client, e)
    if not allowed_cids:
        await e.reply("⛔ У тебя нет доступа к топикам закрытых групп, в которых ты не состоишь.")
        return
    topics = await asyncio.to_thread(list_known_topics, allowed_cids)
    if not topics:
        await e.reply("📭 Я пока ещё не зафиксировала топиков или сообщений в доступных тебе группах.")
        return
    lines = ["📋 **Топики в группе, к которым у тебя есть доступ:**\n"]
    for idx, t in enumerate(topics, 1):
        lines.append(f"{idx}. 📌 **{t['topic_title']}** (сообщений: {t['message_count']})")
    lines.append("\n💡 Спроси меня: *«Что писали в топике Important Announcements?»* или *«Найди в группе информацию про дедлайн»*.")
    await e.reply("\n".join(lines))

@client.on(events.NewMessage(pattern=r'^/calendar(@\w+)?(\s|$)'))
async def show_calendar_cmd(e):
    creds = await asyncio.to_thread(load_user_creds, e.sender_id)
    if not creds:
        await e.reply(f"📅 Сначала подключи Google аккаунт:\n{build_auth_url(e.sender_id)}")
        return
    await show_calendar_events(e, e.sender_id, creds)

def format_timezone_panel(user_id: int) -> tuple[str, list]:
    now_dt, tz_name, offset_str = get_user_now(user_id)
    cur_time = now_dt.strftime("%H:%M (%d.%m.%Y)")
    text = (
        f"🌍 **Настройка часового пояса**\n\n"
        f"📍 Твой текущий пояс: **{tz_name}** (`{offset_str}`)\n"
        f"🕒 Твоё местное время: **{cur_time}**\n\n"
        "Выбери нужный регион кнопкой ниже или напиши свой город/смещение (например `/tz Almaty`, `/tz Moscow`, `/tz +5`):"
    )
    buttons = [
        [
            Button.inline("🇰🇷 Корея (Сеул/Тэгу, UTC+9)", b"settz:Asia/Seoul"),
        ],
        [
            Button.inline("🇰🇿 Казахстан (Алматы/Астана, UTC+5)", b"settz:Asia/Almaty"),
        ],
        [
            Button.inline("🇺🇿 Узбекистан (Ташкент, UTC+5)", b"settz:Asia/Tashkent"),
        ],
        [
            Button.inline("🇷🇺 Россия (Москва/СПб, UTC+3)", b"settz:Europe/Moscow"),
        ],
        [
            Button.inline("🇰🇬 Кыргызстан (Бишкек, UTC+6)", b"settz:Asia/Bishkek"),
            Button.inline("🇬🇧 Лондон (UTC+0)", b"settz:Europe/London"),
        ],
    ]
    return text, buttons

@client.on(events.NewMessage(pattern=r'(?i)^/(timezone|tz)(@\w+)?(?:\s+([\s\S]*))?$'))
async def timezone_cmd(e):
    uid = e.sender_id
    arg = (e.pattern_match.group(3) or "").strip()
    if arg:
        resolved = resolve_timezone_name(arg)
        if not resolved:
            await e.reply(
                f"❌ Не удалось распознать часовой пояс «{arg}».\n\n"
                "Примеры:\n"
                "• `/tz Almaty` или `/tz Казахстан`\n"
                "• `/tz Moscow` или `/tz Москва`\n"
                "• `/tz Tashkent` или `/tz Ташкент`\n"
                "• `/tz Seoul` или `/tz Корея`\n"
                "• `/tz +5` или `/tz UTC+3`\n\n"
                "Или просто нажми /tz без параметров и выбери кнопкой!"
            )
            return
        saved = await asyncio.to_thread(set_user_timezone, uid, resolved)
        now_dt, tz_name, offset_str = get_user_now(uid)
        await e.reply(
            f"✅ **Часовой пояс успешно сохранён!**\n\n"
            f"📍 Пояс: **{saved}** (`{offset_str}`)\n"
            f"🕒 Твоё текущее время: **{now_dt.strftime('%H:%M (%d.%m.%Y)')}**\n\n"
            "Теперь все напоминания, календарь и ответы ИИ работают по твоему местному времени."
        )
        return

    text, buttons = format_timezone_panel(uid)
    await e.reply(text, buttons=buttons)

@client.on(events.NewMessage(pattern=r'^/(connectgoogle|connectcalendar|connectgmail|reconnect)(@\w+)?(\s|$)'))
async def connect_gmail(e):
    await e.reply(f"⚠️ **Подключение Google (Календарь и Gmail)**\n\nАвторизуйся по ссылке:\n{build_auth_url(e.sender_id)}")

@client.on(events.NewMessage(pattern=r'(?i)^/sendShak(@\w+)?(?:\s+([\s\S]*))?$'))
async def send_shak(e):
    arg = (e.pattern_match.group(2) or "").strip()
    if arg:
        raw = arg.lstrip("!").strip()
        parts = raw.split("/", 1)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            await send_shak_message(e, e.sender_id, parts[0].strip(), parts[1].strip())
            return
    user_states[e.sender_id] = "waiting_for_submitmessage"
    await e.reply('Напиши сообщение в формате: `!username/текст`')

@client.on(events.NewMessage(pattern=r'(?i)^/addAdminShak(@\w+)?(?:\s+(.*))?$'))
async def add_admin_shak_cmd(e):
    if not is_owner(e.sender_id):
        await e.reply("⛔ Эта команда доступна только главному администратору.")
        return
    args = (e.pattern_match.group(2) or "").strip()
    if args:
        added = await asyncio.to_thread(add_video_admins, args)
        all_admins = await asyncio.to_thread(list_video_admins)
        await e.reply(
            f"✅ Добавлены в безлимитные видео-админы: **{', '.join(added) if added else 'никто'}**\n\n"
            f"📋 **Текущий список безлимита:**\n" + "\n".join(all_admins)
        )
    else:
        user_states[e.sender_id] = "waiting_for_add_admin_shak"
        all_admins = await asyncio.to_thread(list_video_admins)
        await e.reply(
            "👑 **Добавление безлимитного доступа к видео**\n\n"
            "📋 **Сейчас в списке:**\n" + "\n".join(all_admins) + "\n\n"
            "Напиши `@username` (или несколько через пробел), кого добавить (или /cancel):"
        )

@client.on(events.NewMessage(pattern=r'(?i)^/deleteAdminShak(@\w+)?(?:\s+(.*))?$'))
async def delete_admin_shak_cmd(e):
    if not is_owner(e.sender_id):
        await e.reply("⛔ Эта команда доступна только главному администратору.")
        return
    args = (e.pattern_match.group(2) or "").strip()
    if args:
        removed, not_found = await asyncio.to_thread(remove_video_admins, args)
        all_admins = await asyncio.to_thread(list_video_admins)
        msg_parts = []
        if removed:
            msg_parts.append(f"🗑 Удалены из безлимита: **{', '.join(removed)}**")
        if not_found:
            msg_parts.append(f"⚠️ Не найдены в списке: {', '.join(not_found)}")
        msg_parts.append("\n📋 **Текущий список безлимита:**\n" + "\n".join(all_admins))
        await e.reply("\n".join(msg_parts))
    else:
        user_states[e.sender_id] = "waiting_for_del_admin_shak"
        all_admins = await asyncio.to_thread(list_video_admins)
        await e.reply(
            "🗑 **Удаление из безлимитного доступа к видео**\n\n"
            "📋 **Сейчас в списке:**\n" + "\n".join(all_admins) + "\n\n"
            "Напиши `@username` (или несколько через пробел), кого удалить (или /cancel):"
        )

@client.on(events.NewMessage(pattern=r'(?i)^/listAdminShak(@\w+)?(\s|$)'))
async def list_admin_shak_cmd(e):
    if not is_owner(e.sender_id):
        await e.reply("⛔ Эта команда доступна только главному администратору.")
        return
    all_admins = await asyncio.to_thread(list_video_admins)
    await e.reply("📋 **Список безлимитных видео-админов:**\n" + "\n".join(all_admins))


async def run_antigravity_task(event, instruction: str):
    status_msg = await event.reply(
        "🧠 **Antigravity Agent запущен...**\n"
        "📥 Читаю актуальный код из GitHub, проектирую изменения, проверяю синтаксис и пушу..."
    )
    try:
        res = await asyncio.to_thread(execute_self_improvement_sync, instruction)
        short_sha = res["new_commit_sha"][:7]
        prev_sha = res["previous_commit_sha"]
        files_str = ", ".join(f"`{f}`" for f in res["modified_files"])
        text = (
            f"🚀 **Самоулучшение выполнено и запушено в GitHub!**\n\n"
            f"📝 **Что сделано:**\n{res['summary_ru']}\n\n"
            f"📂 **Файлы:** {files_str}\n"
            f"🔗 **Коммит:** [{short_sha}]({res['commit_url']}) — `{res['commit_message']}`\n\n"
            f"⏳ _Render уже начал автоматический редеплой (~1–2 минуты)._"
        )
        btns = [
            [
                Button.inline("⏪ Откатить этот коммит", data=f"agyrb:{prev_sha}".encode("utf-8")),
                Button.inline("🔌 Выйти из Antigravity", data=b"agyexit:1"),
            ]
        ]
        await status_msg.edit(text, buttons=btns, link_preview=False)
    except Exception as ex:
        await status_msg.edit(
            f"❌ **Antigravity остановил авто-пуш:**\n{ex}",
            buttons=[[Button.inline("🔌 Выйти из Antigravity", data=b"agyexit:1")]],
        )


@client.on(events.NewMessage(pattern=r'(?i)^/(antigravity|agy|agyShak)(@\w+)?(?:\s+([\s\S]*))?$'))
async def antigravity_cmd(e):
    if not is_owner(e.sender_id):
        await e.reply("⛔ Режим Antigravity доступен только создателю бота.")
        return
    instruction = (e.pattern_match.group(3) or "").strip()
    if instruction:
        user_states[e.sender_id] = "antigravity_mode"
        await run_antigravity_task(e, instruction)
        return

    if user_states.get(e.sender_id) == "antigravity_mode":
        user_states.pop(e.sender_id, None)
        await e.reply("🔌 **Режим Antigravity выключен.** Я снова в обычном режиме!")
    else:
        user_states[e.sender_id] = "antigravity_mode"
        await e.reply(
            "🧠 **Режим Antigravity включён!**\n\n"
            "Теперь любое твоё сообщение (текстом или голосовым) воспринимается как команда на самоулучшение моего кода.\n"
            "Например: *«Кристина, хочу чтобы ты теперь делала то-то...»*\n\n"
            "Я сама изменю код, проверю синтаксис и **сразу запушу в GitHub**.",
            buttons=[[Button.inline("🔌 Выйти из Antigravity", data=b"agyexit:1")]],
        )

async def ask_gemini_with_typing(chat_id: int, text: str, user_id: int) -> str:
    """ask_gemini со статусом «печатает...»; если статус не удалось показать — просто отвечаем без него (без повторного вызова модели)."""
    called = False
    try:
        async with client.action(chat_id, "typing"):
            called = True
            return await ask_gemini(text, user_id=user_id)
    except Exception:
        if called:
            raise
    return await ask_gemini(text, user_id=user_id)

@client.on(events.MessageEdited)
async def on_message_edited(event):
    if not event.is_private:
        try:
            await record_group_message(client, event)
        except Exception:
            pass

@client.on(events.NewMessage)
async def necessary_task_handler(event):
    if not event.is_private:
        try:
            await record_group_message(client, event)
        except Exception as ex:
            print(f"Record group msg error: {ex}")

    if event.text and event.text.startswith("/"): return
    uid, sender = event.sender_id, await event.get_sender()
    state = user_states.get(uid)

    try:
        target_owner = None
        if event.is_reply:
            rmsg = await event.get_reply_message()
            if rmsg:
                target_owner = find_shak_sender(event.chat_id, rmsg.id)
        if not target_owner and event.is_private:
            # Если прямой Reply не найден, но пользователь в ЛС отвечает на недавнее сообщение, отправленное в этот же чат
            target_owner = find_recent_shak_sender_for_chat(event.chat_id)
        if target_owner:
            s_name = getattr(sender, "first_name", "") or getattr(sender, "title", "") or "Пользователь"
            uname = f"@{sender.username}" if getattr(sender, "username", None) else f"ID: {uid}"
            await client.send_message(
                target_owner,
                f"📩 **Сообщение/ответ от {s_name} ({uname}):**"
            )
            try:
                await client.forward_messages(target_owner, event.message)
            except Exception:
                if event.text:
                    await client.send_message(target_owner, event.text)
                elif event.message.media:
                    await client.send_file(target_owner, event.message.media, caption=event.message.message or "")
            clear_shak_tracking_for_chat(event.chat_id)
            # Не показываем пользователю, что ответ передан, и не прерываем обработку (не делаем return),
            # чтобы бот ответил на запрос пользователя через Gemini штатным образом.
    except Exception as ex:
        print(f"Error checking shak relay message: {ex}")

    if not event.is_private:
        raw_l = (event.raw_text or "").lower()
        mentioned = bool(
            event.mentioned or (BOT_USERNAME and f"@{BOT_USERNAME}" in raw_l) or "кристин" in raw_l
            or "christin" in raw_l or "портал" in raw_l or "portal" in raw_l
            or "еверитайм" in raw_l or "эвритайм" in raw_l or "everytime" in raw_l
            or "топик" in raw_l or "групп" in raw_l
            or "сгенерируй видео" in raw_l or "сделай видео" in raw_l
        )
        if mentioned:
            remember_group_topic(event)
        elif state is None and not is_active_group_topic(event):
            if event.is_reply:
                rmsg = await event.get_reply_message()
                if not (rmsg and rmsg.out): return
            else:
                return

    if await handle_dgist_conversation_step(event, uid, state, user_states): return
    if await handle_everytime_conversation_step(event, uid, state, user_states): return
    if await handle_event_reg_conversation_step(client, event, uid, state, user_states): return
    if await handle_instaswipe_conversation_step(client, event, uid, state, user_states): return

    if state == "antigravity_mode" and is_owner(uid):
        if event.message.voice:
            vb = await event.message.download_media(file=bytes)
            if not vb:
                return await event.reply("Не удалось скачать аудио.")
            txt = await transcribe_voice(vb)
            if not txt:
                return await event.reply("Не удалось распознать речь.")
            await run_antigravity_task(event, txt)
            return
        if event.text:
            clean_instruction = event.text.strip()
            if clean_instruction:
                await run_antigravity_task(event, clean_instruction)
            return

    if state == "waiting_for_add_admin_shak" and event.text:
        user_states.pop(uid, None)
        added = await asyncio.to_thread(add_video_admins, event.text)
        all_admins = await asyncio.to_thread(list_video_admins)
        await event.reply(
            f"✅ Добавлены в безлимитные видео-админы: **{', '.join(added) if added else 'никто'}**\n\n"
            f"📋 **Текущий список безлимита:**\n" + "\n".join(all_admins)
        )
        return

    if state == "waiting_for_del_admin_shak" and event.text:
        user_states.pop(uid, None)
        removed, not_found = await asyncio.to_thread(remove_video_admins, event.text)
        all_admins = await asyncio.to_thread(list_video_admins)
        msg_parts = []
        if removed:
            msg_parts.append(f"🗑 Удалены из безлимита: **{', '.join(removed)}**")
        if not_found:
            msg_parts.append(f"⚠️ Не найдены в списке: {', '.join(not_found)}")
        msg_parts.append("\n📋 **Текущий список безлимита:**\n" + "\n".join(all_admins))
        await event.reply("\n".join(msg_parts))
        return

    if isinstance(state, tuple) and state[0] == "waiting_for_manual_email":
        _, name, topic, s_name = state
        clean_em = clean_email_address(event.text or "")
        if clean_em:
            gmail = await asyncio.to_thread(get_gmail_client_for, uid)
            user_states.pop(uid, None)
            if gmail:
                try:
                    await send_draft_to_telegram(event, gmail, uid, clean_em, name, topic, s_name)
                except Exception as ex:
                    await safe_reply(event, f"❌ Ошибка при создании черновика: {ex}")
            else: await event.reply(f"Сессия не найдена. Авторизуйся: {build_auth_url(uid)}")
        else: await event.reply("Это не похоже на email. Попробуй ещё раз или введи /cancel")
        return

    if isinstance(state, tuple) and state[0] == "waiting_for_draft_text":
        _, draft_id, msg_id = state
        new_text = (event.text or "").strip()
        user_states.pop(uid, None)
        if not new_text:
            await event.reply("Текст не может быть пустым.")
            return
        await apply_draft_update(draft_id, new_text, uid, msg_id)
        await event.reply("✅ Текст черновика обновлён!")
        return

    if (event.text and event.text.startswith("!") and state == "waiting_for_submitmessage") or (state == "waiting_for_submitmessage" and event.text):
        raw = event.text.lstrip("!").strip()
        parts = raw.split("/", 1)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            user_states.pop(uid, None)
            await send_shak_message(event, uid, parts[0].strip(), parts[1].strip())
        else:
            await event.reply("Формат: `!username/текст сообщения` (или /cancel)")
        return

    if state == "waiting_for_pdf_prompt":
        if event.text and event.text.strip().lower() in ("/cancel", "cancel", "отмена"):
            pending_pdfs.pop(uid, None)
            user_states.pop(uid, None)
            await event.reply("❌ Обработка PDF отменена.")
            return

        prompt_txt = ""
        if event.message.voice:
            vb = await event.message.download_media(file=bytes)
            if vb:
                prompt_txt = await transcribe_voice(vb)
        elif event.text:
            prompt_txt = strip_bot_mentions(event.text) or event.text

        if not prompt_txt:
            await event.reply("Пожалуйста, напиши текстом или скажи голосом, что сделать с PDF-файлом (или напиши /cancel):")
            return

        pdf_data = pending_pdfs.pop(uid, None)
        user_states.pop(uid, None)
        if not pdf_data or not pdf_data.get("bytes"):
            await event.reply("⚠️ Файл не найден или сессия устарела. Отправь PDF-документ заново.")
            return

        fname = pdf_data.get("filename", "document.pdf")
        st = await event.reply(f"⏳ Читаю и анализирую PDF «{fname}»...")
        try:
            ans = await process_pdf_document(
                pdf_data["bytes"],
                prompt_txt,
                filename=fname,
                user_id=uid
            )
            await safe_edit_message(st, ans)
        except Exception as ex:
            await st.edit(f"❌ Ошибка обработки PDF: {ex}")
        return

    if event.message and event.message.file:
        if await try_handle_instagram_file_upload(client, event, uid, user_states):
            return

    is_pdf_doc = False
    pdf_filename = "document.pdf"
    if event.message and event.message.file:
        m_type = getattr(event.message.file, "mime_type", "") or ""
        f_name = getattr(event.message.file, "name", "") or ""
        if m_type == "application/pdf" or (f_name and f_name.lower().endswith(".pdf")):
            is_pdf_doc = True
            if f_name:
                pdf_filename = f_name

    if is_pdf_doc:
        caption = (event.raw_text or "").strip()
        if caption:
            caption = strip_bot_mentions(caption) or caption

        st = await event.reply(f"📥 Загружаю PDF «{pdf_filename}»...")
        try:
            pdf_bytes = await event.message.download_media(file=bytes)
            if not pdf_bytes:
                await st.edit("❌ Не удалось скачать PDF-файл.")
                return
            if len(pdf_bytes) > 20 * 1024 * 1024:
                await st.edit("❌ Файл слишком большой (> 20 МБ). Пришли файл меньшего размера.")
                return

            if caption:
                await st.edit(f"⏳ Читаю и анализирую PDF «{pdf_filename}»...")
                ans = await process_pdf_document(
                    pdf_bytes,
                    caption,
                    filename=pdf_filename,
                    user_id=uid
                )
                await safe_edit_message(st, ans)
            else:
                pending_pdfs[uid] = {
                    "bytes": pdf_bytes,
                    "filename": pdf_filename,
                }
                user_states[uid] = "waiting_for_pdf_prompt"
                await st.edit(
                    f"📄 Получила PDF-документ **{pdf_filename}**!\n\n"
                    f"Что с ним сделать? Напиши вопрос или задачу (например: *«сделай краткую выжимку»*, *«переведи на русский»*, *«ответь на вопросы...»*) — или просто отправь голосовое сообщение:"
                )
        except Exception as ex:
            await st.edit(f"❌ Ошибка загрузки PDF: {ex}")
        return

    if event.message.voice:
        try:
            vb = await event.message.download_media(file=bytes)
            if not vb: return await event.reply("Не удалось скачать аудио.")
            txt = await transcribe_voice(vb)
            if txt:
                if not await try_handle_email_intent(event, uid, txt):
                    ans = await ask_gemini_with_typing(event.chat_id, txt, uid)
                    await send_response_smart(client, event, ans)
                    await asyncio.to_thread(save_communication, sender.username if sender else None, txt)
            else: await event.reply("Не удалось распознать речь.")
        except Exception as ex: await event.reply(f"Ошибка аудио: {ex}")
        finally:
            # Сбрасываем только «старое» состояние; новое (например, ожидание email) оставляем
            if state is not None and user_states.get(uid) == state:
                user_states.pop(uid, None)

    elif event.photo:
        prev_task = photo_tasks.get(uid)
        if state != "waiting_for_imageprompt" and (not prev_task or prev_task.done()):
            pending_photos[uid].clear()
            pending_captions.pop(uid, None)
        if prev_task and not prev_task.done():
            prev_task.cancel()
        if len(pending_photos[uid]) < 10:
            pending_photos[uid].append(event.message)
        if event.raw_text and event.raw_text.strip():
            pending_captions[uid] = strip_bot_mentions(event.raw_text) or event.raw_text.strip()

        async def _flush_photos(u=uid, ev=event):
            await asyncio.sleep(0.8)
            cap = pending_captions.pop(u, None)
            if cap:
                msgs = list(pending_photos.pop(u, []))
                user_states.pop(u, None)
                if msgs:
                    is_vid, vid_prompt_en = await detect_photo_video_intent(cap)
                    if is_vid:
                        snd = await ev.get_sender()
                        uname = getattr(snd, "username", None) if snd else None
                        img_bytes = await msgs[0].download_media(file=bytes)
                        await handle_video_generation(ev, u, uname, cap, prompt_en=vid_prompt_en, image_bytes=img_bytes)
                        return
                    st = await ev.reply(f"⏳ Обрабатываю фото ({len(msgs)} шт.)...")
                    try:
                        ans = await process_telegram_images(msgs, cap, user_id=u)
                        await safe_edit_message(st, ans)
                    except Exception as ex:
                        await st.edit(f"❌ Ошибка: {ex}")
            else:
                user_states[u] = "waiting_for_imageprompt"
                await ev.reply(f"📸 Получила фото ({len(pending_photos[u])}/10 шт.)! Что с ними сделать?")

        photo_tasks[uid] = spawn_background(_flush_photos())

    elif state == "waiting_for_imageprompt" and event.text:
        prev_task = photo_tasks.pop(uid, None)
        if prev_task and not prev_task.done():
            prev_task.cancel()
        msgs = list(pending_photos.pop(uid, []))
        pending_captions.pop(uid, None)
        user_states.pop(uid, None)
        if msgs:
            clean_txt = strip_bot_mentions(event.text) or event.text
            is_vid, vid_prompt_en = await detect_photo_video_intent(clean_txt)
            if is_vid:
                uname = getattr(sender, "username", None) if sender else None
                img_bytes = await msgs[0].download_media(file=bytes)
                await handle_video_generation(event, uid, uname, clean_txt, prompt_en=vid_prompt_en, image_bytes=img_bytes)
                return
            st = await event.reply(f"⏳ Обрабатываю фото ({len(msgs)} шт.)...")
            try:
                ans = await process_telegram_images(msgs, clean_txt, user_id=uid)
                await safe_edit_message(st, ans)
            except Exception as ex:
                await st.edit(f"❌ Ошибка: {ex}")

    elif event.text:
        clean_txt = strip_bot_mentions(event.text) or event.text
        try:
            if not await try_handle_email_intent(event, uid, clean_txt):
                ans = await ask_gemini_with_typing(event.chat_id, clean_txt, uid)
                await send_response_smart(client, event, ans)
                await asyncio.to_thread(save_communication, sender.username if sender else None, clean_txt)
        except Exception as ex: await event.reply(f"Ошибка: {ex}")