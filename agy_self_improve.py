import ast
import base64
import os
import re
import time
from typing import Literal
import requests
from pydantic import BaseModel, Field
from google import genai
from google.genai import types
from env import GEMINI_API_KEY

DEFAULT_REPO = "altairmurat/telegram_christina"
DEFAULT_BRANCH = "main"

CODE_EXTENSIONS = (".py", ".txt", ".yaml", ".yml", ".json", ".md", "Dockerfile")
IGNORED_PATHS = {
    ".env",
    "credentials.json",
    "token.json",
    "session_cookie.txt",
    "dgist_seen_ids.json",
    "test.db",
}


class CodePatch(BaseModel):
    target: str = Field(
        description="Exact existing code block from the file to be replaced. Include enough surrounding lines to be unique."
    )
    replacement: str = Field(
        description="Complete drop-in replacement code block with exact indentation."
    )


class FileModification(BaseModel):
    filepath: str = Field(
        description="Relative file path in the repository, e.g. 'main.py', 'llm.py', 'dgist_bot_handlers.py'."
    )
    operation: Literal["patch", "create", "overwrite"] = Field(
        description="Use 'patch' for modifying existing files via target/replacement blocks. Use 'create' for new files or 'overwrite' only when rewriting a small file completely."
    )
    patches: list[CodePatch] = Field(
        default_factory=list,
        description="List of search-and-replace patches when operation is 'patch'.",
    )
    full_content: str = Field(
        default="",
        description="Full file content only when operation is 'create' or 'overwrite'.",
    )


class SelfImprovementPlan(BaseModel):
    summary_ru: str = Field(
        description="Подробное и понятное объяснение на русском языке для владельца бота: что именно изменено, в каких файлах и как теперь это работает."
    )
    commit_message: str = Field(
        description="Short, clean git commit message in English describing the change."
    )
    modifications: list[FileModification] = Field(
        description="List of files to modify or create."
    )


def get_github_token() -> str | None:
    """Находит GitHub PAT в переменных окружения (поддерживает любые стандартные имена или префиксы ghp_ / github_pat_)."""
    candidate_keys = (
        "GITHUB_TOKEN",
        "GITHUB_PAT",
        "GH_TOKEN",
        "GITHUB_API_TOKEN",
        "GITHUB_API_KEY",
        "GIT_TOKEN",
        "PAT",
    )
    for k in candidate_keys:
        val = (os.getenv(k) or "").strip().strip('"').strip("'")
        if val:
            return val

    for k, val in os.environ.items():
        v = (val or "").strip().strip('"').strip("'")
        if v.startswith("ghp_") or v.startswith("github_pat_"):
            return v
    return None


def get_repo_info() -> tuple[str, str]:
    repo = (os.getenv("GITHUB_REPO") or DEFAULT_REPO).strip().strip("/")
    if repo.endswith(".git"):
        repo = repo[:-4]
    if "github.com/" in repo:
        repo = repo.split("github.com/", 1)[1].strip("/")
    branch = (os.getenv("GITHUB_BRANCH") or DEFAULT_BRANCH).strip()
    return repo, branch


def _gh_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def fetch_repo_snapshot(token: str, repo: str, branch: str) -> tuple[str, str, dict[str, str]]:
    """Возвращает (head_commit_sha, base_tree_sha, {filepath: content})."""
    headers = _gh_headers(token)
    ref_url = f"https://api.github.com/repos/{repo}/git/ref/heads/{branch}"
    r_ref = requests.get(ref_url, headers=headers, timeout=20)
    if r_ref.status_code != 200:
        raise RuntimeError(
            f"Ошибка доступа к GitHub репозиторию {repo} (ветка {branch}): HTTP {r_ref.status_code} — {r_ref.text[:300]}"
        )
    head_sha = r_ref.json()["object"]["sha"]

    commit_url = f"https://api.github.com/repos/{repo}/git/commits/{head_sha}"
    r_commit = requests.get(commit_url, headers=headers, timeout=20)
    r_commit.raise_for_status()
    base_tree_sha = r_commit.json()["tree"]["sha"]

    tree_url = f"https://api.github.com/repos/{repo}/git/trees/{base_tree_sha}?recursive=1"
    r_tree = requests.get(tree_url, headers=headers, timeout=25)
    r_tree.raise_for_status()
    tree_items = r_tree.json().get("tree", [])

    files: dict[str, str] = {}
    for item in tree_items:
        if item.get("type") != "blob":
            continue
        path = item.get("path", "")
        size = item.get("size", 0)
        if not path or path in IGNORED_PATHS or path.startswith(".") or "/" in path and path.split("/")[0] in ("user_data", "browser_profile", "__pycache__"):
            continue
        if not (path.endswith(CODE_EXTENSIONS) or path == "Dockerfile"):
            continue
        if size > 180_000:
            continue

        blob_url = f"https://api.github.com/repos/{repo}/contents/{path}?ref={head_sha}"
        rb = requests.get(blob_url, headers=headers, timeout=20)
        if rb.status_code == 200:
            data = rb.json()
            if data.get("encoding") == "base64" and data.get("content"):
                try:
                    files[path] = base64.b64decode(data["content"]).decode("utf-8")
                except Exception:
                    pass
    return head_sha, base_tree_sha, files


