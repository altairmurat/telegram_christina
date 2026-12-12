#!/usr/bin/env python3
"""DGIST Bulletin Board Monitor — конденсированная и надежная версия."""
import os, re, json, time, urllib.parse, requests
from bs4 import BeautifulSoup
from datetime import datetime, timezone
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

load_dotenv()

BASE_URL = "https://stuecm.dgist.ac.kr"
CATEGORIES = {
    "_0031": ("PB_ST00220031", "Latest / Student Bulletin"),
    "_0014": ("PB_ST00220014", "Academic Notice"),
    "_0161": ("BD000240", "Scholarships"),
    "_0162": ("PB_ST00220162", "Career & Jobs"),
    "_0004": ("PB_ST00220004", "Student Support"),
}
SITE_KEY, LANGUAGE, POSTS_PER_CATEGORY, REQUEST_DELAY_SEC = "ST0022", "en", 20, 1.0
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "seen_ids.json")
LOG_FILE = os.path.join(BASE_DIR, "summaries_log.jsonl")
SESSION_COOKIE_FILE = os.path.join(BASE_DIR, "session_cookie.txt")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Content-Type": "application/x-www-form-urlencoded",
    "Referer": BASE_URL,
}

class SessionExpiredError(Exception): pass

class NoticeSummary(BaseModel):
    important: bool = Field(description="True if notice contains deadlines, scholarships, rules, free dinner lectures, or required actions")
    summary: str = Field(description="Concise 1-2 sentence Russian summary of the notice")
    is_free_dinner_event: bool = Field(
        default=False,
        description=(
            "True ONLY if this notice announces a lecture, seminar, talk, workshop, conference, or campus event "
            "that provides FREE DINNER / evening meal (e.g., 'dinner', 'free dinner', 'supper', '저녁', '저녁 식사', "
            "'저녁 도시락', '석식', happy hour with dinner, or an evening lecture >= 16:30 offering free meal/food/pizza). "
            "False for cafeteria weekly menus, lunch-only events, scholarships, or general notices without free dinner."
        ),
    )
    event_title: str = Field(default="", description="Concise title of the lecture/event if it is an event, else empty string")
    event_datetime: str = Field(default="", description="Event date and time in Russian (e.g. '24 ноября 2026 (вт), 18:30'), else empty string")
    event_venue: str = Field(default="", description="Event venue/room (e.g. 'DGIST E8-312' or 'E1 Convention Hall'), else empty string")
    event_short_desc: str = Field(default="", description="Short 1-2 sentence Russian description of the event and what dinner/food is provided")
    registration_url: str = Field(default="", description="Exact registration URL (especially Google Forms) if present in the post or links, else empty string")

def build_user_paths(uid: int) -> dict:
    base = os.path.join(BASE_DIR, "user_data", str(uid))
    os.makedirs(base, exist_ok=True)
    return {
        "state_file": os.path.join(base, "seen_ids.json"),
        "log_file": os.path.join(base, "summaries_log.jsonl"),
        "cookie_file": os.path.join(base, "session_cookie.txt"),
        "browser_profile_dir": os.path.join(base, "browser_profile"),
    }

def load_seen(path: str = STATE_FILE) -> dict:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f: return json.load(f)
        except Exception: pass
    return {}

def save_seen(seen: dict, path: str = STATE_FILE):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f: json.dump(seen, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)

MAX_SEEN_IDS_PER_CATEGORY = 300

def _trim_ids(ids) -> list:
    """Оставляет только самые свежие ID (по числовому значению), чтобы seen_ids не рос бесконечно."""
    return sorted(ids, key=lambda x: int(x) if str(x).isdigit() else 0, reverse=True)[:MAX_SEEN_IDS_PER_CATEGORY]

def append_log(entry: dict, path: str = LOG_FILE):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")

def looks_like_login_page(html: str, url: str = "") -> bool:
    low = (html or "").lower()
    u = (url or "").lower()
    if any(m in u for m in ("/login.html", "/login.do", "/sso/login", "isign.dgist.ac.kr")): return True
    markers = ('name="loginform"', 'id="loginform"', 'name="j_password"', 'id="password"', 'name="userpassword"')
    return sum(m in low for m in markers) >= 2 or ("sendurl" in low and "isign.dgist.ac.kr" in low)

