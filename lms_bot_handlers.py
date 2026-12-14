"""
lms_bot_handlers.py
-------------------
Telegram-интерфейс DGIST LMS: подключение аккаунта, оценки по курсам,
системы оценивания из силлабусов и прогноз итогового грейда.

Оценки — личные данные, поэтому всё показывается только в личном чате с ботом.
"""

import asyncio
import re
import traceback

from telethon import Button, events

import dgist_lms as lms
from dgist_lms import esc

_pending_username: dict[int, str] = {}
_busy: set[int] = set()

PRIVATE_ONLY_TEXT = "🔒 Оценки — личное. Напиши мне в личку: /lms"
NOT_CONNECTED_TEXT = (
    "🎓 <b>DGIST LMS не подключена</b>\n\n"
    "Нажми /connectlms — я сама буду входить в lms.dgist.ac.kr, смотреть оценки, читать силлабусы "
    "и прикидывать итоговый грейд.\n"
    "🔐 Логин, пароль и сессия хранятся только в зашифрованном виде."
)


def _term_key(term: str) -> str:
    y, o = lms.term_sort_key(term)
    return f"{y}-{o}"


def _term_by_key(courses: list[dict], key: str | None) -> str | None:
    if key:
        for t in lms.list_terms(courses):
            if _term_key(t) == key:
                return t
    return lms.default_term(courses)


def _short_term(term: str) -> str:
    y, o = lms.term_sort_key(term)
    return f"{y} {({1: 'весна', 2: 'лето', 3: 'осень', 4: 'зима'}).get(o, '')}".strip()


def _fmt_num(x) -> str:
    if x is None:
        return "—"
    return f"{x:.1f}".rstrip("0").rstrip(".") if isinstance(x, float) else str(x)


def _hub_buttons() -> list:
    return [
        [Button.inline("📊 Мои оценки", b"lms:g:"), Button.inline("🔮 Прогноз грейда", b"lms:f:")],
        [Button.inline("📚 Системы оценивания", b"lms:p:")],
        [Button.inline("🔌 Отключить LMS", b"lms:off")],
    ]


def _term_switch_row(courses: list[dict], current: str, action: str) -> list:
    row = []
    for t in lms.list_terms(courses)[:4]:
        if t == current:
            continue
        row.append(Button.inline(f"🗂 {_short_term(t)}", f"lms:{action}:{_term_key(t)}".encode()))
    return row[:3]


# ─────────────────────────────────────────────────────────────────────────────
# Построение экранов (синхронно, вызывается через asyncio.to_thread)
# ─────────────────────────────────────────────────────────────────────────────

def build_hub(uid: int) -> tuple[str, list]:
    if not lms.is_lms_connected(uid):
        return NOT_CONNECTED_TEXT, [[Button.inline("🔗 Подключить LMS", b"lms:connect")]]
    courses = lms.list_courses(uid)
    term = lms.default_term(courses)
    n = sum(1 for c in courses if c["term"] == term)
    txt = (
        "🎓 <b>DGIST LMS</b>\n\n"
        f"Текущий семестр: <b>{esc(lms.term_label(term))}</b> · курсов: {n}\n"
        "Что посмотрим?"
    )
    return txt, _hub_buttons()


def build_grades_overview(uid: int, term_key: str | None = None, refresh: bool = False) -> tuple[str, list]:
    courses = lms.list_courses(uid, refresh=refresh)
    term = _term_by_key(courses, term_key)
    term_courses = [c for c in courses if c["term"] == term]
    lines = [f"📊 <b>Оценки · {esc(lms.term_label(term))}</b>", ""]
    btns, row = [], []
    for c in term_courses:
        grades = lms.get_course_grades(uid, c["id"], refresh=refresh)
        policy = lms.load_policy(uid, c["id"])
        st = lms.compute_course_standing(grades, policy)
        lines.append(f"<b>{esc(c['short'])}</b>")
        if st["weighted_percent"] is not None:
            lines.append(
                f"▸ <b>{_fmt_num(st['weighted_percent'])}%</b> по весам силлабуса "
                f"<i>(оценено {int(st['weight_covered'])}% веса)</i>"
            )
        elif st["points_percent"] is not None:
            lines.append(f"▸ <b>{_fmt_num(st['points_percent'])}%</b> по сумме баллов · {st['graded_count']}/{st['total_count']} работ")
        else:
            lines.append("▸ <i>пока нет оценок</i>")
        row.append(Button.inline(f"📘 {c['short'][:28]}", f"lms:c:{c['id']}".encode()))
        if len(row) == 2:
            btns.append(row)
            row = []
    if row:
        btns.append(row)
    if not term_courses:
        lines.append("<i>В этом семестре курсов нет.</i>")
    lines.append("\n<i>Нажми на курс, чтобы увидеть все работы.</i>")
    tk = _term_key(term) if term else ""
    btns.append([Button.inline("🔮 Прогноз", f"lms:f:{tk}".encode()), Button.inline("🔄 Обновить", f"lms:gr:{tk}".encode())])
    switch = _term_switch_row(courses, term, "g")
    if switch:
        btns.append(switch)
    return "\n".join(lines), btns