def _apply_single_patch(content: str, target: str, replacement: str) -> str | None:
    if not target:
        return None
    if target in content:
        return content.replace(target, replacement, 1)

    norm_content = content.replace("\r\n", "\n")
    norm_target = target.replace("\r\n", "\n")
    norm_replacement = replacement.replace("\r\n", "\n")
    if norm_target in norm_content:
        return norm_content.replace(norm_target, norm_replacement, 1)

    # Fallback: сопоставление по строкам без правых пробелов
    c_lines = norm_content.split("\n")
    t_lines = norm_target.strip("\n").split("\n")
    if not t_lines:
        return None
    t_stripped = [ln.rstrip() for ln in t_lines]
    n_t = len(t_stripped)
    for i in range(len(c_lines) - n_t + 1):
        window = [c_lines[i + j].rstrip() for j in range(n_t)]
        if window == t_stripped:
            new_lines = c_lines[:i] + norm_replacement.strip("\n").split("\n") + c_lines[i + n_t :]
            return "\n".join(new_lines)
    return None


def _validate_python_syntax(filepath: str, code: str) -> str | None:
    """Возвращает None если синтаксис корректен, иначе текст ошибки."""
    if not filepath.endswith(".py"):
        return None
    try:
        ast.parse(code, filename=filepath)
        compile(code, filepath, "exec")
        return None
    except SyntaxError as e:
        return f"SyntaxError в {filepath} (строка {e.lineno}): {e.msg}\nТекст строки: {e.text}"
    except Exception as e:
        return f"Ошибка компиляции {filepath}: {e}"


def _build_codebase_prompt(files: dict[str, str]) -> str:
    blocks = []
    # Приоритетный порядок файлов
    priority = [
        "main.py",
        "llm.py",
        "dgist_bot_handlers.py",
        "dgist_monitor.py",
        "everytime_bot_handlers.py",
        "everytime_monitor.py",
        "fal_video.py",
        "google_calendar.py",
        "group_memory.py",
        "models.py",
        "database.py",
        "env.py",
        "requirements.txt",
    ]
    ordered_keys = [k for k in priority if k in files] + [k for k in sorted(files.keys()) if k not in priority]
    for path in ordered_keys:
        blocks.append(f"=== FILE: {path} ===\n{files[path]}\n=== END OF FILE: {path} ===")
    return "\n\n".join(blocks)


# Бюджет контекста: весь репозиторий (~300k+ токенов) не влезает в поминутную квоту
# бесплатного тарифа Gemini (429 RESOURCE_EXHAUSTED), поэтому отправляем только релевантные файлы.
MAX_CONTEXT_CHARS = int(os.getenv("AGY_MAX_CONTEXT_CHARS", "260000") or "260000")  # ≈ 70-80k токенов
MAX_SELECTED_FILES = 12
ALWAYS_INCLUDE = ("models.py", "env.py", "database.py", "requirements.txt")


class FileSelection(BaseModel):
    files: list[str] = Field(
        description="Relative paths of the repository files that must be read or modified to complete the task, most important first."
    )


def _models_to_try() -> list[str]:
    models: list[str] = []
    for m in (
        os.getenv("AGY_MODEL"),
        "gemini-3.8-flash",
        os.getenv("GEMINI_MODEL"),
        "gemini-3.5-flash",
        "gemini-3.5-flash-lite",
        "gemini-flash-latest",
    ):
        m = (m or "").strip()
        if m and m not in models:
            models.append(m)
    return models


def _short_err(e: Exception) -> str:
    s = str(e)
    for code in ("429", "503", "404", "400", "500"):
        if s.startswith(code):
            if code == "429":
                return "429 — превышена квота Gemini (слишком большой запрос или лимит тарифа)"
            if code == "503":
                return "503 — модель перегружена"
            if code == "404":
                return "404 — модель недоступна для этого ключа"
    return s[:200]