def fetch_list(session: requests.Session, menu_key: str, board_id: str, page: int = 1) -> list[dict]:
    url = f"{BASE_URL}/s/potal_board/{menu_key}/listBbs.do"
    body = {"currentPage": page, "BOARD_ID": board_id, "SITE_KEY": SITE_KEY, "MENU_KEY": menu_key, "language": LANGUAGE}
    resp = session.post(url, data=body, timeout=30)
    resp.raise_for_status()
    html = resp.text
    if looks_like_login_page(html, resp.url):
        raise SessionExpiredError(f"Сессия истекла при запросе списка для {menu_key}.")
    soup = BeautifulSoup(html, "html.parser")
    rows = soup.select("table.boardList tr") or soup.select("table tr")
    posts = []
    for row in rows:
        link = row.select_one("a.selectListTitle") or row.select_one('a[href*="viewBbs.do"]')
        if not link: continue
        href = link.get("href", "") or link.get("onclick", "")
        m = re.search(r"NOTIWR_NO=(\d+)", href) or re.search(r"NOTIWR_NO['\"]?\s*[,=]\s*['\"]?(\d+)", str(row))
        if not m: continue
        cells = row.find_all("td")
        title = link.get_text(" ", strip=True)
        if not title: continue
        posts.append({
            "post_id": m.group(1), "title": title,
            "author": cells[-3].get_text(strip=True) if len(cells) >= 3 else "",
            "date": cells[-2].get_text(strip=True) if len(cells) >= 2 else "",
            "views": cells[-1].get_text(strip=True) if len(cells) >= 1 else ""
        })
    return posts[:POSTS_PER_CATEGORY]

def _extract_links_and_enrich_html(container) -> list[dict]:
    if not container:
        return []
    links = []
    seen_urls = set()
    for a in container.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.lower().startswith("javascript:"):
            continue
        if href.startswith("/"):
            href = BASE_URL + href
        if not href.startswith("http"):
            continue
        label = a.get_text(" ", strip=True) or "Ссылка"
        if href not in seen_urls:
            seen_urls.add(href)
            links.append({"label": label[:120], "url": href})
        if href not in label:
            a.replace_with(f"{label} ({href})")
    raw_txt = container.get_text("\n", strip=True)
    for m in re.finditer(r"https?://[^\s<>\"')\]}]+", raw_txt):
        u = m.group(0).rstrip(".,;:")
        if u not in seen_urls:
            seen_urls.add(u)
            links.append({"label": "Ссылка из текста", "url": u})
    return links

