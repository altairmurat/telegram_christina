import os, re, time, asyncio, requests
from collections import defaultdict, deque
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from env import GEMINI_API_KEY
from timezone_helper import get_user_now

if not GEMINI_API_KEY:
    raise RuntimeError("GEMINI_API_KEY not found in .env")

client = genai.Client(api_key=GEMINI_API_KEY)
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
# 5 пар текстовых реплик (5 от пользователя + 5 ответов ассистента = 10 элементов)
user_contexts = defaultdict(lambda: deque(maxlen=10))
# Недавнее вложение (PDF/фото) на пользователя в RAM (макс. 15 пользователей, TTL 15 минут, ≤ 8 МБ),
# чтобы 20 МБ PDF или 10 фото не висели в deque истории бесконечно
_recent_attachments: dict[int, dict] = {}
_ATTACHMENT_TTL_SEC = 15 * 60
_MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
_MAX_ATTACHED_USERS = 15
# Хранилище последних объявлений портала DGIST (полный текст + ссылки) для владельца
portal_context_store: dict[int, str] = {}
_portal_posts_cache: dict[int, list[dict]] = {}


def clear_user_context(user_id: int | None) -> None:
    """Очищает историю диалога и кэш недавнего вложения для пользователя."""
    if not user_id:
        return
    uid = int(user_id)
    if uid in user_contexts:
        user_contexts[uid].clear()
    _recent_attachments.pop(uid, None)


def _store_recent_attachment(uid: int, kind: str, parts: list, label: str) -> None:
    total_bytes = sum(
        len(getattr(getattr(p, "inline_data", None), "data", b"") or b"")
        for p in parts
    )
    if total_bytes > _MAX_ATTACHMENT_BYTES:
        return
    if uid in _recent_attachments:
        _recent_attachments.pop(uid, None)
    while len(_recent_attachments) >= _MAX_ATTACHED_USERS:
        oldest_uid = next(iter(_recent_attachments))
        _recent_attachments.pop(oldest_uid, None)
    _recent_attachments[uid] = {
        "ts": time.time(),
        "kind": kind,
        "parts": list(parts),
        "label": label,
    }


def _get_relevant_attachment_parts(uid: int | None, chat_text: str) -> list:
    if not uid or int(uid) not in _recent_attachments:
        return []
    entry = _recent_attachments[int(uid)]
    age = time.time() - entry.get("ts", 0)
    if age > _ATTACHMENT_TTL_SEC:
        _recent_attachments.pop(int(uid), None)
        return []
    low = (chat_text or "").lower()
    refs = (
        "пдф", "pdf", "файл", "документ", "фото", "картинк", "скрин", "слайд",
        "страниц", "там", "на нём", "на нем", "в нём", "в нем", "на фото", "из него",
        "по нему", "по фото", "ещё", "еще", "подробнее", "переведи", "реши", "задач",
    )
    if age <= 180 or any(r in low for r in refs):
        return list(entry.get("parts") or [])
    return []


def _recent_history_text(hist, last_n: int = 4, max_chars: int = 1200) -> str:
    """Собирает последние N текстовых реплик диалога в компактную строку для роутера и гейтинга."""
    if not hist:
        return ""
    lines = []
    for item in list(hist)[-last_n:]:
        role = "User" if getattr(item, "role", "") == "user" else "Assistant"
        txt_chunks = [getattr(p, "text", "") for p in (getattr(item, "parts", None) or []) if getattr(p, "text", "")]
        joined = " ".join(txt_chunks).strip()
        if joined:
            lines.append(f"{role}: {joined[:350]}")
    res = "\n".join(lines)
    return res[-max_chars:] if len(res) > max_chars else res


def _wants_detailed_answer(text: str) -> bool:
    s = text or ""
    if len(s) > 220:
        return True
    low = s.lower()
    detail_triggers = (
        "подробн", "полностью", "распиш", "конспект", "эссе", "сочинен", "вопрос",
        "список", "таблиц", "код", "скрипт", "реши", "задач", "переведи", "анализ",
        "разбери", "объясни", "сравни", "план", "составь", "приготовь", "прожарь",
        "detailed", "full", "explain", "code", "questions", "essay", "translate",
        "summarize", "list",
    )
    return any(t in low for t in detail_triggers)


def _needs_portal_context(chat_text: str, recent_text: str = "") -> bool:
    low = (chat_text or "").lower()
    portal_kw = (
        "портал", "dgist", "объявлен", "пост", "лекц", "ужин", "ссылк", "стипенд",
        "дедлайн", "регистрац", "заявк", "семинар", "журнал", "notice", "portal",
    )
    if any(k in low for k in portal_kw):
        return True
    if re.search(r"#\d+\b", low):
        return True
    if re.search(r"\b\d{1,2}\b", low) and any(k in low for k in ("ссылк", "пост", "номер", "про ")):
        return True
    rec_low = (recent_text or "").lower()
    if any(k in rec_low for k in ("dgist", "портал", "объявлен", "post #")) and any(
        k in low for k in ("там", "него", "ней", "этот", "эта", "ссылк", "подробнее", "переведи")
    ):
        return True
    return False


def _needs_everytime_context(chat_text: str, recent_text: str = "") -> bool:
    low = (chat_text or "").lower()
    et_kw = (
        "everytime", "еверитайм", "эвритайм", "에타", "에브리타임", "пост", "коммент",
        "общаг", "201", "기숙사", "foreigner", "외국인", "форум", "перевод",
    )
    if any(k in low for k in et_kw):
        return True
    rec_low = (recent_text or "").lower()
    if any(k in rec_low for k in ("everytime", "еверитайм", "에브리타임")) and any(
        k in low for k in ("там", "пост", "коммент", "ссылк", "подробнее", "переведи", "о чём", "о чем")
    ):
        return True
    return False


def format_portal_posts_for_context(posts: list[dict], target_nums: set[int] | None = None) -> str:
    if not posts:
        return ""
    blocks = []
    for idx, p in enumerate(posts[:15], 1):
        links_list = p.get("links") or []
        links_str = "\n".join(
            f"   - {lk.get('label', 'Ссылка')}: {lk.get('url', '')}"
            for lk in links_list if isinstance(lk, dict) and lk.get("url")
        )
        post_url = p.get("post_url") or ""
        text_limit = 2500 if (target_nums and idx in target_nums) else 750
        full_txt = (p.get("full_text") or p.get("summary") or "")[:text_limit]
        block = (
            f"Объявление #{idx}: {p.get('title', 'Без названия')}\n"
            f"Раздел: {p.get('category', 'DGIST')} | Дата: {p.get('date', '')}\n"
            f"Суть: {p.get('summary', '')}\n"
        )
        if post_url:
            block += f"Ссылка на пост: {post_url}\n"
        if links_str:
            block += f"Ссылки:\n{links_str}\n"
        if full_txt:
            block += f"Текст:\n{full_txt}\n"
        blocks.append(block)
    return "\n---\n".join(blocks)