def _policy_lines(policy: dict | None, standing: dict) -> list[str]:
    if not policy or not policy.get("extracted_at"):
        return ["📄 <i>Систему оценивания ещё не читала — нажми «Прочитать силлабус».</i>"]
    if not policy.get("found"):
        checked = ", ".join(policy.get("checked_files") or []) or "подходящих файлов нет"
        return [f"📄 <i>В материалах не нашла системы оценивания (смотрела: {esc(checked)}).</i>"]
    out = ["<b>По силлабусу</b>"]
    comp_stats = {c["name"]: c for c in standing.get("components", [])}
    for comp in policy.get("components") or []:
        cs = comp_stats.get(comp.get("name")) or {}
        avg = f" · сейчас <b>{_fmt_num(cs.get('avg_percent'))}%</b>" if cs.get("avg_percent") is not None else " · <i>нет оценок</i>"
        extra = f" <i>({esc(comp['notes'])})</i>" if comp.get("notes") else ""
        out.append(f"• {esc(comp.get('name'))} — {_fmt_num(float(comp.get('weight_percent') or 0))}%{avg}{extra}")
    curve = {"yes": "есть", "no": "нет (абсолютная шкала)"}.get(policy.get("curve"), "неизвестно")
    out.append(f"〰️ Кёрв: <b>{curve}</b>" + (f" — {esc(policy['curve_details'])}" if policy.get("curve_details") else ""))
    if policy.get("letter_cutoffs"):
        out.append(f"🔤 Шкала: {esc(policy['letter_cutoffs'])}")
    if policy.get("other_rules"):
        out.append(f"⚠️ {esc(policy['other_rules'])}")
    if standing.get("weighted_percent") is not None:
        out.append(f"▸ Итого сейчас: <b>{_fmt_num(standing['weighted_percent'])}%</b> <i>(оценено {int(standing['weight_covered'])}% веса)</i>")
    src = ", ".join(policy.get("source_files") or [])
    if src:
        out.append(f"<i>Источник: {esc(src)}</i>")
    return out


def build_course_detail(uid: int, course_id: str) -> tuple[str, list]:
    courses = lms.list_courses(uid)
    course = next((c for c in courses if c["id"] == course_id), None)
    if not course:
        return "Курс не найден — обнови список: /lms", [[Button.inline("⬅️ Назад", b"lms:g:")]]
    grades = lms.get_course_grades(uid, course_id)
    policy = lms.load_policy(uid, course_id)
    st = lms.compute_course_standing(grades, policy)

    lines = [f"📘 <b>{esc(course['short'])}</b>", f"<i>{esc(course['korean'])} · {esc(lms.term_label(course['term']))}</i>", ""]
    work = [g for g in grades if not g["calculated"]]
    totals = [g for g in grades if g["calculated"] and g["graded"]]
    if work:
        lines.append("<b>Работы</b>")
        for g in work:
            if g["exempt"]:
                lines.append(f"➖ {esc(g['name'])} — освобождён(а)")
            elif g["graded"]:
                pct = f" · {_fmt_num(round(g['score'] / g['possible'] * 100, 1))}%" if g["possible"] else ""
                lines.append(f"✅ {esc(g['name'])} — {_fmt_num(g['score'])}/{_fmt_num(g['possible'])}{pct}")
            else:
                lines.append(f"⏳ {esc(g['name'])} — нет оценки")
    else:
        lines.append("<i>В журнале пока нет работ.</i>")
    for g in totals:
        lines.append(f"Σ {esc(g['name'])} — <b>{esc(g['text'] or _fmt_num(g['score']))}</b>" + (f"/{_fmt_num(g['possible'])}" if g["possible"] else ""))
    if st["points_percent"] is not None and st["weighted_percent"] is None:
        lines.append(f"▸ По сумме баллов: <b>{_fmt_num(st['points_percent'])}%</b>")
    lines.append("")
    lines.extend(_policy_lines(policy, st))
    stats = (policy or {}).get("class_stats")
    if stats and (stats.get("mean") is not None or stats.get("std") is not None):
        lines.append(f"👥 Класс: среднее <b>{_fmt_num(stats.get('mean'))}</b>, σ <b>{_fmt_num(stats.get('std'))}</b> <i>(вручную)</i>")

    text = "\n".join(lines)
    if len(text) > 3900:
        text = text[:3880] + "\n…"
    read_label = "📄 Перечитать силлабус" if policy and policy.get("extracted_at") else "📄 Прочитать силлабус"
    term_key = _term_key(course["term"])
    btns = [
        [Button.inline("🔮 Прогноз по курсу", f"lms:fc:{course_id}".encode()), Button.inline(read_label, f"lms:rp:{course_id}".encode())],
        [Button.inline("👥 Среднее и σ класса", f"lms:s:{course_id}".encode())],
        [Button.inline("⬅️ К списку курсов", f"lms:g:{term_key}".encode())],
    ]
    return text, btns


