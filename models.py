from sqlalchemy import Column, Integer, String, Text, BigInteger, DateTime, Boolean, Float
import datetime
from database import Base

class GoogleAccount(Base):
    __tablename__ = "google_accounts"
    id = Column(Integer, primary_key=True)
    telegram_user_id = Column(BigInteger, unique=True, index=True)
    email = Column(String, nullable=True)          # для показа "подключено как X@gmail.com"
    token_json = Column(Text)                      # весь Credentials.to_json() одной строкой
    
class Communication(Base):
    __tablename__ = "communication"
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String)
    usermessage = Column(String)
    
class DgistAccount(Base):
    __tablename__ = "dgist_accounts"

    id = Column(Integer, primary_key=True)
    telegram_user_id = Column(BigInteger, unique=True, index=True)

    dgist_username = Column(String)              # логин от портала — не секрет, не шифруем
    dgist_password_enc = Column(Text)             # ЗАШИФРОВАНО через crypto_utils.encrypt()

    email_address = Column(String)                # почта, куда приходит код — не секрет
    email_app_password_enc = Column(Text)          # ЗАШИФРОВАНО
    email_imap_host = Column(String, default="imap.gmail.com")

class GroupTopic(Base):
    __tablename__ = "group_topics"

    id = Column(Integer, primary_key=True, autoincrement=True)
    chat_id = Column(BigInteger, index=True)
    topic_id = Column(Integer, index=True)
    topic_title = Column(String)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow)

class GroupMessage(Base):
    __tablename__ = "group_messages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    message_id = Column(BigInteger, index=True)
    chat_id = Column(BigInteger, index=True)
    topic_id = Column(Integer, index=True, nullable=True)
    topic_title = Column(String, nullable=True)
    sender_id = Column(BigInteger, nullable=True)
    sender_name = Column(String, nullable=True)
    text = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, index=True)

class CalendarReminder(Base):
    __tablename__ = "calendar_reminders"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, index=True)
    event_id = Column(String, nullable=True)
    title = Column(String)
    event_time_str = Column(String, nullable=True)
    remind_at = Column(DateTime, index=True)
    is_important = Column(Boolean, default=False)
    is_sent = Column(Boolean, default=False, index=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

class VideoAdmin(Base):
    __tablename__ = "video_admins"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String, unique=True, index=True, nullable=True)  # в нижнем регистре без @
    telegram_user_id = Column(BigInteger, unique=True, index=True, nullable=True)
    added_at = Column(DateTime, default=datetime.datetime.utcnow)

class VideoGenerationLog(Base):
    __tablename__ = "video_generation_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, index=True)
    username = Column(String, index=True, nullable=True)
    prompt = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, index=True)

class DgistSessionState(Base):
    __tablename__ = "dgist_session_states"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, unique=True, index=True)
    session_cookie = Column(Text, nullable=True)       # кука для HTTP-запросов stuecm.dgist.ac.kr
    storage_state_json = Column(Text, nullable=True)   # полное состояние сессии Playwright (SSO куки в БД вместо тяжелой папки профиля)
    seen_ids_json = Column(Text, nullable=True)        # JSON со списком уже просмотренных объявлений
    group_target_json = Column(Text, nullable=True)    # JSON активного топика группы для авто-уведомлений
    updated_at = Column(DateTime, default=datetime.datetime.utcnow)

class ShakRelay(Base):
    __tablename__ = "shak_relays"

    id = Column(Integer, primary_key=True, autoincrement=True)
    sender_id = Column(BigInteger, index=True)
    recipient_chat_id = Column(BigInteger, index=True)
    message_id = Column(BigInteger, index=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

class EverytimeState(Base):
    __tablename__ = "everytime_states"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, unique=True, index=True)
    session_cookie = Column(Text, nullable=True)       # кука etsid (или полная строка Cookie от everytime.kr)
    keywords_json = Column(Text, nullable=True)        # JSON-список ключевых слов пользователя
    seen_ids_json = Column(Text, nullable=True)        # JSON с просмотренными ID постов и кэшем последних переводов
    updated_at = Column(DateTime, default=datetime.datetime.utcnow)

class UserSetting(Base):
    __tablename__ = "user_settings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, unique=True, index=True)
    timezone = Column(String, default="Asia/Seoul", nullable=True)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow)


