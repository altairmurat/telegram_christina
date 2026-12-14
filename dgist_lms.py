"""
dgist_lms.py
------------
Интеграция с DGIST LMS (Blackboard Learn Ultra, https://lms.dgist.ac.kr).

- Вход через DGIST SSO (saml.dgist.ac.kr, форма id/pw): сначала лёгким HTTP-клиентом,
  при неудаче — через headless Chromium (Playwright).
- Логин, пароль, куки сессии и извлечённые системы оценивания хранятся в БД только
  в зашифрованном виде (Fernet, crypto_utils).
- Курсы, оценки, материалы и объявления берутся из внутреннего REST API Blackboard
  (/learn/api/v1 и /learn/api/public/v1) с куками сессии студента.
- Система оценивания курса (веса, кёрв, шкала) извлекается Gemini из силлабуса /
  первой лекции и сохраняется в БД; прогноз итогового грейда строится по оценкам,
  этой системе и статистике класса (если она известна).
"""

import datetime
import html as _html
import io
import json
import os
import re
import threading
import time
import zipfile
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

import models
from crypto_utils import decrypt, encrypt
from database import SessionLocal, engine
from env import GEMINI_API_KEY

LMS_BASE = "https://lms.dgist.ac.kr"
SAML_LOGIN_PROCESS = "https://saml.dgist.ac.kr/authentication/idpw/loginProcess"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
MAX_DOWNLOAD_BYTES = 15 * 1024 * 1024
MAX_SYLLABUS_FILES = 3
CACHE_TTL_SEC = 10 * 60

_genai_client = genai.Client(api_key=GEMINI_API_KEY)
_sessions: dict[int, requests.Session] = {}
_sessions_lock = threading.Lock()
_user_locks: dict[int, threading.Lock] = {}
_cache: dict[tuple, tuple[float, object]] = {}
_tables_ready = False


class LmsError(RuntimeError):
    pass


class LmsNotConnected(LmsError):
    pass


class LmsLoginError(LmsError):
    pass


# ─────────────────────────────────────────────────────────────────────────────
# БД: зашифрованные учётные данные, сессия и политики оценивания
# ─────────────────────────────────────────────────────────────────────────────

def _ensure_tables():
    global _tables_ready
    if _tables_ready:
        return
    try:
        models.LmsAccount.__table__.create(bind=engine, checkfirst=True)
        models.LmsCoursePolicy.__table__.create(bind=engine, checkfirst=True)
        models.LmsSharedPolicy.__table__.create(bind=engine, checkfirst=True)
        models.LmsManualScore.__table__.create(bind=engine, checkfirst=True)
        _tables_ready = True
    except Exception as ex:
        print(f"[LMS] create tables warning: {ex}")


def _user_lock(uid: int) -> threading.Lock:
    with _sessions_lock:
        return _user_locks.setdefault(int(uid), threading.Lock())


def save_lms_account(uid: int, username: str, password: str, cookies: dict | None = None, lms_user_id: str | None = None):
    _ensure_tables()
    db = SessionLocal()
    try:
        acc = db.query(models.LmsAccount).filter_by(telegram_user_id=uid).first()
        if not acc:
            acc = models.LmsAccount(telegram_user_id=uid)
            db.add(acc)
        acc.username_enc = encrypt(username)
        acc.password_enc = encrypt(password)
        acc.session_enc = encrypt(json.dumps(cookies)) if cookies else None
        acc.lms_user_id = lms_user_id
        acc.updated_at = datetime.datetime.utcnow()
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _load_account(uid: int) -> dict | None:
    _ensure_tables()
    db = SessionLocal()
    try:
        acc = db.query(models.LmsAccount).filter_by(telegram_user_id=uid).first()
        if not acc:
            return None
        cookies = None
        if acc.session_enc:
            try:
                cookies = json.loads(decrypt(acc.session_enc))
            except Exception:
                cookies = None
        return {
            "username": decrypt(acc.username_enc),
            "password": decrypt(acc.password_enc),
            "cookies": cookies,
            "lms_user_id": acc.lms_user_id,
        }
    finally:
        db.close()


def _save_session(uid: int, cookies: dict, lms_user_id: str | None):
    db = SessionLocal()
    try:
        acc = db.query(models.LmsAccount).filter_by(telegram_user_id=uid).first()
        if acc:
            acc.session_enc = encrypt(json.dumps(cookies))
            if lms_user_id:
                acc.lms_user_id = lms_user_id
            acc.updated_at = datetime.datetime.utcnow()
            db.commit()
    except Exception as ex:
        db.rollback()
        print(f"[LMS] save session failed: {ex}")
    finally:
        db.close()


def is_lms_connected(uid: int) -> bool:
    _ensure_tables()
    db = SessionLocal()
    try:
        return db.query(models.LmsAccount.id).filter_by(telegram_user_id=uid).first() is not None
    finally:
        db.close()


def delete_lms_account(uid: int):
    _ensure_tables()
    db = SessionLocal()
    try:
        db.query(models.LmsAccount).filter_by(telegram_user_id=uid).delete()
        db.query(models.LmsCoursePolicy).filter_by(telegram_user_id=uid).delete()
        db.query(models.LmsManualScore).filter_by(telegram_user_id=uid).delete()
        # Общие системы оценивания курсов не удаляем — ими пользуются другие студенты
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    with _sessions_lock:
        _sessions.pop(uid, None)
    for k in [k for k in _cache if k[0] == uid]:
        _cache.pop(k, None)


def load_policy(uid: int, course_id: str) -> dict | None:
    """Система оценивания курса — общая для всех его студентов (lms_shared_policies)."""
    _ensure_tables()
    db = SessionLocal()
    try:
        row = db.query(models.LmsSharedPolicy).filter_by(course_id=course_id).first()
        if row and row.policy_enc:
            try:
                return json.loads(decrypt(row.policy_enc))
            except Exception:
                return None
        # Совместимость: политики, сохранённые до появления общей таблицы, переносим в общую
        legacy = db.query(models.LmsCoursePolicy).filter_by(telegram_user_id=uid, course_id=course_id).first()
        if legacy and legacy.policy_enc:
            try:
                policy = json.loads(decrypt(legacy.policy_enc))
            except Exception:
                return None
            db.close()
            save_policy(uid, course_id, policy)
            return policy
        return None
    finally:
        db.close()