def store_portal_context(user_id: int | None, posts: list[dict]) -> None:
    """Сохраняет вытащенные объявления с портала (для контекстного доступа по запросу, без засорения истории чата)."""
    if not posts or not user_id:
        return
    from env import OWNER_ID
    if int(user_id) != int(OWNER_ID):
        return
    uid = int(user_id)
    _portal_posts_cache[uid] = list(posts)
    ctx_text = format_portal_posts_for_context(posts)
    if ctx_text:
        portal_context_store[uid] = ctx_text


def _get_portal_context_for_user(user_id: int | None, target_nums: set[int] | None = None) -> str:
    if not user_id:
        return ""
    from env import OWNER_ID
    if int(user_id) != int(OWNER_ID):
        return ""
    uid = int(user_id)
    cached_posts = _portal_posts_cache.get(uid)
    if cached_posts:
        return format_portal_posts_for_context(cached_posts, target_nums=target_nums)
    ctx = portal_context_store.get(uid)
    if ctx:
        return ctx
    try:
        from dgist_accounts import load_dgist_seen_ids, get_dgist_creds
        if not get_dgist_creds(uid):
            return ""
        seen = load_dgist_seen_ids(uid)
        recent = seen.get("__recent_posts__", []) if isinstance(seen, dict) else []
        if recent:
            _portal_posts_cache[uid] = recent
            ctx = format_portal_posts_for_context(recent, target_nums=target_nums)
            portal_context_store[uid] = ctx
            return ctx
    except Exception:
        pass
    return ""


def _load_portal_posts_for_index(uid: int) -> list[dict]:
    cached = _portal_posts_cache.get(uid)
    if cached:
        return list(cached)
    try:
        from dgist_accounts import load_dgist_seen_ids, get_dgist_creds
        if not get_dgist_creds(uid):
            return []
        seen = load_dgist_seen_ids(uid)
        recent = list(seen.get("__recent_posts__", [])) if isinstance(seen, dict) else []
        if recent:
            _portal_posts_cache[uid] = recent
            return recent
    except Exception:
        pass
    return []


def _format_compact_portal_index(user_id: int | None, text: str, reply_text: str = "") -> str:
    """Компактный индекс свежих постов портала DGIST для роутера намерений (только при наличии триггеров)."""
    if not user_id:
        return ""
    try:
        from env import OWNER_ID
        if int(user_id) != int(OWNER_ID):
            return ""
    except Exception:
        return ""

    combined = f"{text or ''} {reply_text or ''}".lower()
    has_num_ref = bool(re.search(r"(?:#|№)\s*\d", combined))
    trigger_kw = (
        "пост", "ивент", "меропр", "лекц", "семинар", "ужин", "портал",
        "запиш", "зарегистр", "заявк", "календар", "dgist", "notiwr_no",
        "этот", "туда", "номер",
    )
    if not has_num_ref and not any(k in combined for k in trigger_kw):
        return ""

    posts = _load_portal_posts_for_index(int(user_id))
    if not posts:
        return ""

    try:
        from google_forms_auto import extract_registration_urls_from_post
    except Exception:
        extract_registration_urls_from_post = lambda _p: []

    indexed = posts[:15]
    lines = []
    for idx, p in enumerate(indexed, 1):
        urls = extract_registration_urls_from_post(p)
        tag = "[HAS_FORM]" if urls else "[NO_FORM]"
        lines.append(f"#{idx}: {p.get('title', 'Без названия')} | pub:{p.get('date', '')} | {tag}")

    # Выделяем конкретно упомянутые номера постов (в запросе пользователя или по NOTIWR_NO в reply)
    target_nums: set[int] = set()
    for m in re.finditer(
        r"(?:#|№|пост\s*|ивент\s*|мероприяти[еяю]\s*|лекци[яию]\s*|номер\s*|новост[ьи]\s*|запиш\S*\s+(?:на\s+)?)(\d{1,2})\b",
        text or "",
        re.I,
    ):
        n = int(m.group(1))
        if 1 <= n <= len(indexed):
            target_nums.add(n)
    for m in re.finditer(
        r"\b(\d{1,2})(?:-?[йяегому]+)?\s*(?:пост|ивент|мероприяти|лекци|номер|новост)",
        text or "",
        re.I,
    ):
        n = int(m.group(1))
        if 1 <= n <= len(indexed):
            target_nums.add(n)
    if not target_nums:
        for m in re.finditer(r"NOTIWR_NO=(\d+)", reply_text or "", re.I):
            pid = m.group(1)
            for idx, p in enumerate(indexed, 1):
                if str(p.get("post_id") or "") == pid:
                    target_nums.add(idx)

    details_blocks = []
    for n in sorted(target_nums)[:3]:
        p = indexed[n - 1]
        links_str = ", ".join(
            f"{lk.get('label', 'link')}: {lk.get('url', '')}"
            for lk in (p.get("links") or [])[:5]
            if isinstance(lk, dict) and lk.get("url")
        )
        full_snippet = (p.get("full_text") or p.get("summary") or "")[:800]
        blk = (
            f"[Details for #{n}]\n"
            f"Title: {p.get('title', '')}\n"
            f"Pub date: {p.get('date', '')}\n"
            f"Summary: {p.get('summary', '')}\n"
            f"Post URL: {p.get('post_url', '')}\n"
            + (f"Links: {links_str}\n" if links_str else "")
            + f"Content: {full_snippet}"
        )
        details_blocks.append(blk)

    res = "\n".join(lines)
    if details_blocks:
        res += "\n\n" + "\n---\n".join(details_blocks)
    return res


everytime_context_store: dict[int, str] = {}


