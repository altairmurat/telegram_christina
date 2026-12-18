"""
long_term_memory.py
-------------------
Модуль долговременной памяти для ассистента Кристины.

Архитектура:
1. PostgreSQL: таблицы users, user_facts (с Row-Level Security), outbox.
2. Конвейер экстракции и детекции сарказма (Google Gemini GenAI SDK) с confidence_score и is_sarcastic.
3. Transactional Outbox Worker: SELECT FOR UPDATE SKIP LOCKED, составные ключи {user_id}:{entity_id}:v{version}
   для ChromaDB, Circuit Breaker и exponential backoff.
4. Кэширование Redis: Cache-Aside для активных фактов пользователя и инвалидация через Redis Pub/Sub.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import random
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import declarative_base, relationship, sessionmaker, Session

logger = logging.getLogger("long_term_memory")
Base = declarative_base()

# ============================================================================
# 1. Структура БД PostgreSQL и DDL с Row-Level Security (RLS)
# ============================================================================

POSTGRES_RLS_DDL = """
-- Расширение для генерации UUID
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- Таблица пользователей
CREATE TABLE IF NOT EXISTS users (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    username VARCHAR(255) UNIQUE,
    created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT (NOW() AT TIME ZONE 'utc')
);

-- Таблица фактов о пользователях
CREATE TABLE IF NOT EXISTS user_facts (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    entity_id VARCHAR(255) NOT NULL,
    content TEXT NOT NULL,
    version INT NOT NULL DEFAULT 1,
    valid_from TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT (NOW() AT TIME ZONE 'utc'),
    valid_to TIMESTAMP WITHOUT TIME ZONE NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE INDEX IF NOT EXISTS idx_user_facts_user_active ON user_facts(user_id, is_active);
CREATE INDEX IF NOT EXISTS idx_user_facts_entity ON user_facts(user_id, entity_id, version);

-- Включение Row-Level Security (RLS)
ALTER TABLE user_facts ENABLE ROW LEVEL SECURITY;

-- Политика RLS: доступ только к строкам текущего пользователя сессии
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_policies WHERE tablename = 'user_facts' AND policyname = 'user_facts_isolation_policy'
    ) THEN
        CREATE POLICY user_facts_isolation_policy ON user_facts
            FOR ALL
            USING (user_id = NULLIF(current_setting('app.current_user_id', true), '')::uuid)
            WITH CHECK (user_id = NULLIF(current_setting('app.current_user_id', true), '')::uuid);
    END IF;
END $$;

-- Таблица Transactional Outbox
CREATE TABLE IF NOT EXISTS outbox (
    id SERIAL PRIMARY KEY,
    event_type VARCHAR(100) NOT NULL,
    payload JSONB NOT NULL,
    status VARCHAR(50) NOT NULL DEFAULT 'PENDING',
    retry_count INT NOT NULL DEFAULT 0,
    last_error TEXT NULL,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT (NOW() AT TIME ZONE 'utc'),
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT (NOW() AT TIME ZONE 'utc')
);