def save_policy(uid: int, course_id: str, policy: dict, course_name: str | None = None):
    _ensure_tables()
    db = SessionLocal()
    try:
        row = db.query(models.LmsSharedPolicy).filter_by(course_id=course_id).first()
        if not row:
            row = models.LmsSharedPolicy(course_id=course_id)
            db.add(row)
        row.policy_enc = encrypt(json.dumps(policy, ensure_ascii=False))
        row.source = policy.get("source") or "syllabus"
        if course_name:
            row.course_name = course_name
        if row.source == "manual":
            row.contributed_by = uid
        row.updated_at = datetime.datetime.utcnow()
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def set_class_stats(uid: int, course_id: str, mean: float | None, std: float | None, note: str = "") -> dict:
    policy = load_policy(uid, course_id) or {"found": False, "components": []}
    policy["class_stats"] = {"mean": mean, "std": std, "note": note.strip(), "source": "manual"}
    save_policy(uid, course_id, policy)
    return policy


# ── Баллы, вписанные студентом вручную (личные, зашифрованы) ──

def load_manual_scores(uid: int, course_id: str) -> dict:
    _ensure_tables()
    db = SessionLocal()
    try:
        row = db.query(models.LmsManualScore).filter_by(telegram_user_id=uid, course_id=course_id).first()
        if not row or not row.data_enc:
            return {}
        try:
            return json.loads(decrypt(row.data_enc)) or {}
        except Exception:
            return {}
    finally:
        db.close()


HIDDEN_KEY = "__hidden__"


def _update_manual_data(uid: int, course_id: str, mutate) -> dict:
    _ensure_tables()
    db = SessionLocal()
    try:
        row = db.query(models.LmsManualScore).filter_by(telegram_user_id=uid, course_id=course_id).first()
        if not row:
            row = models.LmsManualScore(telegram_user_id=uid, course_id=course_id)
            db.add(row)
        data = {}
        if row.data_enc:
            try:
                data = json.loads(decrypt(row.data_enc)) or {}
            except Exception:
                data = {}
        mutate(data)
        row.data_enc = encrypt(json.dumps(data, ensure_ascii=False))
        row.updated_at = datetime.datetime.utcnow()
        db.commit()
        return data
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def toggle_hidden_item(uid: int, course_id: str, item: str) -> bool:
    """Скрывает/возвращает работу из LMS только для этого студента. Возвращает True, если теперь скрыта."""
    state = {}

    def _mut(data):
        hidden = list(data.get(HIDDEN_KEY, []))
        if item in hidden:
            hidden.remove(item)
            state["hidden"] = False
        else:
            hidden.append(item)
            state["hidden"] = True
        data[HIDDEN_KEY] = hidden

    _update_manual_data(uid, course_id, _mut)
    return state["hidden"]


def hidden_items(uid: int, course_id: str) -> list[str]:
    return list(load_manual_scores(uid, course_id).get(HIDDEN_KEY, []))


def remove_policy_component(uid: int, course_id: str, index: int) -> dict:
    """Удаляет компонент из общей системы оценивания курса (видно всем студентам курса)."""
    policy = load_policy(uid, course_id)
    if not policy or not policy.get("components"):
        raise LmsError("системы оценивания нет")
    comps = list(policy["components"])
    if not 0 <= index < len(comps):
        raise LmsError("компонент не найден — обнови карточку курса")
    comps.pop(index)
    policy["components"] = comps
    policy["source"] = "manual"
    policy["found"] = bool(comps)
    save_policy(uid, course_id, policy)
    return policy


def set_manual_score(uid: int, course_id: str, item: str, score: float | None, possible: float | None = None, custom: bool = False) -> dict:
    """score=None удаляет вписанный балл."""
    item = (item or "").strip()[:80]
    if not item or item == HIDDEN_KEY:
        raise ValueError("пустое название работы")

    def _mut(data):
        if score is None:
            data.pop(item, None)
        else:
            data[item] = {"score": float(score), "possible": float(possible) if possible else None, "custom": bool(custom)}

    return _update_manual_data(uid, course_id, _mut)


# ─────────────────────────────────────────────────────────────────────────────
# Вход через DGIST SSO
# ─────────────────────────────────────────────────────────────────────────────

def _new_http() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9,ko;q=0.8"})
    return s


def _lms_cookies(s: requests.Session) -> dict:
    return {c.name: c.value for c in s.cookies if "lms.dgist.ac.kr" in (c.domain or "")}


def _whoami(s: requests.Session) -> str | None:
    try:
        r = s.get(f"{LMS_BASE}/learn/api/v1/users/me", headers={"Accept": "application/json"}, timeout=20, allow_redirects=False)
        if r.status_code == 200 and r.headers.get("content-type", "").startswith("application/json"):
            return r.json().get("id")
    except Exception:
        pass
    return None


def _follow_auto_forms(s: requests.Session, resp: requests.Response, max_hops: int = 6) -> requests.Response:
    """Проходит цепочку SAML: авто-сабмит форм (SAMLResponse/RelayState) и JS-редиректы."""
    for _ in range(max_hops):
        text = resp.text or ""
        soup = BeautifulSoup(text, "html.parser")
        form = soup.find("form")
        if form and (form.find("input", attrs={"name": "SAMLResponse"}) or form.find("input", attrs={"name": "SAMLRequest"})):
            action = urljoin(resp.url, form.get("action") or resp.url)
            data = {i.get("name"): i.get("value", "") for i in form.find_all("input") if i.get("name")}
            method = (form.get("method") or "post").lower()
            resp = s.post(action, data=data, timeout=30) if method == "post" else s.get(action, params=data, timeout=30)
            continue
        m = re.search(r"""(?:location\.(?:href|replace)\s*(?:=|\()\s*|window\.location\s*=\s*)["']([^"']+)["']""", text)
        if m and "idPwLogin" not in m.group(1):
            resp = s.get(urljoin(resp.url, m.group(1)), timeout=30)
            continue
        break
    return resp