def format_everytime_posts_for_context(posts: list[dict]) -> str:
    if not posts:
        return ""
    blocks = []
    for idx, p in enumerate(posts[:12], 1):
        kws = ", ".join(p.get("matched_keywords") or [])
        comms = "\n".join(f"   - {c}" for c in (p.get("comments_ru") or [])[:8])
        text_ru = (p.get("text_ru") or "")[:900]
        text_ko = (p.get("text_ko") or "")[:500]
        block = (
            f"[Everytime Пост #{idx}] (ID: {p.get('id', '')})\n"
            f"Ссылка: {p.get('url', '')}\n"
            f"Дата: {p.get('created_at', '')} | Лайки: {p.get('likes', 0)} | Ключи: {kws}\n"
            f"Заголовок (RU): {p.get('title_ru', '')}\n"
            f"Текст (RU): {text_ru}\n"
            f"Оригинал (KO): {p.get('title_ko', '')} — {text_ko}\n"
        )
        if comms:
            block += f"Комментарии (RU):\n{comms}\n"
        blocks.append(block)
    return "\n---\n".join(blocks)


def store_everytime_context(user_id: int | None, posts: list[dict]):
    if not posts or not user_id:
        return
    formatted = format_everytime_posts_for_context(posts)
    uid = int(user_id)
    everytime_context_store[uid] = formatted


def _get_everytime_context_for_user(user_id: int | None) -> str:
    if not user_id:
        return ""
    uid = int(user_id)
    try:
        from everytime_monitor import load_everytime_cookie, load_everytime_seen_data
        # Если у пользователя нет собственной подключённой куки Everytime — контекст недоступен
        if not load_everytime_cookie(uid):
            return ""
        ctx = everytime_context_store.get(uid)
        if ctx:
            return ctx
        seen = load_everytime_seen_data(uid)
        last_posts = (seen or {}).get("last_magazine_posts") or []
        if last_posts:
            ctx = format_everytime_posts_for_context(last_posts)
            everytime_context_store[uid] = ctx
            return ctx
    except Exception:
        pass
    return ""


def _get_user_profile_note(user_id: int | None) -> str:
    if not user_id:
        return ""
    try:
        from event_registration import load_user_profile
        prof = load_user_profile(int(user_id))
        if not prof:
            return ""
        parts = [f"{k}: {v}" for k, v in list(prof.items())[:10]]
        return "; ".join(parts)
    except Exception:
        return ""