def fetch_detail(session: requests.Session, menu_key: str, board_id: str, post_id: str) -> dict:
    url = f"{BASE_URL}/s/potal_board/{menu_key}/viewBbs.do"
    params = {"NOTIWR_NO": post_id, "currentPage": 1, "BOARD_ID": board_id, "SITE_KEY": SITE_KEY, "MENU_KEY": menu_key, "language": LANGUAGE}
    resp = session.get(url, params=params, timeout=30)
    resp.raise_for_status()
    if looks_like_login_page(resp.text, resp.url):
        raise SessionExpiredError(f"Сессия истекла при открытии поста {post_id}.")
    soup = BeautifulSoup(resp.text, "html.parser")
    eng, kor, body = soup.select_one("tr#cntn_eng_view"), soup.select_one("tr#cntn_kor_view"), soup.select_one("td.boardViewBody")

    # Извлекаем ссылки сразу из ВСЕХ секций (eng, kor, body), чтобы не пропустить Google Forms в корейской вкладке
    links = []
    seen_link_urls = set()
    for node in (eng, kor, body):
        if not node:
            continue
        for lk in _extract_links_and_enrich_html(node):
            u = lk.get("url", "")
            if u and u not in seen_link_urls:
                seen_link_urls.add(u)
                links.append(lk)

    eng_text = eng.get_text("\n", strip=True) if eng else ""
    kor_text = kor.get_text("\n", strip=True) if kor else ""
    body_text = body.get_text("\n", strip=True) if body else ""

    if eng_text:
        low_eng = eng_text.lower()
        # Если английская вкладка короткая или отсылает к корейскому тексту, добавляем корейскую часть
        if kor_text and (len(eng_text) < 220 or "refer to the korean" in low_eng or "refer to korean" in low_eng or "korean materials" in low_eng):
            text = f"{eng_text}\n\n---\n{kor_text}"
        else:
            text = eng_text
    elif kor_text:
        text = kor_text
    else:
        text = body_text

    if not text:
        candidates = [el.get_text(" ", strip=True) for el in soup.select("td, div")]
        text = max(candidates, key=len, default="")
        for m in re.finditer(r"https?://[^\s<>\"')\]}]+", text):
            u = m.group(0).rstrip(".,;:")
            if all(x["url"] != u for x in links):
                links.append({"label": "Ссылка", "url": u})

    attachments = []
    seen_att = set()
    for el in soup.select("[onclick]"):
        oc = el.get("onclick", "") or ""
        m = re.search(
            r"fnDownloadFile\(\s*['\"]?([^'\",)]+)['\"]?\s*,\s*['\"]?([^'\",)]+)['\"]?\s*\)",
            oc,
        )
        fn_name = ""
        if not m:
            m = re.search(
                r"fnViewFileCheck\(\s*['\"]?([^'\",)]+)['\"]?\s*,\s*['\"]?([^'\",)]+)['\"]?(?:\s*,\s*['\"]([^'\"]*)['\"])?\s*\)",
                oc,
            )
            if m and m.group(3):
                fn_name = m.group(3).strip()
        if m:
            key = (m.group(1).strip(), m.group(2).strip())
            if key in seen_att:
                continue
            seen_att.add(key)
            lbl = fn_name or el.get_text(" ", strip=True) or (el.get("title") or "").strip() or (el.get("value") or "").strip() or "attachment"
            attachments.append({"conn_no": key[0], "seq_no": key[1], "label": lbl[:160]})

    post_url = f"{url}?language={LANGUAGE}&NOTIWR_NO={post_id}&currentPage=1&BOARD_ID={board_id}&SITE_KEY={SITE_KEY}&MENU_KEY={menu_key}"

    images = []
    seen_imgs = set()
    for node in (eng, kor, body):
        if not node:
            continue
        for img in node.find_all("img", src=True):
            src = (img.get("src") or "").strip()
            if not src or src.lower().startswith("data:"):
                continue
            full_src = urllib.parse.urljoin(post_url, src)
            low_src = full_src.lower()
            if any(skip in low_src for skip in ("/icon", "btn_", "bullet", "blank.", "spacer")):
                continue
            if full_src not in seen_imgs:
                seen_imgs.add(full_src)
                images.append(full_src)
            if len(images) >= 5:
                break
        if len(images) >= 5:
            break

    return {"text": text, "links": links, "post_url": post_url, "attachments": attachments, "images": images}

def summarize_with_gemini(title: str, text: str, category: str, links: list[dict] | None = None) -> dict:
    preview = (" ".join((text or "").split()))[:300] or "Описание объявления недоступно."
    default_res = {
        "important": True,
        "summary": preview,
        "is_free_dinner_event": False,
        "event_title": "",
        "event_datetime": "",
        "event_venue": "",
        "event_short_desc": "",
        "registration_url": "",
    }
    if not gemini_client:
        return default_res
    links_txt = "\n".join(f"- {lk.get('label', '')}: {lk.get('url', '')}" for lk in (links or []) if isinstance(lk, dict) and lk.get("url"))
    prompt = (
        f"Раздел: {category}\nЗаголовок: {title}\n"
        f"Ссылки из поста:\n{links_txt or 'нет'}\n"
        f"Текст:\n{text[:4500]}\n\n"
        "Сделай краткое описание на русском языке (максимум 2 предложения), определи important=true "
        "(дедлайн, стипендия, регистрация, лекция с бесплатным ужином, важное изменение правил) или false.\n"
        "Также проверь, является ли это лекцией/семинаром/мероприятием, где предоставляют БЕСПЛАТНЫЙ УЖИН "
        "(dinner, free dinner, 저녁, 저녁 식사, 저녁 도시락, 석식, happy hour с ужином и т.п.): "
        "если да — поставь is_free_dinner_event=true и заполни event_title, event_datetime, event_venue, event_short_desc и registration_url."
    )
    try:
        cfg = types.GenerateContentConfig(response_mime_type="application/json", response_schema=NoticeSummary, temperature=0.15)
        res = gemini_client.models.generate_content(model=GEMINI_MODEL, contents=prompt, config=cfg)
        parsed = NoticeSummary.model_validate_json(res.text or "{}")
        return {
            "important": parsed.important or parsed.is_free_dinner_event,
            "summary": parsed.summary or preview,
            "is_free_dinner_event": bool(parsed.is_free_dinner_event),
            "event_title": (parsed.event_title or "").strip(),
            "event_datetime": (parsed.event_datetime or "").strip(),
            "event_venue": (parsed.event_venue or "").strip(),
            "event_short_desc": (parsed.event_short_desc or "").strip(),
            "registration_url": (parsed.registration_url or "").strip(),
        }
    except Exception as e:
        print(f"[GEMINI] Warning: {e}, using preview fallback")
        return default_res