def _login_http(username: str, password: str) -> requests.Session:
    s = _new_http()
    r = s.get(f"{LMS_BASE}/", timeout=30)
    r = _follow_auto_forms(s, r)
    if _whoami(s):
        return s
    soup = BeautifulSoup(r.text or "", "html.parser")
    form = soup.find("form", id="form-login")
    if not form:
        raise LmsLoginError(f"не нашла форму входа SSO (URL: {r.url})")
    data = {i.get("name"): i.get("value", "") for i in form.find_all("input") if i.get("name")}
    data.update({"id": username, "pw": password})
    r2 = s.post(SAML_LOGIN_PROCESS, data=data, timeout=30, headers={"Referer": r.url})
    r2 = _follow_auto_forms(s, r2)
    if _whoami(s):
        return s
    # SSO мог оставить нас на портале Blackboard — пробуем ещё раз открыть LMS
    r3 = _follow_auto_forms(s, s.get(f"{LMS_BASE}/ultra/stream", timeout=30))
    if _whoami(s):
        return s
    err = BeautifulSoup(r2.text or "", "html.parser").find(id="error-alert")
    err_txt = err.get_text(" ", strip=True) if err else ""
    raise LmsLoginError(err_txt or f"SSO не вернул сессию LMS (URL: {r3.url})")


def _login_browser(username: str, password: str) -> requests.Session:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage", "--disable-gpu", "--no-zygote"],
        )
        try:
            ctx = browser.new_context(user_agent=UA)
            page = ctx.new_page()
            page.route(
                "**/*",
                lambda route: route.abort() if route.request.resource_type in ("image", "media", "font") else route.continue_(),
            )
            page.goto(f"{LMS_BASE}/", wait_until="domcontentloaded", timeout=45000)
            try:
                page.wait_for_selector("input#id", timeout=25000)
            except Exception:
                pass
            if page.locator("input#id").count():
                page.fill("input#id", username)
                page.fill("input#pw", password)
                page.click("#btn-login")
                deadline = time.time() + 60
                while time.time() < deadline:
                    if "lms.dgist.ac.kr" in page.url and "saml" not in page.url:
                        break
                    alert = page.locator("#error-alert")
                    if alert.count() and alert.is_visible():
                        raise LmsLoginError(alert.inner_text().strip() or "неверный логин или пароль")
                    page.wait_for_timeout(1000)
                page.wait_for_timeout(2500)
            s = _new_http()
            for c in ctx.cookies():
                s.cookies.set(c["name"], c["value"], domain=c.get("domain"), path=c.get("path") or "/")
            if not _whoami(s):
                raise LmsLoginError(f"после входа нет доступа к LMS (URL: {page.url})")
            return s
        finally:
            browser.close()


def _login(username: str, password: str) -> requests.Session:
    try:
        return _login_http(username, password)
    except LmsLoginError as http_err:
        msg = str(http_err).lower()
        if any(w in msg for w in ("password", "비밀번호", "아이디", "invalid", "incorrect", "일치")):
            raise
        print(f"[LMS] HTTP-вход не удался ({http_err}), пробую через браузер")
    except Exception as http_err:
        print(f"[LMS] HTTP-вход упал ({http_err}), пробую через браузер")
    return _login_browser(username, password)


def connect_lms(uid: int, username: str, password: str) -> dict:
    """Проверяет логин/пароль входом в LMS и сохраняет всё в зашифрованном виде."""
    s = _login(username, password)
    me = _whoami(s)
    save_lms_account(uid, username, password, _lms_cookies(s), me)
    with _sessions_lock:
        _sessions[uid] = s
    courses = list_courses(uid)
    return {"lms_user_id": me, "courses": len(courses)}


def _session(uid: int, force_login: bool = False) -> tuple[requests.Session, str]:
    acc = _load_account(uid)
    if not acc:
        raise LmsNotConnected("LMS не подключён")
    with _user_lock(uid):
        s = None if force_login else _sessions.get(uid)
        if s is None and not force_login and acc.get("cookies"):
            s = _new_http()
            for k, v in acc["cookies"].items():
                s.cookies.set(k, v, domain="lms.dgist.ac.kr", path="/")
        me = _whoami(s) if s is not None else None
        if not me:
            s = _login(acc["username"], acc["password"])
            me = _whoami(s)
            if not me:
                raise LmsLoginError("не удалось войти в LMS")
            _save_session(uid, _lms_cookies(s), me)
        with _sessions_lock:
            _sessions[uid] = s
        return s, me


def _api(uid: int, path: str, params: dict | None = None):
    s, _ = _session(uid)
    url = path if path.startswith("http") else f"{LMS_BASE}{path}"
    r = s.get(url, params=params, headers={"Accept": "application/json"}, timeout=30, allow_redirects=False)
    if r.status_code in (401, 302, 303):
        s, _ = _session(uid, force_login=True)
        r = s.get(url, params=params, headers={"Accept": "application/json"}, timeout=30, allow_redirects=False)
    if r.status_code == 403:
        return None
    r.raise_for_status()
    return r.json()


def _cached(key: tuple, fn, ttl: int = CACHE_TTL_SEC, refresh: bool = False):
    now = time.time()
    hit = _cache.get(key)
    if hit and not refresh and now - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (now, val)
    if len(_cache) > 500:
        for k in sorted(_cache, key=lambda k: _cache[k][0])[:100]:
            _cache.pop(k, None)
    return val


