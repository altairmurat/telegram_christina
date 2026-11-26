#!/usr/bin/env python3
"""DGIST Auto-Login с 2FA через почту (Playwright) и сохранением сессии напрямую в БД."""
import os, time, re, imaplib, email
from email.header import decode_header
from email.utils import parsedate_to_datetime
from playwright.sync_api import sync_playwright
from dotenv import load_dotenv
from dgist_accounts import load_dgist_session, save_dgist_session

load_dotenv()

PORTAL_LOGIN_URL = "https://my.dgist.ac.kr/com/portal/index.do?language=en"
ECM_URL = "https://stuecm.dgist.ac.kr/site/ecmSiteList/index.do"
USERNAME_SEL, PASS_SEL = "input#loginID", "input#password"
LOGIN_BTN, ALERT_BTN = "button[onclick='passwordLogin();']", "button#alert_btn"
CODE_SEL, CODE_SUBMIT = "input#code", "button[onclick='ok();']"
USER_MARKER = "div.user-info span.name"
CODE_REGEX = r"\b(\d{6})\b"

def _decode(val):
    if not val: return ""
    return "".join(t.decode(e or "utf-8", "ignore") if isinstance(t, bytes) else str(t) for t, e in decode_header(val))

def _get_body(msg) -> str:
    if msg.is_multipart():
        plain, html = [], []
        for p in msg.walk():
            if "attachment" in str(p.get("Content-Disposition", "")): continue
            ct = p.get_content_type()
            try:
                pay = p.get_payload(decode=True)
                if not pay: continue
                txt = pay.decode(p.get_content_charset() or "utf-8", "ignore")
                (plain if ct == "text/plain" else html if ct == "text/html" else []).append(txt)
            except Exception: pass
        if plain: return "\n".join(plain)
        if html: return "\n".join(html)
    try:
        pay = msg.get_payload(decode=True)
        if pay: return pay.decode(msg.get_content_charset() or "utf-8", "ignore")
    except Exception: pass
    return str(msg.get_payload() or "")

def fetch_verification_code(min_timestamp: float, email_addr: str, email_pass: str, imap_host: str = "imap.gmail.com") -> str:
    deadline = time.time() + 90
    since_date = time.strftime("%d-%b-%Y", time.gmtime(min_timestamp - 86400))
    last_err = None

    while time.time() < deadline:
        try:
            M = imaplib.IMAP4_SSL(imap_host, 993)
            try:
                M.login(email_addr, email_pass)
                M.select("INBOX", readonly=True)
                _, data = M.search(None, "SINCE", since_date, "FROM", '"no-reply@dgist.ac.kr"')
                if data and data[0]:
                    candidates = []
                    for mid in data[0].split():
                        _, hdr_data = M.fetch(mid, "(BODY.PEEK[HEADER])")
                        if not hdr_data or not hdr_data[0]: continue
                        hdr = email.message_from_bytes(hdr_data[0][1])
                        if "인증" not in _decode(hdr.get("Subject")): continue
                        try: ts = parsedate_to_datetime(hdr.get("Date")).timestamp()
                        except Exception: ts = 0
                        if ts >= min_timestamp - 120: candidates.append((ts, mid))

                    if candidates:
                        candidates.sort(key=lambda x: x[0], reverse=True)
                        _, body_data = M.fetch(candidates[0][1], "(BODY.PEEK[])")
                        if body_data and body_data[0]:
                            text = re.sub(r"<[^>]+>", " ", _get_body(email.message_from_bytes(body_data[0][1])))
                            m = (re.search(r"(?:인증번호|인증\s*код|code|verification)[\s:=*#\[\]]*([0-9]{6})", text, re.I)
                                 or re.search(CODE_REGEX, text))
                            if m: return m.group(1)
            finally:
                try: M.logout()
                except Exception: pass
        except Exception as e:
            last_err = e
        time.sleep(3)
    hint = f" Последняя ошибка IMAP: {type(last_err).__name__}: {last_err}" if last_err else ""
    raise TimeoutError(f"Не дождался письма с кодом подтверждения.{hint}")

def wait_for_sso_to_finish(page, timeout_ms: int = 120000) -> bool:
    deadline = time.time() + (timeout_ms / 1000)
    while time.time() < deadline:
        url = page.url
        if "my.dgist.ac.kr" in url and "login" not in url.lower(): return True
        try: page.wait_for_timeout(1000)
        except Exception: break
    return "my.dgist.ac.kr" in page.url and "login" not in page.url.lower()

def open_ecm(page) -> bool:
    for _ in range(3):
        try: page.goto(ECM_URL, wait_until="domcontentloaded", timeout=60000)
        except Exception: pass
        page.wait_for_timeout(4000)
        if "stuecm.dgist.ac.kr" in page.url and "isign" not in page.url: return True
        if "isign.dgist.ac.kr" in page.url or "savetoken" in page.url.lower():
            wait_for_sso_to_finish(page, timeout_ms=60000)
            page.wait_for_timeout(3000)
            if "stuecm.dgist.ac.kr" in page.url and "isign" not in page.url: return True
    return False

def extract_cookie_string(context, out_file: str | None = None) -> str:
    # Куки самого stuecm идут первыми: при совпадающих именах (JSESSIONID и т.п.) сервер берёт первое значение
    cookies = sorted(context.cookies(), key=lambda c: 0 if "stuecm.dgist.ac.kr" in c.get("domain", "") else 1)
    seen = set()
    parts = []
    for c in cookies:
        if "dgist.ac.kr" in c.get("domain", ""):
            key = (c["domain"], c["name"])
            if key not in seen and c.get("name") and c.get("value"):
                seen.add(key)
                parts.append(f"{c['name']}={c['value']}")
    cookie_str = "; ".join(parts)
    if out_file:
        try:
            os.makedirs(os.path.dirname(out_file) or ".", exist_ok=True)
            with open(out_file, "w", encoding="utf-8") as f:
                f.write(cookie_str)
        except Exception:
            pass
    return cookie_str