def _call_gemini_structured(system_instruction: str, prompt: str, schema):
    """Пробует модели по очереди; при 503/429 делает одну повторную попытку с паузой. Возвращает объект схемы."""
    client = genai.Client(api_key=GEMINI_API_KEY)
    errors: list[str] = []
    for model_name in _models_to_try():
        for attempt in range(2):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        response_mime_type="application/json",
                        response_schema=schema,
                        temperature=0.1,
                    ),
                )
                if not resp.text:
                    raise RuntimeError("пустой ответ модели (возможно, обрезан по лимиту вывода)")
                return schema.model_validate_json(resp.text)
            except Exception as e:
                msg = str(e)
                print(f"[AGY] Модель {model_name} (попытка {attempt + 1}) вернула ошибку: {msg[:500]}")
                if attempt == 0 and (msg.startswith("503") or msg.startswith("429")):
                    time.sleep(8)
                    continue
                errors.append(f"• {model_name}: {_short_err(e)}")
                break
    raise RuntimeError("Не удалось сгенерировать изменения кода через Gemini:\n" + "\n".join(errors))


def _call_gemini_coder(system_instruction: str, prompt: str) -> SelfImprovementPlan:
    return _call_gemini_structured(system_instruction, prompt, SelfImprovementPlan)


def _build_repo_index(files: dict[str, str]) -> str:
    """Краткое оглавление репозитория: путь, размер и имена верхнеуровневых функций/классов."""
    lines = []
    for path in sorted(files):
        content = files[path]
        names: list[str] = []
        if path.endswith(".py"):
            try:
                tree = ast.parse(content)
                names = [
                    n.name for n in tree.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                ]
            except SyntaxError:
                pass
        extra = f" — {', '.join(names[:40])}" if names else ""
        lines.append(f"{path} ({len(content.splitlines())} строк){extra}")
    return "\n".join(lines)


def _select_relevant_files(user_instruction: str, files: dict[str, str]) -> dict[str, str]:
    """Отбирает файлы для контекста так, чтобы запрос уложился в MAX_CONTEXT_CHARS."""
    total = sum(len(c) for c in files.values())
    if total <= MAX_CONTEXT_CHARS:
        return files

    chosen: list[str] = []
    try:
        selection = _call_gemini_structured(
            "Ты помогаешь ИИ-разработчику выбрать файлы репозитория Telegram-бота, нужные для задачи.",
            (
                f"ЗАДАЧА:\n{user_instruction}\n\n"
                f"ОГЛАВЛЕНИЕ РЕПОЗИТОРИЯ:\n{_build_repo_index(files)}\n\n"
                f"Выбери не больше {MAX_SELECTED_FILES} файлов, которые нужно прочитать или изменить. "
                "Новые файлы, которых ещё нет, не указывай."
            ),
            FileSelection,
        )
        chosen = [p.strip().lstrip("./") for p in selection.files]
    except Exception as e:
        print(f"[AGY] Не удалось отобрать файлы через Gemini, использую эвристику: {e}")

    # Эвристика на случай сбоя отбора: файлы, упомянутые в задаче, + main.py
    if not chosen:
        low = user_instruction.lower()
        chosen = [p for p in files if p.lower() in low or p.rsplit(".", 1)[0].lower() in low]
        chosen.append("main.py")

    selected: dict[str, str] = {}
    budget = MAX_CONTEXT_CHARS
    for path in [*chosen[:MAX_SELECTED_FILES], *ALWAYS_INCLUDE]:
        if path in files and path not in selected and len(files[path]) <= budget:
            selected[path] = files[path]
            budget -= len(files[path])
    return selected or {"main.py": files.get("main.py", "")}