# ─────────────────────────────────────────────────────────────────────────────
# Курсы и оценки
# ─────────────────────────────────────────────────────────────────────────────

_TERM_ORDER = {"1학기": 1, "여름": 2, "2학기": 3, "겨울": 4}
_TERM_RU = {"1학기": "весенний семестр", "여름": "летний семестр", "2학기": "осенний семестр", "겨울": "зимний семестр"}


def term_sort_key(term_name: str) -> tuple:
    m = re.search(r"(\d{4})", term_name or "")
    year = int(m.group(1)) if m else 0
    order = next((v for k, v in _TERM_ORDER.items() if k in (term_name or "")), 0)
    return (year, order)


def term_label(term_name: str) -> str:
    m = re.search(r"(\d{4})", term_name or "")
    kind = next((v for k, v in _TERM_RU.items() if k in (term_name or "")), "")
    return f"{m.group(1)}, {kind}" if m and kind else (term_name or "Без семестра")


def is_regular_term(term_name: str) -> bool:
    return "1학기" in (term_name or "") or "2학기" in (term_name or "")


def short_course_name(name: str) -> str:
    """'일반물리Ⅱ (General PhysicsⅡ )_02[ 2026_2학기 ]' -> 'General Physics Ⅱ'."""
    base = re.sub(r"_\d+\s*\[.*$", "", name or "").strip()
    parens = re.findall(r"\(([^()]*)\)", base)
    eng = next((p.strip() for p in reversed(parens) if re.search(r"[A-Za-z]{3,}", p)), "")
    out = eng or re.sub(r"\s*\([^()]*\)", "", base).strip() or base
    out = re.sub(r"([a-z])([ⅠⅡⅢⅣ])", r"\1 \2", out)
    return re.sub(r"\s{2,}", " ", out).strip()


def korean_course_name(name: str) -> str:
    base = re.sub(r"_\d+\s*\[.*$", "", name or "").strip()
    return re.sub(r"\s*\([^()]*[A-Za-z]{3,}[^()]*\)\s*$", "", base).strip()


def list_courses(uid: int, refresh: bool = False) -> list[dict]:
    def _fetch():
        _, me = _session(uid)
        data = _api(
            uid,
            f"/learn/api/v1/users/{me}/memberships",
            {"expand": "course", "limit": 500, "fields": "courseId,course.name,course.courseId,course.term,course.isAvailable"},
        ) or {}
        out = []
        for m in data.get("results", []):
            c = m.get("course") or {}
            if not c.get("name"):
                continue
            term = ((c.get("term") or {}).get("name") or "").strip()
            out.append({
                "id": m.get("courseId"),
                "code": c.get("courseId"),
                "name": c.get("name"),
                "short": short_course_name(c.get("name")),
                "korean": korean_course_name(c.get("name")),
                "term": term,
                "available": bool(c.get("isAvailable", True)),
            })
        out.sort(key=lambda x: (term_sort_key(x["term"]), x["short"]), reverse=True)
        return out

    return _cached((uid, "courses"), _fetch, ttl=3600, refresh=refresh)


def list_terms(courses: list[dict]) -> list[str]:
    terms = sorted({c["term"] for c in courses if c["term"]}, key=term_sort_key, reverse=True)
    return terms


def default_term(courses: list[dict]) -> str | None:
    terms = list_terms(courses)
    regular = [t for t in terms if is_regular_term(t)]
    return (regular or terms or [None])[0]


def _num(x):
    try:
        return float(x) if x is not None else None
    except (TypeError, ValueError):
        return None


def get_course_grades(uid: int, course_id: str, refresh: bool = False) -> list[dict]:
    def _fetch():
        _, me = _session(uid)
        items = []
        offset = 0
        while True:
            data = _api(
                uid,
                f"/learn/api/v1/courses/{course_id}/gradebook/grades",
                {
                    "userId": me, "limit": 100, "offset": offset, "expand": "column",
                    "includeNoGradeItems": "true", "skipExternalGrade": "true", "skipKnowledgeCheck": "true",
                },
            ) or {}
            res = data.get("results", [])
            for g in res:
                col = g.get("column") or {}
                if col.get("deleted") or col.get("visibleInBook") is False:
                    continue
                dg = g.get("displayGrade") or {}
                score = _num(dg.get("score"))
                if score is None:
                    score = _num(g.get("effectiveScore"))
                if score is None:
                    score = _num(g.get("manualScore"))
                possible = _num(g.get("pointsPossible")) or _num(col.get("possible"))
                graded = g.get("status") == "GRADED" and score is not None and not g.get("isExempt")
                items.append({
                    "name": (col.get("effectiveColumnName") or col.get("localizedColumnName") or col.get("columnName") or "?").strip(),
                    "score": score,
                    "possible": possible,
                    "text": dg.get("text"),
                    "graded": graded,
                    "exempt": bool(g.get("isExempt")),
                    "calculated": bool(g.get("isCalculatedColumnGrade")) or (col.get("calculationType") not in (None, "NON_CALCULATED")),
                    "due": col.get("dueDate"),
                    "position": col.get("position") or 0,
                })
            paging = data.get("paging") or {}
            if not paging.get("nextPage") or not res:
                break
            offset += len(res)
        items.sort(key=lambda x: (x["calculated"], x["position"], x["name"]))
        return items

    raw = _cached((uid, "grades", course_id), _fetch, refresh=refresh)
    return merge_manual_scores(raw, load_manual_scores(uid, course_id))


