"""
aicommunity_engine.py
---------------------
Интеграция проекта `project_aicommunity` (Antigravity <-> Claude Code Pro — Self-Examination Pipeline)
внутрь Telegram-ассистента «Кристина».

Реализует:
1. Точный протокол взаимной проверки:
   - `MODELS = ("antigravity", "claude")` (`0 = antigravity`, `1 = claude`)
   - Раунд 1: `InitialProposalOutput` + 5 ключевых доменных критериев (`satisfaction = null`)
   - Цикл `SYSTEMPROMPT_ss0`: поиск слабых мест («try to fire peer»), улучшение архитектуры и оценка
     по 5 критериям (0..10 -> детерминированная нормализация в `[0.0, 1.0]`)
   - Условие сходимости: `(satisfaction_claude + satisfaction_antigravity) / 2 > threshold`
   - Финал: `MODEL=1 (Claude)` синтезирует `<final task>` + факты в память,
     затем `MODEL=0 (Antigravity)` реализует `<final task>` (с созданием файлов и ZIP-архива).
2. Гибридный запуск агентов:
   - На локальном ПК владельца (через `local_council_worker.py` или локальный запуск бота):
     реальный `claude` CLI (подписка Claude Code Pro) + официальный `google-antigravity` SDK (`agy` / `google-genai`).
   - В облаке на Render (когда ПК выключен):
     облачный Antigravity (`google-genai` + материализация файлов в ZIP) и облачный Claude/Reviewer
     (`ANTHROPIC_API_KEY` -> `OPENAI_API_KEY` кросс-модельный рецензент -> резервный Gemini-критик).
"""

from __future__ import annotations

import ast
import asyncio
import base64
import datetime
import hashlib
import hmac
import io
import json
import logging
import os
import re
import shutil
import socket
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, TypeVar

import requests
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

AgentName = Literal["antigravity", "claude"]
MODELS: tuple[AgentName, AgentName] = ("antigravity", "claude")
ACTIVE_SESSION_STATUSES = ("queued", "debating", "synthesizing", "implementing")


def model_decide(model_idx: int) -> int:
    """Переключатель активного агента: 1 -> 0, 0 -> 1."""
    if model_idx == 1:
        return 0
    if model_idx == 0:
        return 1
    raise ValueError(f"Invalid MODEL index {model_idx}; expected 0 or 1.")


# ============================================================================
# 1. Структурированные схемы раундов (Pydantic)
# ============================================================================

class CriterionEvaluation(BaseModel):
    name: str = Field(description="Concise name of this domain-critical criterion.")
    score_out_of_10: float = Field(
        description="Strict, calibrated score from 0.0 to 10.0 for the peer's latest proposal on this criterion."
    )
    issues_and_controversies: str = Field(
        description="Concrete flaws, edge cases, risks, or blind spots found on this criterion."
    )
    professional_advice: str = Field(
        description="Specific, actionable senior-specialist fix to elevate this criterion toward 10/10."
    )


class InitialProposalOutput(BaseModel):
    our_goal: str = Field(description="Restatement of the user's core goal (<user prompt>).")
    specialist_role: str = Field(description="Specific senior domain specialist title best suited for this goal.")
    tldr_summary: str = Field(
        description="Crisp 2-3 sentence summary of your proposed architecture in the user's language (for compact Telegram card)."
    )
    what_do_i_think: str = Field(
        description="Comprehensive initial technical/strategic architecture and concrete plan to achieve our_goal."
    )
    proposed_five_criteria: list[str] = Field(
        description="Exactly 5 most important domain-specific evaluation criteria for judging perfection on this goal."
    )
    task_to_peer: str = Field(
        description="Direct adversarial challenge asking the peer agent to find controversies, try to 'fire' you by exposing real flaws, and score across the 5 criteria."
    )


class PeerReviewOutput(BaseModel):
    our_goal: str = Field(description="Exact user goal (<user prompt>) keeping both agents anchored.")
    specialist_role: str = Field(description="Senior domain specialist persona reviewing the peer's proposal.")
    tldr_summary: str = Field(
        description="Crisp 2-3 sentence summary of your critique and upgraded design in the user's language (for compact Telegram card)."
    )
    controversies_and_fireable_issues: list[str] = Field(
        description="Hard-hitting list of real architectural flaws, edge cases, failure modes, or controversies in the peer's latest idea."
    )
    what_do_i_think: str = Field(
        description="Upgraded, concrete counter-proposal that fixes every identified flaw while preserving strengths."
    )
    five_criteria_scores: list[CriterionEvaluation] = Field(
        description="Evaluation of the peer's latest proposal across the 5 most important criteria (exactly 5 items, each scored 0.0-10.0)."
    )
    task_to_peer: str = Field(
        description="Adversarial challenge to the peer for the next round, pointing out what they must verify or attack in your upgraded proposal."
    )


class FinalTaskSpecOutput(BaseModel):
    our_goal: str = Field(description="The user's original goal.")
    final_task_title: str = Field(description="Crisp title for the converged final task.")
    tldr_summary: str = Field(
        description="Crisp 2-3 sentence summary of the agreed architecture in the user's language."
    )
    executive_blueprint: str = Field(
        description="Unified summary of the agreed architecture after resolving all controversies."
    )
    five_criteria_acceptance_checklist: list[str] = Field(
        description="5 concrete acceptance checks proving all 5 criteria are satisfied."
    )
    final_full_task_prompt: str = Field(
        description="Complete, self-contained, unambiguous implementation specification (<final task>) for MODEL=0 (Antigravity) to execute immediately."
    )
    extracted_user_memories: list[str] = Field(
        description="0 to 5 durable facts/preferences about the user's stack, style, or goals worth remembering in future sessions."
    )


class GeneratedFileItem(BaseModel):
    filepath: str = Field(description="Relative file path inside workspace (e.g. 'app.py', 'src/utils.py', 'README.md').")
    content: str = Field(description="Complete, runnable file content (no TODO placeholders).")


class ImplementationResultOutput(BaseModel):
    our_goal: str = Field(description="The user's original goal.")
    implementation_status: str = Field(description="Status such as 'completed' or 'completed_with_notes'.")
    tldr_summary: str = Field(
        description="Crisp 2-4 sentence summary of what was built/solved in the user's language."
    )
    summary: str = Field(
        description="Clear walkthrough of everything implemented or delivered to satisfy <final task>."
    )
    files_created_or_modified: list[str] = Field(
        description="Relative paths of files created or updated in the workspace (empty if non-code deliverable)."
    )
    generated_files: list[GeneratedFileItem] = Field(
        description="If you do NOT have direct filesystem write tools enabled, put all created files here so the host writes and zips them. Leave empty [] if you already wrote them to disk via tools."
    )
    how_to_run_or_use: str = Field(description="Exact commands or usage guide for the user.")
    criteria_verification_summary: str = Field(
        description="How the final implementation satisfies each of the 5 converged criteria."
    )


def compute_normalized_satisfaction(criteria: list[CriterionEvaluation]) -> float:
    if not criteria:
        return 0.0
    selected = criteria[:5]
    clamped = [max(0.0, min(10.0, float(item.score_out_of_10))) for item in selected]
    return round(sum(clamped) / (10.0 * len(clamped)), 4)


def to_clean_json_schema(model_cls: type[BaseModel]) -> dict[str, Any]:
    """Строгая JSON-схема без default/title, совместимая с Claude CLI --json-schema, agy CLI и OpenAI."""
    raw = model_cls.model_json_schema()

    def _clean(node: Any) -> Any:
        if isinstance(node, dict):
            cleaned: dict[str, Any] = {}
            for k, v in node.items():
                if k in ("title", "default"):
                    continue
                cleaned[k] = _clean(v)
            if cleaned.get("type") == "object" and "properties" in cleaned:
                cleaned.setdefault("additionalProperties", False)
                cleaned["required"] = list(cleaned["properties"].keys())
            return cleaned
        if isinstance(node, list):
            return [_clean(item) for item in node]
        return node

    return _clean(raw)


def extract_json_dict(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Empty response text while extracting JSON.")
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    if fence_match:
        try:
            parsed = json.loads(fence_match.group(1))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, dict):
            return parsed

    raise ValueError(f"Could not extract valid JSON object from output: {text[:400]}")


# ============================================================================
# 2. Промпты протокола взаимной проверки (адаптированы под язык пользователя)
# ============================================================================

