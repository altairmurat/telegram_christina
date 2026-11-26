# Christina — Telegram AI Assistant

Личный AI-ассистент в Telegram на базе **Google Gemini API**, с интеграцией Gmail и автоматическим мониторингом портала DGIST.

## 🚀 Основные возможности

1. **Google Gemini AI (по умолчанию `gemini-3.5-flash-lite`, меняется через `GEMINI_MODEL`):**
   * **Голосовые сообщения:** прямое распознавание аудио `audio/ogg` без промежуточной конвертации.
   * **Мультимодальное зрение (до 10 фото):** одновременный анализ альбомов и серий фотографий вместе с подписью или последующим промптом.
   * **Генерация PDF через LaTeX:** автоматическое создание научных и учебных PDF-документов с формулами (`XeLaTeX`) по текстовому или голосовому запросу.
   * **Умный чат:** изолированный контекст диалога (последние 5 пар сообщений) для каждого пользователя.

2. **Работа с Gmail:**
   * Автоматическое распознавание намерений написать письмо (Structured Outputs с Pydantic).
   * Поиск адресов получателей по истории переписки.
   * Генерация черновика и редактирование прямо через Telegram (Inline-режим или Telegram Mini App).
   * Мгновенная отправка или отмена в один клик.

3. **Мониторинг портала DGIST:**
   * Фоновый мониторинг объявлений каждые 33 часа.
   * Автоматический вход через Playwright Chromium с обработкой 2FA OTP через IMAP.
   * Нейросетевая суммаризация новых важных объявлений на русском языке.
   * Ручная проверка по команде `/checkportal`.
   * Безопасное хранение учётных данных с шифрованием Fernet (`AES-128-CBC`).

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