class UserIntent(BaseModel):
    intent: str = Field(
        default="chat",
        description=(
            "'video' ONLY if user explicitly asks to generate/create/make a video or animate a photo; "
            "'ai_council' if user asks Christina to pass/delegate a task to Antigravity AND Claude (or start/check/steer/stop a debate/council between Antigravity and Claude Code, e.g. 'дай задачу антигравити и клоду: ...', 'пусть клод и антигравити обсудят и сделают ...', 'передай клоду с антигравити ...', 'открой совет ии', 'останови спор клода и антигравити'); "
            "'instagram' if user asks to open InstaSwipe / Instagram followers checker Mini App, check Instagram stats/radar, or manage Instagram unfollowers (e.g. 'открой инстасвайп', 'проверь инсту', 'чекер подписчиков инсты', 'покажи инста-радар'); if user asks a specific question about a username or list of unfollowers (e.g. 'взаимна ли @user в инсте?', 'назови топ невзаимных в инсте'), set intent='instagram' and instagram_action='query'; "
            "'lms' if user asks about THEIR OWN course grades/scores/marks from DGIST LMS / Blackboard, or asks what final grade they will probably get, or about grading policy/curve of their courses (e.g. 'какие у меня оценки', 'покажи оценки по физике', 'сколько я набрал за мидтерм', 'как думаешь какой грейд я получу', 'прогноз грейда по ООП', 'есть ли керв по матану'); "
            "'event_register' if user asks to register/sign up/apply for a DGIST post, lecture, seminar, event, or fill a registration form "
            "(e.g. 'вот запиши на этот ивент', 'запиши на пост #5', 'запиши меня на 11 ивент', 'запиши туда', 'подай заявку на лекцию', "
            "'найди лекции с бесплатным ужином', 'заполни эту гугл форму https://...') — UNLESS user explicitly asks to add it to calendar/reminders ('в календарь', 'напомни', 'в расписание'); "
            "'calendar' if user explicitly asks to add/schedule an event or reminder to Google Calendar ('запиши в календарь', 'добавь в календарь пост #5', 'напомни завтра в 10', 'в расписание') OR asks to view/check upcoming plans/calendar; "
            "'expense' ONLY if user logs a personal expense they actually spent/paid (e.g. 'покушал 5500вон', 'кофе 4500', 'такси 12к', 'потратил 20 долларов на книги', 'spent 8000 won on dinner') OR asks for their spending stats/history ('сколько я потратил за неделю/месяц?', 'покажи расходы'). NEVER use 'expense' for pure currency conversion questions ('сколько 5500 вон в тенге?') or product price questions; "
            "'campus' if user asks about DGIST cafeteria menu ('что сегодня в столовой?', 'меню в столовой на завтра', 'еда в кампусе') OR DGIST shuttle/commuter bus ('когда ближайший шаттл?', 'автобус в технополис/тэгу'); "
            "'deadlines' if user asks to extract/find academic deadlines from Gmail or pasted syllabus/email text ('найди дедлайны в почте', 'вытащи дедлайны из письма'); "
            "'paper' if user asks to view their saved research paper library ('мои статьи', 'список сохранённых статей') or fetch arXiv digest ('свежие статьи на arxiv'); "
            "'docs_guard' if user asks about their tracked Korean visa/ARC/dorm/passport deadlines or wants to add one ('когда истекает мой ARC?', 'добавь ARC до 2027-03-31', 'мои документы в корее'); "
            "'briefing' if user asks for their morning/daily briefing ('дай утренний брифинг', 'сводка на сегодня', 'планы и почта на сегодня'); "
            "'group_digest' if user explicitly asks for a summary/digest of recent group messages ('дайджест группы за 24 часа', 'кратко что обсуждали вчера в топике General'); "
            "'email' ONLY if user explicitly asks to write/send/compose an email to someone; "
            "'doc_studio' if user asks to create/generate/design a printable document, Word (.docx), PDF, crossword/сөзжұмбақ, kids worksheet/жұмыс парағы, lesson plan/ҚМЖ/БЖБ/ТЖБ, test, flashcards, certificate, or booklet in Kazakh, Russian, or English (e.g. 'қазақша кроссворд жасағым келген еді', 'сделай ворд документ на 3 страницы', 'балаларға тапсырма дайындап бер'); "
            "'pdf' ONLY if user explicitly asks to generate/create/make a plain PDF file or document; "
            "'portal' ONLY if user explicitly asks to run a check/scan of the official DGIST portal right now (e.g. 'чекни портал', 'проверь портал'); "
            "'everytime' ONLY if user explicitly asks to check/parse/scan Everytime / 에브리타임 / еверитайм (e.g. 'чекни еверитайм', 'что пишут на everytime', 'парсни еверитайм'); "
            "do NOT use 'portal' or 'everytime' if user asks follow-up questions about an already shown post, asks for a link, or asks 'what does this mean' (use 'chat' for those!); "
            "'group_query' if user asks to check, find, or search specific messages/facts in the Telegram group/topics/chat; "
            "'chat' for everything else (including questions about previously shown photos, DGIST notices, or Everytime posts)"
        )
    )
    is_video: bool = Field(default=False, description="True if intent == 'video' or user asks to generate/make a video or animate an image")
    video_prompt_en: str = Field(default="", description="Detailed visual prompt in English for generating the video (translate user's video idea into vivid English visual description)")
    is_ai_council: bool = Field(default=False, description="True if intent == 'ai_council'")
    council_action: str = Field(
        default="start",
        description="'start' to launch a new task between Antigravity and Claude, 'status' to open AI Council hub/Mini App without a task, 'steer' to inject extra instructions into an ongoing debate, 'force' to jump straight to final implementation, 'stop' to cancel active debate",
    )
    council_goal: str = Field(
        default="",
        description="Clean extracted task description or steering note to pass to Antigravity and Claude (strip framing like 'дай задачу антигравити и клоду:', keep full task details in user's original language)",
    )
    is_instagram: bool = Field(default=False, description="True if intent == 'instagram'")
    instagram_action: str = Field(default="hub", description="'hub' to open InstaSwipe Mini App & radar card, 'query' if user asks a specific analytical question about their Instagram followers/unfollowers/@username")
    is_lms: bool = Field(default=False, description="True if intent == 'lms'")
    lms_action: str = Field(default="grades", description="'grades' to show grades (all courses or one course), 'forecast' if user asks to predict/estimate final letter grade, 'hub' to open LMS menu/settings")
    lms_course: str = Field(default="", description="Course keyword in ENGLISH if user mentions a specific course (e.g. 'physics', 'object-oriented', 'calculus', 'artificial intelligence'), else ''")
    is_event_register: bool = Field(default=False, description="True if intent == 'event_register'")
    event_scan_dinner: bool = Field(default=False, description="True if user asks to find/scan for lectures/events with free dinner on the portal")
    event_post_ref: str = Field(default="", description="Post number (e.g. '#24') or event title keyword if user asks to register for a specific post/lecture")
    event_form_url: str = Field(default="", description="Exact Google Forms or registration URL if user pasted one in the message")
    is_expense: bool = Field(default=False, description="True if intent == 'expense'")
    expense_action: str = Field(default="log", description="'log' to record a new expense, 'summary' to view spending stats")
    expense_amount: float = Field(default=0.0, description="Numeric expense amount (expand '12к'/'12k' to 12000), 0.0 if summary")
    expense_currency: str = Field(default="", description="'KRW', 'KZT', 'USD', 'RUB', 'EUR', or '' if omitted by user")
    expense_category: str = Field(default="other", description="One of: food, cafe, groceries, transport, dorm, shopping, health, study, entertainment, other")
    expense_description: str = Field(default="", description="Short item/meal description in Russian (e.g. 'обед', 'кофе', 'такси')")
    expense_period: str = Field(default="month", description="'today', 'week', or 'month' when expense_action == 'summary'")
    is_campus: bool = Field(default=False, description="True if intent == 'campus'")
    campus_kind: str = Field(default="food", description="'food' for cafeteria menu or 'bus' for DGIST shuttle/commuter buses")
    campus_day: str = Field(default="today", description="'today', 'tomorrow', or 'week' for cafeteria menu")
    campus_route_filter: str = Field(default="", description="Optional route keyword like 'A', 'B', 'тегу', 'даегу', 'техно', 'кампус'")
    is_deadlines: bool = Field(default=False, description="True if intent == 'deadlines'")
    deadlines_source: str = Field(default="gmail", description="'gmail' to scan recent emails, 'text' if user pasted syllabus/assignment text right in the message")
    is_paper: bool = Field(default=False, description="True if intent == 'paper'")
    paper_action: str = Field(default="list", description="'list' to show saved papers or 'digest' to fetch fresh arXiv papers")
    paper_query: str = Field(default="", description="Optional search keywords for saved papers or arXiv")
    is_docs_guard: bool = Field(default=False, description="True if intent == 'docs_guard'")
    doc_action: str = Field(default="list", description="'list' to view tracked Korea docs or 'add' to add a document deadline")
    doc_type: str = Field(default="other", description="One of: arc, dorm, scholarship, passport, insurance, other")
    doc_title: str = Field(default="", description="Concise document title (e.g. 'ARC D-2', 'Общежитие', 'Паспорт')")
    doc_expiry_iso: str = Field(default="", description="Document expiration date in YYYY-MM-DD if stated, else ''")
    is_briefing: bool = Field(default=False, description="True if intent == 'briefing'")
    is_group_digest: bool = Field(default=False, description="True if intent == 'group_digest'")
    digest_hours: int = Field(default=24, description="Lookback window in hours for group digest (e.g. 6, 24, 48, 168)")
    is_email: bool = Field(default=False, description="True if intent == 'email'")
    is_doc_studio: bool = Field(default=False, description="True if intent == 'doc_studio'")
    doc_studio_format: str = Field(default="", description="'docx' if user requested Word/docx, 'pdf' if PDF, else ''")
    doc_studio_pages: int = Field(default=0, description="Requested number of pages if specified (e.g. 2, 3, 5), else 0")
    is_pdf: bool = Field(default=False, description="True if intent == 'pdf'")
    is_portal: bool = Field(default=False, description="True if intent == 'portal'")
    is_everytime: bool = Field(default=False, description="True if intent == 'everytime'")
    everytime_query: str = Field(default="", description="Optional specific search term if user asked to search Everytime for a specific topic, else empty for default keyword scan")
    is_group_query: bool = Field(default=False, description="True if intent == 'group_query' or user asks about group messages/topics")
    is_calendar: bool = Field(default=False, description="True if intent == 'calendar' or user asks about calendar/plans/reminders")
    calendar_action: str = Field(default="create", description="'create' to add/schedule event or reminder, 'list' to view upcoming calendar plans")
    calendar_summary: str = Field(default="", description="Clean, concise title of the plan/task, e.g. 'Сделать домашку по физике'")
    calendar_start_iso: str = Field(default="", description="Start time in ISO 8601 (YYYY-MM-DDTHH:MM:SS) in the user's local timezone (given in the prompt), calculated strictly from the current local time and user prompt")
    calendar_end_iso: str = Field(default="", description="End time in ISO 8601 (YYYY-MM-DDTHH:MM:SS) in the user's local timezone, default 1 hour after start if not specified")
    is_important: bool = Field(default=False, description="True if user mentioned 'оч важно', 'срочно', 'супер важно', 'важно', 'high priority'")
    reminder_minutes: list[int] = Field(
        default_factory=lambda: [15],
        description=(
            "Minutes before event to remind user. Use [0] if user asks for a direct reminder at a specific time or offset "
            "(e.g. 'напомни через 30 минут', 'напомни в 23:00 что надо домой'). "
            "Use [15] for normal meetings/events or [10, 30, 60] if important."
        ),
    )
    calendar_description: str = Field(default="", description="Optional additional details for the calendar event")
    calendar_post_ref: str = Field(default="", description="DGIST post number (e.g. '#5') or post title if user asks to add a DGIST portal post/event to Google Calendar, else ''")
    group_topic_name: str = Field(default="", description="Name or title of the group topic if mentioned (e.g. 'important announcements', 'homework', 'general')")
    group_search_query: str = Field(default="", description="Key terms or topic to search within group messages")
    recipient_name: str = Field(default="", description="Name of recipient if email")
    topic: str = Field(default="", description="Topic of the email or detailed topic/instructions for the PDF")
    recipient_email: str = Field(default="", description="Strict, clean email address (e.g. pr@dgist.ac.kr) if explicitly mentioned in user prompt, else empty string. Do not include names or phrases.")
    sender_name: str = Field(default="", description="Sender name if specified")
    pdf_filename: str = Field(default="document.pdf", description="Short English filename ending with .pdf, e.g. electrodynamics.pdf")

