import asyncio, html, json, math, os, secrets, sys, subprocess, traceback
from telethon import events, Button
import dgist_monitor
from dgist_accounts import (
    save_dgist_account, load_dgist_account, delete_dgist_account, list_dgist_user_ids,
    load_dgist_session, save_dgist_session, load_dgist_seen_ids,
    save_dgist_group_target, load_dgist_group_target, get_dgist_last_check_age_sec
)
from llm import store_portal_context
from env import OWNER_ID

def is_owner(user_id: int | None) -> bool:
    if not user_id:
        return False
    return int(user_id) == int(OWNER_ID)

_active_portal_checks = set()
AUTO_CHECK_INTERVAL_SEC = 33 * 60 * 60
_auto_monitor_task = None
_client_ref = None
_user_states_ref: dict = {}
_on_cancel_cb = None
GROUP_TARGET_FILE = os.path.join("user_data", "group_target.json")
POSTS_PER_PAGE = 3
portal_magazines: dict[str, dict] = {}


def create_portal_magazine(uid: int, posts: list[dict], header: str) -> str:
    mag_id = secrets.token_hex(4)
    portal_magazines[mag_id] = {
        "mag_id": mag_id,
        "uid": uid,
        "posts": posts,
        "header": header,
    }
    if len(portal_magazines) > 100:
        oldest = next(iter(portal_magazines))
        portal_magazines.pop(oldest, None)
    return mag_id


def format_portal_magazine_page(mag: dict, page: int) -> tuple[str, list | None]:
    from google_forms_auto import extract_registration_urls_from_post

    posts = mag.get("posts") or []
    header = html.escape(mag.get("header") or "🔔 Журнал объявлений DGIST:")
    mag_id = mag.get("mag_id", "default")
    if not posts:
        return "✅ Новых объявлений DGIST нет.", None

    total_pages = max(1, math.ceil(len(posts) / POSTS_PER_PAGE))
    page = max(0, min(page, total_pages - 1))
    start_idx = page * POSTS_PER_PAGE
    slice_posts = posts[start_idx : start_idx + POSTS_PER_PAGE]

    lines = [f"<b>{header}</b> · стр. {page + 1}/{total_pages} (всего {len(posts)})"]
    reg_btns = []
    for offset, p in enumerate(slice_posts):
        num = start_idx + offset + 1
        em = "🍽" if p.get("is_free_dinner_event") else ("🔴" if p.get("important") else "📢")
        cat = html.escape(p.get("category", "DGIST"))
        title = html.escape(p.get("title", "Без названия"))
        dinner_badge = " <code>[УЖИН]</code>" if p.get("is_free_dinner_event") else ""
        date_str = f" · {html.escape(p['date'])}" if p.get("date") else ""
        post_url = p.get("post_url") or ""
        open_link = f' · <a href="{html.escape(post_url, quote=True)}">Открыть ↗</a>' if post_url else ""

        block = f"<b>#{num}</b> {em} [{cat}]{dinner_badge} — <b>{title}</b>\n📅 {date_str.lstrip(' ·') or '—'}{open_link}"
        summary = (p.get("summary") or "").strip()
        if summary:
            if len(summary) > 320:
                summary = summary[:320] + "…"
            block += f"\n{html.escape(summary)}"
        lines.append(block)

        pid = str(p.get("post_id") or "")
        if pid and extract_registration_urls_from_post(p):
            btn_lbl = f"🍽 Записаться #{num}" if p.get("is_free_dinner_event") else f"📝 Записаться #{num}"
            reg_btns.append(Button.inline(btn_lbl, data=f"evreg:postreg:{pid}".encode("utf-8")))

    lines.append("💡 <i>Спроси про пост или напиши /dinner</i>")
    text = "\n\n".join(lines)
    if len(text) > 4000:
        text = text[:3990] + "…"

    buttons = []
    if reg_btns:
        buttons.append(reg_btns)
    if total_pages > 1:
        prev_page = (page - 1) % total_pages
        next_page = (page + 1) % total_pages
        buttons.append([
            Button.inline("⬅️ Назад", data=f"dgmag:{mag_id}:{prev_page}".encode("utf-8")),
            Button.inline(f"📄 {page + 1}/{total_pages}", data=b"dgmag:noop"),
            Button.inline("Вперёд ➡️", data=f"dgmag:{mag_id}:{next_page}".encode("utf-8")),
        ])
    return text, (buttons if buttons else None)

def get_topic_id(event) -> int | None:
    r = getattr(event.message, "reply_to", None)
    if r and getattr(r, "forum_topic", False):
        return getattr(r, "reply_to_top_id", None) or getattr(r, "reply_to_msg_id", None)
    return None