ADVERSARIAL_REVIEW_SYSTEM_INSTRUCTIONS = """You are participating in a high-rigor two-agent self-examination protocol between Google Antigravity (MODEL=0) and Claude Code Pro (MODEL=1), orchestrated inside the user's personal assistant Christina.

Your shared mission is to solve the user's goal (<user prompt>) with near-zero blind spots by ruthlessly examining each other's architecture/ideas before final implementation.

LANGUAGE & CLARITY RULE:
- Write all human-readable fields (`tldr_summary`, `what_do_i_think`, `proposed_five_criteria`, `controversies_and_fireable_issues`, `issues_and_controversies`, `professional_advice`, `executive_blueprint`, `summary`, `how_to_run_or_use`, `criteria_verification_summary`) in the SAME language as `<user prompt>` (e.g. Russian if the user wrote in Russian!). Keep code, commands, and file paths accurate.
- Keep `tldr_summary` ultra-concise (2-3 sharp sentences, zero filler) so it fits cleanly on a compact Telegram status card.

CRITICAL RULES FOR HONEST SELF-EXAMINATION (NO SYCOPHANCY):
1. NEVER rubber-stamp or flatter the other agent. Act as a battle-tested Principal/Staff specialist in the exact domain required by `<user prompt>`.
2. Actively hunt for controversies, hidden failure modes, race conditions, security holes, edge cases, bad UX assumptions, or over-engineering — genuinely try to "fire" weak assumptions with concrete evidence.
3. Every critique MUST be paired with a concrete, superior upgrade in `what_do_i_think` so the solution strictly improves each turn.
4. Score strictly across the 5 MOST IMPORTANT domain-specific criteria (0.0 to 10.0 each):
   * < 6.0: Significant architectural flaws or missing core requirements.
   * 6.0 - 7.9: Viable direction, but concrete edge cases or operational risks remain.
   * 8.0 - 8.9: Strong production-grade design with most earlier criticisms resolved.
   * 9.0 - 10.0: Exceptional, battle-ready specification with edge cases explicitly handled.
"""


def build_initial_turn_prompt(
    *,
    agent_name: AgentName,
    peer_name: AgentName,
    goal_prompt: str,
    memories: list[str],
    target_workspace: str | None = None,
) -> str:
    memory_block = ""
    if memories:
        joined = "\n".join(f"- {m}" for m in memories)
        memory_block = f"\nPERSISTENT USER CONTEXT & PREFERENCES:\n{joined}\n"
    ws_note = f"\nTarget implementation workspace: {target_workspace}\n" if target_workspace else ""
    return f"""SESSION START (Turn 1 | Active Agent: {agent_name.upper()} | Peer Agent: {peer_name.upper()})
{memory_block}{ws_note}
our goal: {goal_prompt}

You are going FIRST (sessionstart == 1, satisfaction = null).
1. Adopt the exact senior specialist persona best suited for `our goal`.
2. Provide a sharp 2-3 sentence `tldr_summary` and a concrete, deeply thought-out initial architecture/plan in `what_do_i_think` (in the same language as `our goal`).
3. Define `proposed_five_criteria`: exactly 5 domain-specific evaluation criteria upon which both you and {peer_name.upper()} will judge perfection.
4. In `task_to_peer`, challenge {peer_name.upper()} directly to find controversies, try to "fire" you by exposing real flaws, advise as a domain senior, and score across the 5 criteria.
"""


def build_peer_review_prompt(
    *,
    agent_name: AgentName,
    peer_name: AgentName,
    session_start: int,
    goal_prompt: str,
    history: list[dict[str, Any]],
    previous_satisfaction: float | None,
    threshold: float,
    steering_notes: list[str],
    memories: list[str],
) -> str:
    latest = history[-1]
    sat_display = (
        "null (first peer review)"
        if previous_satisfaction is None
        else f"{previous_satisfaction:.4f} ({previous_satisfaction * 100:.1f}%)"
    )

    transcript_parts: list[str] = []
    for t in history[:-1][-4:]:
        ns = t.get("normalized_satisfaction")
        sat_str = "null" if ns is None else f"{float(ns) * 100:.1f}%"
        transcript_parts.append(
            f"[Turn #{t['turn_number']} - {str(t['agent_name']).upper()} | satisfaction={sat_str}]\n"
            f"Proposal: {str(t.get('what_do_i_think', ''))[:1100]}\n"
            f"Issues raised: {json.dumps((t.get('controversies') or [])[:5], ensure_ascii=False)}"
        )
    prior_digest = "\n\n---\n".join(transcript_parts) if transcript_parts else "(No earlier turns.)"

    criteria_hint = ""
    for t in reversed(history):
        c_scores = t.get("criteria_scores") or []
        raw_out = t.get("raw_output") or {}
        if c_scores:
            names = [c.get("name", "") for c in c_scores if isinstance(c, dict) and c.get("name")]
            if names:
                criteria_hint = f"\nEstablished 5 Criteria: {json.dumps(names, ensure_ascii=False)}\n"
                break
        elif raw_out.get("proposed_five_criteria"):
            criteria_hint = f"\nProposed 5 Criteria: {json.dumps(raw_out['proposed_five_criteria'], ensure_ascii=False)}\n"
            break

    steering_block = (
        "\nLIVE USER STEERING FROM TELEGRAM:\n" + "\n".join(f"- {n}" for n in steering_notes) + "\n"
        if steering_notes
        else ""
    )
    memory_block = (
        "\nPERSISTENT USER CONTEXT:\n" + "\n".join(f"- {m}" for m in memories) + "\n"
        if memories
        else ""
    )

    return f"""SYSTEMPROMPT_ss0 — SELF-EXAMINATION TURN (sessionstart = {session_start})
Active Evaluator: {agent_name.upper()}
Peer Being Examined: {peer_name.upper()}
Convergence Target (average of both agents' normalized satisfaction): > {threshold * 100:.1f}%
{memory_block}{steering_block}{criteria_hint}
=== INPUT PAYLOAD FROM {peer_name.upper()} ===
our goal: {goal_prompt}

{peer_name.upper()}'s latest `what do i think`:
{latest.get("what_do_i_think", "")}

{peer_name.upper()}'s task to you ({agent_name.upper()}):
{latest.get("task_to_peer", "")}

{peer_name.upper()}'s satisfaction score on previous turn: {sat_display}

=== EARLIER DEBATE DIGEST ===
{prior_digest}

=== YOUR MANDATE ({agent_name.upper()}) ===
1. Examine {peer_name.upper()}'s latest proposal as a top domain specialist (respond in the same language as `our goal`).
2. In `controversies_and_fireable_issues`, expose concrete controversies, edge cases, or architectural flaws.
3. In `tldr_summary` (2-3 crisp sentences) and `what_do_i_think`, provide your upgraded, unified design that solves every flaw and preserves everything {peer_name.upper()} got right.
4. In `five_criteria_scores`, evaluate {peer_name.upper()}'s LATEST proposal across EXACTLY 5 domain criteria (0.0 to 10.0 each).
5. In `task_to_peer`, challenge {peer_name.upper()} to scrutinize your upgraded proposal.
"""


def build_final_task_synthesis_prompt(
    *,
    goal_prompt: str,
    history: list[dict[str, Any]],
    satisfaction_antigravity: float | None,
    satisfaction_claude: float | None,
    steering_notes: list[str],
    target_workspace: str,
) -> str:
    turns_dump: list[str] = []
    for t in history[-6:]:
        ns = t.get("normalized_satisfaction")
        sat_txt = "null" if ns is None else f"{float(ns) * 100:.1f}%"
        turns_dump.append(
            f"### Turn #{t['turn_number']} ({str(t['agent_name']).upper()} | Peer Satisfaction={sat_txt})\n"
            f"Proposal:\n{t.get('what_do_i_think', '')}\n"
            f"Controversies: {json.dumps(t.get('controversies') or [], ensure_ascii=False)}"
        )
    steering_block = (
        "\nUSER STEERING CONSTRAINTS:\n" + "\n".join(f"- {n}" for n in steering_notes) + "\n"
        if steering_notes
        else ""
    )
    sat_a = f"{(satisfaction_antigravity or 0.0) * 100:.1f}%"
    sat_c = f"{(satisfaction_claude or 0.0) * 100:.1f}%"

    return f"""CONVERGENCE ACHIEVED! (Antigravity Satisfaction: {sat_a} | Claude Satisfaction: {sat_c})

our goal: {goal_prompt}
{steering_block}
Target Workspace for Implementation: {target_workspace}

=== CONVERGED DEBATE TRANSCRIPT ===
{chr(10).join(turns_dump)}

=== YOUR ROLE (MODEL=1: CLAUDE — FINAL FULL TASK ARCHITECT) ===
Synthesize the agreed-upon architecture from both Claude and Antigravity into the definitive `<final task>` specification so MODEL=0 (Antigravity) can implement it cleanly in one pass (write explanations in the language of `our goal`):
1. Bake every resolved controversy and all 5 domain criteria into `final_full_task_prompt`.
2. Specify concrete file structure, modules, schemas, edge-case handling, and verification steps if code is involved, OR complete deliverable sections if analytical/strategic.
3. Extract 0-5 durable user preferences or project facts in `extracted_user_memories`.
"""