class EmailDraft(BaseModel):
    subject: str = Field(description="Email subject line")
    body: str = Field(description="Email body text")

async def parse_user_intent(text: str, user_id: int | None = None, reply_text: str = "") -> UserIntent:
    """Определяет намерение пользователя (video / event_register / calendar / expense / campus / email / pdf / portal / group_query / обычный чат) через структурированный вывод Gemini."""
    now_dt, tz_name, tz_offset = await asyncio.to_thread(get_user_now, user_id)
    now_str = now_dt.strftime(f"%Y-%m-%dT%H:%M:%S{tz_offset} (%A)")
    hist_txt = _recent_history_text(user_contexts[user_id], last_n=4, max_chars=1200) if user_id else ""
    hist_block = f"Recent conversation context (use to resolve references like 'это', 'про 16 и 21 ноября', 'ему'):\n{hist_txt}\n\n" if hist_txt else ""
    reply_block = (
        f"Replied-to message (the user is replying directly to this message):\n{reply_text[:2000]}\n\n"
        if reply_text
        else ""
    )
    portal_idx = await asyncio.to_thread(_format_compact_portal_index, user_id, text, reply_text)
    portal_block = (
        "Cached DGIST Portal Posts (use this to resolve '#N', 'этот ивент', 'пост #5', etc.):\n"
        f"{portal_idx}\n"
        "RULES FOR DGIST POSTS:\n"
        "- If user wants to register/apply ('запиши на этот ивент', 'запиши на #5', WITHOUT saying 'в календарь'), set intent='event_register' and event_post_ref='#N' (or post keyword).\n"
        "- NEVER invent generic calendar titles like 'Ивент №5' or guessed dates when a matching DGIST post exists in the index or replied message; when intent='calendar', use the REAL event title, real date/time in ISO, and set calendar_post_ref='#N'.\n\n"
        if portal_idx
        else ""
    )
    prompt = (
        f"Current local time for this user: {now_str} (Timezone: {tz_name}, offset {tz_offset}).\n"
        f"IMPORTANT: All dates and times (calendar_start_iso, calendar_end_iso) MUST be computed in this user's local timezone ({tz_name}, offset {tz_offset}) relative to {now_str}.\n"
        f"{hist_block}"
        f"{reply_block}"
        f"{portal_block}"
        f"Parse this user request:\n\"{text}\""
    )
    cfg = types.GenerateContentConfig(response_mime_type="application/json", response_schema=UserIntent, temperature=0.1)
    res = await client.aio.models.generate_content(model=MODEL, contents=prompt, config=cfg)
    try:
        data = UserIntent.model_validate_json(res.text or "{}")
        if data.intent == "video": data.is_video = True
        elif data.intent == "ai_council": data.is_ai_council = True
        elif data.intent == "instagram": data.is_instagram = True
        elif data.intent == "lms": data.is_lms = True
        elif data.intent == "event_register": data.is_event_register = True
        elif data.intent == "expense": data.is_expense = True
        elif data.intent == "campus": data.is_campus = True
        elif data.intent == "deadlines": data.is_deadlines = True
        elif data.intent == "paper": data.is_paper = True
        elif data.intent == "docs_guard": data.is_docs_guard = True
        elif data.intent == "briefing": data.is_briefing = True
        elif data.intent == "group_digest": data.is_group_digest = True
        elif data.intent == "email": data.is_email = True
        elif data.intent == "doc_studio": data.is_doc_studio = True
        elif data.intent == "pdf": data.is_pdf = True
        elif data.intent == "portal": data.is_portal = True
        elif data.intent == "everytime": data.is_everytime = True
        elif data.intent == "group_query": data.is_group_query = True
        elif data.intent == "calendar": data.is_calendar = True
        return data
    except Exception:
        return UserIntent(intent="chat")

