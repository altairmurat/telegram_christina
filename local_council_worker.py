#!/usr/bin/env python3
"""
local_council_worker.py
-----------------------
Локальный ПК-воркер для Кристины: подключает твой залогиненный `claude.exe` (Claude Code Pro)
и локальный `google-antigravity` SDK напрямую к Кристине на Render (по исходящему HTTPS с HMAC-подписью,
без ngrok и без проброса портов).

Пока скрипт запущен на ПК:
- Кристина видит `💻 ПК Онлайн` и отдаёт задачи реальному Claude Code Pro CLI + Antigravity на твоём ПК.
- Созданные файлы сохраняются локально в `workspace_output` (или в папке из `/council_ws`) + отправляются ZIP-архивом в чат.
Когда ПК выключен:
- Кристина на Render автоматически переключается на облачный режим.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import socket
import sys
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
AICOMM_ENV = Path(r"C:\Users\user\Desktop\project_aicommunity\.env")
if AICOMM_ENV.exists():
    load_dotenv(AICOMM_ENV, override=False)

from aicommunity_engine import (  # noqa: E402
    AntigravityHybridAdapter,
    ClaudeHybridAdapter,
    execute_pipeline_loop,
    sign_worker_payload,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
)
logger = logging.getLogger("council_worker")

DEFAULT_WORKSPACE_BASE = Path(
    os.getenv("COUNCIL_LOCAL_WORKSPACE_ROOT")
    or r"C:\Users\user\Desktop\project_aicommunity\workspace_output"
)


def _resolve_server_url(cli_url: str | None = None) -> str:
    for cand in (
        cli_url,
        os.getenv("COUNCIL_SERVER_URL"),
        os.getenv("WEBAPP_URL"),
        "https://telegram-christina.onrender.com",
    ):
        c = (cand or "").strip().strip('"').strip("'").rstrip("/")
        if c.startswith(("https://", "http://")):
            return c
    return "https://telegram-christina.onrender.com"


def _signed_post_sync(server_url: str, path: str, payload: dict[str, Any], timeout: int = 35) -> dict[str, Any]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    ts, sig = sign_worker_payload(raw)
    resp = requests.post(
        f"{server_url}{path}",
        data=raw,
        headers={
            "Content-Type": "application/json",
            "X-Worker-Ts": ts,
            "X-Worker-Sig": sig,
        },
        timeout=timeout,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"POST {path} HTTP {resp.status_code}: {resp.text[:300]}")
    return resp.json()


class LocalCouncilBridgeWorker:
    def __init__(self, server_url: str, poll_sec: float = 5.0) -> None:
        self.server_url = server_url
        self.poll_sec = poll_sec
        self.hostname = socket.gethostname() or "Windows-PC"
        self.worker_id = f"pc-{self.hostname.lower()}"
        self.antigravity = AntigravityHybridAdapter(prefer_local_sdk=True)
        self.claude = ClaudeHybridAdapter(allow_cli=True)
        self._latest_controls: dict[str, Any] = {}

    def _health_payload(self, active_sid: str = "") -> dict[str, Any]:
        agy_h = self.antigravity.health_check()
        cl_h = self.claude.health_check()
        return {
            "worker_id": self.worker_id,
            "hostname": self.hostname,
            "claude_ready": bool(cl_h["claude_cli_path"] or cl_h["ready"]),
            "claude_path": cl_h.get("claude_cli_path") or "",
            "agy_ready": bool(agy_h["ready"]),
            "agy_backend": agy_h.get("selected_backend") or "",
            "default_workspace": str(DEFAULT_WORKSPACE_BASE),
            "active_session_id": active_sid,
        }

    async def poll_once(self, active_sid: str = "") -> dict[str, Any]:
        payload = self._health_payload(active_sid=active_sid)
        return await asyncio.to_thread(_signed_post_sync, self.server_url, "/api/aicommunity/worker/poll", payload)

    async def _execute_job(self, job: dict[str, Any]) -> None:
        sess = job["session"]
        sid = sess["id"]
        short_id = sess.get("short_id") or sid[:8]
        memories = job.get("memories") or []
        existing_turns = job.get("existing_turns") or []

        ws_raw = (sess.get("target_workspace") or "").strip()
        if not ws_raw or ws_raw.startswith("/"):
            ws_dir = str((DEFAULT_WORKSPACE_BASE / short_id).resolve())
        else:
            ws_dir = str(Path(ws_raw).expanduser().resolve())
        Path(ws_dir).mkdir(parents=True, exist_ok=True)

        logger.info("▶ Claimed session #%s | Goal: %s | Workspace: %s", short_id, sess["goal_prompt"][:90], ws_dir)
        self._latest_controls = {
            "status": sess.get("status", "debating"),
            "cancel_requested": False,
            "force_implement": bool(sess.get("force_implement")),
            "steering_notes": list(sess.get("steering_notes") or []),
        }

        async def _on_turn(turn_payload: dict[str, Any], sess_upd: dict[str, Any]) -> int | None:
            logger.info(
                "  ✓ Turn #%s (%s | %s) completed in %ss",
                turn_payload["turn_number"],
                turn_payload["agent_name"],
                turn_payload["phase"],
                turn_payload["duration_seconds"],
            )
            res = await asyncio.to_thread(
                _signed_post_sync,
                self.server_url,
                "/api/aicommunity/worker/turn",
                {
                    "session_id": sid,
                    "turn": turn_payload,
                    "session_update": sess_upd,
                },
                60,
            )
            return res.get("telegram_message_id")

        async def _poll_controls(_sid: str) -> dict[str, Any]:
            try:
                r = await self.poll_once(active_sid=sid)
                if isinstance(r.get("controls"), dict):
                    self._latest_controls = r["controls"]
            except Exception as exc:
                logger.warning("Control poll warning: %s", exc)
            return self._latest_controls

        pipeline_task = asyncio.create_task(
            execute_pipeline_loop(
                session_dict=sess,
                memories=memories,
                existing_turns=existing_turns,
                antigravity=self.antigravity,
                claude=self.claude,
                workspace_dir=ws_dir,
                on_turn_completed=_on_turn,
                poll_live_controls=_poll_controls,
            )
        )

        # Фоновый heartbeat + мгновенная отмена subprocess при нажатии «🛑 Стоп» в Telegram
        async def _heartbeat_and_cancel_watcher() -> None:
            while not pipeline_task.done():
                await asyncio.sleep(4.5)
                if pipeline_task.done():
                    break
                ctrl = await _poll_controls(sid)
                if ctrl.get("cancel_requested") or ctrl.get("status") == "cancelled":
                    logger.info("🛑 Stop requested from Telegram for #%s — cancelling turn!", short_id)
                    pipeline_task.cancel()
                    break

        watcher = asyncio.create_task(_heartbeat_and_cancel_watcher())
        try:
            await pipeline_task
            logger.info("🏁 Session #%s finished and delivered to Christina!", short_id)
        except asyncio.CancelledError:
            logger.info("🛑 Session #%s cancelled.", short_id)
            try:
                await asyncio.to_thread(
                    _signed_post_sync,
                    self.server_url,
                    "/api/aicommunity/worker/fail",
                    {"session_id": sid, "cancelled": True, "error": "Cancelled by user."},
                )
            except Exception:
                pass
        except Exception as exc:
            logger.exception("❌ Session #%s error: %s", short_id, exc)
            try:
                await asyncio.to_thread(
                    _signed_post_sync,
                    self.server_url,
                    "/api/aicommunity/worker/fail",
                    {"session_id": sid, "cancelled": False, "error": str(exc)},
                )
            except Exception:
                pass
        finally:
            watcher.cancel()

    async def run_forever(self) -> None:
        agy_h = self.antigravity.health_check()
        cl_h = self.claude.health_check()
        logger.info("==========================================================")
        logger.info("🪐🧠 Christina Local AI Council Worker")
        logger.info("• Server URL  : %s", self.server_url)
        logger.info("• Hostname    : %s", self.hostname)
        logger.info("• Antigravity : %s (ready=%s)", agy_h["selected_backend"], agy_h["ready"])
        logger.info("• Claude Code : %s (cli=%s)", cl_h["selected_backend"], cl_h["claude_cli_path"] or "none")
        logger.info("• Workspace   : %s", DEFAULT_WORKSPACE_BASE)
        logger.info("==========================================================")

        while True:
            try:
                resp = await self.poll_once()
                job = resp.get("job")
                if job and isinstance(job, dict) and job.get("session"):
                    await self._execute_job(job)
                    continue
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                logger.warning("Bridge poll warning (%s) — retrying in %.0fs...", exc, self.poll_sec)
            await asyncio.sleep(self.poll_sec)


def main() -> None:
    parser = argparse.ArgumentParser(description="Local PC Worker for Christina Antigravity <-> Claude Council")
    parser.add_argument("--server", default="", help="Override Christina URL (default: WEBAPP_URL from .env)")
    parser.add_argument("--poll", type=float, default=5.0, help="Poll interval in seconds")
    args = parser.parse_args()

    url = _resolve_server_url(args.server)
    worker = LocalCouncilBridgeWorker(server_url=url, poll_sec=args.poll)
    try:
        asyncio.run(worker.run_forever())
    except KeyboardInterrupt:
        logger.info("Worker stopped.")
        sys.exit(0)


if __name__ == "__main__":
    main()
