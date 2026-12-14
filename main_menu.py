"""
main_menu.py
------------
Главное меню Кристины: всё основное — в одно нажатие.

- Постоянная кнопка «🏠 Меню» внизу личного чата (reply-клавиатура) и команда /menu.
- Инлайн-меню с разделами; каждая кнопка сразу запускает функцию бота
  (оценки, прогноз, столовая, шаттл, брифинг, расходы, календарь и т.д.).
- Экран «⚙️ Подключения» показывает, что уже подключено, и подключает в один тап.
"""

import asyncio
import traceback

from telethon import Button, events

MENU_BUTTON_TEXT = "🏠 Меню"


class _CallbackAsMessage:
    """Адаптер: позволяет вызывать функции «команд» (ожидающие сообщение) из нажатия инлайн-кнопки."""

    def __init__(self, cb_event, message_id: int):
        self._cb = cb_event
        self.client = cb_event.client
        self.sender_id = cb_event.sender_id
        self.chat_id = cb_event.chat_id
        self.is_private = cb_event.is_private
        self.id = message_id
        self.raw_text = ""
        self.text = ""
        self.message = None
        self.pattern_match = None

    async def reply(self, *args, **kwargs):
        kwargs.pop("reply_to", None)
        return await self.client.send_message(self.chat_id, *args, **kwargs)

    respond = reply

    async def get_sender(self):
        return await self._cb.get_sender()

    async def get_chat(self):
        return await self._cb.get_chat()

    def __getattr__(self, name):
        return getattr(self._cb, name)


def reply_keyboard():
    return [[Button.text(MENU_BUTTON_TEXT, resize=True)]]


def build_menu(owner: bool) -> tuple[str, list]:
    txt = (
        "🏠 <b>Главное меню</b>\n\n"
        "Выбирай — всё запускается одним нажатием. А можно просто написать мне обычным текстом "
        "(<i>«какие у меня оценки?»</i>, <i>«что сегодня в столовой?»</i>)."
    )
    btns = [
        [Button.inline("📊 Оценки", b"mm:grades"), Button.inline("🔮 Прогноз грейда", b"mm:forecast")],
        [Button.inline("📅 Календарь", b"mm:calendar"), Button.inline("⏰ Дедлайны из почты", b"mm:deadlines")],
        [Button.inline("🍱 Столовая", b"mm:food"), Button.inline("🚌 Шаттл", b"mm:bus")],
        [Button.inline("☀️ Брифинг дня", b"mm:briefing"), Button.inline("💸 Расходы", b"mm:spent")],
        [Button.inline("🇰🇷 Everytime", b"mm:everytime"), Button.inline("🛂 Виза и ARC", b"mm:visa")],
        [Button.inline("📚 Статьи", b"mm:paper"), Button.inline("📸 InstaSwipe", b"mm:insta")],
    ]
    if owner:
        btns.append([Button.inline("🎓 Проверить портал", b"mm:portal"), Button.inline("🍽 Лекции с ужином", b"mm:dinner")])
    btns.append([Button.inline("⚙️ Подключения", b"mm:connections"), Button.inline("❓ Все команды", b"mm:help")])
    return txt, btns


def build_connections(uid: int, owner: bool, google_connected: bool) -> tuple[str, list]:
    import dgist_lms
    import everytime_monitor as etm

    lms_ok = dgist_lms.is_lms_connected(uid)
    try:
        et_ok = bool(etm.load_everytime_cookie(uid))
    except Exception:
        et_ok = False
    portal_ok = False
    if owner:
        try:
            from dgist_accounts import load_dgist_account
            portal_ok = load_dgist_account(uid) is not None
        except Exception:
            pass

    def mark(ok: bool) -> str:
        return "✅" if ok else "⚪️"

    lines = [
        "⚙️ <b>Подключения</b>",
        "",
        f"{mark(lms_ok)} <b>DGIST LMS</b> — оценки, силлабусы, прогноз грейда",
        f"{mark(google_connected)} <b>Google</b> — Gmail, календарь, дедлайны",
        f"{mark(et_ok)} <b>Everytime</b> — лента и уведомления",
    ]
    if owner:
        lines.append(f"{mark(portal_ok)} <b>Портал DGIST</b> — объявления и лекции")
    lines.append("\n🔐 Пароли и сессии хранятся только в зашифрованном виде.")

    btns = []
    btns.append([Button.inline("🔌 Отключить LMS" if lms_ok else "🔗 Подключить LMS", b"lms:off" if lms_ok else b"lms:connect")])
    btns.append([Button.inline("🔄 Переподключить Google" if google_connected else "🔗 Подключить Google", b"mm:google")])
    if not et_ok:
        btns.append([Button.inline("🔗 Подключить Everytime", b"mm:et_connect")])
    if owner and not portal_ok:
        btns.append([Button.inline("🔗 Подключить портал", b"mm:portal_connect")])
    btns.append([Button.inline("⬅️ Меню", b"mm:menu")])
    return "\n".join(lines), btns