def merge_manual_scores(items: list[dict], manual: dict) -> list[dict]:
    """Подставляет баллы, вписанные студентом, туда, где LMS оценки ещё нет; LMS всегда в приоритете."""
    hidden = {n.lower() for n in manual.get(HIDDEN_KEY, [])}
    manual = {k: v for k, v in manual.items() if k != HIDDEN_KEY}
    out = []
    seen = set()
    for g in items:
        if g["name"].lower() in hidden and not g["calculated"]:
            seen.add(g["name"].lower())
            continue
        g = dict(g, manual=False)
        key = g["name"]
        seen.add(key.lower())
        m = manual.get(key)
        if m and not g["graded"] and not g["calculated"]:
            g["score"] = m["score"]
            g["possible"] = m.get("possible") or g["possible"] or 100.0
            g["graded"] = True
            g["manual"] = True
        out.append(g)
    extra_pos = max((g.get("position") or 0 for g in items), default=0) + 1
    for name, m in manual.items():
        if name.lower() in seen or name.lower() in hidden:
            continue
        out.append({
            "name": name, "score": m["score"], "possible": m.get("possible") or 100.0, "text": None,
            "graded": True, "exempt": False, "calculated": False, "due": None,
            "position": extra_pos, "manual": True, "custom": True,
        })
        extra_pos += 1
    out.sort(key=lambda x: (x["calculated"], x["position"], x["name"]))
    return out


def get_course_announcement_stats(uid: int, course_id: str) -> str:
    """Ищет в объявлениях курса упоминания среднего/σ/распределения (их часто публикуют после экзаменов)."""
    def _fetch():
        try:
            data = _api(uid, f"/learn/api/public/v1/courses/{course_id}/announcements", {"limit": 50, "fields": "title,body,created"}) or {}
        except Exception:
            return ""
        rx = re.compile(r"(average|mean|median|std|standard deviation|deviation|평균|표준편차|중앙값|분포|curve|커브|상대평가|절대평가)", re.I)
        chunks = []
        for a in data.get("results", []):
            body = BeautifulSoup(a.get("body") or "", "html.parser").get_text(" ", strip=True)
            text = f"{a.get('title') or ''}: {body}"
            if rx.search(text):
                chunks.append(f"[{(a.get('created') or '')[:10]}] {text[:600]}")
        return "\n".join(chunks)[:2000]

    return _cached((uid, "ann", course_id), _fetch, ttl=3600)


# ─────────────────────────────────────────────────────────────────────────────
# Силлабус / первая лекция → система оценивания (Gemini)
# ─────────────────────────────────────────────────────────────────────────────

class GradeComponent(BaseModel):
    name: str = Field(description="Component name as in the syllabus, e.g. 'Midterm exam', 'Quizzes', 'Homework', 'Attendance'")
    weight_percent: float = Field(description="Weight of this component in the final grade, in percent (0-100)")
    gradebook_columns: list[str] = Field(
        default_factory=list,
        description="EXACT names from the provided gradebook column list that belong to this component (empty if none match yet)",
    )
    drop_lowest: int = Field(default=0, description="How many lowest scores are dropped in this component (0 if not stated)")
    notes: str = Field(default="", description="Short extra rule for this component, e.g. 'best 5 of 7 quizzes'")


class GradingPolicy(BaseModel):
    found: bool = Field(description="True if the documents actually describe how the final grade is computed")
    components: list[GradeComponent] = Field(default_factory=list)
    grading_type: str = Field(default="unknown", description="'relative' (상대평가, curve by ranking), 'absolute' (절대평가, fixed cutoffs), 'pass_fail' or 'unknown'")
    curve: str = Field(default="unknown", description="'yes' if a curve/relative grading is used, 'no' if explicitly absolute, else 'unknown'")
    curve_details: str = Field(default="", description="Details about curve or relative distribution, e.g. 'A ≤ 30%, A+B ≤ 70%', in Russian")
    letter_cutoffs: str = Field(default="", description="Letter grade cutoffs if stated, e.g. 'A+ ≥ 95, A0 ≥ 90, ...', else ''")
    other_rules: str = Field(default="", description="Other important rules in Russian: attendance penalties, F if absent > N, minimum exam score, extra credit")
    source_files: list[str] = Field(default_factory=list, description="Titles of the documents where the policy was found")
    confidence: str = Field(default="low", description="'high', 'medium' or 'low'")


_SYLLABUS_RX = re.compile(r"syllab|강의\s*계획|수업\s*계획|course\s*(info|outline|overview|policy|guide)|grading|evaluation|평가\s*(방법|기준)|성적", re.I)
_INTRO_RX = re.compile(r"orientation|introduc|intro\b|\bOT\b|오리엔테이션|course\s*intro|chapter\s*0\b|ch\s*0\b", re.I)
_FIRST_RX = re.compile(r"(lecture|lec|week|chapter|ch|class)[\s_.-]*0*1(?!\d)|(?<!\d)0*1\s*(주차|강|차시)|\bL0*1\b|\bW0*1\b", re.I)
_NOISE_RX = re.compile(r"solution|problem|quiz|exam|homework|\bhw\d|exercise|assignment|answer|정답|과제|퀴즈|시험", re.I)


def _list_course_contents(uid: int, course_id: str) -> list[dict]:
    fields = "id,title,contentHandler,hasChildren,created,parentId,body,position"
    top = (_api(uid, f"/learn/api/public/v1/courses/{course_id}/contents", {"fields": fields, "limit": 200}) or {}).get("results", [])
    items = list(top)
    titles = {c["id"]: c.get("title") or "" for c in top}
    for c in top:
        if not c.get("hasChildren"):
            continue
        offset = 0
        while offset < 1000:
            data = _api(
                uid,
                f"/learn/api/public/v1/courses/{course_id}/contents/{c['id']}/children",
                {"recursive": "true", "fields": fields, "limit": 200, "offset": offset},
            ) or {}
            res = data.get("results", [])
            items.extend(res)
            for r in res:
                titles[r["id"]] = r.get("title") or ""
            if not (data.get("paging") or {}).get("nextPage") or not res:
                break
            offset += len(res)
    for it in items:
        it["_parent_title"] = titles.get(it.get("parentId"), "")
    return items