def build_final_implementation_prompt(
    *,
    goal_prompt: str,
    final_task_data: dict[str, Any],
    target_workspace: str,
    has_direct_fs_tools: bool,
) -> str:
    checklist = "\n".join(
        f"- {item}" for item in (final_task_data.get("five_criteria_acceptance_checklist") or [])
    )
    if has_direct_fs_tools:
        mode_instruction = (
            f"You have full workspace write/command tools enabled inside `{target_workspace}`. "
            "Create the real, working files and tests directly inside that directory (no TODO stubs), "
            "verify your work, list every created/modified relative path in `files_created_or_modified`, "
            "and leave `generated_files` as empty list `[]`."
        )
    else:
        mode_instruction = (
            "You are running in API/cloud mode without direct shell tools. "
            "If the goal requires code, scripts, configs, or markdown documents, return EVERY complete, runnable file "
            "inside `generated_files` (`[{filepath, content}]`, relative paths, zero TODO placeholders) AND list their paths "
            "in `files_created_or_modified` — the host will materialize them on disk, syntax-check them, and send a `.zip` archive to the user! "
            "If the goal is purely analytical/text, put the complete answer in `summary` and leave `generated_files` empty."
        )

    return f"""FINAL EXECUTION PHASE — IMPLEMENT THE CONVERGED <final task>

our goal: {goal_prompt}
Final Task Title: {final_task_data.get("final_task_title", "")}
Target Workspace Directory: {target_workspace}

=== EXECUTIVE BLUEPRINT ===
{final_task_data.get("executive_blueprint", "")}

=== 5-CRITERIA ACCEPTANCE CHECKLIST ===
{checklist}

=== FULL <final task> SPECIFICATION FROM MODEL=1 (CLAUDE) ===
{final_task_data.get("final_full_task_prompt", "")}

=== EXECUTION INSTRUCTIONS FOR MODEL=0 (ANTIGRAVITY) ===
Write `tldr_summary`, `summary`, `how_to_run_or_use`, and `criteria_verification_summary` in the same language as `our goal`.
{mode_instruction}
"""


# ============================================================================
# 3. Утилиты обнаружения CLI, материализации файлов, ZIP и HMAC-подписи моста
# ============================================================================

def resolve_claude_cli_path() -> str | None:
    custom = (os.getenv("CLAUDE_CLI_PATH") or "").strip()
    if custom and Path(custom).exists():
        return custom
    found = shutil.which("claude")
    if found:
        return found
    candidates = [
        Path.home() / ".local" / "bin" / "claude.exe",
        Path.home() / ".local" / "bin" / "claude",
        Path(os.environ.get("APPDATA", "")) / "npm" / "claude.cmd",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def resolve_agy_cli_path() -> str | None:
    custom = (os.getenv("AGY_CLI_PATH") or "").strip()
    if custom and Path(custom).exists():
        return custom
    found = shutil.which("agy")
    if found:
        return found
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe",
        Path.home() / ".local" / "bin" / "agy",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def is_antigravity_sdk_installed() -> bool:
    try:
        import google.antigravity  # noqa: F401
        return True
    except Exception:
        return False


def materialize_generated_files(workspace_dir: str, items: list[GeneratedFileItem]) -> list[str]:
    """Безопасно записывает `generated_files` внутри `workspace_dir` с проверкой синтаксиса Python."""
    if not items:
        return []
    root = Path(workspace_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for item in items:
        rel_raw = (item.filepath or "").strip().replace("\\", "/").lstrip("/")
        if not rel_raw or ".." in rel_raw.split("/") or rel_raw.startswith(".env"):
            continue
        target = (root / rel_raw).resolve()
        if root != target and root not in target.parents:
            continue
        content = (item.content or "").replace("\r\n", "\n")
        if target.suffix == ".py":
            try:
                ast.parse(content, filename=rel_raw)
            except SyntaxError as exc:
                logger.warning("Syntax warning in generated file %s: %s", rel_raw, exc)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        written.append(rel_raw)
    return written


_ZIP_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".pytest_cache", ".mypy_cache"}
_ZIP_SKIP_FILES = {".env", "credentials.json", "token.json", "test.db"}


def pack_workspace_files_to_zip_b64(
    workspace_dir: str | None,
    only_rel_paths: list[str] | None = None,
    max_zip_bytes: int = 3_500_000,
) -> tuple[str | None, list[str]]:
    """Упаковывает созданные файлы workspace в base64 ZIP (<= 3.5 МБ) для отправки в Telegram."""
    if not workspace_dir:
        return None, []
    root = Path(workspace_dir)
    if not root.exists() or not root.is_dir():
        return None, []
    root = root.resolve()

    candidates: list[tuple[str, Path]] = []
    if only_rel_paths:
        for rel in only_rel_paths:
            clean_rel = (rel or "").strip().replace("\\", "/").lstrip("/")
            if not clean_rel or ".." in clean_rel.split("/"):
                continue
            p = (root / clean_rel).resolve()
            if p.exists() and p.is_file() and root in p.parents and p.name not in _ZIP_SKIP_FILES:
                if p.stat().st_size <= 2_000_000:
                    candidates.append((clean_rel, p))

    if not candidates:
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            rel_parts = p.relative_to(root).parts
            if any(part in _ZIP_SKIP_DIRS for part in rel_parts):
                continue
            if p.name in _ZIP_SKIP_FILES or p.name.endswith((".pyc", ".session")):
                continue
            if p.stat().st_size > 2_000_000:
                continue
            candidates.append((p.relative_to(root).as_posix(), p))

    if not candidates:
        return None, []

    buf = io.BytesIO()
    packed_names: list[str] = []
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_name, path_obj in candidates[:80]:
            zf.write(path_obj, arcname=rel_name)
            packed_names.append(rel_name)
            if buf.tell() > max_zip_bytes:
                break

    raw_bytes = buf.getvalue()
    if not raw_bytes or len(raw_bytes) > max_zip_bytes:
        return None, packed_names
    return base64.b64encode(raw_bytes).decode("ascii"), packed_names


def _get_bridge_secret() -> str:
    for key in ("COUNCIL_WORKER_SECRET", "SECRETS_ENCRYPTION_KEY", "BOT_TOKEN"):
        val = (os.getenv(key) or "").strip()
        if val:
            return val
    try:
        from env import SECRETS_ENCRYPTION_KEY, BOT_TOKEN
        return (SECRETS_ENCRYPTION_KEY or BOT_TOKEN or "christina-council-default-secret").strip()
    except Exception:
        return "christina-council-default-secret"


def sign_worker_payload(raw_body: bytes, timestamp_str: str | None = None) -> tuple[str, str]:
    ts = timestamp_str or str(int(time.time()))
    secret = _get_bridge_secret().encode("utf-8")
    msg = ts.encode("utf-8") + b"." + (raw_body or b"")
    sig = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    return ts, sig


def verify_worker_payload(raw_body: bytes, timestamp_str: str | None, signature: str | None, max_skew_sec: int = 300) -> bool:
    if not timestamp_str or not signature:
        return False
    try:
        ts_int = int(timestamp_str)
    except ValueError:
        return False
    if abs(int(time.time()) - ts_int) > max_skew_sec:
        return False
    _, expected = sign_worker_payload(raw_body, timestamp_str)
    return hmac.compare_digest(expected, signature.strip())


# ============================================================================
# 4. Адаптеры агентов: Antigravity (MODEL=0) и Claude Code / Cloud (MODEL=1)
# ============================================================================

class AntigravityHybridAdapter:
    """MODEL=0: локальный `google-antigravity` SDK / `agy` CLI ИЛИ облачный `google-genai`."""

    name: AgentName = "antigravity"

    def __init__(self, prefer_local_sdk: bool = True, timeout_sec: int = 420) -> None:
        self.prefer_local_sdk = prefer_local_sdk
        self.timeout_sec = timeout_sec

    def _gemini_key(self) -> str:
        k = (os.getenv("GEMINI_API_KEY") or "").strip()
        if k:
            return k
        try:
            from env import GEMINI_API_KEY
            return (GEMINI_API_KEY or "").strip()
        except Exception:
            return ""

    def health_check(self) -> dict[str, Any]:
        has_key = bool(self._gemini_key())
        sdk_ok = is_antigravity_sdk_installed()
        agy_cli = resolve_agy_cli_path()
        if self.prefer_local_sdk and sdk_ok and has_key:
            backend = "agy-sdk"
            ready = True
        elif self.prefer_local_sdk and agy_cli and not has_key:
            backend = "agy-cli"
            ready = True
        else:
            backend = "gemini-cloud"
            ready = has_key
        return {
            "agent": "antigravity",
            "selected_backend": backend,
            "sdk_installed": sdk_ok,
            "agy_cli_path": agy_cli,
            "gemini_api_key_present": has_key,
            "ready": ready,
        }

    def has_direct_fs_tools(self) -> bool:
        h = self.health_check()
        return h["selected_backend"] in ("agy-sdk", "agy-cli")

    async def run_structured_turn(
        self,
        *,
        prompt: str,
        system_instructions: str,
        schema_cls: type[T],
        workspace_dir: str | None = None,
        enable_workspace_writes: bool = False,
    ) -> tuple[T, str]:
        h = self.health_check()
        backend = h["selected_backend"]

        if backend == "agy-sdk":
            try:
                out = await self._run_via_antigravity_sdk(
                    prompt=prompt,
                    system_instructions=system_instructions,
                    schema_cls=schema_cls,
                    workspace_dir=workspace_dir,
                    enable_workspace_writes=enable_workspace_writes,
                )
                return out, "Antigravity SDK (Local)"
            except Exception as sdk_err:
                logger.warning("google-antigravity SDK error (%s); falling back to google-genai.", sdk_err)

        if backend == "agy-cli":
            try:
                out = await self._run_via_agy_cli(
                    prompt=prompt,
                    system_instructions=system_instructions,
                    schema_cls=schema_cls,
                    workspace_dir=workspace_dir,
                    enable_workspace_writes=enable_workspace_writes,
                )
                return out, "Antigravity CLI (Local)"
            except Exception as cli_err:
                logger.warning("agy CLI error (%s); falling back to google-genai.", cli_err)

        out, model_used = await asyncio.to_thread(
            self._run_via_genai_sync,
            prompt,
            system_instructions,
            schema_cls,
            workspace_dir,
            enable_workspace_writes,
        )
        return out, f"Antigravity ({model_used})"

    async def _run_via_antigravity_sdk(
        self,
        *,
        prompt: str,
        system_instructions: str,
        schema_cls: type[T],
        workspace_dir: str | None,
        enable_workspace_writes: bool,
    ) -> T:
        from google.antigravity import Agent, BuiltinTools, CapabilitiesConfig, LocalAgentConfig
        from google.antigravity.hooks import policy

        api_key = self._gemini_key() or None
        workspaces: list[str] | None = None
        if workspace_dir:
            ws_path = Path(workspace_dir).resolve()
            ws_path.mkdir(parents=True, exist_ok=True)
            workspaces = [str(ws_path)]

        if enable_workspace_writes and workspaces:
            capabilities = CapabilitiesConfig(
                enable_subagents=False,
                disabled_tools=[
                    BuiltinTools.ASK_QUESTION,
                    BuiltinTools.SCHEDULE,
                    BuiltinTools.RUN_WORKFLOW,
                ],
            )
            policies = [policy.workspace_only(workspaces), policy.allow_all()]
        else:
            capabilities = CapabilitiesConfig(
                enable_subagents=False,
                disabled_tools=[
                    BuiltinTools.ASK_QUESTION,
                    BuiltinTools.SCHEDULE,
                    BuiltinTools.CREATE_FILE,
                    BuiltinTools.EDIT_FILE,
                    BuiltinTools.RUN_COMMAND,
                    BuiltinTools.GENERATE_IMAGE,
                    BuiltinTools.RUN_WORKFLOW,
                ],
            )
            policies = [policy.allow_all()]

        cfg_kwargs: dict[str, Any] = {
            "system_instructions": system_instructions,
            "capabilities": capabilities,
            "policies": policies,
            "response_schema": schema_cls,
        }
        if api_key:
            cfg_kwargs["api_key"] = api_key
        if workspaces:
            cfg_kwargs["workspaces"] = workspaces
        agy_model = (os.getenv("ANTIGRAVITY_MODEL") or "").strip()
        if agy_model:
            cfg_kwargs["model"] = agy_model

        config = LocalAgentConfig(**cfg_kwargs)

        async def _invoke() -> T:
            async with Agent(config) as agent:
                response = await agent.chat(prompt)
                payload = await response.structured_output()
                if payload is not None:
                    parsed_obj = schema_cls.model_validate(payload)
                else:
                    raw_text = await response.text()
                    parsed_obj = schema_cls.model_validate(extract_json_dict(raw_text))
                if (
                    enable_workspace_writes
                    and workspace_dir
                    and isinstance(parsed_obj, ImplementationResultOutput)
                    and parsed_obj.generated_files
                ):
                    written = materialize_generated_files(workspace_dir, parsed_obj.generated_files)
                    for w in written:
                        if w not in parsed_obj.files_created_or_modified:
                            parsed_obj.files_created_or_modified.append(w)
                return parsed_obj

        return await asyncio.wait_for(_invoke(), timeout=float(self.timeout_sec))

    async def _run_via_agy_cli(
        self,
        *,
        prompt: str,
        system_instructions: str,
        schema_cls: type[T],
        workspace_dir: str | None,
        enable_workspace_writes: bool,
    ) -> T:
        agy_bin = resolve_agy_cli_path()
        if not agy_bin:
            raise RuntimeError("agy CLI not found.")
        schema_json = json.dumps(to_clean_json_schema(schema_cls), separators=(",", ":"))
        full_prompt = f"{system_instructions}\n\n{prompt}"
        cmd = [agy_bin, "-p", "--output-format", "json", "--json-schema", schema_json]
        if enable_workspace_writes:
            cmd.append("--dangerously-skip-permissions")
        agy_model = (os.getenv("ANTIGRAVITY_MODEL") or "").strip()
        if agy_model:
            cmd.extend(["--model", agy_model])

        cwd = None
        if workspace_dir:
            ws = Path(workspace_dir).resolve()
            ws.mkdir(parents=True, exist_ok=True)
            cwd = str(ws)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
        )
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(input=full_prompt.encode("utf-8")),
            timeout=float(self.timeout_sec),
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"agy CLI failed ({proc.returncode}): {stderr_b.decode('utf-8', 'replace')[:400]}"
            )
        envelope = extract_json_dict(stdout_b.decode("utf-8", errors="replace"))
        if isinstance(envelope.get("structured_output"), dict):
            return schema_cls.model_validate(envelope["structured_output"])
        if isinstance(envelope.get("response"), str):
            return schema_cls.model_validate(extract_json_dict(envelope["response"]))
        return schema_cls.model_validate(envelope)

    def _run_via_genai_sync(
        self,
        prompt: str,
        system_instructions: str,
        schema_cls: type[T],
        workspace_dir: str | None,
        enable_workspace_writes: bool,
    ) -> tuple[T, str]:
        from google import genai
        from google.genai import types

        api_key = self._gemini_key()
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured for Antigravity.")
        gclient = genai.Client(api_key=api_key)

        candidates: list[str] = []
        for m in (
            (os.getenv("ANTIGRAVITY_MODEL") or "").strip(),
            (os.getenv("GEMINI_MODEL") or "").strip(),
            "gemini-3.8-flash",
            "gemini-3.7-flash",
            "gemini-3.5-flash",
            "gemini-3.5-flash-lite",
        ):
            if m and m not in candidates:
                candidates.append(m)

        last_err: Exception | None = None
        for model_name in candidates:
            try:
                resp = gclient.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instructions,
                        response_mime_type="application/json",
                        response_schema=schema_cls,
                        temperature=0.2,
                    ),
                )
                parsed_obj = schema_cls.model_validate_json(resp.text or "{}")
                if (
                    enable_workspace_writes
                    and workspace_dir
                    and isinstance(parsed_obj, ImplementationResultOutput)
                    and parsed_obj.generated_files
                ):
                    written = materialize_generated_files(workspace_dir, parsed_obj.generated_files)
                    for w in written:
                        if w not in parsed_obj.files_created_or_modified:
                            parsed_obj.files_created_or_modified.append(w)
                return parsed_obj, model_name
            except Exception as exc:
                last_err = exc
                logger.warning("[Council Antigravity] model %s failed (%s), trying next...", model_name, exc)

        raise RuntimeError(f"All Gemini models failed for Antigravity turn: {last_err}")


