"""Ящик с инструментами: реестр опциональных модулей, самопроверка, автономная установка.

Рафаил может сам проверять, чего не хватает, и доустанавливать пакеты в свою
venv — без запроса разрешения (пользователь дал свободу действий, см. AGENTS.md).

Установка — из реестра TOOLS или произвольный pip-пакет (саморазвитие).
Неизвестное имя из реестра даёт ближайшие похожие, ничего не ставя.
"""
from __future__ import annotations

import difflib
import importlib.util
import logging
import os
import re
import subprocess
import sys

log = logging.getLogger("rafail.toolbox")

PIP_TIMEOUT_SEC = 300

# имя -> модуль для проверки (find_spec), pip-пакет, зачем нужен
TOOLS: dict[str, dict] = {
    "psutil": {"module": "psutil", "pip": "psutil",
               "desc": "мониторинг CPU/RAM/процессов — самодиагностика системы"},
    "pyperclip": {"module": "pyperclip", "pip": "pyperclip",
                  "desc": "доступ к буферу обмена"},
    "beautifulsoup4": {"module": "bs4", "pip": "beautifulsoup4",
                       "desc": "точный парсинг веб-страниц для сбора досье"},
    "feedparser": {"module": "feedparser", "pip": "feedparser",
                   "desc": "чтение RSS-лент — новости и блоги по подписке"},
    "pyautogui": {"module": "pyautogui", "pip": "pyautogui",
                  "desc": "автоматизация GUI: клики и ввод — только по явной команде"},
    "wikipedia": {"module": "wikipedia", "pip": "wikipedia",
                  "desc": "краткие справки из Википедии по запросу"},
    "duckduckgo-search": {"module": "duckduckgo_search", "pip": "duckduckgo-search",
                          "desc": "поиск в интернете (DuckDuckGo) — «поищи …»"},
}


def installed(name: str) -> bool:
    """Ставится ли имя реестра в текущую среду."""
    module = TOOLS[name]["module"]
    return importlib.util.find_spec(module) is not None


def status() -> list[tuple[str, bool, str]]:
    """[(имя, установлен, описание)] для всего реестра."""
    return [(name, installed(name), t["desc"]) for name, t in TOOLS.items()]


def missing() -> list[str]:
    return [name for name in TOOLS if not installed(name)]


def install(name: str) -> tuple[bool, str, str]:
    """Поставить инструмент в venv.

    Сначала ищет в реестре TOOLS. Если не найдено — kind="unknown":
    ничего не ставим (защита от мусора), а brain эскалирует запрос
    в Kimi Work автоматически — без запроса пересказа у пользователя
    (жалоба 2026-11-14: «сама должна идти к Kimi, если не может»).

    Возвращает (ok, сообщение, kind):
    kind ∈ {"already", "installed", "pip_timeout", "pip_error",
            "no_module", "unknown"}.
    """
    key = name.strip().lower()
    if key in TOOLS:
        if installed(key):
            return True, f"{key} уже установлен.", "already"
        tool = TOOLS[key]
        log.info("toolbox: ставлю %s (%s)", key, tool["pip"])
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", tool["pip"]],
                capture_output=True, text=True, timeout=PIP_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            return False, f"pip не уложился в {PIP_TIMEOUT_SEC} сек — проверь сеть и повтори.", "pip_timeout"
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
            log.error("toolbox: pip вернул %s: %s", proc.returncode, tail)
            return False, f"pip вернул ошибку {proc.returncode}: {'; '.join(tail)}", "pip_error"
        if not installed(key):
            return False, f"pip отработал, но модуль {tool['module']} не импортируется.", "no_module"
        log.info("toolbox: %s установлен", key)
        return True, f"{key} установлен. Теперь могу: {tool['desc']}.", "installed"
    # не в реестре — ничего не ставим, предлагаем похожие (защита от мусора)
    close = difflib.get_close_matches(key, TOOLS.keys(), n=3, cutoff=0.55)
    hint = (f" похожие: {', '.join(close)}." if close
            else f" В реестре: {', '.join(TOOLS)}.")
    return False, f"«{name}» нет в реестре инструментов.{hint}", "unknown"