def push_commit_to_github(
    token: str,
    repo: str,
    branch: str,
    base_commit_sha: str,
    base_tree_sha: str,
    modified_files: dict[str, str],
    commit_message: str,
) -> str:
    headers = _gh_headers(token)
    tree_elements = []
    for filepath, content in modified_files.items():
        tree_elements.append(
            {
                "path": filepath,
                "mode": "100644",
                "type": "blob",
                "content": content,
            }
        )

    r_new_tree = requests.post(
        f"https://api.github.com/repos/{repo}/git/trees",
        headers=headers,
        json={"base_tree": base_tree_sha, "tree": tree_elements},
        timeout=30,
    )
    if r_new_tree.status_code not in (200, 201):
        raise RuntimeError(f"Ошибка создания Git tree: {r_new_tree.status_code} {r_new_tree.text[:300]}")
    new_tree_sha = r_new_tree.json()["sha"]

    r_new_commit = requests.post(
        f"https://api.github.com/repos/{repo}/git/commits",
        headers=headers,
        json={
            "message": f"[Antigravity Auto] {commit_message}",
            "tree": new_tree_sha,
            "parents": [base_commit_sha],
        },
        timeout=30,
    )
    if r_new_commit.status_code not in (200, 201):
        raise RuntimeError(f"Ошибка создания Git commit: {r_new_commit.status_code} {r_new_commit.text[:300]}")
    new_commit_sha = r_new_commit.json()["sha"]

    r_update_ref = requests.patch(
        f"https://api.github.com/repos/{repo}/git/refs/heads/{branch}",
        headers=headers,
        json={"sha": new_commit_sha, "force": False},
        timeout=30,
    )
    if r_update_ref.status_code != 200:
        raise RuntimeError(f"Ошибка обновления ветки {branch}: {r_update_ref.status_code} {r_update_ref.text[:300]}")
    return new_commit_sha


def rollback_github_branch(target_commit_sha: str) -> dict:
    """Откатывает ветку на указанный SHA коммита (создавая новый коммит с деревом от старого коммита, без force-push)."""
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", (target_commit_sha or "").strip()):
        raise ValueError(f"Некорректный SHA коммита: {target_commit_sha!r}")
    target_commit_sha = target_commit_sha.strip()
    token = get_github_token()
    if not token:
        raise RuntimeError("Не найден GitHub токен в переменных окружения.")
    repo, branch = get_repo_info()
    headers = _gh_headers(token)

    # Получаем текущий HEAD
    r_ref = requests.get(f"https://api.github.com/repos/{repo}/git/ref/heads/{branch}", headers=headers, timeout=20)
    r_ref.raise_for_status()
    current_head_sha = r_ref.json()["object"]["sha"]

    # Получаем tree целевого коммита, к которому откатываемся
    r_target = requests.get(
        f"https://api.github.com/repos/{repo}/git/commits/{target_commit_sha}", headers=headers, timeout=20
    )
    r_target.raise_for_status()
    target_tree_sha = r_target.json()["tree"]["sha"]

    # Создаём коммит отката поверх текущего HEAD с деревом target_tree_sha
    r_revert_commit = requests.post(
        f"https://api.github.com/repos/{repo}/git/commits",
        headers=headers,
        json={
            "message": f"[Antigravity Rollback] Revert to {target_commit_sha[:7]}",
            "tree": target_tree_sha,
            "parents": [current_head_sha],
        },
        timeout=25,
    )
    r_revert_commit.raise_for_status()
    new_sha = r_revert_commit.json()["sha"]

    r_upd = requests.patch(
        f"https://api.github.com/repos/{repo}/git/refs/heads/{branch}",
        headers=headers,
        json={"sha": new_sha, "force": False},
        timeout=25,
    )
    r_upd.raise_for_status()
    return {
        "repo": repo,
        "branch": branch,
        "reverted_to": target_commit_sha,
        "new_commit_sha": new_sha,
    }


def _is_forbidden_path(path: str) -> bool:
    """Агенту запрещено трогать секреты, сам agy_self_improve.py, скрытые файлы/папки (.github/workflows и т.п.)
    и выходить за пределы репозитория."""
    if not path or path in IGNORED_PATHS or path == "agy_self_improve.py":
        return True
    parts = path.replace("\\", "/").split("/")
    return any(not part or part.startswith(".") for part in parts)