def run_once(
    cookie: str = "",
    state_file: str = STATE_FILE,
    log_file: str = LOG_FILE,
    uid: int | None = None,
) -> dict:
    from dgist_accounts import load_dgist_seen_ids, save_dgist_seen_ids, save_dgist_session
    if not cookie: raise RuntimeError("Не передана session cookie для DGIST.")
    session = requests.Session()
    session.headers.update(HEADERS)
    session.headers["Cookie"] = cookie

    seen = load_dgist_seen_ids(uid) if uid else {}
    if not seen:
        seen = load_seen(state_file)
        if seen and uid:
            save_dgist_seen_ids(uid, seen)

    real_keys = [k for k in seen.keys() if not k.startswith("__")]
    is_first = not bool(real_keys)
    recent_stored: list[dict] = list(seen.get("__recent_posts__", []))
    need_initial_seed = is_first or not recent_stored

    new_imp, new_min, processed_titles = [], [], set()
    seeded_posts = []

    for menu_key, (board_id, cat_name) in CATEGORIES.items():
        try: posts = fetch_list(session, menu_key, board_id)
        except SessionExpiredError as e: return {"new_important": [], "new_minor": [], "digest_top10": [], "recent_posts": recent_stored, "error": str(e)}
        except Exception as e:
            print(f"[LIST ERROR] {menu_key}: {e}")
            continue
        time.sleep(REQUEST_DELAY_SEC)

        ex_ids = set(seen.get(menu_key, []))
        curr_ids = {p["post_id"] for p in posts}
        if is_first:
            ex_ids.update(curr_ids)
            seen[menu_key] = _trim_ids(ex_ids)
            # При первой инициализации загружаем до 6 последних постов (по 3 из раздела), чтобы журнал и контекст сразу работали
            if need_initial_seed and len(seeded_posts) < 6:
                for p in posts[:3]:
                    if len(seeded_posts) >= 6:
                        break
                    t_key = p["title"].strip().lower()
                    if t_key in processed_titles:
                        continue
                    try:
                        detail = fetch_detail(session, menu_key, board_id, p["post_id"])
                        verdict = summarize_with_gemini(p["title"], detail["text"], cat_name, links=detail["links"])
                        processed_titles.add(t_key)
                        seeded_posts.append({
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                            "category": cat_name,
                            "post_id": p["post_id"],
                            "title": p["title"],
                            "date": p["date"],
                            "author": p["author"],
                            "important": verdict["important"],
                            "summary": verdict["summary"],
                            "is_free_dinner_event": verdict.get("is_free_dinner_event", False),
                            "event_title": verdict.get("event_title", ""),
                            "event_datetime": verdict.get("event_datetime", ""),
                            "event_venue": verdict.get("event_venue", ""),
                            "event_short_desc": verdict.get("event_short_desc", ""),
                            "registration_url": verdict.get("registration_url", ""),
                            "full_text": detail["text"][:4500],
                            "links": detail["links"],
                            "post_url": detail["post_url"],
                            "attachments": detail["attachments"],
                            "images": detail.get("images", []),
                        })
                    except Exception:
                        pass
            continue

        fresh = [p for p in posts if p["post_id"] not in ex_ids]
        # Если в БД ещё не было сохранённых постов для журнала, подгрузим несколько свежих
        if not fresh and need_initial_seed and len(seeded_posts) < 5:
            fresh = posts[:2]

        for p in fresh:
            pid = p["post_id"]
            t_key = p["title"].strip().lower()
            if t_key in processed_titles:
                ex_ids.add(pid); continue
            try:
                detail = fetch_detail(session, menu_key, board_id, pid)
            except SessionExpiredError as e:
                # Не сохраняем seen: вызывающий код перелогинится и перезапустит проверку,
                # иначе уже обработанные посты пометились бы просмотренными и уведомления о них потерялись бы.
                return {"new_important": new_imp, "new_minor": new_min, "digest_top10": [], "recent_posts": recent_stored, "error": str(e)}
            except Exception as e:
                print(f"[DETAIL ERROR] post={pid}: {e}")
                ex_ids.add(pid); continue
            time.sleep(REQUEST_DELAY_SEC)

            verdict = summarize_with_gemini(p["title"], detail["text"], cat_name, links=detail["links"])
            processed_titles.add(t_key)
            entry = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "category": cat_name,
                "post_id": pid,
                "title": p["title"],
                "date": p["date"],
                "author": p["author"],
                "important": verdict["important"],
                "summary": verdict["summary"],
                "is_free_dinner_event": verdict.get("is_free_dinner_event", False),
                "event_title": verdict.get("event_title", ""),
                "event_datetime": verdict.get("event_datetime", ""),
                "event_venue": verdict.get("event_venue", ""),
                "event_short_desc": verdict.get("event_short_desc", ""),
                "registration_url": verdict.get("registration_url", ""),
                "full_text": detail["text"][:4500],
                "links": detail["links"],
                "post_url": detail["post_url"],
                "attachments": detail["attachments"],
                "images": detail.get("images", []),
            }
            append_log(entry, log_file)
            if pid not in seen.get(menu_key, []):
                (new_imp if entry["important"] else new_min).append(entry)
            else:
                seeded_posts.append(entry)
            ex_ids.add(pid)
        seen[menu_key] = _trim_ids(ex_ids)

    newly_found = new_imp + new_min + seeded_posts
    if newly_found:
        existing_by_id = {x.get("post_id"): x for x in recent_stored if isinstance(x, dict)}
        for item in newly_found:
            existing_by_id.pop(item.get("post_id"), None)
        recent_stored = (newly_found + list(existing_by_id.values()))[:25]
        seen["__recent_posts__"] = recent_stored

    if uid:
        save_dgist_seen_ids(uid, seen)
        # Если сервер обновил куки в ходе ответа, сохраняем актуальную куку в БД
        if session.cookies:
            merged = {k.strip(): v.strip() for part in cookie.split(";") if "=" in part for k, v in [part.split("=", 1)]}
            for ck in session.cookies:
                merged[ck.name] = ck.value
            new_cookie_str = "; ".join(f"{k}={v}" for k, v in merged.items())
            save_dgist_session(uid, session_cookie=new_cookie_str)
    save_seen(seen, state_file)
    return {
        "new_important": new_imp,
        "new_minor": new_min,
        "digest_top10": seeded_posts,
        "recent_posts": recent_stored,
        "error": None,
    }

def run_once_for_user(uid: int, dgist_cookie=None) -> dict:
    from dgist_accounts import load_dgist_session, save_dgist_session
    paths = build_user_paths(uid)
    cookie = dgist_cookie if isinstance(dgist_cookie, str) else ""
    if not cookie:
        cookie = load_dgist_session(uid).get("session_cookie", "")
    if not cookie and os.path.exists(paths["cookie_file"]):
        with open(paths["cookie_file"], "r", encoding="utf-8") as f:
            cookie = f.read().strip()
        if cookie:
            save_dgist_session(uid, session_cookie=cookie)
    if not cookie: raise RuntimeError(f"Не найдена cookie для пользователя {uid}")
    return run_once(cookie=cookie, state_file=paths["state_file"], log_file=paths["log_file"], uid=uid)

if __name__ == "__main__":
    c_file = os.path.join(BASE_DIR, "session_cookie.txt")
    c = open(c_file).read().strip() if os.path.exists(c_file) else ""
    print(json.dumps(run_once(cookie=c), ensure_ascii=False, indent=2))