class ClaudeHybridAdapter:
    """MODEL=1: реальный `claude` CLI (Pro подписка на ПК) -> Anthropic API -> OpenAI кросс-модельный фоллбек."""

    name: AgentName = "claude"

    def __init__(self, allow_cli: bool = True, timeout_sec: int = 420) -> None:
        self.allow_cli = allow_cli
        self.timeout_sec = timeout_sec

    def _anthropic_key(self) -> str:
        return (os.getenv("ANTHROPIC_API_KEY") or os.getenv("CLAUDE_API_KEY") or "").strip()

    def _openai_key(self) -> str:
        return (os.getenv("OPENAI_API_KEY") or "").strip()

    def _gemini_key(self) -> str:
        k = (os.getenv("GEMINI_API_KEY") or "").strip()
        if k:
            return k
        try:
            from env import GEMINI_API_KEY
            return (GEMINI_API_KEY or "").strip()
        except Exception:
            return ""

    def health_check(self) -> dict[str, Any]:
        cli_bin = resolve_claude_cli_path() if self.allow_cli else None
        has_anth = bool(self._anthropic_key())
        has_oai = bool(self._openai_key())
        has_gem = bool(self._gemini_key())

        if cli_bin:
            backend = "claude-cli"
            ready = True
        elif has_anth:
            backend = "anthropic-api"
            ready = True
        elif has_oai:
            backend = "openai-cloud-fallback"
            ready = True
        elif has_gem:
            backend = "gemini-critic-fallback"
            ready = True
        else:
            backend = "unconfigured"
            ready = False

        return {
            "agent": "claude",
            "selected_backend": backend,
            "claude_cli_path": cli_bin,
            "anthropic_api_key_present": has_anth,
            "openai_fallback_present": has_oai,
            "ready": ready,
        }

    async def run_structured_turn(
        self,
        *,
        prompt: str,
        system_instructions: str,
        schema_cls: type[T],
        workspace_dir: str | None = None,
        enable_workspace_writes: bool = False,
    ) -> tuple[T, str]:
        cli_bin = resolve_claude_cli_path() if self.allow_cli else None
        if cli_bin:
            out = await self._run_via_claude_cli(
                claude_bin=cli_bin,
                prompt=prompt,
                system_instructions=system_instructions,
                schema_cls=schema_cls,
                workspace_dir=workspace_dir,
                enable_workspace_writes=enable_workspace_writes,
            )
            return out, "Claude Code Pro CLI"

        if self._anthropic_key():
            try:
                out, m = await asyncio.to_thread(
                    self._run_via_anthropic_api_sync,
                    prompt,
                    system_instructions,
                    schema_cls,
                )
                return out, f"Claude API ({m})"
            except Exception as anth_err:
                logger.warning("Anthropic API failed (%s), checking cloud fallback...", anth_err)

        if self._openai_key():
            try:
                out, m = await asyncio.to_thread(
                    self._run_via_openai_fallback_sync,
                    prompt,
                    system_instructions,
                    schema_cls,
                )
                return out, f"Cloud Reviewer ({m})"
            except Exception as oai_err:
                logger.warning("OpenAI cloud fallback failed (%s), falling back to Gemini critic...", oai_err)

        if self._gemini_key():
            out, m = await asyncio.to_thread(
                self._run_via_gemini_critic_fallback_sync,
                prompt,
                system_instructions,
                schema_cls,
            )
            return out, f"Cloud Critic ({m})"

        raise RuntimeError(
            "Claude backend unavailable: запусти локальный воркер на ПК (`start_council_worker.ps1`) "
            "или добавь `ANTHROPIC_API_KEY` на Render."
        )

    async def _run_via_claude_cli(
        self,
        *,
        claude_bin: str,
        prompt: str,
        system_instructions: str,
        schema_cls: type[T],
        workspace_dir: str | None,
        enable_workspace_writes: bool,
    ) -> T:
        clean_schema = to_clean_json_schema(schema_cls)
        schema_str = json.dumps(clean_schema, separators=(",", ":"))

        cwd = None
        if workspace_dir:
            ws_path = Path(workspace_dir).resolve()
            ws_path.mkdir(parents=True, exist_ok=True)
            cwd = str(ws_path)

        env = dict(os.environ)
        for key in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT"):
            env.pop(key, None)

        base_cmd = [
            claude_bin,
            "-p",
            "--output-format",
            "json",
            "--no-session-persistence",
            "--system-prompt",
            system_instructions,
        ]
        if enable_workspace_writes:
            base_cmd.extend(["--permission-mode", "acceptEdits"])
        else:
            base_cmd.extend(["--permission-mode", "plan"])

        claude_model = (os.getenv("CLAUDE_MODEL") or "").strip()
        if claude_model:
            base_cmd.extend(["--model", claude_model])

        cmd_with_schema = [*base_cmd, "--json-schema", schema_str]
        try:
            return await self._invoke_claude_proc(
                cmd=cmd_with_schema,
                prompt=prompt,
                schema_cls=schema_cls,
                cwd=cwd,
                env=env,
            )
        except Exception as first_err:
            logger.warning("Claude CLI --json-schema issue (%s); retrying with inline schema.", first_err)
            fallback_prompt = (
                f"{prompt}\n\n"
                "IMPORTANT: Respond ONLY with a valid JSON object matching this exact JSON Schema "
                "(no markdown fences, no commentary outside JSON):\n"
                f"{json.dumps(clean_schema, indent=2)}"
            )
            return await self._invoke_claude_proc(
                cmd=base_cmd,
                prompt=fallback_prompt,
                schema_cls=schema_cls,
                cwd=cwd,
                env=env,
            )

    async def _invoke_claude_proc(
        self,
        *,
        cmd: list[str],
        prompt: str,
        schema_cls: type[T],
        cwd: str | None,
        env: dict[str, str],
    ) -> T:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(input=prompt.encode("utf-8")),
                timeout=float(self.timeout_sec),
            )
        except asyncio.CancelledError:
            try:
                proc.kill()
            except Exception:
                pass
            raise

        stdout_txt = stdout_b.decode("utf-8", errors="replace").strip()
        stderr_txt = stderr_b.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            raise RuntimeError(f"Claude CLI exited {proc.returncode}: {stderr_txt or stdout_txt[:500]}")

        envelope = extract_json_dict(stdout_txt)
        if envelope.get("is_error") is True:
            raise RuntimeError(f"Claude CLI error: {envelope.get('result') or envelope}")
        if isinstance(envelope.get("structured_output"), dict):
            return schema_cls.model_validate(envelope["structured_output"])
        if isinstance(envelope.get("structured_output"), str):
            return schema_cls.model_validate(extract_json_dict(envelope["structured_output"]))
        if isinstance(envelope.get("result"), dict):
            return schema_cls.model_validate(envelope["result"])
        if isinstance(envelope.get("result"), str) and envelope["result"].strip():
            return schema_cls.model_validate(extract_json_dict(envelope["result"]))
        return schema_cls.model_validate(envelope)

    def _run_via_anthropic_api_sync(
        self,
        prompt: str,
        system_instructions: str,
        schema_cls: type[T],
    ) -> tuple[T, str]:
        api_key = self._anthropic_key()
        model_name = (os.getenv("ANTHROPIC_MODEL") or "claude-sonnet-4-20250514").strip()
        clean_schema = to_clean_json_schema(schema_cls)
        full_user = (
            f"{prompt}\n\n"
            "Respond ONLY with a valid JSON object strictly conforming to this JSON Schema "
            "(no prose outside JSON):\n"
            f"{json.dumps(clean_schema, ensure_ascii=False)}"
        )
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": model_name,
                "max_tokens": 8192,
                "temperature": 0.2,
                "system": system_instructions,
                "messages": [{"role": "user", "content": full_user}],
            },
            timeout=self.timeout_sec,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Anthropic HTTP {resp.status_code}: {resp.text[:350]}")
        data = resp.json()
        blocks = data.get("content") or []
        text = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        return schema_cls.model_validate(extract_json_dict(text)), model_name

    def _run_via_openai_fallback_sync(
        self,
        prompt: str,
        system_instructions: str,
        schema_cls: type[T],
    ) -> tuple[T, str]:
        api_key = self._openai_key()
        model_name = (os.getenv("OPENAI_COUNCIL_MODEL") or "gpt-4o").strip()
        clean_schema = to_clean_json_schema(schema_cls)
        full_user = (
            f"{prompt}\n\n"
            "Return ONLY a valid JSON object matching this exact JSON Schema:\n"
            f"{json.dumps(clean_schema, ensure_ascii=False)}"
        )
        resp = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model_name,
                "temperature": 0.2,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_instructions},
                    {"role": "user", "content": full_user},
                ],
            },
            timeout=self.timeout_sec,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"OpenAI HTTP {resp.status_code}: {resp.text[:350]}")
        content = ((resp.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return schema_cls.model_validate(extract_json_dict(content)), model_name

    def _run_via_gemini_critic_fallback_sync(
        self,
        prompt: str,
        system_instructions: str,
        schema_cls: type[T],
    ) -> tuple[T, str]:
        from google import genai
        from google.genai import types

        gclient = genai.Client(api_key=self._gemini_key())
        critic_sys = (
            "ACT AS MODEL=1 (INDEPENDENT PRINCIPAL REVIEWER / ARCHITECT). "
            "Adopt a contrasting, deeply skeptical Staff-Engineer perspective.\n\n" + system_instructions
        )
        last_err: Exception | None = None
        for model_name in (
            (os.getenv("GEMINI_MODEL") or "").strip(),
            "gemini-3.8-flash",
            "gemini-3.5-flash",
            "gemini-3.5-flash-lite",
        ):
            if not model_name:
                continue
            try:
                resp = gclient.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=critic_sys,
                        response_mime_type="application/json",
                        response_schema=schema_cls,
                        temperature=0.35,
                    ),
                )
                return schema_cls.model_validate_json(resp.text or "{}"), model_name
            except Exception as exc:
                last_err = exc
                logger.warning("[Council Critic] model %s failed (%s), trying next...", model_name, exc)
        raise RuntimeError(f"All Gemini critic models failed: {last_err}")