def build_policies_overview(uid: int, term: str) -> tuple[str, list]:
    courses = [c for c in lms.list_courses(uid) if c["term"] == term]
    lines = [f"📚 <b>Системы оценивания · {esc(lms.term_label(term))}</b>", ""]
    btns, row = [], []
    for c in courses:
        p = lms.load_policy(uid, c["id"]) or {}
        lines.append(f"<b>{esc(c['short'])}</b>")
        if p.get("found") and p.get("components"):
            comps = ", ".join(f"{x.get('name')} {_fmt_num(float(x.get('weight_percent') or 0))}%" for x in p["components"])
            curve = {"yes": "кёрв есть", "no": "без кёрва"}.get(p.get("curve"), "кёрв неизвестен")
            lines.append(f"▸ {esc(comps)} · <i>{curve}</i>")
        else:
            lines.append("▸ <i>в материалах не нашла</i>")
        row.append(Button.inline(f"📘 {c['short'][:28]}", f"lms:c:{c['id']}".encode()))
        if len(row) == 2:
            btns.append(row)
            row = []
    if row:
        btns.append(row)
    btns.append([Button.inline("🔮 Прогноз", f"lms:f:{_term_key(term)}".encode()), Button.inline("⬅️ Меню LMS", b"lms:hub")])
    return "\n".join(lines), btns


def format_forecast(fc, title: str, term_key: str = "") -> tuple[str, list]:
    lines = [f"🔮 <b>Прогноз грейдов · {esc(title)}</b>", ""]
    for c in fc.courses:
        lines.append(f"<b>{esc(c.course)}</b> — <b>{esc(c.expected_grade)}</b> <i>({esc(c.grade_range)})</i>")
        lines.append(f"<i>уверенность: {esc(c.confidence)}</i>")
        lines.append(esc(c.reasoning))
        if c.to_improve:
            lines.append(f"💡 {esc(c.to_improve)}")
        lines.append("")
    lines.append(f"📈 {esc(fc.overall)}")
    lines.append("\n<i>Это прикидка по текущим оценкам, а не гарантия. Если знаешь среднее и σ класса — добавь их в карточке курса, прогноз станет точнее.</i>")
    text = "\n".join(lines)
    if len(text) > 4000:
        text = text[:3980] + "\n…"
    btns = [[Button.inline("📊 Оценки", f"lms:g:{term_key}".encode()), Button.inline("⬅️ Меню LMS", b"lms:hub")]]
    return text, btns


def _match_course(courses: list[dict], hint: str) -> dict | None:
    hint = (hint or "").strip().lower()
    if not hint:
        return None
    for c in courses:
        if hint in c["short"].lower() or hint in c["korean"].lower() or hint in (c["code"] or "").lower():
            return c
    words = [w for w in re.split(r"\W+", hint) if len(w) >= 3]
    best, best_score = None, 0
    for c in courses:
        hay = f"{c['short']} {c['korean']}".lower()
        sc = sum(1 for w in words if w in hay)
        if sc > best_score:
            best, best_score = c, sc
    return best


# ─────────────────────────────────────────────────────────────────────────────
# Асинхронные действия
# ─────────────────────────────────────────────────────────────────────────────