def login_and_get_cookie(
    dgist_user,
    dgist_pass,
    email_addr,
    email_pass,
    profile_dir=None,
    cookie_file=None,
    imap_host="imap.gmail.com",
    telegram_user_id: int | None = None,
):
    saved_sess = load_dgist_session(telegram_user_id) if telegram_user_id else {"storage_state": None}
    storage_state = saved_sess.get("storage_state")

    with sync_playwright() as p:
        # Облегчённый запуск браузера в памяти (без создания тяжёлой папки профиля на диске)
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                "--disable-extensions",
                "--no-zygote",
            ],
        )
        ctx_kwargs = {}
        if isinstance(storage_state, dict) and storage_state.get("cookies"):
            ctx_kwargs["storage_state"] = storage_state
        ctx = browser.new_context(**ctx_kwargs)
        try:
            page = ctx.new_page()
            # Блокируем тяжёлые картинки/шрифты/медиа, чтобы портал грузился быстро и не зависал на Render
            page.route(
                "**/*",
                lambda route: route.abort()
                if route.request.resource_type in ("image", "media", "font")
                else route.continue_(),
            )
            loaded = False
            for attempt in range(2):
                try:
                    page.goto(PORTAL_LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
                    loaded = True
                    break
                except Exception as goto_err:
                    print(f"[LOGIN] Попытка {attempt+1} загрузки портала: {goto_err}")
                    try:
                        if page.locator(f"{USER_MARKER}, {USERNAME_SEL}").count() > 0:
                            loaded = True
                            break
                    except Exception:
                        pass
            if not loaded:
                page.goto(PORTAL_LOGIN_URL, wait_until="commit", timeout=45000)

            # Ждём завершения цепочки редиректов SSO (до 25 секунд)
            alive = False
            start_wait = time.time()
            while time.time() - start_wait < 25:
                curr_url = page.url.lower()
                try:
                    # Если пользователь уже авторизован и открылся профиль/портал
                    if "my.dgist.ac.kr" in curr_url and "login" not in curr_url and page.locator(USER_MARKER).count() > 0:
                        alive = True
                        break
                    # Если перенаправило на страницу логина (auth.dgist.ac.kr или форма с loginID)
                    if page.locator(USERNAME_SEL).count() > 0:
                        alive = False
                        break
                except Exception:
                    # Контекст страницы мог пересоздаться во время навигации/редиректа
                    pass
                page.wait_for_timeout(500)

            if not alive:
                # Если форма логина так и не появилась за 25 секунд, проверяем ещё раз маркер
                if page.locator(USERNAME_SEL).count() == 0:
                    try:
                        if page.locator(USER_MARKER).count() > 0:
                            alive = True
                    except Exception:
                        pass
                if not alive and page.locator(USERNAME_SEL).count() == 0:
                    raise RuntimeError(f"Страница входа не загрузилась вовремя. Текущий URL: {page.url}")

                page.fill(USERNAME_SEL, dgist_user)
                page.fill(PASS_SEL, dgist_pass)
                click_ts = time.time()
                page.click(LOGIN_BTN)
                page.wait_for_selector(ALERT_BTN, timeout=15000)
                page.click(ALERT_BTN)
                page.wait_for_selector(CODE_SEL, timeout=15000)
                code = fetch_verification_code(click_ts, email_addr, email_pass, imap_host)
                page.fill(CODE_SEL, code)
                page.click(CODE_SUBMIT)
                if not wait_for_sso_to_finish(page, 120000):
                    raise RuntimeError(f"SSO не завершился: {page.url}")

            if not open_ecm(page):
                raise RuntimeError(f"Не удалось открыть ECM: {page.url}")

            cookie_str = extract_cookie_string(ctx, cookie_file)
            new_storage_state = ctx.storage_state()
            if telegram_user_id:
                save_dgist_session(telegram_user_id, session_cookie=cookie_str, storage_state=new_storage_state)
            return cookie_str
        finally:
            try:
                ctx.close()
            except Exception:
                pass
            try:
                browser.close()
            except Exception:
                pass

def login_for_telegram_user(
    telegram_user_id: int = None,
    dgist_username: str = None,
    dgist_password: str = None,
    email_address: str = None,
    email_app_password: str = None,
    imap_host: str = "imap.gmail.com",
    **kwargs
):
    uid = telegram_user_id or kwargs.get("uid")
    u = dgist_username or kwargs.get("dgist_user")
    pw = dgist_password or kwargs.get("dgist_pass")
    em = email_address or kwargs.get("email_addr")
    ep = email_app_password or kwargs.get("email_pass")
    return login_and_get_cookie(u, pw, em, ep, imap_host=imap_host, telegram_user_id=uid)

if __name__ == "__main__":
    u, p = os.getenv("DGIST_USERNAME"), os.getenv("DGIST_PASSWORD")
    em, ep = os.getenv("EMAIL_ADDRESS"), os.getenv("EMAIL_APP_PASSWORD")
    if u and p:
        login_and_get_cookie(u, p, em, ep, "browser_profile", "session_cookie.txt", os.getenv("EMAIL_IMAP_HOST", "imap.gmail.com"))