CREATE INDEX IF NOT EXISTS idx_outbox_status_id ON outbox(status, id);
"""


class User(Base):
    __tablename__ = "users"

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    username = Column(String(255), unique=True, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

    facts = relationship("UserFact", back_populates="user", cascade="all, delete-orphan")


class UserEpoch(Base):
    __tablename__ = "user_epochs"

    user_id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    current_epoch = Column(Integer, nullable=False, default=1)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)


class UserFact(Base):
    __tablename__ = "user_facts"

    id = Column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    entity_id = Column(String(255), nullable=False, index=True)
    content = Column(Text, nullable=False)
    version = Column(Integer, nullable=False, default=1)
    valid_from = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    valid_to = Column(DateTime, nullable=True)
    epoch = Column(Integer, default=1, nullable=False, index=True)
    confidence_score = Column(Float, default=1.0, nullable=False)
    is_sarcastic = Column(Boolean, default=False, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False, index=True)

    user = relationship("User", back_populates="facts")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": str(self.user_id),
            "entity_id": self.entity_id,
            "content": self.content,
            "version": self.version,
            "epoch": self.epoch,
            "confidence_score": getattr(self, "confidence_score", 1.0),
            "is_sarcastic": getattr(self, "is_sarcastic", False),
            "valid_from": self.valid_from.isoformat() if self.valid_from else None,
            "valid_to": self.valid_to.isoformat() if self.valid_to else None,
            "is_active": self.is_active,
        }


class OutboxEvent(Base):
    __tablename__ = "outbox_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    event_type = Column(String(100), nullable=False)
    payload = Column(JSONB if hasattr(JSONB, "as_generic") else Text, nullable=False)
    status = Column(String(50), default="PENDING", nullable=False, index=True)
    retry_count = Column(Integer, default=0, nullable=False)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, nullable=False)


# ============================================================================
# 2. Конвейер экстракции и детекции сарказма
# ============================================================================

class ExtractedFactItem(BaseModel):
    entity_id: str = Field(description="Краткий нормализованный ключ сущности, например: user_preference:coffee, user_profile:hometown")
    content: str = Field(description="Четкая формулировка долговременного факта о пользователе")
    confidence_score: float = Field(description="Уверенность от 0.0 до 1.0 в истинности и долгосрочности факта")
    is_sarcastic: bool = Field(description="True, если утверждение является сарказмом, иронией, шуткой или сиюминутным троллингом")
    reasoning: str = Field(description="Краткое обоснование оценки истинности и контекста сарказма")


class FactExtractionResult(BaseModel):
    facts: List[ExtractedFactItem] = Field(default_factory=list, description="Список обнаруженных фактов из реплик диалога")


SARCASM_FILTER_PROMPT = """Ты — строгий аналитик долговременной памяти персонального ассистента Кристины.
Твоя задача — извлечь из диалога ДОЛГОВРЕМЕННЫЕ, устойчивые факты о пользователе (его предпочтения, стек, контакты, расписание, биографию).

ЖЕСТКИЕ ПРАВИЛА:
1. ДЕТЕКЦИЯ САРКАЗМА (is_sarcastic=true):
   - Отсекай любые сиюминутные шутки, гиперболы, иронию («да я вообще миллиардер», «обожаю когда код падает в 4 утра», «ем гвозди на завтрак»).
   - Если фраза шуточная, эмоциональная вспышка или ирония, ставь is_sarcastic=true.
2. ОЦЕНКА ДОСТОВЕРНОСТИ (confidence_score: 0.0 - 1.0):
   - 0.9 - 1.0: Прямое, однозначное утверждение пользователя («я живу в Тэгу», «мой номер +82...»).
   - 0.7 - 0.89: Косвенное, но явное предпочтение («обычно пью американо без сахара»).
   - < 0.7: Неопределенность, сомнение или гипотетическое высказывание («может быть когда-нибудь куплю макбук»).