def _friendly_error(ex: Exception) -> str:
    if isinstance(ex, lms.LmsNotConnected):
        return NOT_CONNECTED_TEXT
    if isinstance(ex, lms.LmsLoginError):
        return f"❌ <b>Не получилось войти в LMS:</b> {esc(ex)}\nЕсли менял пароль — переподключи: /connectlms"
    return f"❌ <b>Ошибка LMS:</b> {esc(str(ex)[:300])}"


async def _show(event, builder, *args, edit: bool = False):
    try:
        txt, btns = await asyncio.to_thread(builder, *args)
    except Exception as ex:
        traceback.print_exc()
        txt, btns = _friendly_error(ex), None
    if edit:
        await event.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
    else:
        await event.reply(txt, parse_mode="html", buttons=btns, link_preview=False)


async def _ensure_policies(uid: int, courses: list[dict], status_msg, force: bool = False):
    for i, c in enumerate(courses, 1):
        existing = await asyncio.to_thread(lms.load_policy, uid, c["id"])
        if existing and existing.get("extracted_at") and not force:
            continue
        try:
            await status_msg.edit(f"📄 Читаю силлабус {i}/{len(courses)}: <b>{esc(c['short'])}</b>…", parse_mode="html")
        except Exception:
            pass
        try:
            await asyncio.to_thread(lms.extract_course_policy, uid, c, force)
        except Exception as ex:
            print(f"[LMS] policy extraction failed for {c['id']}: {ex}")


async def run_lms_forecast(event, uid: int, course_hint: str = "", term_key: str | None = None, course_id: str | None = None, edit_msg=None):
    if uid in _busy:
        await event.reply("⏳ Уже считаю прогноз, подожди немного.")
        return
    _busy.add(uid)
    st = edit_msg
    try:
        courses = await asyncio.to_thread(lms.list_courses, uid)
        term = _term_by_key(courses, term_key)
        targets = [c for c in courses if c["term"] == term]
        title = lms.term_label(term)
        picked = None
        if course_id:
            picked = next((c for c in courses if c["id"] == course_id), None)
        elif course_hint:
            picked = _match_course(targets, course_hint) or _match_course(courses, course_hint)
        if picked:
            targets, title, term = [picked], picked["short"], picked["term"]
        if not targets:
            await event.reply("В этом семестре нет курсов для прогноза.")
            return
        if st is None:
            st = await event.reply("🔮 Собираю оценки и системы оценивания…")
        else:
            await st.edit("🔮 Собираю оценки и системы оценивания…")
        await _ensure_policies(uid, targets, st)
        await st.edit("🧮 Считаю прогноз…")
        fc = await asyncio.to_thread(lms.build_forecast, uid, targets)
        txt, btns = format_forecast(fc, title, _term_key(term))
        await st.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
    except Exception as ex:
        traceback.print_exc()
        msg = _friendly_error(ex)
        if st:
            await st.edit(msg, parse_mode="html")
        else:
            await event.reply(msg, parse_mode="html")
    finally:
        _busy.discard(uid)


async def run_lms_grades(event, uid: int, course_hint: str = ""):
    if not event.is_private:
        await event.reply(PRIVATE_ONLY_TEXT)
        return
    if not await asyncio.to_thread(lms.is_lms_connected, uid):
        await event.reply(NOT_CONNECTED_TEXT, parse_mode="html", buttons=[[Button.inline("🔗 Подключить LMS", b"lms:connect")]])
        return
    st = await event.reply("📊 Загружаю оценки из LMS…")
    if course_hint:
        try:
            courses = await asyncio.to_thread(lms.list_courses, uid)
            term = lms.default_term(courses)
            c = _match_course([x for x in courses if x["term"] == term], course_hint) or _match_course(courses, course_hint)
            if c:
                await _show(st, build_course_detail, uid, c["id"], edit=True)
                return
        except Exception as ex:
            await st.edit(_friendly_error(ex), parse_mode="html")
            return
    await _show(st, build_grades_overview, uid, None, edit=True)


async def run_lms_hub(event, uid: int):
    if not event.is_private:
        await event.reply(PRIVATE_ONLY_TEXT)
        return
    await _show(event, build_hub, uid)