def register_main_menu(client, user_states: dict, *, is_owner, show_calendar, build_auth_url, load_user_creds, help_builder):
    """Регистрирует меню. Функции из main.py передаются явно, чтобы не было циклического импорта."""

    async def send_menu(event, with_keyboard: bool = True):
        txt, btns = build_menu(is_owner(event.sender_id))
        if with_keyboard and event.is_private:
            # Reply-клавиатуру и инлайн-кнопки нельзя повесить на одно сообщение — ставим клавиатуру отдельной строкой
            await event.respond("Кнопка «🏠 Меню» теперь всегда внизу чата 👇", buttons=reply_keyboard())
        await event.respond(txt, parse_mode="html", buttons=btns, link_preview=False)

    @client.on(events.NewMessage(pattern=r"(?i)^/(menu|меню)(@\w+)?(\s|$)"))
    async def menu_cmd(e):
        await send_menu(e, with_keyboard=e.is_private)

    @client.on(events.NewMessage(pattern=r"^/start(@\w+)?(\s|$)"))
    async def start_menu(e):
        if e.is_private:
            await send_menu(e)

    @client.on(events.NewMessage(pattern=rf"^{MENU_BUTTON_TEXT}$"))
    async def menu_button(e):
        user_states.pop(e.sender_id, None)
        await send_menu(e, with_keyboard=False)

    @client.on(events.CallbackQuery(pattern=rb"^mm:"))
    async def menu_cb(event):
        action = event.data.decode("utf-8", "ignore").split(":", 1)[1]
        uid = event.sender_id
        owner = is_owner(uid)
        msg = await event.get_message()
        ev = _CallbackAsMessage(event, msg.id if msg else 0)

        try:
            if action == "menu":
                await event.answer()
                txt, btns = build_menu(owner)
                return await event.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
            if action == "help":
                await event.answer()
                txt, btns = help_builder(owner, expanded=True)
                return await event.respond(txt, parse_mode="html", buttons=btns, link_preview=False)
            if action == "connections":
                await event.answer()
                creds = await asyncio.to_thread(load_user_creds, uid)
                txt, btns = await asyncio.to_thread(build_connections, uid, owner, bool(creds))
                return await event.edit(txt, parse_mode="html", buttons=btns, link_preview=False)

            # Личные данные (оценки, расходы, почта) — только в личке
            if not event.is_private and action in ("grades", "forecast", "spent", "visa", "deadlines", "calendar", "google"):
                return await event.answer("🔒 Это личное — открой меню в личке с ботом", alert=True)

            await event.answer("⏳")
            if action == "grades":
                from lms_bot_handlers import run_lms_grades
                await run_lms_grades(ev, uid)
            elif action == "forecast":
                import dgist_lms
                from lms_bot_handlers import NOT_CONNECTED_TEXT, run_lms_forecast
                if not await asyncio.to_thread(dgist_lms.is_lms_connected, uid):
                    await ev.reply(NOT_CONNECTED_TEXT, parse_mode="html", buttons=[[Button.inline("🔗 Подключить LMS", b"lms:connect")]])
                else:
                    await run_lms_forecast(ev, uid)
            elif action == "calendar":
                await show_calendar(ev)
            elif action == "deadlines":
                from academic_tools import scan_gmail_for_deadlines
                await scan_gmail_for_deadlines(client, ev, uid)
            elif action == "food":
                from dgist_campus import run_food_command
                await run_food_command(ev)
            elif action == "bus":
                from dgist_campus import run_bus_command
                await run_bus_command(ev)
            elif action == "briefing":
                from briefing_and_digest import build_morning_briefing_html
                st = await ev.reply("☀️ Собираю брифинг…")
                txt, btns = await build_morning_briefing_html(uid)
                await st.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
            elif action == "spent":
                from expenses_tracker import build_expense_stats_html
                txt, btns = await asyncio.to_thread(build_expense_stats_html, uid, "month")
                await ev.reply(txt, parse_mode="html", buttons=btns)
            elif action == "visa":
                from korea_docs_guard import build_docs_hub_html
                txt, btns = await asyncio.to_thread(build_docs_hub_html, uid)
                await ev.reply(txt, parse_mode="html", buttons=btns)
            elif action == "everytime":
                from everytime_bot_handlers import run_everytime_command
                await run_everytime_command(ev)
            elif action == "paper":
                from academic_tools import run_paper_command
                await run_paper_command(client, ev, uid, "")
            elif action == "insta":
                from instaswipe_handlers import send_instaswipe_hub
                await send_instaswipe_hub(client, ev, uid, user_states)
            elif action == "portal" and owner:
                from dgist_bot_handlers import run_portal_check
                await run_portal_check(ev)
            elif action == "dinner" and owner:
                from event_registration import scan_and_register_dinner_events
                await scan_and_register_dinner_events(client, ev, uid, user_states)
            elif action == "google":
                await ev.reply(
                    "🔗 Подключение Google (Gmail + Календарь): открой ссылку и разреши доступ.",
                    buttons=[[Button.url("Открыть Google", build_auth_url(uid))]],
                )
            elif action == "et_connect":
                user_states[uid] = "waiting_for_everytime_cookie"
                await ev.reply(
                    "🇰🇷 <b>Подключение Everytime</b>\n\n"
                    "Открой <code>everytime.kr</code> на компьютере (где ты вошла), нажми F12 → Application → Cookies → "
                    "<code>https://everytime.kr</code>, скопируй значение <b>etsid</b> и пришли мне сюда. Отмена — /cancel",
                    parse_mode="html",
                )
            elif action == "portal_connect" and owner:
                user_states[uid] = "waiting_for_dgist_username"
                await ev.reply("🎓 <b>Подключение портала DGIST</b> (1/4)\n\nВведи логин от портала:", parse_mode="html")
        except Exception as ex:
            traceback.print_exc()
            await ev.reply(f"❌ Не получилось: {str(ex)[:300]}")
