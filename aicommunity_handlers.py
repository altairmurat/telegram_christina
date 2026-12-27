"""
aicommunity_handlers.py
-----------------------
Telegram-команды, компактные карточки раундов, inline-кнопки управления,
маршруты Mini App (`/aicommunity`, `/api/aicommunity/*`) и HMAC-защищённый мост
для локального ПК-воркера (`local_council_worker.py` с реальным Claude Code Pro CLI
и Google Antigravity SDK).
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import html
import io
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from telethon import Button, events
from telethon.tl import types as tl_types

import ig_crypto_db
from agy_self_improve import execute_self_improvement_sync
from aicommunity_engine import (
    MODELS,
    AntigravityHybridAdapter,
    ClaudeHybridAdapter,
    add_steering_note_sync,
    claim_queued_session_for_worker_sync,
    create_council_session_sync,
    execute_pipeline_loop,
    get_active_council_sessions_sync,
    get_council_artifact_zip_bytes_sync,
    get_council_memories_sync,
    get_council_session_sync,
    get_council_turns_sync,
    get_online_worker_info_sync,
    get_or_create_council_config_sync,
    list_recent_council_sessions_sync,
    record_council_turn_sync,
    record_worker_heartbeat_sync,
    resolve_claude_cli_path,
    save_council_memories_sync,
    update_council_config_sync,
    update_council_session_sync,
    verify_worker_payload,
)
from aicommunity_webapp_ui import COUNCIL_MINIAPP_HTML
from env import OWNER_ID
from instaswipe_handlers import get_public_base_url

logger = logging.getLogger(__name__)

aicommunity_router = APIRouter()
_client_ref = None
_user_states_ref: dict = {}
_running_tasks: dict[str, asyncio.Task] = {}
_watchdog_task: asyncio.Task | None = None

DEFAULT_LOCAL_WORKSPACE_ROOT = r"C:\Users\user\Desktop\project_aicommunity\workspace_output"


def _is_owner(uid: int | str | None) -> bool:
    if not uid or not OWNER_ID:
        return False
    try:
        return int(uid) == int(OWNER_ID)
    except Exception:
        return False


def _esc(val: Any) -> str:
    return html.escape(str(val or ""))


def _trim(text: str, limit: int = 360) -> str:
    s = " ".join((text or "").strip().split())
    if len(s) <= limit:
        return s
    return s[: limit - 1].rstrip() + "…"


# ============================================================================
# 1. URL Mini App и компактные inline-клавиатуры
# ============================================================================

def build_council_webapp_url(uid: int | str, sid: str = "") -> str:
    base = get_public_base_url()
    tok = ig_crypto_db.create_signed_session_token(uid)
    url = f"{base}/aicommunity?token={tok}"
    if sid:
        url += f"&sid={sid}"
    return url


def _webapp_button(label: str, url: str, allow_webview: bool) -> Any:
    webview_cls = getattr(tl_types, "KeyboardButtonWebView", None)
    if allow_webview and webview_cls and url.startswith("https://"):
        return webview_cls(label, url)
    return Button.url(label, url)


def make_session_buttons(
    uid: int,
    session_dict: dict[str, Any],
    chat_id: int | None = None,
    waiting_offline_pc: bool = False,
) -> list:
    sid = session_dict["id"]
    short_id = session_dict.get("short_id") or sid[:8]
    st = session_dict.get("status") or "debating"
    allow_wv = bool(chat_id is None or int(chat_id) > 0)
    app_url = build_council_webapp_url(uid, sid=sid)

    rows: list = []
    if app_url.startswith(("https://", "http://")):
        rows.append([_webapp_button("📱 Полный лог дебатов (Mini App)", app_url, allow_wv)])

    if st in ("queued", "debating", "synthesizing", "implementing"):
        ctrl_row = [Button.inline("🧭 Направить", data=f"aicouncil:steer:{short_id}".encode())]
        if st in ("queued", "debating"):
            ctrl_row.append(Button.inline("⚡ К финалке", data=f"aicouncil:force:{short_id}".encode()))
        ctrl_row.append(Button.inline("🛑 Стоп", data=f"aicouncil:stop:{short_id}".encode()))
        rows.append(ctrl_row)
        if waiting_offline_pc and st == "queued":
            rows.append([
                Button.inline("☁️ Запустить в облаке сейчас", data=f"aicouncil:runcloud:{short_id}".encode())
            ])
    elif st == "completed":
        rows.append([
            Button.inline("🚀 В код Кристины (GitHub)", data=f"aicouncil:selfapply:{short_id}".encode()),
            Button.inline("➕ Новая задача", data=b"aicouncil:new"),
        ])
    else:
        rows.append([Button.inline("➕ Новая задача", data=b"aicouncil:new")])
    return rows


def make_hub_buttons(uid: int, cfg: dict[str, Any], allow_webview: bool = True) -> list:
    app_url = build_council_webapp_url(uid)
    first_lbl = "🪐 Старт: AGY" if int(cfg.get("starting_model_idx") or 0) == 0 else "🧠 Старт: Claude"
    mode_map = {"auto": "⚡ Режим: Гибрид", "local": "💻 Режим: Только ПК", "cloud": "☁️ Режим: Облако"}
    mode_lbl = mode_map.get(cfg.get("exec_mode") or "auto", "⚡ Режим: Гибрид")
    thr_pct = round(float(cfg.get("threshold") or 0.85) * 100)

    rows: list = []
    if app_url.startswith(("https://", "http://")):
        rows.append([_webapp_button("📱 Открыть AI Council Mini App", app_url, allow_webview)])
    rows.append([
        Button.inline("➕ Дать задачу", data=b"aicouncil:new"),
        Button.inline("🔄 Обновить статус", data=b"aicouncil:hub"),
    ])
    rows.append([
        Button.inline(first_lbl, data=b"aicouncil:cfg:toggle_first"),
        Button.inline(mode_lbl, data=b"aicouncil:cfg:cycle_mode"),
    ])
    rows.append([
        Button.inline(f"🎯 Порог: {thr_pct}%", data=b"aicouncil:cfg:cycle_thr"),
        Button.inline("🧠 Память агентов", data=b"aicouncil:mem"),
    ])
    return rows


# ============================================================================
# 2. Компактное форматирование карточек раундов (без спама простынями в чате)
# ============================================================================

def format_compact_turn_card_html(
    turn: dict[str, Any],
    sess_state: dict[str, Any],
    threshold: float,
    target_workspace: str = "",
) -> str:
    agent = turn.get("agent_name") or "antigravity"
    badge = "🪐 <b>ANTIGRAVITY</b>" if agent == "antigravity" else "🧠 <b>CLAUDE CODE</b>"
    backend = _esc(turn.get("backend_label") or "")
    tnum = turn.get("turn_number") or 1
    phase = turn.get("phase") or "peer_review"
    dur = turn.get("duration_seconds")
    dur_part = f" · {dur}с" if dur else ""
    raw = turn.get("raw_output") or {}

    if phase == "initial_proposal":
        tldr = _esc(turn.get("tldr_summary") or _trim(turn.get("what_do_i_think") or "", 380))
        crits = raw.get("proposed_five_criteria") or []
        crit_lines = "\n".join(f"  {i}. {_esc(_trim(c, 75))}" for i, c in enumerate(crits[:5], 1))
        return (
            f"{badge} · <b>Раунд #{tnum} (Старт архитектуры)</b>\n"
            f"⚙️ <code>{backend}</code>{dur_part}\n\n"
            f"💡 <b>Идея:</b> {tldr}\n\n"
            f"📋 <b>5 критериев оценки:</b>\n{crit_lines}"
        )

    if phase == "peer_review":
        tldr = _esc(turn.get("tldr_summary") or _trim(turn.get("what_do_i_think") or "", 320))
        issues = turn.get("controversies") or []
        issues_block = ""
        if issues:
            bullets = "\n".join(f"  • {_esc(_trim(x, 125))}" for x in issues[:3])
            issues_block = f"⚡ <b>Замечания к оппоненту:</b>\n{bullets}\n\n"

        c_scores = turn.get("criteria_scores") or []
        score_lines = "\n".join(
            f"  {i}. {_esc(_trim(c.get('name', ''), 38))}: <code>{float(c.get('score_out_of_10', 0)):.1f}/10</code>"
            for i, c in enumerate(c_scores[:5], 1)
        )
        ns = turn.get("normalized_satisfaction")
        ns_str = f"{float(ns) * 100:.1f}%" if ns is not None else "—"
        sa = sess_state.get("satisfaction_antigravity")
        sc = sess_state.get("satisfaction_claude")
        avg = sess_state.get("avg_satisfaction")
        sa_s = f"{float(sa) * 100:.0f}%" if sa is not None else "—"
        sc_s = f"{float(sc) * 100:.0f}%" if sc is not None else "—"
        avg_s = f"{float(avg) * 100:.1f}%" if avg is not None else "жём 2-й скор"

        conv_footer = ""
        if sess_state.get("status") == "synthesizing":
            reason = _esc(sess_state.get("convergence_reason") or "Порог достигнут")
            conv_footer = f"\n\n✅ <b>Консенсус ({reason})!</b> Claude собирает финальное ТЗ → Antigravity реализует."

        return (
            f"{badge} · <b>Раунд #{tnum} (Разбор → {ns_str})</b>\n"
            f"⚙️ <code>{backend}</code>{dur_part}\n\n"
            f"{issues_block}"
            f"💡 <b>Апгрейд:</b> {tldr}\n\n"
            f"📏 <b>Критерии:</b>\n{score_lines}\n"
            f"⚖️ AGY: <code>{sa_s}</code> · Claude: <code>{sc_s}</code> · <b>Avg: <code>{avg_s}</code></b> "
            f"(цель &gt;<code>{threshold * 100:.0f}%</code>)"
            f"{conv_footer}"
        )

    if phase == "final_task":
        title = _esc(raw.get("final_task_title") or "Финальная спецификация")
        tldr = _esc(turn.get("tldr_summary") or _trim(raw.get("executive_blueprint") or "", 400))
        return (
            f"{badge} · <b>Финальное ТЗ (&lt;final task&gt;)</b>\n"
            f"⚙️ <code>{backend}</code>{dur_part}\n\n"
            f"📌 <b>{title}</b>\n"
            f"🗺️ {tldr}\n\n"
            f"⏭️ <i>Передано Antigravity на реализацию...</i>"
        )

    # phase == "implementation"
    tldr = _esc(turn.get("tldr_summary") or _trim(raw.get("summary") or turn.get("what_do_i_think") or "", 650))
    files = raw.get("files_created_or_modified") or []
    files_part = ""
    if files:
        shown = ", ".join(f"<code>{_esc(f)}</code>" for f in files[:10])
        more = f" (+{len(files) - 10})" if len(files) > 10 else ""
        files_part = f"\n\n🗂️ <b>Файлы ({len(files)}):</b> {shown}{more}"
    ws_part = f"\n📂 <b>Папка:</b> <code>{_esc(target_workspace)}</code>" if target_workspace and not target_workspace.startswith("/tmp") else ""
    howto = (raw.get("how_to_run_or_use") or "").strip()
    howto_part = f"\n\n🚀 <b>Запуск:</b>\n<code>{_esc(howto[:380])}</code>" if howto else ""
    return (
        f"✅ {badge} · <b>Реализация завершена!</b>\n"
        f"⚙️ <code>{backend}</code>{dur_part}{ws_part}\n\n"
        f"🛠️ {tldr}"
        f"{files_part}"
        f"{howto_part}"
    )


def build_hub_card_html(uid: int) -> tuple[str, list]:
    cfg = get_or_create_council_config_sync(uid)
    worker = get_online_worker_info_sync(max_age_sec=35)
    local_cli = resolve_claude_cli_path()
    cloud_claude = ClaudeHybridAdapter(allow_cli=False).health_check()
    active = get_active_council_sessions_sync(uid)
    recent = list_recent_council_sessions_sync(uid, limit=3)

    if local_cli:
        engine_line = f"🟢 <b>Локальный процесс:</b> реальный <code>Claude Code CLI</code> + <code>Antigravity</code>"
    elif worker and worker.get("online"):
        engine_line = (
            f"🟢 <b>ПК-воркер онлайн ({_esc(worker['hostname'])}):</b> "
            f"реальный <code>Claude Code Pro CLI</code> + <code>{_esc(worker['agy_backend'] or 'Antigravity')}</code>"
        )
    else:
        engine_line = (
            f"☁️ <b>ПК-воркер оффлайн → Облачный режим Render</b>\n"
            f"   <i>(AGY: Gemini · Reviewer: <code>{_esc(cloud_claude['selected_backend'])}</code>; "
            f"для реального Claude CLI запусти <code>start_council_worker.ps1</code> на ПК)</i>"
        )

    first_name = "Antigravity" if int(cfg["starting_model_idx"]) == 0 else "Claude"
    ws_disp = cfg["custom_workspace"] or "авто (папка сессии)"
    lines = [
        "🪐🧠 <b>Совет ИИ: Antigravity ↔ Claude Code</b>",
        "",
        engine_line,
        f"• <b>Режим:</b> <code>{_esc(cfg['exec_mode'])}</code> · <b>Первый ход:</b> <b>{first_name}</b>",
        f"• <b>Порог согласия:</b> <code>{cfg['threshold'] * 100:.0f}%</code> · <b>Лимит раундов:</b> <code>{cfg['max_turns']}</code>",
        f"• <b>Workspace (ПК):</b> <code>{_esc(ws_disp)}</code>",
    ]

    if active:
        s = active[0]
        avg = f"{s['avg_satisfaction'] * 100:.1f}%" if s.get("avg_satisfaction") is not None else "—"
        lines.extend([
            "",
            f"🔥 <b>Активная сессия #{_esc(s['short_id'])}</b> (<code>{_esc(s['status'])}</code> · Avg: <code>{avg}</code>):",
            f"<i>{_esc(_trim(s['goal_prompt'], 140))}</i>",
        ])
    elif recent:
        lines.append("\n<b>Последние задачи:</b>")
        for r in recent:
            avg = f"{r['avg_satisfaction'] * 100:.0f}%" if r.get("avg_satisfaction") is not None else "—"
            lines.append(f"• <code>#{_esc(r['short_id'])}</code> [{_esc(r['status'])}] ({avg}) — {_esc(_trim(r['goal_prompt'], 65))}")

    lines.append(
        "\n💡 <i>Просто напиши «дай задачу антигравити и клоду: ...» или используй /council &lt;задача&gt;</i>"
    )
    return "\n".join(lines), make_hub_buttons(uid, cfg, allow_webview=True)


# ============================================================================
# 3. Публикация карточек и ZIP-артефактов в Telegram
# ============================================================================

async def _publish_turn_to_telegram(
    session_dict: dict[str, Any],
    turn_dict: dict[str, Any],
    sess_upd: dict[str, Any],
    zip_b64: str | None = None,
) -> int | None:
    if _client_ref is None:
        return None
    chat_id = session_dict.get("telegram_chat_id") or session_dict.get("telegram_user_id")
    uid = int(session_dict["telegram_user_id"])
    if not chat_id:
        return None

    merged_sess = {**session_dict, **sess_upd}
    card_html = format_compact_turn_card_html(
        turn_dict,
        merged_sess,
        threshold=float(session_dict.get("threshold") or 0.85),
        target_workspace=session_dict.get("target_workspace") or "",
    )
    btns = make_session_buttons(uid, merged_sess, chat_id=int(chat_id))
    reply_to = session_dict.get("last_telegram_msg_id")

    sent_id: int | None = None
    try:
        sent = await _client_ref.send_message(
            int(chat_id),
            card_html,
            parse_mode="html",
            buttons=btns,
            reply_to=reply_to,
            link_preview=False,
        )
        sent_id = int(sent.id)
    except Exception as exc:
        logger.warning("Council card send warning (%s); retrying without reply_to.", exc)
        try:
            sent = await _client_ref.send_message(
                int(chat_id),
                card_html,
                parse_mode="html",
                buttons=btns,
                link_preview=False,
            )
            sent_id = int(sent.id)
        except Exception as exc2:
            logger.error("Council card send failed: %s", exc2)

    if zip_b64 and turn_dict.get("phase") == "implementation":
        try:
            raw_zip = base64.b64decode(zip_b64)
            zfile = io.BytesIO(raw_zip)
            short_id = session_dict.get("short_id") or session_dict["id"][:8]
            zfile.name = f"council_{short_id}_files.zip"
            await _client_ref.send_file(
                int(chat_id),
                zfile,
                caption=f"📦 Архив созданных файлов по задаче <code>#{_esc(short_id)}</code>",
                parse_mode="html",
                reply_to=sent_id or reply_to,
            )
        except Exception as zerr:
            logger.warning("Failed to send council ZIP artifact: %s", zerr)

    return sent_id


# ============================================================================
# 4. Запуск сессии (внутри процесса Кристины или постановка в очередь ПК-воркеру)
# ============================================================================

async def _run_inprocess_council_session(session_id: str, prefer_local: bool) -> None:
    sess = await asyncio.to_thread(get_council_session_sync, session_id)
    if not sess:
        return
    uid = int(sess["telegram_user_id"])
    chat_id = sess.get("telegram_chat_id") or uid

    ws_dir = sess.get("target_workspace") or ""
    temp_dir_obj = None
    if not prefer_local and (not ws_dir or ":" in ws_dir):
        temp_dir_obj = tempfile.TemporaryDirectory(prefix=f"council_{sess['short_id']}_")
        ws_dir = temp_dir_obj.name

    antigravity = AntigravityHybridAdapter(prefer_local_sdk=prefer_local)
    claude = ClaudeHybridAdapter(allow_cli=prefer_local)

    memories = await asyncio.to_thread(get_council_memories_sync, uid, 12)
    existing_turns = await asyncio.to_thread(get_council_turns_sync, session_id)

    async def _on_turn(turn_payload: dict[str, Any], sess_upd: dict[str, Any]) -> int | None:
        nonlocal sess
        extracted_mems = sess_upd.pop("extracted_memories", None) or []
        conv_reason = sess_upd.pop("convergence_reason", "")
        zip_b64 = sess_upd.get("artifact_zip_b64")

        if extracted_mems:
            await asyncio.to_thread(save_council_memories_sync, uid, extracted_mems, session_id)

        db_turn = await asyncio.to_thread(
            record_council_turn_sync,
            session_id=session_id,
            turn_number=turn_payload["turn_number"],
            agent_name=turn_payload["agent_name"],
            backend_label=turn_payload["backend_label"],
            phase=turn_payload["phase"],
            specialist_role=turn_payload["specialist_role"],
            tldr_summary=turn_payload["tldr_summary"],
            what_do_i_think=turn_payload["what_do_i_think"],
            controversies=turn_payload["controversies"],
            task_to_peer=turn_payload["task_to_peer"],
            criteria_scores=turn_payload["criteria_scores"],
            normalized_satisfaction=turn_payload["normalized_satisfaction"],
            duration_seconds=turn_payload["duration_seconds"],
            raw_output=turn_payload["raw_output"],
        )

        # Публикуем карточку в Telegram
        sent_msg_id = await _publish_turn_to_telegram(
            sess,
            db_turn,
            {**sess_upd, "convergence_reason": conv_reason},
            zip_b64=zip_b64,
        )
        if sent_msg_id:
            sess_upd["last_telegram_msg_id"] = sent_msg_id
        updated = await asyncio.to_thread(update_council_session_sync, session_id, **sess_upd)
        if updated:
            sess = updated
        return sent_msg_id

    async def _poll_controls(sid: str) -> dict[str, Any]:
        cur = await asyncio.to_thread(get_council_session_sync, sid)
        return cur or {"cancel_requested": True}

    try:
        await execute_pipeline_loop(
            session_dict=sess,
            memories=memories,
            existing_turns=existing_turns,
            antigravity=antigravity,
            claude=claude,
            workspace_dir=ws_dir,
            on_turn_completed=_on_turn,
            poll_live_controls=_poll_controls,
        )
    except asyncio.CancelledError:
        await asyncio.to_thread(
            update_council_session_sync,
            session_id,
            status="cancelled",
            session_start=0,
            error_message="Остановлено пользователем.",
        )
        if _client_ref and chat_id:
            await _client_ref.send_message(
                int(chat_id),
                f"🛑 Сессия <code>#{_esc(sess['short_id'])}</code> остановлена.",
                parse_mode="html",
            )
    except Exception as exc:
        logger.exception("Council session %s failed: %s", session_id, exc)
        await asyncio.to_thread(
            update_council_session_sync,
            session_id,
            status="failed",
            session_start=0,
            error_message=str(exc)[:1000],
        )
        if _client_ref and chat_id:
            await _client_ref.send_message(
                int(chat_id),
                f"❌ <b>Ошибка сессии #{_esc(sess['short_id'])}:</b>\n<code>{_esc(str(exc)[:600])}</code>",
                parse_mode="html",
            )
    finally:
        _running_tasks.pop(session_id, None)
        if temp_dir_obj is not None:
            try:
                temp_dir_obj.cleanup()
            except Exception:
                pass


def _spawn_inprocess_session(session_id: str, prefer_local: bool) -> None:
    if session_id in _running_tasks and not _running_tasks[session_id].done():
        return
    t = asyncio.create_task(_run_inprocess_council_session(session_id, prefer_local=prefer_local))
    _running_tasks[session_id] = t


async def launch_council_session_for_user(
    *,
    uid: int,
    chat_id: int | None,
    goal_prompt: str,
    reply_to_msg_id: int | None = None,
    notify_telegram: bool = True,
) -> dict[str, Any]:
    goal = (goal_prompt or "").strip()
    if not goal:
        raise ValueError("Описание задачи не может быть пустым.")

    active = await asyncio.to_thread(get_active_council_sessions_sync, uid)
    if active:
        cur = active[0]
        raise RuntimeError(
            f"Уже идёт активная сессия #{cur['short_id']} ({cur['status']}). "
            f"Используй «🧭 Направить», «⚡ К финалке» или «🛑 Стоп»."
        )

    cfg = await asyncio.to_thread(get_or_create_council_config_sync, uid)
    exec_mode = cfg["exec_mode"]  # auto | local | cloud
    local_cli_here = resolve_claude_cli_path()
    worker = await asyncio.to_thread(get_online_worker_info_sync, 35)

    short_tag = datetime.datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    default_ws = cfg["custom_workspace"] or (
        (worker.get("default_workspace") if worker else "") or os.path.join(DEFAULT_LOCAL_WORKSPACE_ROOT, short_tag)
    )

    waiting_offline_pc = False
    run_inprocess = False
    prefer_local_inproc = False

    if exec_mode != "cloud" and local_cli_here:
        # Кристина сама запущена локально на ПК владельца, где есть claude.exe!
        initial_status = "debating"
        exec_owner = "local:inprocess"
        run_inprocess = True
        prefer_local_inproc = True
        route_note = "💻 Локальный запуск (реальный Claude Code Pro CLI + Antigravity)"
    elif exec_mode == "local":
        initial_status = "queued"
        exec_owner = None
        if worker and worker.get("online"):
            route_note = f"💻 Передано на твой ПК ({worker['hostname']} · Claude Code Pro CLI + Antigravity)"
        else:
            waiting_offline_pc = True
            route_note = "⏳ Жду подключения ПК-воркера (`start_council_worker.ps1`) — или запусти в облаке кнопкой ниже"
    elif exec_mode == "auto" and worker and worker.get("online"):
        initial_status = "queued"
        exec_owner = None
        route_note = f"💻 ПК онлайн ({worker['hostname']}) — запускаю реальный Claude Code Pro CLI + Antigravity!"
    else:
        initial_status = "debating"
        exec_owner = "cloud:render"
        run_inprocess = True
        prefer_local_inproc = False
        cloud_c = ClaudeHybridAdapter(allow_cli=False).health_check()["selected_backend"]
        route_note = f"☁️ Облачный режим Render (Antigravity Gemini ↔ {cloud_c})"

    sess = await asyncio.to_thread(
        create_council_session_sync,
        uid=uid,
        chat_id=chat_id or uid,
        goal_prompt=goal,
        exec_target=exec_mode,
        exec_owner=exec_owner,
        starting_model_idx=int(cfg["starting_model_idx"]),
        threshold=float(cfg["threshold"]),
        max_turns=int(cfg["max_turns"]),
        target_workspace=default_ws,
        reply_to_msg_id=reply_to_msg_id,
        initial_status=initial_status,
    )

    if notify_telegram and _client_ref and (chat_id or uid):
        first_agent = "ANTIGRAVITY" if int(sess["current_model_idx"]) == 0 else "CLAUDE CODE"
        start_html = (
            f"⚡ <b>Совет ИИ запущен · <code>#{_esc(sess['short_id'])}</code></b>\n"
            f"🎯 <b>Задача:</b> {_esc(_trim(goal, 280))}\n"
            f"🔌 {_esc(route_note)}\n"
            f"🔄 Старт: <b>{first_agent}</b> · Порог: <code>{sess['threshold'] * 100:.0f}%</code> · Лимит: <code>{sess['max_turns']}</code>"
        )
        btns = make_session_buttons(uid, sess, chat_id=chat_id or uid, waiting_offline_pc=waiting_offline_pc)
        try:
            sent = await _client_ref.send_message(
                int(chat_id or uid),
                start_html,
                parse_mode="html",
                buttons=btns,
                reply_to=reply_to_msg_id,
                link_preview=False,
            )
            sess = await asyncio.to_thread(
                update_council_session_sync, sess["id"], last_telegram_msg_id=int(sent.id)
            ) or sess
        except Exception as exc:
            logger.warning("Failed to send start banner: %s", exc)

    if run_inprocess:
        _spawn_inprocess_session(sess["id"], prefer_local=prefer_local_inproc)

    return sess


async def stop_council_session_by_id(session_id_or_short: str) -> dict[str, Any] | None:
    sess = await asyncio.to_thread(get_council_session_sync, session_id_or_short)
    if not sess:
        return None
    sid = sess["id"]
    updated = await asyncio.to_thread(
        update_council_session_sync,
        sid,
        cancel_requested=True,
        status="cancelled",
        session_start=0,
        error_message="Остановлено пользователем.",
    )
    t = _running_tasks.get(sid)
    if t and not t.done():
        t.cancel()
    return updated


async def _council_watchdog_loop() -> None:
    """Если задача в режиме `auto` ждала ПК-воркер > 25 сек, а воркер уснул — подхватывает её в облаке."""
    while True:
        await asyncio.sleep(10)
        try:
            if not OWNER_ID:
                continue
            active = await asyncio.to_thread(get_active_council_sessions_sync, int(OWNER_ID))
            worker = await asyncio.to_thread(get_online_worker_info_sync, 25)
            for s in active:
                if s["status"] == "queued" and s.get("exec_target") == "auto" and not (worker and worker.get("online")):
                    claimed = await asyncio.to_thread(
                        update_council_session_sync,
                        s["id"],
                        status="debating",
                        exec_owner="cloud:render-failover",
                    )
                    if claimed:
                        logger.info("Watchdog failing over queued session %s to cloud.", s["short_id"])
                        _spawn_inprocess_session(s["id"], prefer_local=False)
        except Exception as exc:
            logger.warning("Council watchdog warning: %s", exc)


# ============================================================================
# 5. FastAPI маршруты: Mini App + REST API + Мост локального ПК-воркера
# ============================================================================

def _authorize_council_owner(
    request: Request,
    x_telegram_init_data: str | None = None,
    x_council_token: str | None = None,
) -> int:
    uid_str = None
    if x_telegram_init_data:
        uid_str = ig_crypto_db.verify_telegram_webapp_init_data(x_telegram_init_data)
    if not uid_str:
        tok = x_council_token or request.query_params.get("token") or ""
        if tok:
            uid_str = ig_crypto_db.verify_signed_session_token(tok)
    if not uid_str:
        raise HTTPException(status_code=401, detail="Открой Mini App через кнопку в Кристине.")
    if not _is_owner(uid_str):
        raise HTTPException(status_code=403, detail="AI Council доступен только владельцу Кристины.")
    return int(uid_str)


async def _verify_worker_bridge_request(request: Request) -> dict[str, Any]:
    raw = await request.body()
    ts = request.headers.get("X-Worker-Ts")
    sig = request.headers.get("X-Worker-Sig")
    if not verify_worker_payload(raw, ts, sig):
        raise HTTPException(status_code=401, detail="Invalid worker HMAC signature.")
    try:
        return json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        return {}


@aicommunity_router.get("/aicommunity", response_class=HTMLResponse)
async def serve_council_miniapp():
    return COUNCIL_MINIAPP_HTML


@aicommunity_router.get("/api/aicommunity/status")
async def api_council_status(
    request: Request,
    x_telegram_init_data: str | None = Header(default=None),
    x_council_token: str | None = Header(default=None),
):
    uid = _authorize_council_owner(request, x_telegram_init_data, x_council_token)
    cfg = await asyncio.to_thread(get_or_create_council_config_sync, uid)
    worker = await asyncio.to_thread(get_online_worker_info_sync, 35)
    agy_h = AntigravityHybridAdapter(prefer_local_sdk=bool(resolve_claude_cli_path())).health_check()
    claude_h = ClaudeHybridAdapter(allow_cli=bool(resolve_claude_cli_path())).health_check()
    return {
        "ok": True,
        "config": cfg,
        "worker": worker,
        "antigravity_ready": agy_h["ready"] or bool(worker and worker.get("agy_ready")),
        "claude_ready": claude_h["ready"] or bool(worker and worker.get("claude_ready")),
        "cloud_claude_backend": claude_h["selected_backend"],
    }


@aicommunity_router.post("/api/aicommunity/config")
async def api_update_council_config(
    request: Request,
    x_telegram_init_data: str | None = Header(default=None),
    x_council_token: str | None = Header(default=None),
):
    uid = _authorize_council_owner(request, x_telegram_init_data, x_council_token)
    body = await request.json()
    updated = await asyncio.to_thread(update_council_config_sync, uid, **body)
    return {"ok": True, "config": updated}


@aicommunity_router.get("/api/aicommunity/sessions")
async def api_list_council_sessions(
    request: Request,
    x_telegram_init_data: str | None = Header(default=None),
    x_council_token: str | None = Header(default=None),
):
    uid = _authorize_council_owner(request, x_telegram_init_data, x_council_token)
    return await asyncio.to_thread(list_recent_council_sessions_sync, uid, 20)


@aicommunity_router.get("/api/aicommunity/sessions/{session_id}")
async def api_get_council_session_detail(
    session_id: str,
    request: Request,
    x_telegram_init_data: str | None = Header(default=None),
    x_council_token: str | None = Header(default=None),
):
    uid = _authorize_council_owner(request, x_telegram_init_data, x_council_token)
    sess = await asyncio.to_thread(get_council_session_sync, session_id)
    if not sess or int(sess["telegram_user_id"]) != uid:
        raise HTTPException(status_code=404, detail="Сессия не найдена.")
    turns = await asyncio.to_thread(get_council_turns_sync, sess["id"])
    return {"session": sess, "turns": turns}


@aicommunity_router.get("/api/aicommunity/sessions/{session_id}/zip")
async def api_download_council_zip(
    session_id: str,
    request: Request,
    x_telegram_init_data: str | None = Header(default=None),
    x_council_token: str | None = Header(default=None),
):
    uid = _authorize_council_owner(request, x_telegram_init_data, x_council_token)
    sess = await asyncio.to_thread(get_council_session_sync, session_id)
    if not sess or int(sess["telegram_user_id"]) != uid:
        raise HTTPException(status_code=404, detail="Сессия не найдена.")
    raw = await asyncio.to_thread(get_council_artifact_zip_bytes_sync, sess["id"])
    if not raw:
        raise HTTPException(status_code=404, detail="ZIP-архив для этой сессии отсутствует.")
    return Response(
        content=raw,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="council_{sess["short_id"]}_files.zip"'},
    )


@aicommunity_router.post("/api/aicommunity/sessions/start")
async def api_start_council_session(
    request: Request,
    x_telegram_init_data: str | None = Header(default=None),
    x_council_token: str | None = Header(default=None),
):
    uid = _authorize_council_owner(request, x_telegram_init_data, x_council_token)
    body = await request.json()
    goal = (body.get("goal_prompt") or "").strip()
    try:
        sess = await launch_council_session_for_user(uid=uid, chat_id=uid, goal_prompt=goal, notify_telegram=True)
        return sess
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@aicommunity_router.post("/api/aicommunity/sessions/{session_id}/steer")
async def api_steer_council_session(
    session_id: str,
    request: Request,
    x_telegram_init_data: str | None = Header(default=None),
    x_council_token: str | None = Header(default=None),
):
    uid = _authorize_council_owner(request, x_telegram_init_data, x_council_token)
    sess = await asyncio.to_thread(get_council_session_sync, session_id)
    if not sess or int(sess["telegram_user_id"]) != uid:
        raise HTTPException(status_code=404, detail="Сессия не найдена.")
    body = await request.json()
    updated = await asyncio.to_thread(add_steering_note_sync, sess["id"], body.get("note") or "")
    return {"ok": True, "session": updated}


@aicommunity_router.post("/api/aicommunity/sessions/{session_id}/force")
async def api_force_council_session(
    session_id: str,
    request: Request,
    x_telegram_init_data: str | None = Header(default=None),
    x_council_token: str | None = Header(default=None),
):
    uid = _authorize_council_owner(request, x_telegram_init_data, x_council_token)
    sess = await asyncio.to_thread(get_council_session_sync, session_id)
    if not sess or int(sess["telegram_user_id"]) != uid:
        raise HTTPException(status_code=404, detail="Сессия не найдена.")
    updated = await asyncio.to_thread(update_council_session_sync, sess["id"], force_implement=True)
    return {"ok": True, "session": updated}


@aicommunity_router.post("/api/aicommunity/sessions/{session_id}/stop")
async def api_stop_council_session(
    session_id: str,
    request: Request,
    x_telegram_init_data: str | None = Header(default=None),
    x_council_token: str | None = Header(default=None),
):
    uid = _authorize_council_owner(request, x_telegram_init_data, x_council_token)
    sess = await asyncio.to_thread(get_council_session_sync, session_id)
    if not sess or int(sess["telegram_user_id"]) != uid:
        raise HTTPException(status_code=404, detail="Сессия не найдена.")
    stopped = await stop_council_session_by_id(sess["id"])
    return {"ok": True, "session": stopped}


# --- Мост для локального ПК-воркера (`local_council_worker.py`) ---

@aicommunity_router.post("/api/aicommunity/worker/poll")
async def api_worker_poll(request: Request):
    data = await _verify_worker_bridge_request(request)
    worker_id = str(data.get("worker_id") or "pc-default")
    hostname = str(data.get("hostname") or "Windows-PC")
    await asyncio.to_thread(
        record_worker_heartbeat_sync,
        worker_id=worker_id,
        hostname=hostname,
        claude_ready=bool(data.get("claude_ready")),
        claude_path=str(data.get("claude_path") or ""),
        agy_ready=bool(data.get("agy_ready")),
        agy_backend=str(data.get("agy_backend") or ""),
        default_workspace=str(data.get("default_workspace") or ""),
    )

    # Если воркер спрашивает live-controls по уже выполняемой сессии
    check_sid = (data.get("active_session_id") or "").strip()
    if check_sid:
        cur = await asyncio.to_thread(get_council_session_sync, check_sid)
        return {
            "ok": True,
            "controls": {
                "status": cur["status"] if cur else "cancelled",
                "cancel_requested": bool(cur.get("cancel_requested")) if cur else True,
                "force_implement": bool(cur.get("force_implement")) if cur else False,
                "steering_notes": cur.get("steering_notes", []) if cur else [],
            },
        }

    # Иначе атомарно выдаём следующую queued задачу, если она есть
    claimed = await asyncio.to_thread(claim_queued_session_for_worker_sync, f"local:{hostname}")
    if not claimed:
        return {"ok": True, "job": None}
    uid = int(claimed["telegram_user_id"])
    memories = await asyncio.to_thread(get_council_memories_sync, uid, 12)
    turns = await asyncio.to_thread(get_council_turns_sync, claimed["id"])
    return {
        "ok": True,
        "job": {
            "session": claimed,
            "memories": memories,
            "existing_turns": turns,
        },
    }


@aicommunity_router.post("/api/aicommunity/worker/turn")
async def api_worker_submit_turn(request: Request):
    data = await _verify_worker_bridge_request(request)
    sid = str(data.get("session_id") or "")
    turn_payload = data.get("turn") or {}
    sess_upd = dict(data.get("session_update") or {})

    sess = await asyncio.to_thread(get_council_session_sync, sid)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found.")

    uid = int(sess["telegram_user_id"])
    extracted_mems = sess_upd.pop("extracted_memories", None) or []
    conv_reason = sess_upd.pop("convergence_reason", "")
    zip_b64 = sess_upd.get("artifact_zip_b64")

    if extracted_mems:
        await asyncio.to_thread(save_council_memories_sync, uid, extracted_mems, sid)

    db_turn = await asyncio.to_thread(
        record_council_turn_sync,
        session_id=sid,
        turn_number=turn_payload["turn_number"],
        agent_name=turn_payload["agent_name"],
        backend_label=turn_payload.get("backend_label") or "",
        phase=turn_payload["phase"],
        specialist_role=turn_payload.get("specialist_role") or "",
        tldr_summary=turn_payload.get("tldr_summary") or "",
        what_do_i_think=turn_payload.get("what_do_i_think") or "",
        controversies=turn_payload.get("controversies") or [],
        task_to_peer=turn_payload.get("task_to_peer") or "",
        criteria_scores=turn_payload.get("criteria_scores") or [],
        normalized_satisfaction=turn_payload.get("normalized_satisfaction"),
        duration_seconds=float(turn_payload.get("duration_seconds") or 0.0),
        raw_output=turn_payload.get("raw_output") or {},
    )

    sent_msg_id = await _publish_turn_to_telegram(
        sess,
        db_turn,
        {**sess_upd, "convergence_reason": conv_reason},
        zip_b64=zip_b64,
    )
    if sent_msg_id:
        sess_upd["last_telegram_msg_id"] = sent_msg_id
    await asyncio.to_thread(update_council_session_sync, sid, **sess_upd)
    return {"ok": True, "telegram_message_id": sent_msg_id}


@aicommunity_router.post("/api/aicommunity/worker/fail")
async def api_worker_fail(request: Request):
    data = await _verify_worker_bridge_request(request)
    sid = str(data.get("session_id") or "")
    err = str(data.get("error") or "Worker error")
    cancelled = bool(data.get("cancelled"))
    sess = await asyncio.to_thread(get_council_session_sync, sid)
    if not sess:
        return {"ok": False}

    new_st = "cancelled" if cancelled else "failed"
    await asyncio.to_thread(
        update_council_session_sync,
        sid,
        status=new_st,
        session_start=0,
        error_message=err[:1000],
    )
    chat_id = sess.get("telegram_chat_id") or sess.get("telegram_user_id")
    if _client_ref and chat_id:
        txt = (
            f"🛑 Сессия <code>#{_esc(sess['short_id'])}</code> остановлена."
            if cancelled
            else f"❌ <b>Ошибка на ПК-воркере (#{_esc(sess['short_id'])}):</b>\n<code>{_esc(err[:550])}</code>"
        )
        await _client_ref.send_message(int(chat_id), txt, parse_mode="html")
    return {"ok": True}


# ============================================================================
# 6. Обработчики команд и диалоговых шагов в Telegram
# ============================================================================

async def handle_council_natural_intent(
    event,
    uid: int,
    action: str,
    goal_or_note: str,
    raw_text: str,
) -> bool:
    if not _is_owner(uid):
        await event.reply("⛔ Совет Antigravity ↔ Claude доступен только создателю бота.")
        return True

    act = (action or "start").strip().lower()
    active = await asyncio.to_thread(get_active_council_sessions_sync, uid)

    if act == "status" or (act == "start" and not (goal_or_note or "").strip()):
        txt, btns = await asyncio.to_thread(build_hub_card_html, uid)
        if not event.is_private:
            cfg = await asyncio.to_thread(get_or_create_council_config_sync, uid)
            btns = make_hub_buttons(uid, cfg, allow_webview=False)
        await event.reply(txt, parse_mode="html", buttons=btns, link_preview=False)
        return True

    if act == "stop":
        if not active:
            await event.reply("ℹ️ Сейчас нет активной сессии Antigravity ↔ Claude.")
            return True
        stopped = await stop_council_session_by_id(active[0]["id"])
        await event.reply(f"🛑 Остановила сессию <code>#{_esc(stopped['short_id'])}</code>.", parse_mode="html")
        return True

    if act == "force":
        if not active:
            await event.reply("ℹ️ Нет активных дебатов для ускоренного перехода к реализации.")
            return True
        await asyncio.to_thread(update_council_session_sync, active[0]["id"], force_implement=True)
        await event.reply(
            f"⚡ Ок! После текущего хода в <code>#{_esc(active[0]['short_id'])}</code> Claude сразу соберёт ТЗ, а Antigravity напишет финалку.",
            parse_mode="html",
        )
        return True

    if act == "steer" or (active and act == "start"):
        if active:
            note = (goal_or_note or raw_text).strip()
            await asyncio.to_thread(add_steering_note_sync, active[0]["id"], note)
            await event.reply(
                f"🧭 Добавила твоё указание в активную сессию <code>#{_esc(active[0]['short_id'])}</code>:\n"
                f"<i>{_esc(_trim(note, 220))}</i>",
                parse_mode="html",
            )
            return True

    try:
        await launch_council_session_for_user(
            uid=uid,
            chat_id=event.chat_id,
            goal_prompt=(goal_or_note or raw_text).strip(),
            reply_to_msg_id=event.id,
            notify_telegram=True,
        )
    except Exception as exc:
        await event.reply(f"⚠️ {_esc(str(exc))}", parse_mode="html")
    return True


def _find_active_session_by_reply_msg_sync(uid: int, replied_msg_id: int) -> dict[str, Any] | None:
    from aicommunity_engine import _db_ctx, session_row_to_dict, ACTIVE_SESSION_STATUSES
    SessionLocal, models = _db_ctx()
    with SessionLocal() as db:
        row = (
            db.query(models.CouncilSession)
            .filter(
                models.CouncilSession.telegram_user_id == int(uid),
                models.CouncilSession.status.in_(ACTIVE_SESSION_STATUSES),
                models.CouncilSession.last_telegram_msg_id == int(replied_msg_id),
            )
            .first()
        )
        if row:
            return session_row_to_dict(row)
        turn = db.query(models.CouncilTurn).filter_by(telegram_message_id=int(replied_msg_id)).first()
        if turn:
            srow = (
                db.query(models.CouncilSession)
                .filter(
                    models.CouncilSession.id == turn.session_id,
                    models.CouncilSession.telegram_user_id == int(uid),
                    models.CouncilSession.status.in_(ACTIVE_SESSION_STATUSES),
                )
                .first()
            )
            if srow:
                return session_row_to_dict(srow)
    return None


async def try_handle_reply_to_council_message(event, uid: int, text: str) -> bool:
    """Позволяет направлять или останавливать активный спор Antigravity <-> Claude обычным реплаем на карточку раунда."""
    if not _is_owner(uid) or not getattr(event, "is_reply", False):
        return False
    clean = (text or "").strip()
    if not clean or clean.startswith("/"):
        return False
    try:
        rmsg = await event.get_reply_message()
    except Exception:
        return False
    if not rmsg:
        return False

    try:
        sess = await asyncio.to_thread(_find_active_session_by_reply_msg_sync, uid, int(rmsg.id))
    except Exception:
        return False
    if not sess:
        return False

    low = clean.lower().rstrip(".!?")
    if low in ("стоп", "останови", "отмена", "stop", "cancel"):
        stopped = await stop_council_session_by_id(sess["id"])
        await event.reply(f"🛑 Сессия <code>#{_esc(stopped['short_id'])}</code> остановлена.", parse_mode="html")
        return True
    if low in ("финалка", "к финалке", "сразу к коду", "реализуй", "force"):
        await asyncio.to_thread(update_council_session_sync, sess["id"], force_implement=True)
        await event.reply(
            f"⚡ Поняла! В сессии <code>#{_esc(sess['short_id'])}</code> сразу переходим к финальному ТЗ и реализации.",
            parse_mode="html",
        )
        return True

    await asyncio.to_thread(add_steering_note_sync, sess["id"], clean)
    await event.reply(
        f"🧭 Передала твоё уточнение Antigravity и Claude в <code>#{_esc(sess['short_id'])}</code>:\n"
        f"<i>{_esc(_trim(clean, 220))}</i>",
        parse_mode="html",
    )
    return True


async def handle_aicommunity_conversation_step(client, event, uid: int, state, user_states: dict) -> bool:
    if not state:
        return False
    is_new_goal = state == "waiting_for_council_goal"
    is_steer = isinstance(state, tuple) and len(state) >= 2 and state[0] == "waiting_for_council_steer"
    if not is_new_goal and not is_steer:
        return False

    txt = ""
    if event.text:
        txt = event.text.strip()
    elif event.message and event.message.voice:
        from llm import transcribe_voice
        vb = await event.message.download_media(file=bytes)
        if vb:
            txt = (await transcribe_voice(vb)).strip()

    if not txt:
        return False
    user_states.pop(uid, None)

    if is_new_goal:
        try:
            await launch_council_session_for_user(
                uid=uid,
                chat_id=event.chat_id,
                goal_prompt=txt,
                reply_to_msg_id=event.id,
                notify_telegram=True,
            )
        except Exception as exc:
            await event.reply(f"⚠️ {_esc(str(exc))}", parse_mode="html")
        return True

    # is_steer
    target_sid = state[1]
    updated = await asyncio.to_thread(add_steering_note_sync, target_sid, txt)
    if not updated:
        await event.reply("⚠️ Сессия уже завершилась или не найдена.")
        return True
    await event.reply(
        f"🧭 Указание передано Antigravity и Claude в сессию <code>#{_esc(updated['short_id'])}</code>:\n"
        f"<i>{_esc(_trim(txt, 240))}</i>",
        parse_mode="html",
    )
    return True


def register_aicommunity_handlers(client, user_states: dict) -> None:
    global _client_ref, _user_states_ref, _watchdog_task
    _client_ref = client
    _user_states_ref = user_states

    if _watchdog_task is None or _watchdog_task.done():
        _watchdog_task = asyncio.create_task(_council_watchdog_loop())

    @client.on(events.NewMessage(pattern=r"(?i)^/(council|duo|debate|aicommunity)(@\w+)?(?:\s+([\s\S]*))?$"))
    async def council_cmd(e):
        if not _is_owner(e.sender_id):
            return await e.reply("⛔ Совет Antigravity ↔ Claude доступен только владельцу бота.")
        arg = (e.pattern_match.group(3) or "").strip()
        if not arg:
            txt, btns = await asyncio.to_thread(build_hub_card_html, e.sender_id)
            if not e.is_private:
                cfg = await asyncio.to_thread(get_or_create_council_config_sync, e.sender_id)
                btns = make_hub_buttons(e.sender_id, cfg, allow_webview=False)
            return await e.reply(txt, parse_mode="html", buttons=btns, link_preview=False)
        await handle_council_natural_intent(e, e.sender_id, "start", arg, arg)

    @client.on(events.NewMessage(pattern=r"(?i)^/steer(@\w+)?(?:\s+([\s\S]*))?$"))
    async def steer_cmd(e):
        if not _is_owner(e.sender_id):
            return
        note = (e.pattern_match.group(2) or "").strip()
        if not note:
            return await e.reply("Напиши: <code>/steer твоё уточнение для активного спора</code>", parse_mode="html")
        await handle_council_natural_intent(e, e.sender_id, "steer", note, note)

    @client.on(events.NewMessage(pattern=r"(?i)^/(force_implement|force)(@\w+)?(\s|$)"))
    async def force_cmd(e):
        if not _is_owner(e.sender_id):
            return
        await handle_council_natural_intent(e, e.sender_id, "force", "", "")

    @client.on(events.NewMessage(pattern=r"(?i)^/council_stop(@\w+)?(\s|$)"))
    async def stop_cmd(e):
        if not _is_owner(e.sender_id):
            return
        await handle_council_natural_intent(e, e.sender_id, "stop", "", "")

    @client.on(events.NewMessage(pattern=r"(?i)^/council_ws(@\w+)?(?:\s+([\s\S]*))?$"))
    async def ws_cmd(e):
        if not _is_owner(e.sender_id):
            return
        arg = (e.pattern_match.group(2) or "").strip()
        if not arg:
            cfg = await asyncio.to_thread(get_or_create_council_config_sync, e.sender_id)
            cur = cfg["custom_workspace"] or f"{DEFAULT_LOCAL_WORKSPACE_ROOT}\\<session>"
            return await e.reply(
                f"📂 Текущая папка реализации на ПК:\n<code>{_esc(cur)}</code>\n\n"
                f"Изменить: <code>/council_ws C:/Users/user/Desktop/my_app</code>\n"
                f"Сбросить на авто-папки: <code>/council_ws reset</code>",
                parse_mode="html",
            )
        new_ws = "" if arg.lower() == "reset" else arg
        cfg = await asyncio.to_thread(update_council_config_sync, e.sender_id, custom_workspace=new_ws)
        disp = cfg["custom_workspace"] or "авто-папка для каждой сессии"
        await e.reply(f"✅ Workspace для Antigravity установлен: <code>{_esc(disp)}</code>", parse_mode="html")

    @client.on(events.CallbackQuery(pattern=rb"^aicouncil:"))
    async def council_callback(event):
        uid = event.sender_id
        if not _is_owner(uid):
            return await event.answer("⛔ Доступно только владельцу бота.", alert=True)
        raw = event.data.decode("utf-8", errors="ignore")
        parts = raw.split(":")
        action = parts[1] if len(parts) > 1 else ""
        arg = parts[2] if len(parts) > 2 else ""

        if action == "hub":
            txt, btns = await asyncio.to_thread(build_hub_card_html, uid)
            if not event.is_private:
                cfg = await asyncio.to_thread(get_or_create_council_config_sync, uid)
                btns = make_hub_buttons(uid, cfg, allow_webview=False)
            await event.answer("Обновлено")
            try:
                await event.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
            except Exception:
                pass
            return

        if action == "new":
            user_states[uid] = "waiting_for_council_goal"
            await event.answer()
            await event.respond(
                "🎯 Напиши (или наговори голосовым) задачу для <b>Antigravity ↔ Claude Code</b>\n"
                "<i>(или /cancel для отмены)</i>:",
                parse_mode="html",
            )
            return

        if action == "mem":
            mems = await asyncio.to_thread(get_council_memories_sync, uid, 15)
            await event.answer()
            if not mems:
                await event.respond("🧠 Сохранённых фактов о твоём стеке/предпочтениях пока нет — они появятся после первых сессий.")
            else:
                lines = "\n".join(f"• {_esc(m)}" for m in mems)
                await event.respond(f"🧠 <b>Память совета Antigravity ↔ Claude:</b>\n{lines}", parse_mode="html")
            return

        if action == "cfg":
            cfg = await asyncio.to_thread(get_or_create_council_config_sync, uid)
            if arg == "toggle_first":
                nxt = 1 if int(cfg["starting_model_idx"]) == 0 else 0
                await asyncio.to_thread(update_council_config_sync, uid, starting_model_idx=nxt)
            elif arg == "cycle_mode":
                order = ["auto", "local", "cloud"]
                cur_m = cfg.get("exec_mode") or "auto"
                nxt_m = order[(order.index(cur_m) + 1) % len(order)] if cur_m in order else "auto"
                await asyncio.to_thread(update_council_config_sync, uid, exec_mode=nxt_m)
            elif arg == "cycle_thr":
                thrs = [0.80, 0.85, 0.90, 0.93]
                cur_t = round(float(cfg.get("threshold") or 0.85), 2)
                nxt_t = thrs[(thrs.index(cur_t) + 1) % len(thrs)] if cur_t in thrs else 0.85
                await asyncio.to_thread(update_council_config_sync, uid, threshold=nxt_t)

            txt, btns = await asyncio.to_thread(build_hub_card_html, uid)
            if not event.is_private:
                new_cfg = await asyncio.to_thread(get_or_create_council_config_sync, uid)
                btns = make_hub_buttons(uid, new_cfg, allow_webview=False)
            await event.answer("Настройка обновлена")
            try:
                await event.edit(txt, parse_mode="html", buttons=btns, link_preview=False)
            except Exception:
                pass
            return

        if action == "steer":
            sess = await asyncio.to_thread(get_council_session_sync, arg)
            if not sess or sess["status"] not in ("queued", "debating", "synthesizing"):
                return await event.answer("Сессия уже в финальной фазе или завершена.", alert=True)
            user_states[uid] = ("waiting_for_council_steer", sess["id"])
            await event.answer()
            await event.respond(
                f"🧭 Пришли текстом или голосом уточнение для <code>#{_esc(sess['short_id'])}</code> "
                f"(оба агента учтут его на следующем ходу):",
                parse_mode="html",
            )
            return

        if action == "force":
            sess = await asyncio.to_thread(get_council_session_sync, arg)
            if not sess or sess["status"] not in ("queued", "debating"):
                return await event.answer("Сессия уже синтезирует финал или завершена.", alert=True)
            await asyncio.to_thread(update_council_session_sync, sess["id"], force_implement=True)
            await event.answer("⚡ Переход к финальному ТЗ и коду поставлен в очередь!", alert=True)
            return

        if action == "stop":
            stopped = await stop_council_session_by_id(arg)
            if not stopped:
                return await event.answer("Сессия не найдена.", alert=True)
            await event.answer("🛑 Сессия остановлена")
            await event.respond(f"🛑 Сессия <code>#{_esc(stopped['short_id'])}</code> остановлена.", parse_mode="html")
            return

        if action == "runcloud":
            sess = await asyncio.to_thread(get_council_session_sync, arg)
            if not sess or sess["status"] != "queued":
                return await event.answer("Сессия уже запущена или завершена.", alert=True)
            await asyncio.to_thread(
                update_council_session_sync,
                sess["id"],
                status="debating",
                exec_owner="cloud:render-manual",
            )
            await event.answer("☁️ Запускаю в облаке!")
            _spawn_inprocess_session(sess["id"], prefer_local=False)
            return

        if action == "selfapply":
            sess = await asyncio.to_thread(get_council_session_sync, arg)
            if not sess:
                return await event.answer("Сессия не найдена.", alert=True)
            ft = sess.get("final_task") or {}
            spec = ft.get("final_full_task_prompt") or sess.get("goal_prompt") or ""
            if not spec:
                return await event.answer("Нет спецификации для применения.", alert=True)
            await event.answer("🚀 Запускаю пуш в репозиторий Кристины...")
            st_msg = await event.respond(
                f"🧠 Применяю согласованное ТЗ из <code>#{_esc(sess['short_id'])}</code> к GitHub-репозиторию Кристины...",
                parse_mode="html",
            )
            try:
                res = await asyncio.to_thread(execute_self_improvement_sync, spec)
                short_sha = res["new_commit_sha"][:7]
                prev_sha = res["previous_commit_sha"]
                files_s = ", ".join(f"<code>{_esc(f)}</code>" for f in res["modified_files"])
                await st_msg.edit(
                    f"🚀 <b>Запушено в GitHub Кристины!</b>\n\n"
                    f"📝 {_esc(res['summary_ru'])}\n\n"
                    f"📂 Файлы: {files_s}\n"
                    f"🔗 Коммит: <a href=\"{_esc(res['commit_url'])}\">{short_sha}</a>",
                    parse_mode="html",
                    buttons=[[Button.inline("⏪ Откатить коммит", data=f"agyrb:{prev_sha}".encode())]],
                    link_preview=False,
                )
            except Exception as exc:
                await st_msg.edit(f"❌ Не удалось авто-запушить в GitHub Кристины:\n<code>{_esc(str(exc)[:600])}</code>", parse_mode="html")
            return