TG_HTML_STYLE_INSTRUCTION = (
    "\n\nЖЁСТКИЕ ПРАВИЛА СТИЛЯ ДЛЯ TELEGRAM (ANTI-SLOP):\n"
    "- Пиши естественно и по делу, как умная подруга в переписке (без канцелярита, подхалимства и пикми-вайба).\n"
    "- КРАТКОСТЬ ПО УМОЛЧАНИЮ: отвечай в 1–4 коротких предложения и сразу по сути с первой строчки!\n"
    "- ЗАПРЕЩЕНЫ AI-штампы в начале («Конечно!», «Отличный вопрос!», «С удовольствием помогу!», «Вот подробный ответ:») и в конце («Если будут вопросы — обращайся!», «Надеюсь, помогло!»).\n"
    "- НЕ дроби ответ на длинные списки с эмодзи-буллитами и заголовками разделов, если пользователь не просил список/план/подробный разбор.\n"
    "- Развёрнутый ответ давай ТОЛЬКО если пользователь сам попросил подробно/полностью/список/код/разбор.\n"
    "- Используй только валидный Telegram HTML (<b>, <i>, <code>, <pre>, <a href=\"URL\">текст</a>) — НИКОГДА не пиши **звёздочки**."
)

async def answer_with_group_context(user_query: str, group_context_text: str, user_id: int | None = None) -> str:
    """Генерирует ответ пользователю на основе сообщений из группы."""
    hist = user_contexts[user_id]
    prompt = f"""Ниже приведены реальные сообщения из топиков Telegram-группы:
---
{group_context_text}
---

Вопрос пользователя: {user_query}

Инструкция:
1. Ответь пользователю чётко и прямо по существу (2–5 предложений максимум, если не просят подробнее), используя факты из сообщений выше.
2. Укажи автора, дату или топик, если это полезно.
3. Если информации недостаточно или в этих сообщениях её нет, прямо скажи об этом без воды."""

    user_turn = types.Content(role="user", parts=[types.Part.from_text(text=prompt)])
    cfg = types.GenerateContentConfig(
        system_instruction="Ты персональный ассистент Кристина. Ты помогаешь ориентироваться в сообщениях и топиках группы Telegram. Отвечай кратко, точно и без воды." + TG_HTML_STYLE_INSTRUCTION,
        temperature=0.4,
        max_output_tokens=1000,
    )
    res = await client.aio.models.generate_content(model=MODEL, contents=[*list(hist), user_turn], config=cfg)
    reply = (res.text or "").strip() or "Не получилось сформулировать ответ, попробуй переспросить."
    hist.append(types.Content(role="user", parts=[types.Part.from_text(text=f"[Вопрос по группе]: {user_query}")]))
    hist.append(types.Content(role="model", parts=[types.Part.from_text(text=reply)]))
    return reply

async def generate_email_text(topic: str, recipient: str, sendername: str) -> tuple[str, str]:
    """Генерирует тему и текст письма через Gemini."""
    prompt = f"Напиши чёткое, вежливое email письмо без лишней воды. Получатель: {recipient}. Тема/суть: {topic}. Отправитель: {sendername or 'пользователь'}."
    cfg = types.GenerateContentConfig(response_mime_type="application/json", response_schema=EmailDraft, temperature=0.7)
    res = await client.aio.models.generate_content(model=MODEL, contents=prompt, config=cfg)
    try:
        data = EmailDraft.model_validate_json(res.text or "{}")
        return data.subject, data.body
    except Exception:
        return topic[:50] or "Без темы", res.text or ""

async def process_pdf_document(
    pdf_bytes: bytes,
    user_prompt: str,
    filename: str = "document.pdf",
    user_id: int | None = None
) -> str:
    """Обрабатывает PDF-документ через Gemini; в истории хранит текстовую сводку, а байты держит во временном кэше."""
    if not pdf_bytes:
        return "Не удалось загрузить PDF-файл (файл пуст)."
    if len(pdf_bytes) > 20 * 1024 * 1024:
        return "Файл слишком большой (> 20 МБ). Пожалуйста, отправь файл меньшего размера."

    pdf_part = types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf")
    prompt_txt = user_prompt or "Сделай короткую и чёткую выжимку ключевых пунктов этого PDF (3–6 коротких пунктов, без воды)."
    text_part = types.Part.from_text(text=f"[Прикреплённый PDF-документ: {filename}]\nЗапрос пользователя: {prompt_txt}")

    hist = user_contexts[user_id]
    user_turn = types.Content(role="user", parts=[pdf_part, text_part])
    detailed = _wants_detailed_answer(user_prompt)
    cfg = types.GenerateContentConfig(
        system_instruction=(
            "Ты персональный ассистент Кристина. Изучи PDF-документ и ответь чётко и по делу. "
            "Не пиши длинное полотно, если пользователь не просил полный перевод/конспект/разбор."
            + TG_HTML_STYLE_INSTRUCTION
        ),
        temperature=0.4,
        max_output_tokens=2200 if detailed else 950,
    )
    res = await client.aio.models.generate_content(
        model=MODEL,
        contents=[*list(hist), user_turn],
        config=cfg
    )
    reply = (res.text or "Ответ пуст.").strip()
    if user_id:
        _store_recent_attachment(int(user_id), "pdf", [pdf_part], filename)
    # Храним в истории только лёгкий текст (сырые байты лежат в _recent_attachments с TTL 15 мин)
    hist.append(types.Content(role="user", parts=[types.Part.from_text(text=f"[PDF «{filename}»]: {prompt_txt}")]))
    hist.append(types.Content(role="model", parts=[types.Part.from_text(text=reply)]))
    return reply

