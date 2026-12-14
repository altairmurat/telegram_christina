"""
Локальная проверка интеграции DGIST LMS (вход → курсы → оценки → силлабус → прогноз).

Запуск из корня проекта:
    python scripts/lms_selftest.py

Логин и пароль вводятся в терминале (пароль скрыт). Данные пишутся только во временную
SQLite-базу в папке TEMP, зашифрованную одноразовым ключом, и удаляются после проверки.
Нужен GEMINI_API_KEY в .env.
"""
import getpass
import os
import sys
import tempfile

from cryptography.fernet import Fernet
from dotenv import load_dotenv

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
load_dotenv(os.path.join(ROOT, ".env"))

tmp_dir = tempfile.mkdtemp(prefix="lms_selftest_")
db_path = os.path.join(tmp_dir, "lms_test.db")
os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"
os.environ["SECRETS_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import dgist_lms as lms  # noqa: E402
import lms_bot_handlers as h  # noqa: E402

UID = 1


def strip_html(s: str) -> str:
    import re
    return re.sub(r"<[^>]+>", "", s)


def main():
    username = input("DGIST LMS логин: ").strip()
    password = getpass.getpass("Пароль (не отображается): ")
    print("\n[1/5] Вход в LMS…")
    info = lms.connect_lms(UID, username, password)
    print(f"  OK: lms_user_id={info['lms_user_id']}, курсов: {info['courses']}")

    print("\n[2/5] Сводка оценок текущего семестра")
    txt, _ = h.build_grades_overview(UID)
    print(strip_html(txt))

    courses = lms.list_courses(UID)
    term = lms.default_term(courses)
    term_courses = [c for c in courses if c["term"] == term]
    course = next((c for c in term_courses if "physics" in c["short"].lower()), term_courses[0])

    print(f"\n[3/5] Ищу силлабус: {course['short']}")
    items = lms._list_course_contents(UID, course["id"])
    cands = lms._pick_syllabus_candidates(items)
    print("  кандидаты:", [c.get("title") for c in cands])
    policy = lms.extract_course_policy(UID, course, refresh=True)
    print("  найдено:", policy.get("found"), "| кёрв:", policy.get("curve"), "| уверенность:", policy.get("confidence"))
    for comp in policy.get("components") or []:
        print(f"   - {comp['name']}: {comp['weight_percent']}% ← {comp.get('gradebook_columns')}")

    print("\n[4/5] Карточка курса")
    txt, _ = h.build_course_detail(UID, course["id"])
    print(strip_html(txt))

    print("\n[5/5] Прогноз по курсу")
    fc = lms.build_forecast(UID, [course])
    txt, _ = h.format_forecast(fc, course["short"])
    print(strip_html(txt))
    print("\n✅ Самопроверка завершена.")


if __name__ == "__main__":
    try:
        main()
    finally:
        try:
            lms.engine.dispose()
            os.remove(db_path)
            os.rmdir(tmp_dir)
        except Exception:
            pass