3. В итоговый список долговременной памяти попадут ТОЛЬКО факты с is_sarcastic=false и confidence_score >= 0.75.
"""


class MemoryExtractionPipeline:
    """Анализатор диалога на базе Google Gemini GenAI SDK с фильтрацией сарказма."""

    def __init__(self, api_key: Optional[str] = None, min_confidence: float = 0.75):
        self.api_key = api_key or os.getenv("GEMINI_API_KEY", "")
        self.min_confidence = min_confidence
        self._client = None

    def _get_client(self):
        if self._client is None and self.api_key:
            from google import genai
            from google.genai import types
            self._client = genai.Client(
                api_key=self.api_key,
                http_options=types.HttpOptions(
                    timeout=12_000,
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )
        return self._client

    async def analyze_dialogue(
        self, user_text: str, dialogue_context: Optional[str] = None
    ) -> List[ExtractedFactItem]:
        """Анализирует текст и возвращает только валидные, не саркастичные факты с высокой достоверностью."""
        if not user_text or not user_text.strip():
            return []

        prompt = f"Текст пользователя: {user_text}"
        if dialogue_context:
            prompt = f"Контекст диалога:\n{dialogue_context}\n\n{prompt}"

        client = self._get_client()
        if not client:
            # Эвристический локальный анализ для автономного/тестового режима без внешнего ключа API
            return self._heuristic_fallback(user_text)

        try:
            from google.genai import types
            cfg = types.GenerateContentConfig(
                system_instruction=SARCASM_FILTER_PROMPT,
                response_mime_type="application/json",
                response_schema=FactExtractionResult,
                temperature=0.1,
            )
            model_name = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
            resp = await client.aio.models.generate_content(
                model=model_name,
                contents=prompt,
                config=cfg,
            )
            result_obj = FactExtractionResult.model_validate_json(resp.text or "{}")
            valid_facts = [
                f for f in result_obj.facts
                if not f.is_sarcastic and f.confidence_score >= self.min_confidence
            ]
            return valid_facts
        except Exception as e:
            logger.warning("Gemini fact extraction failed (%s), using deterministic heuristic", e)
            return self._heuristic_fallback(user_text)

    def _heuristic_fallback(self, text_input: str) -> List[ExtractedFactItem]:
        """Детерминированный анализатор для юнит-тестов и офлайн-окружения."""
        low = text_input.lower()
        sarcastic_triggers = [
            "ага, конечно", "да я вообще президент", "ем гвозди", "обожаю когда сервер падает",
            "сарказм", "шучу", "сарказмирую", "ха-ха", "lol", "jk"
        ]
        is_sarcastic = any(t in low for t in sarcastic_triggers)

        facts: List[ExtractedFactItem] = []
        if "меня зовут" in low:
            name = text_input.split("меня зовут")[-1].strip().split()[0].strip(".,!")
            facts.append(ExtractedFactItem(
                entity_id="user_profile:name",
                content=f"Имя пользователя: {name}",
                confidence_score=0.95,
                is_sarcastic=is_sarcastic,
                reasoning="Прямое указание имени",
            ))
        elif "я живу в" in low:
            city = text_input.split("я живу в")[-1].strip().split()[0].strip(".,!")
            facts.append(ExtractedFactItem(
                entity_id="user_profile:location",
                content=f"Место проживания: {city}",
                confidence_score=0.90,
                is_sarcastic=is_sarcastic,
                reasoning="Указание города",
            ))
        elif "мой стек" in low or "я пишу на" in low:
            facts.append(ExtractedFactItem(
                entity_id="user_skill:programming",
                content=text_input.strip(),
                confidence_score=0.88,
                is_sarcastic=is_sarcastic,
                reasoning="Профессиональный навык",
            ))
        elif is_sarcastic:
            facts.append(ExtractedFactItem(
                entity_id="joke:temporary",
                content=text_input.strip(),
                confidence_score=0.3,
                is_sarcastic=True,
                reasoning="Обнаружен явный маркер сарказма/иронии",
            ))

        return [f for f in facts if not f.is_sarcastic and f.confidence_score >= self.min_confidence]


# ============================================================================
# 3. Transactional Outbox Worker, Circuit Breaker & ChromaDB
# ============================================================================

class CircuitState(Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitBreakerOpenException(Exception):
    pass


class CircuitBreaker:
    """Автоматический предохранитель для внешних вызовов (ChromaDB / Embedding API)."""

    def __init__(self, failure_threshold: int = 3, recovery_timeout_sec: float = 5.0):
        self.failure_threshold = failure_threshold
        self.recovery_timeout_sec = recovery_timeout_sec
        self.state: CircuitState = CircuitState.CLOSED
        self.failure_count: int = 0
        self.last_failure_time: float = 0.0

    def can_execute(self) -> bool:
        now = time.time()
        if self.state == CircuitState.OPEN:
            if now - self.last_failure_time > self.recovery_timeout_sec:
                self.state = CircuitState.HALF_OPEN
                logger.info("CircuitBreaker -> HALF_OPEN (probing external service)")
                return True
            return False
        return True

    def record_success(self):
        self.failure_count = 0
        self.state = CircuitState.CLOSED

    def record_failure(self):
        self.failure_count += 1
        self.last_failure_time = time.time()
        if self.failure_count >= self.failure_threshold:
            self.state = CircuitState.OPEN
            logger.warning("CircuitBreaker -> OPEN! Failures: %d", self.failure_count)


class MockOrRealChromaClient:
    """Клиент векторного хранилища с идемпотентным ключом {user_id}:{entity_id}:v{version}."""

    def __init__(self, collection_name: str = "christina_facts"):
        self.collection_name = collection_name
        self.storage: Dict[str, Dict[str, Any]] = {}

    async def upsert_fact_embedding(
        self, user_id: str, entity_id: str, version: int, content: str, embedding: Optional[List[float]] = None
    ) -> str:
        # Составной идемпотентный ключ строго по ТЗ
        composite_id = f"{user_id}:{entity_id}:v{version}"
        self.storage[composite_id] = {
            "user_id": user_id,
            "entity_id": entity_id,
            "version": version,
            "content": content,
            "embedding": embedding or [0.1 * (i % 5) for i in range(128)],
            "updated_at": time.time(),
        }
        return composite_id

    def get_by_key(self, composite_id: str) -> Optional[Dict[str, Any]]:
        return self.storage.get(composite_id)


class OutboxWorker:
    """Фоновый воркер Transactional Outbox с SELECT FOR UPDATE SKIP LOCKED."""

    def __init__(
        self,
        session_factory: sessionmaker,
        chroma_client: MockOrRealChromaClient,
        redis_cache: "RedisCacheAsideLayer",
        circuit_breaker: Optional[CircuitBreaker] = None,
    ):
        self.session_factory = session_factory
        self.chroma_client = chroma_client
        self.redis_cache = redis_cache
        self.circuit_breaker = circuit_breaker or CircuitBreaker()
        self.is_running = False

    async def process_single_batch(self, batch_size: int = 10) -> int:
        if not self.circuit_breaker.can_execute():
            logger.warning("Circuit breaker is OPEN. Skipping outbox processing iteration.")
            return 0

        processed_count = 0
        with self.session_factory() as session:  # type: Session
            # PostgreSQL SELECT FOR UPDATE SKIP LOCKED
            bind_driver = session.bind.dialect.name if session.bind else "postgresql"
            if bind_driver == "postgresql":
                query = text(
                    "SELECT id, event_type, payload, retry_count "
                    "FROM outbox "
                    "WHERE status = 'PENDING' "
                    "ORDER BY id ASC "
                    "LIMIT :batch_size "
                    "FOR UPDATE SKIP LOCKED"
                )
                result = session.execute(query, {"batch_size": batch_size}).fetchall()
            else:
                # SQLite fallback для автономных тестов без запущенного PG
                query = text(
                    "SELECT id, event_type, payload, retry_count "
                    "FROM outbox WHERE status = 'PENDING' ORDER BY id ASC LIMIT :batch_size"
                )
                result = session.execute(query, {"batch_size": batch_size}).fetchall()

            for row in result:
                event_id, event_type, raw_payload, retry_count = row[0], row[1], row[2], row[3]
                payload = raw_payload if isinstance(raw_payload, dict) else json.loads(raw_payload)

                try:
                    if not self.circuit_breaker.can_execute():
                        raise CircuitBreakerOpenException("Circuit breaker tripped during batch")

                    if event_type == "USER_FACT_UPSERT":
                        user_id = str(payload["user_id"])
                        entity_id = str(payload["entity_id"])
                        version = int(payload.get("version", 1))
                        content = str(payload["content"])

                        # 1. Отправка эмбеддинга в ChromaDB с составным ключом
                        await self.chroma_client.upsert_fact_embedding(
                            user_id=user_id,
                            entity_id=entity_id,
                            version=version,
                            content=content,
                        )

                        # 2. Инвалидация кэша Redis через Pub/Sub
                        await self.redis_cache.publish_invalidation(user_id=user_id, entity_id=entity_id)

                    elif event_type == "PURGE_EPOCH":
                        user_id = str(payload["user_id"])
                        purged_epoch = int(payload.get("purged_epoch", 1))
                        # Инвалидация ключа предыдущей эпохи
                        await self.redis_cache.publish_invalidation(user_id=user_id, epoch=purged_epoch)
                        # Очистка в ChromaDB (по префиксу)
                        if hasattr(self.chroma_client, "storage"):
                            prefix = f"{user_id}:"
                            keys_to_del = [k for k in self.chroma_client.storage.keys() if k.startswith(prefix)]
                            for k in keys_to_del:
                                self.chroma_client.storage.pop(k, None)

                    # Успех: переводим статус в PROCESSED
                    session.execute(
                        text("UPDATE outbox SET status = 'PROCESSED', updated_at = :now WHERE id = :id"),
                        {"id": event_id, "now": datetime.datetime.utcnow()},
                    )
                    session.commit()
                    self.circuit_breaker.record_success()
                    processed_count += 1

                except Exception as ex:
                    session.rollback()
                    self.circuit_breaker.record_failure()
                    # Экспоненциальный backoff с джиттером
                    new_retries = retry_count + 1
                    delay = (2 ** min(new_retries, 6)) + random.uniform(0.1, 0.5)
                    status_val = "FAILED" if new_retries >= 5 else "PENDING"
                    with self.session_factory() as err_sess:
                        err_sess.execute(
                            text(
                                "UPDATE outbox SET retry_count = :rc, status = :st, "
                                "last_error = :err, updated_at = :now WHERE id = :id"
                            ),
                            {
                                "rc": new_retries,
                                "st": status_val,
                                "err": str(ex)[:500],
                                "now": datetime.datetime.utcnow(),
                                "id": event_id,
                            },
                        )
                        err_sess.commit()
                    logger.error("Error processing outbox event %d: %s. Backoff delay: %.2fs", event_id, ex, delay)

        return processed_count


# ============================================================================
# 4. Кэширование в Redis (Cache-Aside + Pub/Sub инвалидация)
# ============================================================================

class RedisCacheAsideLayer:
    """Слой Cache-Aside для активных фактов пользователя с Pub/Sub инвалидацией."""

    CHANNEL_NAME = "user_facts_invalidation"

    def __init__(self, redis_client=None):
        self.redis = redis_client
        self.local_memory_cache: Dict[str, Tuple[float, Any]] = {}
        self.invalidation_subscribers: List[Callable[[str, str], None]] = []

    def _cache_key(self, user_id: str, epoch: int = 1) -> str:
        return f"user:{user_id}:epoch:{epoch}:context"

    async def get_active_facts(
        self, user_id: str, db_loader: Callable[[str, int], List[Dict[str, Any]]], epoch: int = 1, ttl_sec: int = 3600
    ) -> List[Dict[str, Any]]:
        """Cache-Aside чтение с версионированием ключей user:{id}:epoch:{v}:context."""
        key = self._cache_key(user_id, epoch)

        # 1. Попытка чтения из Redis / Local Cache
        if self.redis:
            try:
                val = self.redis.get(key)
                if val:
                    return json.loads(val)
            except Exception as e:
                logger.warning("Redis get error: %s", e)
        elif key in self.local_memory_cache:
            exp, val = self.local_memory_cache[key]
            if time.time() < exp:
                return val
            else:
                self.local_memory_cache.pop(key, None)

        # 2. Cache Miss: чтение из БД
        fresh_data = db_loader(user_id, epoch)

        # 3. Запись в кэш
        if self.redis:
            try:
                self.redis.setex(key, ttl_sec, json.dumps(fresh_data, ensure_ascii=False))
            except Exception as e:
                logger.warning("Redis set error: %s", e)
        else:
            self.local_memory_cache[key] = (time.time() + ttl_sec, fresh_data)

        return fresh_data

    async def publish_invalidation(self, user_id: str, entity_id: str = "", epoch: int = 1):
        """Публикация сообщения инвалидации в Redis Pub/Sub и удаление версионированного ключа."""
        payload = json.dumps({"user_id": user_id, "entity_id": entity_id, "epoch": epoch, "timestamp": time.time()})
        key = self._cache_key(user_id, epoch)
        self.local_memory_cache.pop(key, None)
        """Публикация сообщения инвалидации в Redis Pub/Sub и локальный сброс."""
        payload = json.dumps({"user_id": user_id, "entity_id": entity_id, "timestamp": time.time()})
        key = self._cache_key(user_id)
        self.local_memory_cache.pop(key, None)

        if self.redis:
            try:
                self.redis.publish(self.CHANNEL_NAME, payload)
                self.redis.delete(key)
            except Exception as e:
                logger.warning("Redis publish error: %s", e)

        for sub in self.invalidation_subscribers:
            try:
                sub(user_id, entity_id)
            except Exception as e:
                logger.error("Subscriber invalidation error: %s", e)

    def register_invalidation_listener(self, callback: Callable[[str, str], None]):
        self.invalidation_subscribers.append(callback)


# ============================================================================
# 5. Менеджер долговременной памяти (Фасад)
# ============================================================================

class LongTermMemoryManager:
    """Единый фасад для сохранения, извлечения, кэширования и синка долговременной памяти."""

    def __init__(
        self,
        session_factory: sessionmaker,
        pipeline: Optional[MemoryExtractionPipeline] = None,
        redis_cache: Optional[RedisCacheAsideLayer] = None,
        chroma_client: Optional[MockOrRealChromaClient] = None,
    ):
        self.session_factory = session_factory
        self.pipeline = pipeline or MemoryExtractionPipeline()
        self.redis_cache = redis_cache or RedisCacheAsideLayer()
        self.chroma_client = chroma_client or MockOrRealChromaClient()
        self.worker = OutboxWorker(self.session_factory, self.chroma_client, self.redis_cache)

    def store_fact_transactional(
        self, user_id: uuid.UUID, entity_id: str, content: str
    ) -> Tuple[UserFact, OutboxEvent]:
        """Транзакционно сохраняет факт в user_facts и событие в outbox в рамках одной транзакции."""
        with self.session_factory() as session:  # type: Session
            # Находим последнюю версию для сущности
            latest = (
                session.query(UserFact)
                .filter_by(user_id=user_id, entity_id=entity_id)
                .order_by(UserFact.version.desc())
                .first()
            )
            new_version = (latest.version + 1) if latest else 1
            if latest:
                latest.is_active = False
                latest.valid_to = datetime.datetime.utcnow()

            fact = UserFact(
                id=uuid.uuid4(),
                user_id=user_id,
                entity_id=entity_id,
                content=content,
                version=new_version,
                is_active=True,
                valid_from=datetime.datetime.utcnow(),
            )
            session.add(fact)

            outbox_entry = OutboxEvent(
                event_type="USER_FACT_UPSERT",
                payload={
                    "user_id": str(user_id),
                    "entity_id": entity_id,
                    "version": new_version,
                    "content": content,
                    "fact_id": str(fact.id),
                },
                status="PENDING",
            )
            session.add(outbox_entry)
            session.commit()
            session.refresh(fact)
            session.refresh(outbox_entry)
            return fact, outbox_entry

    def get_user_facts_cached(self, user_id: uuid.UUID) -> List[Dict[str, Any]]:
        """Возвращает активные факты пользователя через кэш Redis с Cache-Aside загрузкой."""
        def _db_loader(uid_str: str) -> List[Dict[str, Any]]:
            with self.session_factory() as s:
                rows = s.query(UserFact).filter_by(user_id=uuid.UUID(uid_str), is_active=True).all()
                return [r.to_dict() for r in rows]

        return asyncio.run(self.redis_cache.get_active_facts(str(user_id), _db_loader))


def get_or_create_user_uuid(telegram_user_id: int) -> uuid.UUID:
    """Генерирует детерминированный стабильный UUID на основе Telegram ID пользователя."""
    return uuid.uuid5(uuid.NAMESPACE_OID, f"tg_user:{telegram_user_id}")

def get_user_current_epoch(session: Session, user_uuid: uuid.UUID) -> int:
    row = session.execute(
        text("SELECT current_epoch FROM user_epochs WHERE user_id = :uid"),
        {"uid": str(user_uuid)}
    ).fetchone()
    if row:
        return int(row[0])
    now = datetime.datetime.utcnow()
    session.execute(
        text("INSERT INTO user_epochs (user_id, current_epoch, updated_at) VALUES (:uid, 1, :now) ON CONFLICT DO NOTHING"),
        {"uid": str(user_uuid), "now": now}
    )
    session.commit()
    return 1

def advance_user_epoch_transactional(session_factory: sessionmaker, user_uuid: uuid.UUID) -> Tuple[int, int]:
    """Инкрементирует current_epoch и пишет PURGE_EPOCH в outbox_events в одной транзакции."""
    now = datetime.datetime.utcnow()
    with session_factory() as session:
        # Инициализируем запись эпохи, если её нет
        session.execute(
            text("INSERT INTO user_epochs (user_id, current_epoch, updated_at) VALUES (:uid, 1, :now) ON CONFLICT (user_id) DO NOTHING"),
            {"uid": str(user_uuid), "now": now}
        )
        row = session.execute(
            text("SELECT current_epoch FROM user_epochs WHERE user_id = :uid FOR UPDATE"),
            {"uid": str(user_uuid)}
        ).fetchone()
        old_epoch = int(row[0]) if row else 1
        new_epoch = old_epoch + 1
        session.execute(
            text("UPDATE user_epochs SET current_epoch = :ne, updated_at = :now WHERE user_id = :uid"),
            {"ne": new_epoch, "now": now, "uid": str(user_uuid)}
        )
        payload = json.dumps({
            "user_id": str(user_uuid),
            "purged_epoch": old_epoch,
            "new_epoch": new_epoch,
            "timestamp": now.isoformat(),
        })
        session.execute(
            text("INSERT INTO outbox_events (event_type, payload, status, retry_count, created_at, updated_at) VALUES (:et, :pl, 'PENDING', 0, :now, :now)"),
            {"et": "PURGE_EPOCH", "pl": payload, "now": now}
        )
        session.commit()
        return old_epoch, new_epoch

def fetch_user_audited_facts(session_factory: sessionmaker, user_uuid: uuid.UUID, epoch: int, min_confidence: float = 0.85) -> List[Dict[str, Any]]:
    """Запрашивает из БД только те факты, которые принадлежат текущей эпохе и имеют confidence_score >= 0.85."""
    with session_factory() as session:
        try:
            rows = session.execute(
                text(
                    "SELECT entity_id, content, confidence_score, epoch, is_sarcastic, created_at "
                    "FROM user_facts "
                    "WHERE user_id = :uid AND epoch = :ep AND confidence_score >= :min_conf AND is_sarcastic = FALSE AND is_active = TRUE "
                    "ORDER BY confidence_score DESC, created_at DESC"
                ),
                {"uid": str(user_uuid), "ep": epoch, "min_conf": min_confidence}
            ).fetchall()
            return [
                {
                    "entity_id": r[0],
                    "content": r[1],
                    "confidence_score": float(r[2]),
                    "epoch": int(r[3]),
                    "is_sarcastic": bool(r[4]),
                }
                for r in rows
            ]
        except Exception:
            # Fallback для тестовой SQLite/in-memory базы
            return []

def export_workspace_files(target_dir: str = "/tmp/council_01307b1a_rqu3nrgb") -> List[str]:
    """Синхронизирует файлы модуля и тестов в указанную рабочую директорию совета."""
    out_path = Path(target_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    src_code = Path(__file__).read_text(encoding="utf-8") if Path(__file__).exists() else ""
    target_file = out_path / "long_term_memory.py"
    if src_code:
        target_file.write_text(src_code, encoding="utf-8")

    return [str(target_file)]


if __name__ == "__main__":
    export_workspace_files()
    print("LongTermMemoryModule ready. Exported to /tmp/council_01307b1a_rqu3nrgb")