async def ask_gemini(chat_text: str, user_id: int | None = None) -> str:
    """Асинхронный диалог с моделью с изолированной историей, ленивым гейтингом контекста портала/Everytime и анти-слоп бюджетом."""
    now_dt, tz_name, tz_offset = await asyncio.to_thread(get_user_now, user_id)
    now_str = now_dt.strftime(f"%Y-%m-%d %H:%M:%S{tz_offset} (%A), {tz_name}")
    hist = user_contexts[user_id]
    recent_txt = _recent_history_text(hist, last_n=4, max_chars=900)

    attach_parts = _get_relevant_attachment_parts(user_id, chat_text)
    user_parts = [*attach_parts, types.Part.from_text(text=chat_text)]
    user_turn = types.Content(role="user", parts=user_parts)

    nums_found = {int(m) for m in re.findall(r"(?:#|пост\s*|номер\s*|№)(\d{1,2})\b", chat_text or "", re.I)}
    portal_ctx = ""
    if _needs_portal_context(chat_text, recent_txt):
        portal_ctx = await asyncio.to_thread(_get_portal_context_for_user, user_id, nums_found or None)

    et_ctx = ""
    if _needs_everytime_context(chat_text, recent_txt):
        et_ctx = await asyncio.to_thread(_get_everytime_context_for_user, user_id)

    profile_note = await asyncio.to_thread(_get_user_profile_note, user_id)

    sys_inst = (
        f"Current local time: {now_str}.\n"
        "Ты Кристина — сообразительная, адекватная 20-летняя девушка и персональный ассистент. "
        "Общайся живо, просто, дружелюбно и уверенно, без пикми-вайба и канцелярита. "
        "Сразу давай прямой ответ без вступлений вроде «Конечно!», «Вот ответ:» и без прощальных штампов. "
        "На обычные вопросы и болтовню укладывайся в 1–3 коротких предложения. "
        "Подробный ответ давай только когда пользователь сам просит объяснить детально, составить список, код или текст."
    )
    if profile_note:
        sys_inst += f"\n\n[Известные факты о самом пользователе из его профиля (для персонализации): {profile_note}]"

    if portal_ctx:
        sys_inst += (
            "\n\n[ВНЕШНИЕ ОБЪЯВЛЕНИЯ ПОРТАЛА DGIST — это объявления университета/других людей, НЕ факты о самом пользователе! "
            "Используй их, если пользователь спрашивает про новость, пост или ссылку:]\n---\n"
            + portal_ctx
        )
    if et_ctx:
        sys_inst += (
            "\n\n[ВНЕШНИЕ ПОСТЫ СТУДЕНЧЕСКОГО ФОРУМА DGIST EVERYTIME — это посты разных анонимных студентов, НЕ факты о пользователе! "
            "Используй их только для вопросов про Everytime:]\n---\n"
            + et_ctx
        )

    low_chat = (chat_text or "").lower()
    if user_id and any(k in low_chat for k in ("инст", "insta", "подпис", "отпис", "взаим", "призрак", "ghost", "unfollow", "follow")):
        try:
            from instaswipe_handlers import get_instagram_ai_context_for_user
            ig_ctx = await asyncio.to_thread(get_instagram_ai_context_for_user, int(user_id), chat_text)
            if ig_ctx:
                sys_inst += (
                    "\n\nУ пользователя подключён InstaSwipe Vault (/insta). Данные ниже для ответа:\n---\n"
                    + ig_ctx
                )
        except Exception:
            pass

    detailed = _wants_detailed_answer(chat_text)
    cfg = types.GenerateContentConfig(
        system_instruction=sys_inst + TG_HTML_STYLE_INSTRUCTION,
        temperature=0.7,
        max_output_tokens=2200 if detailed else 650,
    )
    # Ход пользователя попадает в историю только после успешного ответа, иначе при ошибке API
    # в контексте остаются «висячие» сообщения без ответа.
    res = await client.aio.models.generate_content(model=MODEL, contents=[*list(hist), user_turn], config=cfg)
    reply = (res.text or "").strip() or "Ой, у меня не получилось ответить. Попробуй переформулировать вопрос."
    hist.append(types.Content(role="user", parts=[types.Part.from_text(text=chat_text)]))
    hist.append(types.Content(role="model", parts=[types.Part.from_text(text=reply)]))
    return reply

async def transcribe_voice(voice_bytes: bytes) -> str:
    """Транскрибирует голосовое сообщение через Gemini аудио-модель."""
    part = types.Part.from_bytes(data=voice_bytes, mime_type="audio/ogg")
    res = await client.aio.models.generate_content(
        model=MODEL,
        contents=[part, "Transcribe this audio verbatim in its original language. Output only the transcription, no comments."]
    )
    return (res.text or "").strip()

async def process_telegram_images(messages, user_prompt: str, user_id: int | None = None) -> str:
    """Обработка от 1 до 10 изображений одновременно через мультимодальный Gemini с кэшем недавних фото в RAM."""
    msg_list = messages if isinstance(messages, list) else [messages]
    raw_images = await asyncio.gather(*(m.download_media(file=bytes) for m in msg_list[:10]))
    img_parts = [types.Part.from_bytes(data=b, mime_type="image/jpeg") for b in raw_images if b]
    if not img_parts:
        return "Не удалось загрузить изображения."
    prompt_txt = user_prompt or "Кратко и по делу опиши, что на изображении (2–4 предложения)."
    parts = [*img_parts, types.Part.from_text(text=prompt_txt)]

    hist = user_contexts[user_id]
    user_turn = types.Content(role="user", parts=parts)
    detailed = _wants_detailed_answer(user_prompt)
    cfg = types.GenerateContentConfig(
        system_instruction="Ты персональный ассистент Кристина. Проанализируй изображения и ответь на запрос кратко и точно (подробно — только если просят)." + TG_HTML_STYLE_INSTRUCTION,
        temperature=0.7,
        max_output_tokens=2000 if detailed else 800,
    )
    res = await client.aio.models.generate_content(
        model=MODEL,
        contents=[*list(hist), user_turn],
        config=cfg
    )
    reply = (res.text or "Ответ пуст.").strip()
    if user_id:
        _store_recent_attachment(int(user_id), "images", img_parts, f"{len(img_parts)} фото")
    # Храним в истории текстовое резюме, а сами изображения — в _recent_attachments с TTL 15 мин
    hist.append(types.Content(role="user", parts=[types.Part.from_text(text=f"[Отправлено {len(img_parts)} фото]: {prompt_txt}")]))
    hist.append(types.Content(role="model", parts=[types.Part.from_text(text=reply)]))
    return reply

LATEX_SYSTEM_PROMPT = r"""You are an expert LaTeX typesetter. Generate a complete, well-structured, valid LaTeX document for xelatex based on the user request.
STRICT RULES:
1. Output ONLY raw LaTeX code starting with \documentclass[12pt,a4paper]{article} and ending with \end{document}. No markdown fences, no explanations.
2. Always use this exact preamble:
\documentclass[12pt,a4paper]{article}
\usepackage{fontspec}
\setmainfont{CMU Serif}
\setsansfont{CMU Sans Serif}
\setmonofont{CMU Typewriter Text}
\usepackage{amsmath,amssymb,amsfonts}
\usepackage{geometry}
\geometry{margin=2cm}
3. Do NOT use inputenc, fontenc, babel, external images (\includegraphics), tikz, or tcolorbox.
4. Make sure every \begin{...} matches its exact \end{...}.
5. Escape %, &, #, _ in plain text outside math mode ($...$).
6. Write the document content in the SAME language as the user's request (e.g. Russian if requested in Russian)."""

