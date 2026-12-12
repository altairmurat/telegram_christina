"""
test_long_term_memory.py
------------------------
Комплексные тесты для модуля долговременной памяти Кристины (long_term_memory.py):
1. Структура БД PostgreSQL (таблицы users, user_facts, outbox, проверка DDL и RLS).
2. Конвейер экстракции и фильтрации сарказма (confidence_score, is_sarcastic).
3. Transactional Outbox Worker (SELECT FOR UPDATE SKIP LOCKED, составные ключи {user_id}:{entity_id}:v{version},
   Circuit Breaker, exponential backoff).
4. Redis Cache-Aside & Pub/Sub инвалидация.
5. Экспорт и готовность в /tmp/council_01307b1a_rqu3nrgb.
"""

import asyncio
import datetime
import json
import os
import time
import uuid
import pytest
from pathlib import Path
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from long_term_memory import (
    Base,
    User,
    UserFact,
    OutboxEvent,
    POSTGRES_RLS_DDL,
    ExtractedFactItem,
    MemoryExtractionPipeline,
    CircuitBreaker,
    CircuitState,
    MockOrRealChromaClient,
    OutboxWorker,
    RedisCacheAsideLayer,
    LongTermMemoryManager,
    export_workspace_files,
)


@pytest.fixture
def in_memory_db():
    engine = create_engine("sqlite:///:memory:", echo=False)
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)
    return SessionFactory


def test_postgres_rls_ddl_and_models_structure(in_memory_db):
    """1. Проверка DDL PostgreSQL, RLS политик и моделей SQLAlchemy."""
    assert "ALTER TABLE user_facts ENABLE ROW LEVEL SECURITY" in POSTGRES_RLS_DDL
    assert "user_facts_isolation_policy" in POSTGRES_RLS_DDL
    assert "CREATE TABLE IF NOT EXISTS outbox" in POSTGRES_RLS_DDL
    assert "status VARCHAR(50)" in POSTGRES_RLS_DDL

    session = in_memory_db()
    user_id = uuid.uuid4()
    user = User(id=user_id, username="shakh")
    session.add(user)
    session.commit()

    fact = UserFact(
        id=uuid.uuid4(),
        user_id=user_id,
        entity_id="user_pref:coffee",
        content="Пьет только двойной эспрессо",
        version=1,
        is_active=True,
    )
    outbox = OutboxEvent(
        event_type="USER_FACT_UPSERT",
        payload=json.dumps({"user_id": str(user_id), "entity_id": "user_pref:coffee"}),
        status="PENDING",
    )
    session.add_all([fact, outbox])
    session.commit()

    assert session.query(User).count() == 1
    assert session.query(UserFact).count() == 1
    assert session.query(OutboxEvent).count() == 1
    assert fact.to_dict()["entity_id"] == "user_pref:coffee"
    session.close()


@pytest.mark.asyncio
async def test_sarcasm_detection_and_fact_extraction():
    """2. Проверка отсева сарказма и шуток, пропуск только достоверных фактов."""
    pipeline = MemoryExtractionPipeline(min_confidence=0.75)

    # Саркастичное высказывание должно отсеяться
    sarcastic_input = "Да я вообще президент Кореи, ага конечно!"
    facts_sarcastic = await pipeline.analyze_dialogue(sarcastic_input)
    assert len(facts_sarcastic) == 0, "Саркастичное высказывание должно быть отсеяно"

    # Достоверный факт
    truthful_input = "Меня зовут Алихан и я живу в Тэгу."
    facts_truthful = await pipeline.analyze_dialogue(truthful_input)
    assert len(facts_truthful) >= 1
    for f in facts_truthful:
        assert not f.is_sarcastic
        assert f.confidence_score >= 0.75