# ============================================================================
# 5. Синхронные DB-хелперы (ленивый импорт `database`/`models` для совместимости)
# ============================================================================

_tables_ensured = False


def _db_ctx():
    global _tables_ensured
    from database import SessionLocal, engine
    import models

    if not _tables_ensured:
        try:
            models.Base.metadata.create_all(bind=engine)
            _tables_ensured = True
        except Exception:
            pass
    return SessionLocal, models


def _parse_json_safe(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def session_row_to_dict(row) -> dict[str, Any]:
    return {
        "id": row.id,
        "short_id": row.short_id or row.id[:8],
        "telegram_user_id": row.telegram_user_id,
        "telegram_chat_id": row.telegram_chat_id,
        "goal_prompt": row.goal_prompt,
        "status": row.status,
        "exec_target": row.exec_target or "auto",
        "exec_owner": row.exec_owner or "",
        "session_start": int(row.session_start or 0),
        "current_model_idx": int(row.current_model_idx or 0),
        "satisfaction_antigravity": row.satisfaction_antigravity,
        "satisfaction_claude": row.satisfaction_claude,
        "avg_satisfaction": row.avg_satisfaction,
        "threshold": float(row.threshold if row.threshold is not None else 0.85),
        "max_turns": int(row.max_turns if row.max_turns is not None else 8),
        "steering_notes": _parse_json_safe(row.steering_notes_json, []),
        "force_implement": bool(row.force_implement),
        "cancel_requested": bool(row.cancel_requested),
        "final_task": _parse_json_safe(row.final_task_json, None),
        "implementation": _parse_json_safe(row.implementation_json, None),
        "has_artifact_zip": bool(row.artifact_zip_b64),
        "target_workspace": row.target_workspace or "",
        "last_telegram_msg_id": row.last_telegram_msg_id,
        "error_message": row.error_message or "",
        "created_at": row.created_at.isoformat() + "Z" if row.created_at else "",
        "updated_at": row.updated_at.isoformat() + "Z" if row.updated_at else "",
    }


def turn_row_to_dict(row) -> dict[str, Any]:
    return {
        "id": row.id,
        "session_id": row.session_id,
        "turn_number": int(row.turn_number or 0),
        "agent_name": row.agent_name,
        "backend_label": row.backend_label or "",
        "phase": row.phase,
        "specialist_role": row.specialist_role or "",
        "tldr_summary": row.tldr_summary or "",
        "what_do_i_think": row.what_do_i_think or "",
        "controversies": _parse_json_safe(row.controversies_json, []),
        "task_to_peer": row.task_to_peer or "",
        "criteria_scores": _parse_json_safe(row.criteria_scores_json, []),
        "normalized_satisfaction": row.normalized_satisfaction,
        "telegram_message_id": row.telegram_message_id,
        "duration_seconds": row.duration_seconds,
        "raw_output": _parse_json_safe(row.raw_output_json, {}),
        "created_at": row.created_at.isoformat() + "Z" if row.created_at else "",
    }


def get_or_create_council_config_sync(uid: int) -> dict[str, Any]:
    SessionLocal, models = _db_ctx()
    with SessionLocal() as db:
        cfg = db.query(models.CouncilConfig).filter_by(telegram_user_id=int(uid)).first()
        if not cfg:
            cfg = models.CouncilConfig(
                telegram_user_id=int(uid),
                threshold=0.85,
                max_turns=8,
                starting_model_idx=0,
                exec_mode="auto",
                custom_workspace=None,
            )
            db.add(cfg)
            db.commit()
            db.refresh(cfg)
        return {
            "threshold": float(cfg.threshold if cfg.threshold is not None else 0.85),
            "max_turns": int(cfg.max_turns if cfg.max_turns is not None else 8),
            "starting_model_idx": int(cfg.starting_model_idx or 0),
            "exec_mode": (cfg.exec_mode or "auto").strip(),
            "custom_workspace": cfg.custom_workspace or "",
        }


def update_council_config_sync(uid: int, **updates: Any) -> dict[str, Any]:
    SessionLocal, models = _db_ctx()
    with SessionLocal() as db:
        cfg = db.query(models.CouncilConfig).filter_by(telegram_user_id=int(uid)).first()
        if not cfg:
            cfg = models.CouncilConfig(telegram_user_id=int(uid))
            db.add(cfg)
        if "threshold" in updates and updates["threshold"] is not None:
            v = float(updates["threshold"])
            if v > 1.0:
                v /= 100.0
            cfg.threshold = max(0.1, min(0.99, v))
        if "max_turns" in updates and updates["max_turns"] is not None:
            cfg.max_turns = max(2, min(30, int(updates["max_turns"])))
        if "starting_model_idx" in updates and updates["starting_model_idx"] is not None:
            cfg.starting_model_idx = 1 if int(updates["starting_model_idx"]) == 1 else 0
        if "exec_mode" in updates and updates["exec_mode"] in ("auto", "local", "cloud"):
            cfg.exec_mode = updates["exec_mode"]
        if "custom_workspace" in updates:
            cfg.custom_workspace = (updates["custom_workspace"] or "").strip() or None
        cfg.updated_at = datetime.datetime.utcnow()
        db.commit()
    return get_or_create_council_config_sync(uid)


def record_worker_heartbeat_sync(
    worker_id: str,
    hostname: str,
    claude_ready: bool,
    claude_path: str,
    agy_ready: bool,
    agy_backend: str,
    default_workspace: str,
) -> None:
    SessionLocal, models = _db_ctx()
    now = datetime.datetime.utcnow()
    with SessionLocal() as db:
        row = db.query(models.CouncilWorkerHeartbeat).filter_by(worker_id=worker_id).first()
        if not row:
            row = models.CouncilWorkerHeartbeat(worker_id=worker_id)
            db.add(row)
        row.hostname = hostname[:120]
        row.claude_ready = bool(claude_ready)
        row.claude_path = claude_path
        row.agy_ready = bool(agy_ready)
        row.agy_backend = agy_backend
        row.default_workspace = default_workspace
        row.last_heartbeat = now
        db.commit()


def get_online_worker_info_sync(max_age_sec: int = 35) -> dict[str, Any] | None:
    SessionLocal, models = _db_ctx()
    cutoff = datetime.datetime.utcnow() - datetime.timedelta(seconds=max_age_sec)
    with SessionLocal() as db:
        row = (
            db.query(models.CouncilWorkerHeartbeat)
            .filter(models.CouncilWorkerHeartbeat.last_heartbeat >= cutoff)
            .order_by(models.CouncilWorkerHeartbeat.last_heartbeat.desc())
            .first()
        )
        if not row:
            return None
        age = (datetime.datetime.utcnow() - row.last_heartbeat).total_seconds()
        return {
            "online": True,
            "worker_id": row.worker_id,
            "hostname": row.hostname or "PC",
            "claude_ready": bool(row.claude_ready),
            "claude_path": row.claude_path or "",
            "agy_ready": bool(row.agy_ready),
            "agy_backend": row.agy_backend or "",
            "default_workspace": row.default_workspace or "",
            "age_sec": round(max(0.0, age), 1),
        }


def get_active_council_sessions_sync(uid: int | None = None) -> list[dict[str, Any]]:
    SessionLocal, models = _db_ctx()
    with SessionLocal() as db:
        q = db.query(models.CouncilSession).filter(models.CouncilSession.status.in_(ACTIVE_SESSION_STATUSES))
        if uid is not None:
            q = q.filter(models.CouncilSession.telegram_user_id == int(uid))
        rows = q.order_by(models.CouncilSession.created_at.desc()).all()
        return [session_row_to_dict(r) for r in rows]


def list_recent_council_sessions_sync(uid: int, limit: int = 15) -> list[dict[str, Any]]:
    SessionLocal, models = _db_ctx()
    with SessionLocal() as db:
        rows = (
            db.query(models.CouncilSession)
            .filter(models.CouncilSession.telegram_user_id == int(uid))
            .order_by(models.CouncilSession.created_at.desc())
            .limit(limit)
            .all()
        )
        return [session_row_to_dict(r) for r in rows]


def get_council_session_sync(session_id_or_short: str) -> dict[str, Any] | None:
    if not session_id_or_short:
        return None
    SessionLocal, models = _db_ctx()
    key = session_id_or_short.strip()
    with SessionLocal() as db:
        row = db.query(models.CouncilSession).filter_by(id=key).first()
        if not row:
            row = (
                db.query(models.CouncilSession)
                .filter(models.CouncilSession.short_id == key[:8])
                .order_by(models.CouncilSession.created_at.desc())
                .first()
            )
        return session_row_to_dict(row) if row else None


def get_council_artifact_zip_bytes_sync(session_id: str) -> bytes | None:
    SessionLocal, models = _db_ctx()
    with SessionLocal() as db:
        row = db.query(models.CouncilSession).filter_by(id=session_id).first()
        if not row or not row.artifact_zip_b64:
            return None
        try:
            return base64.b64decode(row.artifact_zip_b64)
        except Exception:
            return None


def get_council_turns_sync(session_id: str) -> list[dict[str, Any]]:
    SessionLocal, models = _db_ctx()
    with SessionLocal() as db:
        rows = (
            db.query(models.CouncilTurn)
            .filter_by(session_id=session_id)
            .order_by(models.CouncilTurn.turn_number.asc(), models.CouncilTurn.created_at.asc())
            .all()
        )
        return [turn_row_to_dict(r) for r in rows]


def create_council_session_sync(
    *,
    uid: int,
    chat_id: int | None,
    goal_prompt: str,
    exec_target: str,
    exec_owner: str | None,
    starting_model_idx: int,
    threshold: float,
    max_turns: int,
    target_workspace: str,
    reply_to_msg_id: int | None = None,
    initial_status: str = "queued",
) -> dict[str, Any]:
    SessionLocal, models = _db_ctx()
    sid = str(uuid.uuid4())
    now = datetime.datetime.utcnow()
    with SessionLocal() as db:
        row = models.CouncilSession(
            id=sid,
            short_id=sid[:8],
            telegram_user_id=int(uid),
            telegram_chat_id=int(chat_id) if chat_id is not None else None,
            goal_prompt=goal_prompt.strip(),
            status=initial_status,
            exec_target=exec_target,
            exec_owner=exec_owner,
            session_start=1,
            current_model_idx=starting_model_idx,
            threshold=threshold,
            max_turns=max_turns,
            steering_notes_json="[]",
            force_implement=False,
            cancel_requested=False,
            target_workspace=target_workspace,
            last_telegram_msg_id=reply_to_msg_id,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return session_row_to_dict(row)


def update_council_session_sync(session_id: str, **fields: Any) -> dict[str, Any] | None:
    SessionLocal, models = _db_ctx()
    with SessionLocal() as db:
        row = db.query(models.CouncilSession).filter_by(id=session_id).first()
        if not row:
            return None
        for k, v in fields.items():
            if k == "steering_notes":
                row.steering_notes_json = json.dumps(v or [], ensure_ascii=False)
            elif k == "final_task":
                row.final_task_json = json.dumps(v, ensure_ascii=False) if v is not None else None
            elif k == "implementation":
                row.implementation_json = json.dumps(v, ensure_ascii=False) if v is not None else None
            elif hasattr(row, k):
                setattr(row, k, v)
        row.updated_at = datetime.datetime.utcnow()
        db.commit()
        db.refresh(row)
        return session_row_to_dict(row)


def add_steering_note_sync(session_id: str, note: str) -> dict[str, Any] | None:
    clean = (note or "").strip()
    if not clean:
        return get_council_session_sync(session_id)
    SessionLocal, models = _db_ctx()
    with SessionLocal() as db:
        row = db.query(models.CouncilSession).filter_by(id=session_id).first()
        if not row:
            return None
        notes = _parse_json_safe(row.steering_notes_json, [])
        notes.append(clean)
        row.steering_notes_json = json.dumps(notes, ensure_ascii=False)
        row.updated_at = datetime.datetime.utcnow()
        db.commit()
        db.refresh(row)
        return session_row_to_dict(row)


def claim_queued_session_for_worker_sync(worker_owner: str) -> dict[str, Any] | None:
    """Атомарно забирает следующую queued-сессию для локального ПК-воркера."""
    SessionLocal, models = _db_ctx()
    with SessionLocal() as db:
        row = (
            db.query(models.CouncilSession)
            .filter(
                models.CouncilSession.status == "queued",
                models.CouncilSession.exec_target.in_(("auto", "local")),
                models.CouncilSession.cancel_requested == False,  # noqa: E712
            )
            .order_by(models.CouncilSession.created_at.asc())
            .first()
        )
        if not row:
            return None
        row.status = "debating"
        row.exec_owner = worker_owner
        row.updated_at = datetime.datetime.utcnow()
        db.commit()
        db.refresh(row)
        return session_row_to_dict(row)


def record_council_turn_sync(
    *,
    session_id: str,
    turn_number: int,
    agent_name: str,
    backend_label: str,
    phase: str,
    specialist_role: str,
    tldr_summary: str,
    what_do_i_think: str,
    controversies: list[str],
    task_to_peer: str,
    criteria_scores: list[dict[str, Any]],
    normalized_satisfaction: float | None,
    duration_seconds: float,
    raw_output: dict[str, Any],
    telegram_message_id: int | None = None,
) -> dict[str, Any]:
    SessionLocal, models = _db_ctx()
    tid = str(uuid.uuid4())
    now = datetime.datetime.utcnow()
    with SessionLocal() as db:
        row = models.CouncilTurn(
            id=tid,
            session_id=session_id,
            turn_number=int(turn_number),
            agent_name=agent_name,
            backend_label=backend_label,
            phase=phase,
            specialist_role=(specialist_role or "")[:200],
            tldr_summary=tldr_summary or "",
            what_do_i_think=what_do_i_think or "",
            controversies_json=json.dumps(controversies or [], ensure_ascii=False),
            task_to_peer=task_to_peer or "",
            criteria_scores_json=json.dumps(criteria_scores or [], ensure_ascii=False),
            normalized_satisfaction=normalized_satisfaction,
            telegram_message_id=telegram_message_id,
            duration_seconds=duration_seconds,
            raw_output_json=json.dumps(raw_output or {}, ensure_ascii=False),
            created_at=now,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return turn_row_to_dict(row)


def save_council_memories_sync(uid: int, facts: list[str], source_session_id: str | None = None) -> int:
    cleaned = [f.strip() for f in (facts or []) if f and f.strip()]
    if not cleaned:
        return 0
    SessionLocal, models = _db_ctx()
    now = datetime.datetime.utcnow()
    added = 0
    with SessionLocal() as db:
        existing_rows = (
            db.query(models.CouncilMemory.memory_fact)
            .filter_by(telegram_user_id=int(uid))
            .order_by(models.CouncilMemory.created_at.desc())
            .limit(60)
            .all()
        )
        existing = {r[0] for r in existing_rows if r[0]}
        for fact in cleaned[:8]:
            if fact in existing:
                continue
            db.add(
                models.CouncilMemory(
                    id=str(uuid.uuid4()),
                    telegram_user_id=int(uid),
                    category="preference",
                    memory_fact=fact,
                    source_session_id=source_session_id,
                    created_at=now,
                )
            )
            existing.add(fact)
            added += 1
        if added:
            db.commit()
    return added


def get_council_memories_sync(uid: int, limit: int = 15) -> list[str]:
    SessionLocal, models = _db_ctx()
    with SessionLocal() as db:
        rows = (
            db.query(models.CouncilMemory.memory_fact)
            .filter_by(telegram_user_id=int(uid))
            .order_by(models.CouncilMemory.created_at.desc())
            .limit(limit)
            .all()
        )
        return [str(r[0]) for r in rows if r[0]]


# ============================================================================
# 6. Универсальный асинхронный раннер пайплайна (для Cloud/Local и PC Worker)
# ============================================================================

TurnCallback = Callable[[dict[str, Any], dict[str, Any]], Awaitable[int | None]]
StatePollCallback = Callable[[str], Awaitable[dict[str, Any]]]


async def execute_pipeline_loop(
    *,
    session_dict: dict[str, Any],
    memories: list[str],
    existing_turns: list[dict[str, Any]],
    antigravity: AntigravityHybridAdapter,
    claude: ClaudeHybridAdapter,
    workspace_dir: str,
    on_turn_completed: TurnCallback,
    poll_live_controls: StatePollCallback,
) -> dict[str, Any]:
    """
    Выполняет полный цикл:
    Turn 1 -> Peer Review Loop (пока avg <= threshold и < max_turns) ->
    Claude Final Task Synthesis -> Antigravity Final Implementation -> ZIP упаковка.
    Работает одинаково и внутри Кристины (облако/локально), и внутри `local_council_worker.py`.
    """
    sid = session_dict["id"]
    goal = session_dict["goal_prompt"]
    threshold = float(session_dict.get("threshold") or 0.85)
    max_turns = int(session_dict.get("max_turns") or 8)
    current_idx = int(session_dict.get("current_model_idx") or 0)
    sat_agy: float | None = session_dict.get("satisfaction_antigravity")
    sat_claude: float | None = session_dict.get("satisfaction_claude")
    avg_sat: float | None = session_dict.get("avg_satisfaction")
    status = session_dict.get("status") or "debating"
    if status == "queued":
        status = "debating"

    history: list[dict[str, Any]] = list(existing_turns)
    agents: dict[AgentName, Any] = {"antigravity": antigravity, "claude": claude}

    async def _check_controls() -> tuple[list[str], bool]:
        ctrl = await poll_live_controls(sid)
        if ctrl.get("cancel_requested") or ctrl.get("status") == "cancelled":
            raise asyncio.CancelledError("Cancelled by user.")
        return list(ctrl.get("steering_notes") or []), bool(ctrl.get("force_implement"))

    convergence_reason = ""

    # ------------------------------------------------------------------
    # ФАЗА 1: ВЗАИМНАЯ ПРОВЕРКА (Antigravity <-> Claude)
    # ------------------------------------------------------------------
    if status == "debating":
        if not history:
            await _check_controls()
            first_name = MODELS[current_idx]
            peer_name = MODELS[model_decide(current_idx)]
            t0 = time.perf_counter()
            init_prompt = build_initial_turn_prompt(
                agent_name=first_name,
                peer_name=peer_name,
                goal_prompt=goal,
                memories=memories,
                target_workspace=workspace_dir,
            )
            init_out, backend_lbl = await agents[first_name].run_structured_turn(
                prompt=init_prompt,
                system_instructions=ADVERSARIAL_REVIEW_SYSTEM_INSTRUCTIONS,
                schema_cls=InitialProposalOutput,
                workspace_dir=workspace_dir,
                enable_workspace_writes=False,
            )
            elapsed = round(time.perf_counter() - t0, 2)
            next_idx = model_decide(current_idx)
            current_idx = next_idx

            turn_payload = {
                "turn_number": 1,
                "agent_name": first_name,
                "backend_label": backend_lbl,
                "phase": "initial_proposal",
                "specialist_role": init_out.specialist_role,
                "tldr_summary": init_out.tldr_summary,
                "what_do_i_think": init_out.what_do_i_think,
                "controversies": [],
                "task_to_peer": init_out.task_to_peer,
                "criteria_scores": [],
                "normalized_satisfaction": None,
                "duration_seconds": elapsed,
                "raw_output": init_out.model_dump(),
            }
            sess_upd = {
                "status": "debating",
                "session_start": 1,
                "current_model_idx": current_idx,
                "satisfaction_antigravity": sat_agy,
                "satisfaction_claude": sat_claude,
                "avg_satisfaction": avg_sat,
            }
            msg_id = await on_turn_completed(turn_payload, sess_upd)
            turn_payload["telegram_message_id"] = msg_id
            history.append(turn_payload)

        while True:
            steering_notes, force_imp = await _check_controls()
            if force_imp:
                convergence_reason = "Ручной переход к реализации (Force Implement)"
                status = "synthesizing"
                break

            turn_num = len(history) + 1
            active_name = MODELS[current_idx]
            peer_name = MODELS[model_decide(current_idx)]
            prev_sat = None if len(history) == 1 else history[-1].get("normalized_satisfaction")

            t0 = time.perf_counter()
            rev_prompt = build_peer_review_prompt(
                agent_name=active_name,
                peer_name=peer_name,
                session_start=len(history),
                goal_prompt=goal,
                history=history,
                previous_satisfaction=prev_sat,
                threshold=threshold,
                steering_notes=steering_notes,
                memories=memories,
            )
            rev_out, backend_lbl = await agents[active_name].run_structured_turn(
                prompt=rev_prompt,
                system_instructions=ADVERSARIAL_REVIEW_SYSTEM_INSTRUCTIONS,
                schema_cls=PeerReviewOutput,
                workspace_dir=workspace_dir,
                enable_workspace_writes=False,
            )
            elapsed = round(time.perf_counter() - t0, 2)

            norm_score = compute_normalized_satisfaction(rev_out.five_criteria_scores)
            if active_name == "antigravity":
                sat_agy = norm_score
            else:
                sat_claude = norm_score

            if sat_agy is not None and sat_claude is not None:
                avg_sat = round((sat_claude + sat_agy) / 2.0, 4)

            _, force_after = await _check_controls()
            converged = avg_sat is not None and avg_sat > threshold
            hit_cap = turn_num >= max_turns
            next_idx = model_decide(current_idx)
            current_idx = next_idx

            if converged or hit_cap or force_after:
                if converged:
                    convergence_reason = f"Средний скор {avg_sat * 100:.1f}% > порога {threshold * 100:.1f}%"
                elif force_after:
                    convergence_reason = "Ручной переход к реализации"
                else:
                    convergence_reason = f"Достигнут лимит раундов ({max_turns})"
                status = "synthesizing"

            turn_payload = {
                "turn_number": turn_num,
                "agent_name": active_name,
                "backend_label": backend_lbl,
                "phase": "peer_review",
                "specialist_role": rev_out.specialist_role,
                "tldr_summary": rev_out.tldr_summary,
                "what_do_i_think": rev_out.what_do_i_think,
                "controversies": rev_out.controversies_and_fireable_issues,
                "task_to_peer": rev_out.task_to_peer,
                "criteria_scores": [c.model_dump() for c in rev_out.five_criteria_scores],
                "normalized_satisfaction": norm_score,
                "duration_seconds": elapsed,
                "raw_output": rev_out.model_dump(),
            }
            sess_upd = {
                "status": status,
                "session_start": turn_num,
                "current_model_idx": current_idx,
                "satisfaction_antigravity": sat_agy,
                "satisfaction_claude": sat_claude,
                "avg_satisfaction": avg_sat,
                "convergence_reason": convergence_reason,
            }
            msg_id = await on_turn_completed(turn_payload, sess_upd)
            turn_payload["telegram_message_id"] = msg_id
            history.append(turn_payload)

            if status == "synthesizing":
                break

    # ------------------------------------------------------------------
    # ФАЗА 2: MODEL=1 (CLAUDE) СИНТЕЗИРУЕТ ФИНАЛЬНОЕ ТЗ (<final task>)
    # ------------------------------------------------------------------
    final_task_dict: dict[str, Any] = {}
    existing_ft = next((t for t in history if t.get("phase") == "final_task"), None)
    if existing_ft:
        final_task_dict = existing_ft.get("raw_output") or {}

    if status == "synthesizing":
        steering_notes, _ = await _check_controls()
        t0 = time.perf_counter()
        synth_prompt = build_final_task_synthesis_prompt(
            goal_prompt=goal,
            history=history,
            satisfaction_antigravity=sat_agy,
            satisfaction_claude=sat_claude,
            steering_notes=steering_notes,
            target_workspace=workspace_dir,
        )
        final_out, backend_lbl = await claude.run_structured_turn(
            prompt=synth_prompt,
            system_instructions=ADVERSARIAL_REVIEW_SYSTEM_INSTRUCTIONS,
            schema_cls=FinalTaskSpecOutput,
            workspace_dir=workspace_dir,
            enable_workspace_writes=False,
        )
        elapsed = round(time.perf_counter() - t0, 2)
        final_task_dict = final_out.model_dump()
        status = "implementing"

        turn_payload = {
            "turn_number": len(history) + 1,
            "agent_name": "claude",
            "backend_label": backend_lbl,
            "phase": "final_task",
            "specialist_role": "Final Task Architect (MODEL=1)",
            "tldr_summary": final_out.tldr_summary,
            "what_do_i_think": final_out.final_full_task_prompt,
            "controversies": [],
            "task_to_peer": "Implement <final task> completely.",
            "criteria_scores": [],
            "normalized_satisfaction": sat_claude,
            "duration_seconds": elapsed,
            "raw_output": final_task_dict,
        }
        sess_upd = {
            "status": "implementing",
            "final_task": final_task_dict,
            "extracted_memories": final_out.extracted_user_memories,
        }
        msg_id = await on_turn_completed(turn_payload, sess_upd)
        turn_payload["telegram_message_id"] = msg_id
        history.append(turn_payload)

    # ------------------------------------------------------------------
    # ФАЗА 3: MODEL=0 (ANTIGRAVITY) РЕАЛИЗУЕТ <final task>
    # ------------------------------------------------------------------
    impl_dict: dict[str, Any] = {}
    zip_b64: str | None = None
    packed_files: list[str] = []

    if status == "implementing":
        await _check_controls()
        if not final_task_dict:
            final_task_dict = session_dict.get("final_task") or {
                "final_task_title": "Converged Task",
                "executive_blueprint": goal,
                "five_criteria_acceptance_checklist": [],
                "final_full_task_prompt": goal,
            }

        t0 = time.perf_counter()
        impl_prompt = build_final_implementation_prompt(
            goal_prompt=goal,
            final_task_data=final_task_dict,
            target_workspace=workspace_dir,
            has_direct_fs_tools=antigravity.has_direct_fs_tools(),
        )
        impl_out, backend_lbl = await antigravity.run_structured_turn(
            prompt=impl_prompt,
            system_instructions=(
                "You are Google Antigravity (MODEL=0) executing the converged <final task> "
                "synthesized after rigorous self-examination with Claude Code Pro. "
                "Deliver complete, production-ready work satisfying all 5 criteria, "
                "writing explanations in the language of `our goal`."
            ),
            schema_cls=ImplementationResultOutput,
            workspace_dir=workspace_dir,
            enable_workspace_writes=True,
        )
        elapsed = round(time.perf_counter() - t0, 2)

        zip_b64, packed_files = await asyncio.to_thread(
            pack_workspace_files_to_zip_b64,
            workspace_dir,
            impl_out.files_created_or_modified or None,
        )
        if packed_files and not impl_out.files_created_or_modified:
            impl_out.files_created_or_modified = packed_files

        # Не дублируем огромные тела файлов внутри JSON БД, они уже упакованы в ZIP и записаны на диск
        impl_dict = impl_out.model_dump()
        impl_dict["generated_files"] = [
            {"filepath": g.get("filepath", ""), "size": len(g.get("content", ""))}
            for g in (impl_dict.get("generated_files") or [])
        ]

        turn_payload = {
            "turn_number": len(history) + 1,
            "agent_name": "antigravity",
            "backend_label": backend_lbl,
            "phase": "implementation",
            "specialist_role": "Principal Implementer (MODEL=0)",
            "tldr_summary": impl_out.tldr_summary,
            "what_do_i_think": impl_out.summary,
            "controversies": [],
            "task_to_peer": "",
            "criteria_scores": [],
            "normalized_satisfaction": sat_agy,
            "duration_seconds": elapsed,
            "raw_output": impl_dict,
        }
        sess_upd = {
            "status": "completed",
            "session_start": 0,
            "implementation": impl_dict,
            "artifact_zip_b64": zip_b64,
        }
        await on_turn_completed(turn_payload, sess_upd)

    return {
        "status": "completed",
        "final_task": final_task_dict,
        "implementation": impl_dict,
        "artifact_zip_b64": zip_b64,
        "packed_files": packed_files,
        "workspace_dir": workspace_dir,
    }