class UserProfile(Base):
    __tablename__ = "user_profiles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, unique=True, index=True)
    profile_json = Column(Text, nullable=True)  # JSON с личными данными для автозаполнения форм (имя, 학번, телефон, email, факультет и т.д.)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow)


class EventRegistration(Base):
    __tablename__ = "event_registrations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(String, unique=True, index=True)
    telegram_user_id = Column(BigInteger, index=True)
    chat_id = Column(BigInteger, nullable=True)
    post_id = Column(String, index=True, nullable=True)
    post_url = Column(Text, nullable=True)
    form_url = Column(Text)
    prefilled_url = Column(Text, nullable=True)
    event_title = Column(String, nullable=True)
    event_description = Column(Text, nullable=True)
    event_datetime = Column(String, nullable=True)
    event_venue = Column(String, nullable=True)
    form_schema_json = Column(Text, nullable=True)
    filled_answers_json = Column(Text, nullable=True)
    missing_fields_json = Column(Text, nullable=True)
    status = Column(String, default="queued", index=True)  # queued | waiting_info | awaiting_approval | submitted | cancelled | failed
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow)


class EncryptedVault(Base):
    """Zero-Knowledge зашифрованный сейф выгрузок Instagram (InstaSwipe Vault) без привязки к открытому Telegram ID."""
    __tablename__ = "encrypted_vaults"

    blind_uid = Column(String, primary_key=True)  # HMAC-SHA256 необратимый слепой идентификатор
    encrypted_dataset = Column(Text, nullable=False)  # zlib + AES-256-GCM блоб профилей Instagram
    encrypted_actions = Column(Text, nullable=False)  # zlib + AES-256-GCM блоб решений (свайпы, теги, корзина)
    encrypted_meta = Column(Text, nullable=False, default="")  # AES-256-GCM метаданные
    has_pin = Column(Boolean, nullable=False, default=False)
    schema_version = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, index=True)


class DgistCafeteriaCache(Base):
    __tablename__ = "dgist_cafeteria_cache"

    id = Column(Integer, primary_key=True, autoincrement=True)
    post_id = Column(String, unique=True, index=True)
    post_url = Column(Text, nullable=True)
    title = Column(String)
    week_json = Column(Text)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow)


class ExpenseRecord(Base):
    __tablename__ = "expense_records"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, index=True)
    amount = Column(Float)
    currency = Column(String, default="KRW")
    amount_krw = Column(Float)
    category = Column(String, default="other")
    description = Column(String)
    source = Column(String, default="text")
    spent_at = Column(DateTime, default=datetime.datetime.utcnow, index=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)


class DocumentTracker(Base):
    __tablename__ = "document_trackers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, index=True)
    doc_type = Column(String)
    title = Column(String)
    expiry_date = Column(String, index=True)
    checklist_json = Column(Text)
    notes = Column(Text, nullable=True)
    reminded_days_json = Column(Text, default="[]")
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow)


class ResearchPaper(Base):
    __tablename__ = "research_papers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, index=True)
    arxiv_id = Column(String, nullable=True, index=True)
    title = Column(String)
    authors = Column(Text, nullable=True)
    year = Column(String, nullable=True)
    url = Column(Text, nullable=True)
    summary_json = Column(Text)
    bibtex = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)


class UserFeaturePref(Base):
    __tablename__ = "user_feature_prefs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, unique=True, index=True)
    briefing_enabled = Column(Boolean, default=False)
    briefing_hour = Column(Integer, default=8)
    briefing_minute = Column(Integer, default=30)
    last_briefing_date = Column(String, nullable=True)
    arxiv_keywords_json = Column(Text, nullable=True)
    last_arxiv_digest_date = Column(String, nullable=True)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow)


class CouncilConfig(Base):
    """Настройки пайплайна Antigravity <-> Claude Code для владельца."""
    __tablename__ = "council_configs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, unique=True, index=True)
    threshold = Column(Float, default=0.85)
    max_turns = Column(Integer, default=8)
    starting_model_idx = Column(Integer, default=0)  # 0 = antigravity, 1 = claude
    exec_mode = Column(String, default="auto")       # auto | local | cloud
    custom_workspace = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow)