async def _start_connect(event, uid: int, user_states: dict):
    _pending_username.pop(uid, None)
    user_states[uid] = "lms_wait_username"
    portal = None
    try:
        from dgist_accounts import load_dgist_account
        portal = await asyncio.to_thread(load_dgist_account, uid)
    except Exception:
        pass
    btns = [[Button.inline("🔑 Взять логин и пароль портала DGIST", b"lms:useportal")]] if portal else None
    await event.respond(
        "🎓 <b>Подключение DGIST LMS</b> (1/2)\n\n"
        "Пришли логин от <code>lms.dgist.ac.kr</code> (DGIST ID).\n"
        "🔐 Логин, пароль и сессия хранятся только в зашифрованном виде. Отмена — /cancel",
        parse_mode="html",
        buttons=btns,
    )


async def _finish_connect(event, uid: int, username: str, password: str, user_states: dict):
    user_states.pop(uid, None)
    _pending_username.pop(uid, None)
    st = await event.respond("🔄 Вхожу в LMS через DGIST SSO… (до минуты)")
    try:
        info = await asyncio.to_thread(lms.connect_lms, uid, username, password)
    except Exception as ex:
        traceback.print_exc()
        await st.edit(
            f"❌ <b>Не получилось войти:</b> {esc(str(ex)[:300])}\n\nПопробуй ещё раз: /connectlms",
            parse_mode="html",
        )
        return
    await st.edit(
        f"✅ <b>LMS подключена!</b> Вижу курсов: {info['courses']}.\n\n"
        "Теперь можно спросить меня, например:\n"
        "• <i>«какие у меня оценки?»</i>\n"
        "• <i>«как думаешь, какой грейд я получу по физике?»</i>",
        parse_mode="html",
        buttons=_hub_buttons(),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Диалоговые шаги
# ─────────────────────────────────────────────────────────────────────────────

_NUM_RX = re.compile(r"-?\d+(?:[.,]\d+)?")


async def handle_lms_conversation_step(event, uid: int, state, user_states: dict) -> bool:
    if state == "lms_wait_username":
        username = (event.raw_text or "").strip()
        if not username or username.startswith("/"):
            await event.reply("Пришли логин LMS текстом (или /cancel).")
            return True
        _pending_username[uid] = username
        user_states[uid] = "lms_wait_password"
        await event.reply(
            "🔑 <b>(2/2)</b> Теперь пароль. Сообщение с ним я сразу удалю.",
            parse_mode="html",
        )
        return True

    if state == "lms_wait_password":
        password = event.raw_text or ""
        try:
            await event.delete()
        except Exception:
            pass
        username = _pending_username.get(uid)
        if not username or not password.strip():
            user_states.pop(uid, None)
            await event.respond("Что-то сбилось, начнём заново: /connectlms")
            return True
        await _finish_connect(event, uid, username, password, user_states)
        return True

    if isinstance(state, tuple) and state and state[0] == "lms_wait_stats":
        course_id = state[1]
        txt = (event.raw_text or "").strip()
        if txt in ("-", "—", "сброс", "reset"):
            mean = std = None
        else:
            nums = [float(n.replace(",", ".")) for n in _NUM_RX.findall(txt)]
            if not nums:
                await event.reply("Не вижу чисел. Пришли, например: <code>55 12</code> (среднее и σ) или /cancel", parse_mode="html")
                return True
            mean = nums[0]
            std = nums[1] if len(nums) > 1 else None
        user_states.pop(uid, None)
        await asyncio.to_thread(lms.set_class_stats, uid, course_id, mean, std, txt)
        await _show(event, build_course_detail, uid, course_id)
        return True

    return False


# ─────────────────────────────────────────────────────────────────────────────
# Регистрация хендлеров
# ─────────────────────────────────────────────────────────────────────────────

def register_lms_handlers(client, user_states: dict):

    @client.on(events.NewMessage(pattern=r"(?i)^/(lms)(@\w+)?(\s|$)"))
    async def lms_cmd(e):
        await run_lms_hub(e, e.sender_id)

    @client.on(events.NewMessage(pattern=r"(?i)^/(grades|оценки)(@\w+)?(?:\s+(.*))?$"))
    async def grades_cmd(e):
        await run_lms_grades(e, e.sender_id, (e.pattern_match.group(3) or "").strip())

    @client.on(events.NewMessage(pattern=r"(?i)^/(forecast|прогноз)(@\w+)?(?:\s+(.*))?$"))
    async def forecast_cmd(e):
        if not e.is_private:
            return await e.reply(PRIVATE_ONLY_TEXT)
        if not await asyncio.to_thread(lms.is_lms_connected, e.sender_id):
            return await e.reply(NOT_CONNECTED_TEXT, parse_mode="html")
        await run_lms_forecast(e, e.sender_id, (e.pattern_match.group(3) or "").strip())

    @client.on(events.NewMessage(pattern=r"(?i)^/connectlms(@\w+)?(\s|$)"))
    async def connect_cmd(e):
        if not e.is_private:
            return await e.reply("🔒 Подключать LMS можно только в личке со мной.")
        await _start_connect(e, e.sender_id, user_states)

    @client.on(events.NewMessage(pattern=r"(?i)^/disconnectlms(@\w+)?(\s|$)"))
    async def disconnect_cmd(e):
        await asyncio.to_thread(lms.delete_lms_account, e.sender_id)
        await e.reply("🗑 LMS отключена: логин, пароль, сессия и сохранённые системы оценивания удалены.")

    @client.on(events.CallbackQuery(pattern=rb"^lms:"))
    async def lms_cb(event):
        uid = event.sender_id
        data = event.data.decode("utf-8", "ignore")
        parts = data.split(":", 2)
        action = parts[1] if len(parts) > 1 else ""
        arg = parts[2] if len(parts) > 2 else ""

        if not event.is_private:
            return await event.answer("🔒 Только в личке с ботом", alert=True)

        if action == "connect":
            await event.answer()
            return await _start_connect(event, uid, user_states)
        if action == "useportal":
            from dgist_accounts import load_dgist_account
            acc = await asyncio.to_thread(load_dgist_account, uid)
            if not acc:
                return await event.answer("Портал DGIST не подключён", alert=True)
            await event.answer("Пробую данные портала…")
            return await _finish_connect(event, uid, acc["dgist_username"], acc["dgist_password"], user_states)
        if action == "off":
            await event.answer()
            return await event.edit(
                "Отключить LMS и удалить из базы логин, пароль, сессию и системы оценивания?",
                buttons=[[Button.inline("🗑 Да, отключить", b"lms:offyes"), Button.inline("Отмена", b"lms:hub")]],
            )
        if action == "offyes":
            await asyncio.to_thread(lms.delete_lms_account, uid)
            await event.answer("Готово")
            return await event.edit("🗑 LMS отключена, данные удалены. Подключить снова: /connectlms")

        if not await asyncio.to_thread(lms.is_lms_connected, uid):
            await event.answer()
            return await event.edit(NOT_CONNECTED_TEXT, parse_mode="html", buttons=[[Button.inline("🔗 Подключить LMS", b"lms:connect")]])

        if action == "hub":
            await event.answer()
            return await _show(event, build_hub, uid, edit=True)
        if action in ("g", "gr"):
            await event.answer("Обновляю…" if action == "gr" else "")
            if action == "gr":
                await event.edit("🔄 Обновляю оценки…")
            return await _show(event, build_grades_overview, uid, arg or None, action == "gr", edit=True)
        if action == "c":
            await event.answer()
            return await _show(event, build_course_detail, uid, arg, edit=True)
        if action == "rp":
            await event.answer("Читаю силлабус…")
            courses = await asyncio.to_thread(lms.list_courses, uid)
            course = next((c for c in courses if c["id"] == arg), None)
            if course:
                msg = await event.get_message()
                await _ensure_policies(uid, [course], msg, force=True)
            return await _show(event, build_course_detail, uid, arg, edit=True)
        if action == "s":
            await event.answer()
            user_states[uid] = ("lms_wait_stats", arg)
            return await event.respond(
                "👥 Пришли <b>среднее</b> и <b>стандартное отклонение</b> класса (в % или баллах итога), например: <code>55 12</code>\n"
                "Если известно только среднее — одно число. Сбросить — <code>-</code>, отмена — /cancel",
                parse_mode="html",
            )
        if action == "f":
            await event.answer()
            msg = await event.get_message()
            return await run_lms_forecast(event, uid, term_key=arg or None, edit_msg=msg)
        if action == "fc":
            await event.answer()
            msg = await event.get_message()
            return await run_lms_forecast(event, uid, course_id=arg, edit_msg=msg)
        if action == "p":
            await event.answer()
            msg = await event.get_message()
            courses = await asyncio.to_thread(lms.list_courses, uid)
            term = _term_by_key(courses, arg or None)
            await _ensure_policies(uid, [c for c in courses if c["term"] == term], msg)
            return await _show(event, build_policies_overview, uid, term, edit=True)
        await event.answer()
