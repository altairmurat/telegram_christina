# Christina — Telegram AI Assistant

Личный AI-ассистент в Telegram на базе **Google Gemini API** с интеграцией Google Календаря и Gmail, мониторингом портала DGIST и Everytime, автоподачей на лекции и **InstaSwipe Vault**.

## 🚀 Основные возможности

1. **Google Gemini AI (по умолчанию `gemini-3.5-flash-lite`, меняется через `GEMINI_MODEL`):**
   * **Краткие и точные ответы:** анти-слоп форматирование HTML без лишнего разбиения на пачки сообщений.
   * **Голосовые сообщения и TTS:** распознавание `audio/ogg` и озвучка только по явному запросу (`/testvoice`, «ответь голосовым»).
   * **Мультимодальность:** анализ до 10 фото/изображений и PDF-документов (`/clear` сбрасывает контекст), генерация PDF (`XeLaTeX`) и коротких видео (`fal.ai`).
   * **Память групповых топиков:** индексация сообщений группы с проверкой членства и ответом только при обращении к боту.

2. **Google Календарь, Напоминания и Gmail:**
   * Добавление событий и просмотр планов (`/calendar`) с учётом часового пояса (`/tz`), настраиваемые Telegram-напоминания.
   * Поиск адресов в истории Gmail, генерация черновиков и редактирование в Telegram Mini App.

3. **DGIST Portal, Everytime и Автоподача (`/dinner`, `/register`):**
   * Мониторинг объявлений портала DGIST (2FA OTP через IMAP, `/checkportal`) и ленты **Everytime DGIST** (`/everytime`, `/etmute`, `/etkeywords`) с переводом слово в слово.
   * Поиск лекций с бесплатным ужином (`/dinner`) и автозаполнение Google Forms по сохранённому профилю (`/myprofile`).

4. **Учёба, Кампус DGIST и Base Lab (`/food`, `/bus`, `/deadlines`, `/paper`):**
   * Живое меню столовой с портала DGIST (`/food`) и ближайшие шаттлы кампуса/Технополиса/Тэгу (`/bus`) с напоминаниями.
   * Извлечение учебных дедлайнов из PDF-силлабусов и Gmail (`/deadlines`) прямо в Google Календарь.
   * Карточки научных статей arXiv/PDF, BibTeX-генерация, личная библиотека и еженедельный дайджест (`/paper`).

5. **Личная продуктивность в Корее (`/briefing`, `/spent`, `/visa`, `/digest`):**
   * Утренний брифинг (`/briefing`): планы дня, важные непрочитанные письма, сроки документов и меню столовой.
   * Быстрый учёт расходов в KRW/KZT/USD (фразы вида «покушал 5500вон» и скан чеков, `/spent`, экспорт CSV).
   * Трекер корейских документов ARC / D-2 / общаги / паспорта (`/visa`) с каскадными напоминаниями и чек-листами.
   * Дайджест групповых обсуждений и топиков (`/digest`).

6. **InstaSwipe Vault (Instagram):**
   * Загрузка ZIP/JSON выгрузки Instagram и Mini App для свайпов невзаимных подписок (`/insta`, `/igexport`).
   * Облачная авто-отписка / удаление подписчиков (`/connectig`) с единым live-сообщением прогресса.
   * Zero-Knowledge шифрование (`AES-256-GCM`) с опциональным PIN и анонимным Blind-ID.

## 🛠 Технологический стек

* **Python 3.10+**
* **Telethon** (Telegram Client API)
* **FastAPI + Uvicorn** (OAuth PKCE & WebApp backend)
* **google-genai** (Google Gemini API)
* **Playwright** (Headless browser automation)
* **SQLAlchemy** (SQLite локально / PostgreSQL в продакшене)
* **Cryptography** (Fernet encryption)

## 📦 Установка и запуск

1. Клонируйте репозиторий:
   ```bash
   git clone https://github.com/altairmurat/telegram_christina.git
   cd telegram_christina
   ```

2. Установите зависимости:
   ```bash
   pip install -r requirements.txt
   playwright install chromium
   ```

3. Настройте конфигурацию:
   Скопируйте `.env.example` в `.env` и укажите ваши ключи:
   ```bash
   cp .env.example .env
   ```
   `SECRETS_ENCRYPTION_KEY` обязателен (Fernet-ключ):
   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
   Для Telegram Mini App (редактор черновиков, InstaSwipe) `WEBAPP_URL` должен быть публичным `https://` адресом.

4. Запустите приложение:
   ```bash
   uvicorn main:app --host 0.0.0.0 --port 8000
   ```
   или через Docker:
   ```bash
   docker build -t telegram_christina .
   docker run -p 8000:8000 --env-file .env telegram_christina
   ```