class CouncilSession(Base):
    """Сессия взаимной проверки и реализации задачи между Antigravity (MODEL=0) и Claude (MODEL=1)."""
    __tablename__ = "council_sessions"

    id = Column(String, primary_key=True)
    short_id = Column(String, index=True)
    telegram_user_id = Column(BigInteger, index=True)
    telegram_chat_id = Column(BigInteger, index=True, nullable=True)
    goal_prompt = Column(Text, nullable=False)
    status = Column(String, default="queued", index=True)  # queued | debating | synthesizing | implementing | completed | cancelled | failed
    exec_target = Column(String, default="auto")           # auto | local | cloud
    exec_owner = Column(String, nullable=True)             # local:<host> | cloud:render
    session_start = Column(Integer, default=0)
    current_model_idx = Column(Integer, default=0)
    satisfaction_antigravity = Column(Float, nullable=True)
    satisfaction_claude = Column(Float, nullable=True)
    avg_satisfaction = Column(Float, nullable=True)
    threshold = Column(Float, default=0.85)
    max_turns = Column(Integer, default=8)
    steering_notes_json = Column(Text, default="[]")
    force_implement = Column(Boolean, default=False)
    cancel_requested = Column(Boolean, default=False)
    final_task_json = Column(Text, nullable=True)
    implementation_json = Column(Text, nullable=True)
    artifact_zip_b64 = Column(Text, nullable=True)
    target_workspace = Column(Text, nullable=True)
    last_telegram_msg_id = Column(BigInteger, nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, index=True)


class CouncilTurn(Base):
    """Отдельный раунд дебатов / синтеза <final task> / финальной реализации."""
    __tablename__ = "council_turns"

    id = Column(String, primary_key=True)
    session_id = Column(String, index=True, nullable=False)
    turn_number = Column(Integer, nullable=False)
    agent_name = Column(String, nullable=False)      # antigravity | claude
    backend_label = Column(String, nullable=True)    # claude-cli | agy-sdk | gemini-cloud | anthropic-api | openai-cloud
    phase = Column(String, nullable=False)           # initial_proposal | peer_review | final_task | implementation
    specialist_role = Column(String, nullable=True)
    tldr_summary = Column(Text, nullable=True)
    what_do_i_think = Column(Text, nullable=False)
    controversies_json = Column(Text, default="[]")
    task_to_peer = Column(Text, nullable=True)
    criteria_scores_json = Column(Text, default="[]")
    normalized_satisfaction = Column(Float, nullable=True)
    telegram_message_id = Column(BigInteger, nullable=True)
    duration_seconds = Column(Float, nullable=True)
    raw_output_json = Column(Text, default="{}")
    created_at = Column(DateTime, default=datetime.datetime.utcnow)


class CouncilMemory(Base):
    """Долговременная память предпочтений и стека пользователя из сессий Antigravity <-> Claude."""
    __tablename__ = "council_memories"

    id = Column(String, primary_key=True)
    telegram_user_id = Column(BigInteger, index=True)
    category = Column(String, default="preference")
    memory_fact = Column(Text, nullable=False)
    source_session_id = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, index=True)


class UserEpoch(Base):
    """Версионирование эпох контекста пользователя для мгновенного сброса памяти без race condition."""
    __tablename__ = "user_epochs"

    user_id = Column(String, primary_key=True)  # UUID пользователя в строковом представлении
    current_epoch = Column(Integer, nullable=False, default=1)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)


class OutboxEventRecord(Base):
    """Таблица Transactional Outbox для синхронизации с ChromaDB и внешними сервисами."""
    __tablename__ = "outbox_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    event_type = Column(String(100), nullable=False)  # PURGE_EPOCH, USER_FACT_UPSERT
    payload = Column(Text, nullable=False)  # JSON-строка
    status = Column(String(50), default="PENDING", nullable=False, index=True)  # PENDING, PROCESSED, FAILED
    retry_count = Column(Integer, default=0, nullable=False)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


class CouncilWorkerHeartbeat(Base):
    """Heartbeat локального ПК-воркера с Claude Code Pro CLI и Google Antigravity SDK."""
    __tablename__ = "council_worker_heartbeats"

    worker_id = Column(String, primary_key=True)
    hostname = Column(String, nullable=True)
    claude_ready = Column(Boolean, default=False)
    claude_path = Column(Text, nullable=True)
    agy_ready = Column(Boolean, default=False)
    agy_backend = Column(String, nullable=True)
    default_workspace = Column(Text, nullable=True)
    last_heartbeat = Column(DateTime, default=datetime.datetime.utcnow, index=True)