def _apply_plan(plan: SelfImprovementPlan, repo_files: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Применяет модификации из плана к снимку репозитория. Возвращает (изменённые файлы, ошибки)."""
    modified_files: dict[str, str] = {}
    errors: list[str] = []
    for mod in plan.modifications:
        path = mod.filepath.strip().lstrip("/")
        if _is_forbidden_path(path):
            print(f"[AGY] Пропускаю запрещённый путь: {path or '<пустой путь>'}")
            continue

        if mod.operation in ("create", "overwrite") or path not in repo_files:
            if not mod.full_content.strip():
                errors.append(f"Пустой контент для файла {path}")
                continue
            new_content = mod.full_content.replace("\r\n", "\n")
        else:
            cur_content = modified_files.get(path, repo_files[path])
            for idx, p in enumerate(mod.patches):
                updated = _apply_single_patch(cur_content, p.target, p.replacement)
                if updated is None:
                    errors.append(f"Не удалось найти блок target #{idx+1} в файле {path}")
                else:
                    cur_content = updated
            new_content = cur_content

        if new_content == repo_files.get(path):
            continue
        syn_err = _validate_python_syntax(path, new_content)
        if syn_err:
            errors.append(syn_err)
        else:
            modified_files[path] = new_content
    return modified_files, errors


def execute_self_improvement_sync(user_instruction: str) -> dict:
    token = get_github_token()
    if not token:
        raise RuntimeError(
            "GitHub токен (PAT) не найден в окружении!\n"
            "Проверь, что на Render добавлена переменная `GITHUB_TOKEN` (или любой токен, начинающийся с `ghp_` / `github_pat_`)."
        )

    repo, branch = get_repo_info()
    head_sha, base_tree_sha, repo_files = fetch_repo_snapshot(token, repo, branch)
    if not repo_files:
        raise RuntimeError("Не удалось прочитать файлы репозитория из GitHub.")

    system_instruction = (
        "Ты — Antigravity, встроенный автономный ИИ-разработчик Telegram-бота «Кристина» (на базе Telethon, FastAPI, SQLAlchemy и Google Gemini SDK).\n"
        "Владелец бота прислал тебе задачу на самоулучшение / изменение кода бота.\n"
        "Твоя задача — аккуратно внести изменения в нужные файлы репозитория так, чтобы код гарантированно скомпилировался и не сломал существующий функционал.\n\n"
        "ПРАВИЛА:\n"
        "1. Для существующих файлов ВСЕГДА используй operation='patch' и указывай точные куски кода в `target` и `replacement` (с сохранением всех отступов!).\n"
        "2. НИКОГДА не удаляй и не ломай файл `agy_self_improve.py` или обработчик команды `/antigravity` / `/agy`.\n"
        "3. НИКОГДА не используй устаревший пакет `google.generativeai` — в проекте используется только новый `from google import genai`.\n"
        "4. Проверяй все импорты и отступы Python."
    )

    context_files = _select_relevant_files(user_instruction, repo_files)
    print(f"[AGY] В контекст отобрано файлов: {len(context_files)} из {len(repo_files)}: {', '.join(context_files)}")
    codebase_str = _build_codebase_prompt(context_files)
    user_prompt = (
        f"ЗАДАЧА ОТ ВЛАДЕЛЬЦА БОТА:\n{user_instruction}\n\n"
        f"ОГЛАВЛЕНИЕ ВСЕГО РЕПОЗИТОРИЯ (для ориентира):\n{_build_repo_index(repo_files)}\n\n"
        f"ПОЛНЫЙ КОД РЕЛЕВАНТНЫХ ФАЙЛОВ ({repo}@{branch}). Патчи можно делать только в этих файлах (или создавать новые):\n{codebase_str}"
    )

    plan = _call_gemini_coder(system_instruction, user_prompt)
    if not plan.modifications:
        raise RuntimeError(f"Агент не предложил изменений в файлах.\nОтвет: {plan.summary_ru}")

    modified_files, patch_errors = _apply_plan(plan, repo_files)

    # Если возникла ошибка применения патча или синтаксиса, даём Gemini 1 автоматическую попытку исправить
    if patch_errors:
        repair_prompt = (
            "При применении твоих изменений возникли следующие ошибки:\n"
            + "\n".join(patch_errors)
            + f"\n\nИсходная задача владельца: {user_instruction}\n"
            "Исправь патчи так, чтобы `target` в точности совпадал с исходным файлом и синтаксис Python был на 100% валидным!\n\n"
            f"{codebase_str}"
        )
        plan = _call_gemini_coder(system_instruction, repair_prompt)
        modified_files, final_errors = _apply_plan(plan, repo_files)
        if final_errors:
            raise RuntimeError("Авто-проверка кода остановила пуш из-за ошибок:\n" + "\n".join(final_errors))

    if not modified_files:
        raise RuntimeError("Ни один файл не был изменён.")

    new_commit_sha = push_commit_to_github(
        token=token,
        repo=repo,
        branch=branch,
        base_commit_sha=head_sha,
        base_tree_sha=base_tree_sha,
        modified_files=modified_files,
        commit_message=plan.commit_message,
    )

    return {
        "repo": repo,
        "branch": branch,
        "previous_commit_sha": head_sha,
        "new_commit_sha": new_commit_sha,
        "commit_url": f"https://github.com/{repo}/commit/{new_commit_sha}",
        "modified_files": list(modified_files.keys()),
        "summary_ru": plan.summary_ru,
        "commit_message": plan.commit_message,
    }