def _score_candidate(it: dict) -> int:
    title = it.get("title") or ""
    parent = it.get("_parent_title") or ""
    s = 0
    if _SYLLABUS_RX.search(title):
        s += 10
    if _INTRO_RX.search(title):
        s += 7
    if _FIRST_RX.search(title):
        s += 5
    if _FIRST_RX.search(parent) or _SYLLABUS_RX.search(parent) or _INTRO_RX.search(parent):
        s += 3
    if _NOISE_RX.search(title) and not _SYLLABUS_RX.search(title):
        s -= 6
    return s


def _pick_syllabus_candidates(items: list[dict]) -> list[dict]:
    docs = [
        it for it in items
        if (it.get("contentHandler") or {}).get("id") in ("resource/x-bb-file", "resource/x-bb-document")
    ]
    scored = sorted(((_score_candidate(it), it.get("created") or "", it) for it in docs), key=lambda x: (-x[0], x[1]))
    picked = [it for sc, _, it in scored if sc > 0][:MAX_SYLLABUS_FILES]
    if not picked:
        oldest = sorted(docs, key=lambda it: it.get("created") or "9999")
        picked = [it for it in oldest if not _NOISE_RX.search(it.get("title") or "")][:2]
    return picked


def _office_text(data: bytes) -> str:
    """Текст из PPTX/DOCX без внешних зависимостей (XML внутри zip)."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = sorted(
                (n for n in z.namelist() if re.match(r"(ppt/slides/slide\d+|word/document)\.xml$", n)),
                key=lambda n: int(re.search(r"(\d+)", n).group(1)) if re.search(r"\d+", n) else 0,
            )
            parts = []
            for n in names:
                xml = z.read(n).decode("utf-8", "ignore")
                runs = [a or b for a, b in re.findall(r"<a:t>([^<]*)</a:t>|<w:t[^>]*>([^<]*)</w:t>", xml)]
                text = _html.unescape(re.sub(r"\s+", " ", " ".join(runs))).strip()
                if text:
                    parts.append(text)
            return "\n".join(parts)
    except Exception:
        return ""


def _download_parts(uid: int, course_id: str, item: dict) -> tuple[list, str]:
    """Возвращает (части для Gemini, подпись источника)."""
    s, _ = _session(uid)
    parts = []
    title = item.get("title") or "?"
    body = item.get("body")
    if body:
        txt = BeautifulSoup(body, "html.parser").get_text("\n", strip=True)
        if txt:
            parts.append(types.Part.from_text(text=f"[Страница курса: {title}]\n{txt[:20000]}"))
    att = _api(uid, f"/learn/api/public/v1/courses/{course_id}/contents/{item['id']}/attachments") or {}
    for a in (att.get("results") or [])[:2]:
        fname = a.get("fileName") or ""
        ext = fname.lower().rsplit(".", 1)[-1] if "." in fname else ""
        if ext not in ("pdf", "pptx", "docx", "txt", "png", "jpg", "jpeg"):
            continue
        url = f"{LMS_BASE}/learn/api/public/v1/courses/{course_id}/contents/{item['id']}/attachments/{a['id']}/download"
        r = s.get(url, timeout=60, stream=True)
        if r.status_code != 200:
            continue
        buf = io.BytesIO()
        for chunk in r.iter_content(65536):
            buf.write(chunk)
            if buf.tell() > MAX_DOWNLOAD_BYTES:
                break
        if buf.tell() > MAX_DOWNLOAD_BYTES:
            continue
        data = buf.getvalue()
        if ext == "pdf":
            parts.append(types.Part.from_text(text=f"[Файл: {fname}]"))
            parts.append(types.Part.from_bytes(data=data, mime_type="application/pdf"))
        elif ext in ("pptx", "docx"):
            txt = _office_text(data)
            if txt:
                parts.append(types.Part.from_text(text=f"[Файл: {fname}]\n{txt[:40000]}"))
        elif ext == "txt":
            parts.append(types.Part.from_text(text=f"[Файл: {fname}]\n{data.decode('utf-8', 'ignore')[:40000]}"))
        else:
            parts.append(types.Part.from_text(text=f"[Изображение: {fname}]"))
            parts.append(types.Part.from_bytes(data=data, mime_type="image/png" if ext == "png" else "image/jpeg"))
    return parts, title


def _gemini_structured(contents, schema, system: str):
    errors = []
    for model in dict.fromkeys(m for m in ("gemini-3.5-flash", os.getenv("GEMINI_MODEL"), "gemini-3.8-flash", "gemini-3.5-flash-lite") if m):
        for attempt in range(2):
            try:
                res = _genai_client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system,
                        response_mime_type="application/json",
                        response_schema=schema,
                        temperature=0.1,
                    ),
                )
                return schema.model_validate_json(res.text or "{}")
            except Exception as e:
                msg = str(e)
                if attempt == 0 and (msg.startswith("503") or msg.startswith("429")):
                    time.sleep(6)
                    continue
                errors.append(f"{model}: {msg[:160]}")
                break
    raise LmsError("Gemini не ответил: " + " | ".join(errors))


def extract_course_policy(uid: int, course: dict, refresh: bool = False) -> dict:
    """Находит силлабус/первую лекцию, извлекает систему оценивания и сохраняет её в БД (зашифрованно)."""
    existing = load_policy(uid, course["id"])
    if existing and existing.get("extracted_at") and not refresh:
        return existing
    manual_found = bool(existing and existing.get("source") == "manual" and existing.get("found"))

    grades = get_course_grades(uid, course["id"])
    column_names = [g["name"] for g in grades if not g["calculated"]]
    items = _list_course_contents(uid, course["id"])
    candidates = _pick_syllabus_candidates(items)

    contents: list = [types.Part.from_text(text=(
        f"Курс: {course['name']}\n"
        f"Колонки журнала оценок (gradebook) студента: {json.dumps(column_names, ensure_ascii=False)}\n\n"
        "Ниже — силлабус и/или первые материалы курса. Найди, как считается итоговая оценка: компоненты и их веса, "
        "есть ли кёрв / относительное оценивание (상대평가), шкала букв, особые правила. "
        "Сопоставь компоненты с колонками журнала (точные имена). Если информации нет — found=false. Ничего не выдумывай."
    ))]
    used = []
    for it in candidates:
        try:
            parts, title = _download_parts(uid, course["id"], it)
        except Exception as ex:
            print(f"[LMS] не скачала '{it.get('title')}': {ex}")
            continue
        if parts:
            contents.extend(parts)
            used.append(title)

    if not used:
        policy = {"found": False, "components": [], "source_files": [], "confidence": "low"}
    else:
        policy = _gemini_structured(
            contents,
            GradingPolicy,
            "Ты аккуратно извлекаешь систему оценивания университетского курса из документов. Пиши пояснения по-русски.",
        ).model_dump()
        policy["source_files"] = policy.get("source_files") or used

    # Вписанную студентами систему оценивания не затираем: веса остаются их, а кёрв/шкалу/правила
    # из силлабуса подставляем только туда, где студенты ничего не указали
    if manual_found:
        existing["checked_files"] = used
        if policy.get("found"):
            existing["syllabus"] = {k: policy.get(k) for k in _SYLLABUS_DETAIL_KEYS}
            _fill_from_syllabus(existing)
        existing["extracted_at"] = datetime.datetime.utcnow().isoformat(timespec="seconds")
        save_policy(uid, course["id"], existing, course_name=course.get("name"))
        return existing

    policy["checked_files"] = used
    policy["source"] = "syllabus"
    if policy.get("found"):
        policy["syllabus"] = {k: policy.get(k) for k in _SYLLABUS_DETAIL_KEYS}
    policy["extracted_at"] = datetime.datetime.utcnow().isoformat(timespec="seconds")
    if existing and existing.get("class_stats"):
        policy["class_stats"] = existing["class_stats"]
    save_policy(uid, course["id"], policy, course_name=course.get("name"))
    return policy


_SYLLABUS_DETAIL_KEYS = ("grading_type", "curve", "curve_details", "letter_cutoffs", "other_rules")


def _fill_from_syllabus(policy: dict) -> None:
    """Дополняет вписанную вручную систему кёрвом/шкалой/правилами из силлабуса, если студент их не указал."""
    syl = policy.get("syllabus") or {}
    filled = []
    for k in _SYLLABUS_DETAIL_KEYS:
        mine = policy.get(k)
        theirs = syl.get(k)
        if theirs and theirs != "unknown" and (not mine or mine == "unknown"):
            policy[k] = theirs
            filled.append(k)
    policy["filled_from_syllabus"] = filled


def save_manual_policy(uid: int, course: dict, text: str) -> dict:
    """Разбирает систему оценивания, написанную студентом своими словами, и сохраняет её общей для курса."""
    grades = get_course_grades(uid, course["id"])
    column_names = [g["name"] for g in grades if not g["calculated"]]
    prompt = (
        f"Курс: {course['name']}\n"
        f"Колонки журнала оценок: {json.dumps(column_names, ensure_ascii=False)}\n\n"
        "Студент описал систему оценивания своими словами. Преобразуй её в структуру: компоненты с весами в процентах "
        "(если веса в сумме не 100 — оставь как есть), сопоставь компоненты с колонками журнала (точные имена), "
        "кёрв / относительное оценивание, шкалу букв, особые правила. Если студент чего-то не указал — оставь пустым / 'unknown', "
        "не выдумывай. found=true, если указан хотя бы один компонент с весом.\n\n"
        f"ТЕКСТ СТУДЕНТА:\n{text[:3000]}"
    )
    policy = _gemini_structured(
        prompt, GradingPolicy, "Ты аккуратно переводишь описание системы оценивания курса в структуру. Пояснения — по-русски."
    ).model_dump()
    if not policy.get("components"):
        raise LmsError("не поняла веса компонентов — напиши, например: «Midterm 30, Final 40, Quizzes 20, HW 10, кёрв есть»")
    existing = load_policy(uid, course["id"]) or {}
    policy.update({
        "found": True,
        "source": "manual",
        "source_files": ["вписано студентами вручную"],
        "manual_text": text[:3000],
        "extracted_at": datetime.datetime.utcnow().isoformat(timespec="seconds"),
        "checked_files": existing.get("checked_files") or [],
    })
    if existing.get("class_stats"):
        policy["class_stats"] = existing["class_stats"]
    syllabus = existing.get("syllabus") or (
        {k: existing.get(k) for k in _SYLLABUS_DETAIL_KEYS} if existing.get("source") == "syllabus" and existing.get("found") else None
    )
    if syllabus:
        policy["syllabus"] = syllabus
        _fill_from_syllabus(policy)
    save_policy(uid, course["id"], policy, course_name=course.get("name"))
    return policy


# ─────────────────────────────────────────────────────────────────────────────
# Расчёт текущего результата и прогноз
# ─────────────────────────────────────────────────────────────────────────────

def _pct(g: dict) -> float | None:
    if not g["graded"] or not g["possible"]:
        return None
    return max(0.0, g["score"] / g["possible"] * 100.0)


_COMPONENT_SYNONYMS = {
    "midterm": ("midterm", "mid-term", "mid term", "중간"),
    "final": ("final", "기말"),
    "quiz": ("quiz", "퀴즈"),
    "homework": ("homework", "hw", "assignment", "과제", "problem set", "pset"),
    "attendance": ("attendance", "출석"),
    "project": ("project", "프로젝트", "term project"),
    "lab": ("lab", "실험", "report"),
    "presentation": ("presentation", "발표"),
    "participation": ("participation", "참여"),
}


def _concepts(text: str) -> set[str]:
    t = (text or "").lower()
    return {k for k, words in _COMPONENT_SYNONYMS.items() if any(w in t for w in words)}


def _guess_component(item_name: str, comps: list[dict]) -> int | None:
    """Сопоставляет работу компоненту по смыслу названия (Quiz-3 → Quizzes, Final → Final exam)."""
    ic = _concepts(item_name)
    if not ic:
        return None
    hits = [i for i, c in enumerate(comps) if ic & _concepts(c.get("name") or "")]
    return hits[0] if len(hits) == 1 else None


def compute_course_standing(grades: list[dict], policy: dict | None) -> dict:
    """Детерминированный расчёт: средний % по компонентам с весами силлабуса (или по сумме баллов)."""
    raw = [g for g in grades if not g["calculated"]]
    graded = [g for g in raw if _pct(g) is not None]
    total_pts = sum(g["score"] for g in graded)
    total_possible = sum(g["possible"] for g in graded)
    result = {
        "graded_count": len(graded),
        "total_count": len(raw),
        "points_percent": round(total_pts / total_possible * 100, 1) if total_possible else None,
        "weighted_percent": None,
        "weight_covered": 0.0,
        "components": [],
    }
    comps = (policy or {}).get("components") or []
    if not comps:
        return result

    by_name = {g["name"].strip().lower(): g for g in raw}
    mapped = {
        i: [by_name[n.strip().lower()] for n in (c.get("gradebook_columns") or []) if (n or "").strip().lower() in by_name]
        for i, c in enumerate(comps)
    }
    # Работы, не привязанные ни к одному компоненту (новые колонки, вписанные вручную) — пробуем по названию
    taken = {g["name"].lower() for cols in mapped.values() for g in cols}
    for g in raw:
        if g["name"].lower() in taken:
            continue
        i = _guess_component(g["name"], comps)
        if i is not None:
            mapped[i].append(g)
            taken.add(g["name"].lower())

    used_names = set()
    w_sum = 0.0
    w_graded = 0.0
    acc = 0.0
    for i, c in enumerate(comps):
        w = float(c.get("weight_percent") or 0)
        cols = mapped[i]
        used_names.update(g["name"].lower() for g in cols)
        pcts = sorted(p for p in (_pct(g) for g in cols) if p is not None)
        drop = int(c.get("drop_lowest") or 0)
        if drop and len(pcts) > drop:
            pcts = pcts[drop:]
        avg = round(sum(pcts) / len(pcts), 1) if pcts else None
        result["components"].append({
            "name": c.get("name"),
            "weight": w,
            "avg_percent": avg,
            "graded": len(pcts),
            "columns": len(cols),
        })
        w_sum += w
        if avg is not None and w > 0:
            w_graded += w
            acc += w * avg
    if w_graded:
        result["weighted_percent"] = round(acc / w_graded, 1)
        result["weight_covered"] = round(w_graded / w_sum * 100, 0) if w_sum else 0
    result["unmapped"] = [g["name"] for g in raw if g["name"].lower() not in used_names]
    return result


class CourseForecast(BaseModel):
    course: str = Field(description="Short course name exactly as given")
    expected_grade: str = Field(description="Most likely final letter grade, e.g. 'B+' or 'A0'")
    grade_range: str = Field(description="Realistic range, e.g. 'B0 – A-'")
    confidence: str = Field(description="'высокая', 'средняя' или 'низкая'")
    reasoning: str = Field(description="2-3 short sentences in Russian: why, what drives it, effect of curve / class average if known")
    to_improve: str = Field(default="", description="One concrete sentence in Russian: what score on remaining work is needed for the next grade, if computable")


class GradeForecast(BaseModel):
    courses: list[CourseForecast]
    overall: str = Field(description="2-3 sentence overall summary in Russian, incl. a rough expected GPA on a 4.3 scale if possible")


def build_forecast(uid: int, courses: list[dict]) -> GradeForecast:
    payload = []
    for c in courses:
        grades = get_course_grades(uid, c["id"])
        policy = load_policy(uid, c["id"]) or {}
        standing = compute_course_standing(grades, policy)
        payload.append({
            "course": c["short"],
            "korean_name": c["korean"],
            "grades": [
                {
                    "item": g["name"], "score": g["score"], "possible": g["possible"], "graded": g["graded"],
                    "calculated_total": g["calculated"], "entered_by_student": g.get("manual", False),
                }
                for g in grades
            ],
            "grading_policy": {k: policy.get(k) for k in ("found", "components", "grading_type", "curve", "curve_details", "letter_cutoffs", "other_rules", "confidence")},
            "class_stats": policy.get("class_stats"),
            "announcements_about_stats": get_course_announcement_stats(uid, c["id"]),
            "computed": standing,
        })
    today = datetime.date.today().isoformat()
    prompt = (
        f"Сегодня {today}. Студент DGIST (Корея) просит прикинуть итоговые буквенные оценки по курсам.\n"
        "Шкала DGIST: A+ 4.3, A0 4.0, A- 3.7, B+ 3.3, B0 3.0, B- 2.7, C+ 2.3, C0 2.0, C- 1.7, D+ 1.3, D0 1.0, D- 0.7, F 0.\n"
        "Правила рассуждения:\n"
        "- Опирайся на computed.weighted_percent (по весам силлабуса) или points_percent, если весов нет; учитывай, какая доля веса уже оценена.\n"
        "- Если есть кёрв/상대평가, оценивай по положению относительно среднего класса: используй class_stats или цифры из объявлений (mean/σ → z-score). "
        "Без статистики класса говори об этом прямо и снижай уверенность.\n"
        "- Если есть шкала (letter_cutoffs) и абсолютное оценивание — применяй её.\n"
        "- entered_by_student=true — балл, который студент вписал сам (в LMS ещё не выставлен): учитывай его как настоящий.\n"
        "- Не выдумывай данные; будь честной и конкретной. Курсы без оценок — с низкой уверенностью.\n\n"
        f"ДАННЫЕ:\n{json.dumps(payload, ensure_ascii=False)}"
    )
    return _gemini_structured(prompt, GradeForecast, "Ты — академический консультант. Отвечай по-русски, кратко и по делу.")


def esc(s) -> str:
    return _html.escape(str(s if s is not None else ""))