class LmsAccount(Base):
    """Подключение DGIST LMS (Blackboard). Логин, пароль и куки сессии хранятся только в зашифрованном виде (Fernet)."""
    __tablename__ = "lms_accounts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, unique=True, index=True)
    username_enc = Column(Text, nullable=False)
    password_enc = Column(Text, nullable=False)
    session_enc = Column(Text, nullable=True)          # зашифрованный JSON с куками lms.dgist.ac.kr
    lms_user_id = Column(String, nullable=True)        # внутренний id Blackboard вида _12345_1 (не секрет)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow)


class LmsCoursePolicy(Base):
    """Система оценивания курса, извлечённая из силлабуса/первой лекции (JSON зашифрован)."""
    __tablename__ = "lms_course_policies"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, index=True)
    course_id = Column(String, index=True)             # id курса Blackboard, например _23068_1
    policy_enc = Column(Text, nullable=True)           # зашифрованный JSON: компоненты, веса, кёрв, шкала, статистика класса
    updated_at = Column(DateTime, default=datetime.datetime.utcnow)


class FamilyDocUser(Base):
    """Список пользователей (мама / семья / VIP), которым доступна Студия документов (PDF/Word/кроссворды)."""
    __tablename__ = "family_doc_users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String, unique=True, index=True, nullable=True)  # нижний регистр без @
    telegram_user_id = Column(BigInteger, unique=True, index=True, nullable=True)
    label = Column(String, nullable=True)
    preferred_lang = Column(String, default="kk", nullable=True)
    added_at = Column(DateTime, default=datetime.datetime.utcnow)


class FamilyDocument(Base):
    """Сохранённый документ Студии (с исходным HTML/JSON и снапшотом для итеративных правок и отмены)."""
    __tablename__ = "family_documents"

    id = Column(Integer, primary_key=True, autoincrement=True)
    doc_id = Column(String, unique=True, index=True, nullable=False)
    telegram_user_id = Column(BigInteger, index=True, nullable=False)
    chat_id = Column(BigInteger, nullable=True)
    version = Column(Integer, default=1)
    title = Column(String, nullable=True)
    filename_base = Column(String, nullable=True)
    language = Column(String, default="kk")       # kk | ru | en
    doc_kind = Column(String, default="general")  # crossword | worksheet | lesson_plan | test | general
    current_format = Column(String, default="pdf")  # pdf | docx
    page_count = Column(Integer, default=1)
    source_html = Column(Text, nullable=True)
    structured_json = Column(Text, nullable=True)
    prev_snapshot_json = Column(Text, nullable=True)
    edit_history_json = Column(Text, default="[]")
    last_message_id = Column(BigInteger, index=True, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, index=True)


class LmsSharedPolicy(Base):
    """Общая для всех студентов курса система оценивания (из силлабуса или вписанная вручную)."""
    __tablename__ = "lms_shared_policies"

    id = Column(Integer, primary_key=True, autoincrement=True)
    course_id = Column(String, unique=True, index=True)  # id курса Blackboard (одинаковый у всех студентов секции)
    course_name = Column(String, nullable=True)
    policy_enc = Column(Text, nullable=True)             # зашифрованный JSON системы оценивания + статистика класса
    source = Column(String, default="syllabus")          # syllabus | manual
    contributed_by = Column(BigInteger, nullable=True)   # кто последним вписал вручную
    updated_at = Column(DateTime, default=datetime.datetime.utcnow)


class LmsManualScore(Base):
    """Баллы, которые студент вписал сам (ещё не выставлены в LMS). Личные, JSON зашифрован."""
    __tablename__ = "lms_manual_scores"

    id = Column(Integer, primary_key=True, autoincrement=True)
    telegram_user_id = Column(BigInteger, index=True)
    course_id = Column(String, index=True)
    data_enc = Column(Text, nullable=True)  # {"Final": {"score": 78, "possible": 100, "custom": false}}
    updated_at = Column(DateTime, default=datetime.datetime.utcnow)