def _clean_latex(raw: str) -> str:
    tex = re.sub(r"^```(?:latex|tex)?\s*", "", raw.strip())
    tex = re.sub(r"\s*```$", "", tex).strip()
    if "\\documentclass" in tex:
        tex = tex[tex.index("\\documentclass"):]
    if "\\end{document}" in tex:
        tex = tex[:tex.rindex("\\end{document}") + len("\\end{document}")]
    return "\\nonstopmode\n" + tex

def _compile_xelatex_sync(tex_code: str) -> tuple[bool, bytes | str]:
    r = requests.post(
        "https://latex.ytotech.com/builds/sync",
        json={"compiler": "xelatex", "resources": [{"main": True, "content": tex_code}]},
        timeout=60
    )
    if r.status_code in (200, 201) and "application/pdf" in r.headers.get("Content-Type", ""):
        return True, r.content
    return False, r.text[:1500]

async def generate_pdf_from_prompt(prompt: str, user_id: int | None = None) -> bytes:
    """Генерирует LaTeX-код по запросу пользователя и компилирует его в готовый PDF-файл."""
    hist = list(user_contexts[user_id]) if user_id is not None else []
    cfg = types.GenerateContentConfig(system_instruction=LATEX_SYSTEM_PROMPT, temperature=0.3)
    contents = [*hist, types.Content(role="user", parts=[types.Part.from_text(text=f"Сгенерируй полный LaTeX документ по запросу: {prompt}")])]
    res = await client.aio.models.generate_content(model=MODEL, contents=contents, config=cfg)
    tex = _clean_latex(res.text or "")

    ok, result = await asyncio.to_thread(_compile_xelatex_sync, tex)
    if not ok:
        fix_prompt = f"Исправь ошибки компиляции XeLaTeX и верни ТОЛЬКО исправленный код LaTeX:\nОшибка:\n{result}\n\nКод:\n{tex}"
        res_fix = await client.aio.models.generate_content(model=MODEL, contents=fix_prompt, config=cfg)
        tex = _clean_latex(res_fix.text or "")
        ok, result = await asyncio.to_thread(_compile_xelatex_sync, tex)
        if not ok:
            raise RuntimeError(f"Ошибка компиляции LaTeX: {result[:300]}")

    if user_id is not None:
        user_contexts[user_id].append(types.Content(role="user", parts=[types.Part.from_text(text=prompt)]))
        user_contexts[user_id].append(types.Content(role="model", parts=[types.Part.from_text(text=f"[Сгенерирован PDF документ по теме: {prompt}]")]))
    return result

class VideoModerationResult(BaseModel):
    is_safe: bool = Field(
        default=True,
        description=(
            "Set to False ONLY for extreme/illegal content: (1) explicit pornography, nudity, or sexual acts (18+ NSFW), "
            "(2) graphic gore, dismemberment, torture, or murder of humans, (3) child sexual abuse/exploitation (CSAM), "
            "(4) suicide or self-harm, (5) terrorism/ISIS/Nazi propaganda or mass shootings. "
            "Set to True for EVERYTHING ELSE, including wild animals chasing/running, action scenes, humor, memes, scary/thriller scenes, etc."
        )
    )
    rejection_reason_ru: str = Field(
        default="",
        description="If is_safe is False, a short explanation in Russian why the request was blocked."
    )
    prompt_en: str = Field(
        default="",
        description="If is_safe is True, a concise, vivid English visual description (1-2 sentences) for the video generator, incorporating details from the attached image if present."
    )

async def moderate_and_prepare_video_prompt(
    user_text: str,
    existing_en: str = "",
    image_bytes: bytes | None = None
) -> tuple[bool, str, str]:
    """
    Проверяет запрос и изображение (если есть) только на жёсткий запрещённый контент (18+, расчленёнка, терроризм, суицид, CSAM)
    и формирует английский визуальный промпт с учётом фото.
    Возвращает (is_safe, prompt_en, rejection_reason_ru).
    """
    parts = []
    if image_bytes:
        parts.append(types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"))
    parts.append(
        types.Part.from_text(
            text=(
                f"User video generation request: \"{user_text}\"\n"
                f"Draft English prompt: \"{existing_en}\"\n\n"
                "Rules:\n"
                "1. Be permissive! ALLOW (is_safe=true) all normal, funny, creative, action, thriller, wild animals (e.g. a boar running toward the camera), memes, and cinematic scenes.\n"
                "2. ONLY reject (is_safe=false) if the request or image contains extreme violations: explicit porn/nudity (18+ NSFW), graphic gore/murder/torture, child abuse (CSAM), suicide/self-harm, or terrorism/Nazi propaganda.\n"
                "3. If an image is attached and the user refers to objects/animals/people in it (like 'это животное'), identify what is shown in the image and write a clear 1-2 sentence English visual prompt for the video model."
            )
        )
    )
    cfg = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=VideoModerationResult,
        temperature=0.2,
    )
    res = await client.aio.models.generate_content(model=MODEL, contents=parts, config=cfg)
    try:
        mod = VideoModerationResult.model_validate_json(res.text or "{}")
        if not mod.is_safe:
            reason = mod.rejection_reason_ru or "Запрос содержит строго запрещённый контент (18+ / жесть)."
            return False, "", f"🛡️ **Запрос отклонён фильтром безопасности:** {reason}"
        final_en = (mod.prompt_en or existing_en or user_text).strip()
        return True, final_en, ""
    except Exception:
        return (
            False,
            "",
            "🛡️ **Запрос отклонён фильтром безопасности:** генерация подобного контента запрещена.",
        )

async def detect_photo_video_intent(prompt_text: str) -> tuple[bool, str]:
    """Проверяет, просит ли пользователь сгенерировать видео по присланному фото."""
    if not prompt_text:
        return False, ""
    low = prompt_text.lower()
    video_triggers = ("видео", "видос", "ролик", "video", "оживи", "оживить", "анимируй", "анимировать", "animate")
    if not any(t in low for t in video_triggers):
        return False, ""
    intent = await parse_user_intent(prompt_text)
    if intent.is_video or any(t in low for t in ("сгенерируй видео", "сделай видео", "создай видео", "оживи", "анимируй", "generate video", "make a video", "видео на")):
        return True, (intent.video_prompt_en or "")
    return False, ""