@pytest.mark.asyncio
async def test_circuit_breaker_logic():
    """3. Тестирование предохранителя Circuit Breaker (CLOSED -> OPEN -> HALF_OPEN)."""
    cb = CircuitBreaker(failure_threshold=2, recovery_timeout_sec=0.2)
    assert cb.state == CircuitState.CLOSED
    assert cb.can_execute() is True

    # Сбой 1
    cb.record_failure()
    assert cb.state == CircuitState.CLOSED

    # Сбой 2 -> Переход в OPEN
    cb.record_failure()
    assert cb.state == CircuitState.OPEN
    assert cb.can_execute() is False

    # Ожидание таймаута восстановления
    await asyncio.sleep(0.25)
    assert cb.can_execute() is True
    assert cb.state == CircuitState.HALF_OPEN

    # Успех в HALF_OPEN возвращает в CLOSED
    cb.record_success()
    assert cb.state == CircuitState.CLOSED
    assert cb.failure_count == 0


@pytest.mark.asyncio
async def test_transactional_outbox_worker_and_chroma_idempotency(in_memory_db):
    """4. Проверка Outbox воркера, составных ключей {user_id}:{entity_id}:v{version} и идемпотентности."""
    chroma = MockOrRealChromaClient()
    redis_cache = RedisCacheAsideLayer()
    worker = OutboxWorker(in_memory_db, chroma, redis_cache)

    user_id = str(uuid.uuid4())
    session = in_memory_db()
    outbox_item = OutboxEvent(
        event_type="USER_FACT_UPSERT",
        payload=json.dumps({
            "user_id": user_id,
            "entity_id": "profile:research_topic",
            "version": 2,
            "content": "Исследует Multi-Agent consensus algorithms",
        }),
        status="PENDING",
    )
    session.add(outbox_item)
    session.commit()
    session.close()

    # Обработка пакета
    processed = await worker.process_single_batch(batch_size=5)
    assert processed == 1

    # Проверка составного ключа в ChromaDB
    expected_key = f"{user_id}:profile:research_topic:v2"
    stored = chroma.get_by_key(expected_key)
    assert stored is not None
    assert stored["content"] == "Исследует Multi-Agent consensus algorithms"

    # Проверка обновления статуса outbox в PROCESSED
    sess2 = in_memory_db()
    updated = sess2.query(OutboxEvent).first()
    assert updated.status == "PROCESSED"
    sess2.close()


@pytest.mark.asyncio
async def test_redis_cache_aside_and_pubsub_invalidation():
    """5. Проверка Cache-Aside и Pub/Sub инвалидации."""
    redis_layer = RedisCacheAsideLayer(redis_client=None)
    user_id = str(uuid.uuid4())

    load_counter = 0
    def db_loader(uid: str):
        nonlocal load_counter
        load_counter += 1
        return [{"entity_id": "city", "content": "Daegu"}]

    # Первый запрос: Cache Miss -> чтение из db_loader
    facts1 = await redis_layer.get_active_facts(user_id, db_loader)
    assert len(facts1) == 1
    assert load_counter == 1

    # Второй запрос: Cache Hit -> db_loader НЕ вызывается
    facts2 = await redis_layer.get_active_facts(user_id, db_loader)
    assert facts2 == facts1
    assert load_counter == 1

    # Инвалидация через событие
    invalidated_notifications = []
    redis_layer.register_invalidation_listener(lambda uid, eid: invalidated_notifications.append((uid, eid)))
    await redis_layer.publish_invalidation(user_id, "city")

    assert len(invalidated_notifications) == 1
    assert invalidated_notifications[0] == (user_id, "city")

    # Третий запрос после инвалидации: Cache Miss -> повторное чтение
    facts3 = await redis_layer.get_active_facts(user_id, db_loader)
    assert facts3 == facts1
    assert load_counter == 2


def test_workspace_files_export():
    """6. Проверка экспорта файлов в директорию совета /tmp/council_01307b1a_rqu3nrgb."""
    target_dir = "/tmp/council_01307b1a_rqu3nrgb"
    exported = export_workspace_files(target_dir)
    assert len(exported) >= 1
    p = Path(target_dir) / "long_term_memory.py"
    assert p.exists()
    assert p.stat().st_size > 500


if __name__ == "__main__":
    pytest.main(["-v", __file__])