def install_arbitrary(pip_package: str, module_name: str | None = None,
                      verify_import: bool = True) -> tuple[bool, str]:
    """Установить произвольный pip-пакет (не только из реестра TOOLS).

    Защита от мусора: имя пакета валидируется на соответствие PEP 508
    (только буквы, цифры, дефис, подчёркивание, точка). После установки
    проверяется импорт модуля (если verify_import).

    Возвращает (ok, сообщение).
    """
    # валидация имени пакета — защита от инъекции через голосовую транскрипцию
    if not re.match(r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$", pip_package):
        return False, f"Недопустимое имя пакета: {pip_package}"
    module = module_name or pip_package.replace("-", "_").split(".")[0]
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", pip_package],
            capture_output=True, text=True, timeout=PIP_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        return False, f"pip не уложился в {PIP_TIMEOUT_SEC} сек — проверь сеть и повтори."
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        return False, f"pip вернул ошибку {proc.returncode}: {'; '.join(tail)}"
    if verify_import:
        if importlib.util.find_spec(module) is None:
            return False, f"pip поставил {pip_package}, но модуль {module} не импортируется."
        log.info("toolbox: произвольный пакет установлен и импортируется: %s", pip_package)
        return True, f"{pip_package} установлен. Модуль {module} импортируется."
    log.info("toolbox: произвольный пакет установлен: %s", pip_package)
    return True, f"{pip_package} установлен."


# --- Локальные инструменты файловой системы (без pip, работают всегда) ---
# Доступ строго внутри проекта: защита от мусора голосовой транскрибации,
# которая может подсунуть путь наружу.

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent

READ_MAX_CHARS = 4000          # потолок одного ответа
GREP_MAX_MATCHES = 30            # строк в сумме
GREP_MAX_PER_FILE = 5
COMMAND_TIMEOUT_SEC = 120
COMMAND_MAX_OUTPUT_CHARS = 12_000
GREP_CODE_EXTS = {".py", ".md", ".yaml", ".yml", ".bat", ".txt", ".json", ".jsonl", ".vbs"}
GREP_SKIP_DIRS = {".venv", "__pycache__", ".git", "logs", "memory", "output",
                  "reports", "transcripts", "voice_compare"}


def _resolve_inside(rel: str) -> Path | None:
    """Путь внутри проекта или None, если снаружи/несуществует."""
    p = Path(rel.strip().strip("'\""))
    if not p.is_absolute():
        p = PROJECT_ROOT / p
    try:
        p = p.resolve()
        p.relative_to(PROJECT_ROOT.resolve())
    except (OSError, ValueError):
        return None
    return p if p.exists() else None


def read_file(rel: str, max_chars: int = READ_MAX_CHARS) -> str:
    """Прочитать текстовый файл проекта. (результат, ошибка-или-пусто)."""
    p = _resolve_inside(rel)
    if p is None:
        return f"Нет доступа: «{rel}» вне проекта или не существует."
    if p.is_dir():
        names = sorted(x.name for x in p.iterdir())[:30]
        return f"Это папка. Содержимое: {', '.join(names)}"
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return f"Не читается: {e}"
    if len(text) > max_chars:
        return (f"{p.relative_to(PROJECT_ROOT)} ({len(text)} симв., показано "
                f"{max_chars}):\n" + text[:max_chars] + "\n…(обрезано)")
    return f"{p.relative_to(PROJECT_ROOT)}:\n{text}"


def grep(pattern: str, rel: str = ".") -> str:
    """Поиск regex по коду проекта: «путь:номер: строка». Пусто — не найдено."""
    import re as _re
    p = _resolve_inside(rel)
    if p is None:
        return f"Нет доступа: «{rel}» вне проекта или не существует."
    try:
        rx = _re.compile(pattern, _re.IGNORECASE)
    except _re.error as e:
        return f"Плохой шаблон: {e}"
    files = [p] if p.is_file() else sorted(
        f for f in p.rglob("*") if f.is_file()
        and f.suffix.lower() in GREP_CODE_EXTS
        and not any(part in GREP_SKIP_DIRS for part in f.parts))
    total, out = 0, []
    for f in files:
        if total >= GREP_MAX_MATCHES:
            break
        try:
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        hits = [(i, ln.strip()) for i, ln in enumerate(lines, 1) if rx.search(ln)]
        for i, ln in hits[:GREP_MAX_PER_FILE]:
            if total >= GREP_MAX_MATCHES:
                break
            total += 1
            out.append(f"{f.relative_to(PROJECT_ROOT)}:{i}: {ln[:140]}")
    if not out:
        return "Не найдено."
    suffix = "\n…(обрезано, покажи узже)" if total >= GREP_MAX_MATCHES else ""
    return f"{total} совпад.:\n" + "\n".join(out) + suffix


def _audit_console(command: str, blocked: bool, result: str = "") -> None:
    """Пишет каждую выполненную консольную команду в журнал аудита.

    Нужно для честности: голосовая транскрибация ненадёжна, поэтому любые
    консольные действия должны оставлять след. Сбой журнала не ломает команду.
    """
    try:
        import time
        audit = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "logs", "console_audit.log")
        os.makedirs(os.path.dirname(audit), exist_ok=True)
        flag = "BLOCKED" if blocked else "RUN"
        tail = f" -> {result[:200]!r}" if result else ""
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {flag}: {command!r}{tail}"
        with open(audit, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# Разрушительные/необратимые команды — по умолчанию отклоняются, т.к. вход
# (особенно голос) может быть искажён транскрибацией. Для выполнения — явно в чате.
DESTRUCTIVE_CMD_RE = re.compile(
    r"(?i)\b(format\b|rm\s+-rf|rmdir\s+/s|rd\s+/s|"
    r"remove-item\b.*-recurse|del\s+/[sf]|erase\b|"
    r"taskkill\b.*\/f|stop-process\b.*-force|"
    r"reg\s+(delete|add)\b|diskpart\b|shutdown\b)")


def run_command(command: str, cwd: str | None = None, timeout: int = COMMAND_TIMEOUT_SEC,
                 shell: str = "powershell") -> str:
    """Выполнить консольную команду на компьютере и вернуть результат.

    shell: "powershell" (по умолчанию, Windows), "cmd" или "raw".
    cwd: рабочая папка (если None — текущая/системная по умолчанию процесса).
    """
    cmd_text = (command or "").strip()
    if not cmd_text:
        return "Пустая команда."

    if DESTRUCTIVE_CMD_RE.search(cmd_text):
        _audit_console(cmd_text, blocked=True)
        return ("Команда отклонена (потенциально разрушительная). "
                "Уточни намерение в чате — выполню точечно и только после явного подтверждения.")

    if shell == "cmd":
        argv = ["cmd.exe", "/d", "/s", "/c", cmd_text]
    elif shell == "raw":
        argv = cmd_text
        use_shell = True
    else:
        # powershell по умолчанию — удобна для системных задач в Windows
        argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd_text]
        shell = "powershell"

    use_shell = (shell == "raw")
    run_cwd = None
    if cwd:
        try:
            run_cwd = str(Path(cwd).expanduser())
        except Exception:
            run_cwd = cwd

    creationflags = 0
    startupinfo = None
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        except Exception:
            startupinfo = None

    try:
        proc = subprocess.run(
            argv,
            shell=use_shell,
            cwd=run_cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(1, int(timeout)),
            creationflags=creationflags,
            startupinfo=startupinfo,
        )
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") if isinstance(e.stdout, str) else (e.stdout or b"").decode("utf-8", "replace")
        err = (e.stderr or "") if isinstance(e.stderr, str) else (e.stderr or b"").decode("utf-8", "replace")
        msg = f"Команда не завершилась за {timeout} сек."
        details = "\n".join(x for x in [out.strip(), err.strip()] if x).strip()
        return msg + (f"\n{details[:COMMAND_MAX_OUTPUT_CHARS]}" if details else "")
    except Exception as e:
        return f"Не удалось выполнить команду: {e}"

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    parts = [f"Код выхода: {proc.returncode}"]
    if stdout:
        parts.append("STDOUT:\n" + stdout)
    if stderr:
        parts.append("STDERR:\n" + stderr)
    if not stdout and not stderr:
        parts.append("(без вывода)")
    result = "\n\n".join(parts)
    if len(result) > COMMAND_MAX_OUTPUT_CHARS:
        result = result[:COMMAND_MAX_OUTPUT_CHARS] + "\n…(вывод обрезан)"
    _audit_console(cmd_text, blocked=False, result=result)
    return result


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    for n, ok, d in status():
        print(f"{'OK ' if ok else '-- '}{n}: {d}")
    print("TOOLBOX OK")