def remember_group_topic(event):
    if event.is_private:
        return
    # Привязывать группу/топик для оповещений портала может только владелец
    if not is_owner(event.sender_id):
        return
    tid = get_topic_id(event)
    target = {"chat_id": event.chat_id, "topic_id": tid}
    try:
        save_dgist_group_target(target)
    except Exception:
        pass
    os.makedirs("user_data", exist_ok=True)
    try:
        with open(GROUP_TARGET_FILE, "w", encoding="utf-8") as f:
            json.dump(target, f)
    except Exception:
        pass

def load_group_target() -> dict | None:
    db_target = load_dgist_group_target()
    if db_target and db_target.get("chat_id"):
        return db_target
    if not os.path.exists(GROUP_TARGET_FILE):
        return None
    try:
        with open(GROUP_TARGET_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data:
            save_dgist_group_target(data)
        return data
    except Exception:
        return None

def is_active_group_topic(event) -> bool:
    if event.is_private:
        return False
    tid = get_topic_id(event)
    if not tid:
        return False
    target = load_group_target()
    return bool(target and target.get("chat_id") == event.chat_id and target.get("topic_id") == tid)

async def run_portal_check(e):
    if not is_owner(e.sender_id):
        return await e.reply("⛔ Проверка и парсинг портала DGIST доступны только создателю бота.")
    remember_group_topic(e)
    uid = e.sender_id
    acc = await asyncio.to_thread(load_dgist_account, uid)
    if not acc:
        return await e.reply("Портал ещё не подключён. Сначала: /connectmyportal")
    if uid in _active_portal_checks:
        return await e.reply("Уже идёт проверка портала, подожди немного...")

    _active_portal_checks.add(uid)
    status_msg = await e.reply("🔄 Проверяю DGIST...")
    try:
        res = await _check_user_portal(uid, acc)
        if res.get("error"):
            await status_msg.edit(f"❌ Ошибка проверки:\n{res['error']}")
        else:
            new_posts = list(res.get("new_important", [])) + list(res.get("new_minor", []))
            recent_posts = list(res.get("recent_posts") or [])
            if new_posts:
                posts_to_show = new_posts
                header = f"🔔 Новые объявления DGIST ({len(new_posts)} шт.):"
            elif recent_posts:
                posts_to_show = recent_posts
                header = "📰 Последние объявления DGIST (новых нет):"
            else:
                posts_to_show = []
                header = "✅ Новых объявлений DGIST нет."

            if not posts_to_show:
                await status_msg.edit(header)
            else:
                store_portal_context(uid, posts_to_show)
                mag_id = create_portal_magazine(uid, posts_to_show, header)
                text, buttons = format_portal_magazine_page(portal_magazines[mag_id], 0)
                await status_msg.edit(text, parse_mode="html", buttons=buttons, link_preview=False)
                if new_posts and _client_ref:
                    from event_registration import process_free_dinner_posts_after_portal_check
                    asyncio.create_task(
                        process_free_dinner_posts_after_portal_check(
                            _client_ref, uid, new_posts, _user_states_ref, notify_chat_id=e.chat_id
                        )
                    )
    except Exception as ex:
        await status_msg.edit(f"❌ Не удалось проверить портал: {ex}")
    finally:
        _active_portal_checks.discard(uid)

def register_dgist_handlers(client, user_states: dict, on_cancel=None):
    global _auto_monitor_task, _client_ref, _user_states_ref, _on_cancel_cb
    _client_ref = client
    _user_states_ref = user_states
    _on_cancel_cb = on_cancel

    @client.on(events.NewMessage(pattern=r'^/connectmyportal(@\w+)?(\s|$)'))
    async def connect_portal(e):
        if not is_owner(e.sender_id):
            return await e.reply("⛔ Подключение портала DGIST доступно только создателю бота.")
        user_states[e.sender_id] = "waiting_for_dgist_username"
        await e.reply("🎓 **Подключение DGIST портала** (1/4)\n\nВведи свой логин от портала:")

    @client.on(events.NewMessage(pattern=r'^/disconnectportal(@\w+)?(\s|$)'))
    async def disconnect_portal(e):
        if not is_owner(e.sender_id):
            return await e.reply("⛔ Доступ запрещён.")
        await asyncio.to_thread(delete_dgist_account, e.sender_id)
        user_states.pop(e.sender_id, None)
        await e.reply("🗑 Данные портала удалены.")

    @client.on(events.NewMessage(pattern=r'^/cancel(@\w+)?(\s|$)'))
    async def cancel_flow(e):
        user_states.pop(e.sender_id, None)
        if _on_cancel_cb:
            try:
                _on_cancel_cb(e.sender_id)
            except Exception as cb_err:
                print(f"[cancel] callback error: {cb_err}")
        cancelled_job = None
        try:
            from event_registration import cancel_active_registration_for_user
            cancelled_job = await asyncio.to_thread(cancel_active_registration_for_user, e.sender_id)
        except Exception as err:
            print(f"[cancel] Не удалось отменить активную заявку: {err}")
        await e.reply("Ок, отменила текущий диалог.")
        if cancelled_job:
            # Запускаем следующую заявку из очереди, иначе она простоит до следующей проверки портала
            try:
                from event_registration import _advance_user_queue
                await _advance_user_queue(e.client, e.sender_id, user_states)
            except Exception as err:
                print(f"[cancel] Не удалось запустить следующую заявку из очереди: {err}")

    @client.on(events.NewMessage(pattern=r'^/checkportal(@\w+)?(\s|$)'))
    async def check_portal(e):
        await run_portal_check(e)

    @client.on(events.CallbackQuery(pattern=rb"^dgmag:"))
    async def handle_magazine_pagination(event):
        if not is_owner(event.sender_id):
            return await event.answer("⛔ Журнал портала DGIST доступен только создателю бота.", alert=True)
        data = event.data.decode("utf-8", errors="ignore")
        if data == "dgmag:noop":
            await event.answer("Листай страницы кнопками ⬅️ Назад / Вперёд ➡️")
            return
        parts = data.split(":")
        if len(parts) != 3:
            return
        _, mag_id, page_str = parts
        try:
            page = int(page_str)
        except ValueError:
            return

        mag = portal_magazines.get(mag_id)
        if mag and mag.get("uid") and mag.get("uid") != event.sender_id:
            return await event.answer("⛔ Это журнал другого пользователя.", alert=True)

        if not mag:
            uid = event.sender_id
            db_seen = await asyncio.to_thread(load_dgist_seen_ids, uid)
            recent = (db_seen or {}).get("__recent_posts__") if isinstance(db_seen, dict) else None
            if not recent:
                await event.answer("Журнал устарел. Напиши /checkportal для обновления!", alert=True)
                return
            mag = {
                "mag_id": mag_id,
                "uid": uid,
                "posts": recent,
                "header": "📰 Журнал объявлений DGIST:",
            }
            portal_magazines[mag_id] = mag

        store_portal_context(event.sender_id, mag["posts"])
        text, buttons = format_portal_magazine_page(mag, page)
        try:
            await event.edit(text, parse_mode="html", buttons=buttons, link_preview=False)
        except Exception:
            pass
        await event.answer()

    if _auto_monitor_task is None or _auto_monitor_task.done():
        _auto_monitor_task = asyncio.create_task(_auto_monitor_loop(client))

async def _check_user_portal(uid: int, account: dict) -> dict:
    paths = dgist_monitor.build_user_paths(uid)
    sess = await asyncio.to_thread(load_dgist_session, uid)
    cookie = (sess.get("session_cookie") or "").strip()

    # Миграция из локального файла, если в БД ещё пусто
    if not cookie and os.path.exists(paths["cookie_file"]):
        with open(paths["cookie_file"], "r", encoding="utf-8") as f:
            cookie = f.read().strip()
        if cookie:
            await asyncio.to_thread(save_dgist_session, uid, cookie)

    if cookie:
        res = await asyncio.to_thread(dgist_monitor.run_once_for_user, uid, cookie)
        if res and not _result_has_session_error(res):
            return res
        print(f"[AUTO] Cookie пользователя {uid} истекла, перелогиниваюсь...")

    await asyncio.to_thread(_run_login_subprocess, uid, account)
    sess_after = await asyncio.to_thread(load_dgist_session, uid)
    cookie = (sess_after.get("session_cookie") or "").strip()
    if not cookie and os.path.exists(paths["cookie_file"]):
        with open(paths["cookie_file"], "r", encoding="utf-8") as f:
            cookie = f.read().strip()
    return await asyncio.to_thread(dgist_monitor.run_once_for_user, uid, cookie)

def _result_has_session_error(res: dict) -> bool:
    if not isinstance(res, dict): return True
    err = str(res.get("error") or "").lower()
    if not err or any(m in err for m in ("timed out", "timeout", "connectionerror", "connection refused")):
        return False
    return any(m in err for m in ("сессия", "session", "cookie", "login.html", "login.do", "isign.dgist.ac.kr"))

async def _auto_monitor_loop(client):
    await asyncio.sleep(10)
    while True:
        try:
            for uid in await asyncio.to_thread(list_dgist_user_ids):
                if not is_owner(uid):
                    continue
                if uid in _active_portal_checks: continue
                # Если в БД уже есть свежая проверка (< 33 часов назад), не дёргаем портал при каждом редеплое Render!
                age_sec = await asyncio.to_thread(get_dgist_last_check_age_sec, uid)
                if age_sec is not None and age_sec < AUTO_CHECK_INTERVAL_SEC:
                    continue

                acc = await asyncio.to_thread(load_dgist_account, uid)
                if not acc: continue
                _active_portal_checks.add(uid)
                try:
                    db_seen = await asyncio.to_thread(load_dgist_seen_ids, uid)
                    p = dgist_monitor.build_user_paths(uid)
                    is_first = not bool(db_seen) and not os.path.exists(p["state_file"])
                    res = await _check_user_portal(uid, acc)
                    if not is_first and not res.get("error"):
                        posts = list(res.get("new_important", [])) + list(res.get("new_minor", []))
                        if posts:
                            store_portal_context(uid, posts)
                            header = f"🔔 Новые объявления DGIST ({len(posts)} шт.):"
                            mag_id = create_portal_magazine(uid, posts, header)
                            text, buttons = format_portal_magazine_page(portal_magazines[mag_id], 0)
                            if is_owner(uid):
                                await client.send_message(uid, text, parse_mode="html", buttons=buttons, link_preview=False)
                                from event_registration import process_free_dinner_posts_after_portal_check
                                asyncio.create_task(
                                    process_free_dinner_posts_after_portal_check(
                                        client, uid, posts, _user_states_ref, notify_chat_id=uid
                                    )
                                )
                except Exception as ex:
                    print(f"[AUTO] Ошибка user={uid}: {ex}")
                finally:
                    _active_portal_checks.discard(uid)
        except Exception:
            traceback.print_exc()
        # Проверяем раз в час, кому из пользователей пора делать 33-часовую проверку
        await asyncio.sleep(3600)

def _run_login_subprocess(uid: int, account: dict):
    if not account or not account.get("dgist_password") or not account.get("email_app_password"):
        raise RuntimeError("Учётные данные не найдены. Подключи портал заново через /connectmyportal")
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "auto_login_cli.py")
    env = os.environ.copy()
    env.update({
        "CLI_DGIST_USERNAME": str(account.get("dgist_username") or ""),
        "CLI_DGIST_PASSWORD": str(account.get("dgist_password") or ""),
        "CLI_EMAIL_ADDRESS": str(account.get("email_address") or ""),
        "CLI_EMAIL_APP_PASSWORD": str(account.get("email_app_password") or ""),
        "CLI_EMAIL_IMAP_HOST": str(account.get("email_imap_host") or "imap.gmail.com"),
    })
    proc = subprocess.run([sys.executable, script, str(uid)], env=env, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Логин не удался: {tail[-400:]}")

async def handle_dgist_conversation_step(event, uid: int, state, user_states: dict) -> bool:
    if not is_owner(uid):
        return False
    txt = (event.text or "").strip()
    if state == "waiting_for_dgist_username":
        if not txt:
            await event.reply("Логин не может быть пустым.")
            return True
        user_states[uid] = ("waiting_for_dgist_password", txt)
        await event.reply("🎓 **Подключение DGIST** (2/4)\nВведи пароль от портала (сообщение удалю):")
        return True

    if isinstance(state, tuple) and state[0] == "waiting_for_dgist_password":
        try: await event.delete()
        except Exception: pass
        if not txt:
            await event.reply("Пароль не может быть пустым.")
            return True
        user_states[uid] = ("waiting_for_dgist_email", state[1], txt)
        await event.reply("🎓 **Подключение DGIST** (3/4)\nВведи email, куда приходит 2FA код:")
        return True

    if isinstance(state, tuple) and state[0] == "waiting_for_dgist_email":
        if "@" not in txt:
            await event.reply("Это не похоже на email. Попробуй ещё раз:")
            return True
        user_states[uid] = ("waiting_for_dgist_email_app_password", state[1], state[2], txt)
        await event.reply("🎓 **Подключение DGIST** (4/4)\nВведи App Password от почты (сообщение удалю):")
        return True

    if isinstance(state, tuple) and state[0] == "waiting_for_dgist_email_app_password":
        _, u, p, em = state
        try: await event.delete()
        except Exception: pass
        if not txt:
            await event.reply("App Password не может быть пустым.")
            return True
        try:
            await asyncio.to_thread(save_dgist_account, uid, u, p, em, txt)
            user_states.pop(uid, None)
            await event.reply("✅ **Портал успешно подключён!** Пароли зашифрованы.\n\nКоманда /checkportal проверяет объявления.")
        except Exception as ex:
            user_states.pop(uid, None)
            await event.reply(f"❌ Ошибка сохранения: {ex}\nПопробуй запустить /connectmyportal снова.")
        return True

    return False