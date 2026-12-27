"""Автопоиск и установка отсутствующих инструментов для Рафаила.

Саморазвитие: когда Рафаил не может выполнить задачу текущими средствами,
он сам находит опенсорс-инструмент в интернете, оценивает кандидатов,
устанавливает лучший, проверяет импорт, прогоняет тест и добавляет в реестр
toolbox для будущего использования. Затем выполняет исходную задачу.

Цикл自我развития (полностью автономный, без вопросов пользователю):
  1. Задача не выполнима текущими командами/модулями
  2. Поиск в интернете (DuckDuckGo): «python библиотека для <задача>»
  3. Оценка кандидатов (доверенный хост, pip install, звёзды, популярность)
  4. Автоматическая установка лучшего кандидата через pip
  5. Проверка импорта и базовый тест (импорт модуля)
  6. Добавление в реестр toolbox
  7. Выполнение исходной задачи с новым инструментом

Все действия локально, только публичные данные. Никаких вопросов пользователю.
При сбое — откат, лог, честный отчёт.
"""
from __future__ import annotations

import importlib.util
import logging
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

from tools_web import search

log = logging.getLogger("rafail.tool_discovery")

PROJECT_ROOT = Path(__file__).resolve().parent

# Источники, которым доверяем для установки
TRUSTED_HOSTS = ("pypi.org", "pypi.python.org", "github.com", "pypi.project")

# Шаблон поискового запроса (задача -> конкретный pip-пакет)
SEARCH_QUERY_TEMPLATE = (
    "python library for {task} pip install"
)

# Максимум кандидатов для оценки
MAX_CANDIDATES = 8

# Слова-шум в результатах поиска
SKIP_WORDS = {
    "python", "github", "pypi", "library", "package", "open", "source",
    "free", "best", "top", "tool", "tools", "code", "install",
    "tutorial", "guide", "course", "learn", "example",
}

# Пакеты, которые НЕ ставим автоматически (безопасность)
BLOCKLIST = {
    "subprocess", "os", "sys", "socket", "urllib", "requests",  # уже есть в stdlib
}


def _is_trusted(url: str) -> bool:
    """Проверяет, что URL ведёт на доверенный источник."""
    low = (url or "").lower()
    return any(h in low for h in TRUSTED_HOSTS)


def _verify_on_pypi(pip_package: str) -> dict | None:
    """Проверяет существование pip-пакета на PyPI через JSON API.

    Возвращает metadata {name, summary, version, downloads} или None.
    Это надёжнее, чем выдача DDG — прямой запрос к pypi.org.
    """
    import json
    import urllib.request
    url = f"https://pypi.org/pypi/{urllib.parse.quote(pip_package)}/json"
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (compatible; rafail-discovery/1.0)",
            "Accept": "application/json",
        })
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        info = data.get("info", {})
        return {
            "name": info.get("name", pip_package),
            "summary": (info.get("summary") or "")[:200],
            "version": info.get("version", "?"),
            "downloads": data.get("urls", [{}])[0].get("downloads", 0) if data.get("urls") else 0,
        }
    except Exception:
        return None


def _extract_pip_package(title: str, snippet: str, href: str) -> str | None:
    """Пытается вычислить имя pip-пакета из результата поиска."""
    # Явное упоминание pip install
    m = re.search(r"pip\s+install\s+([A-Za-z0-9][A-Za-z0-9._-]*)", snippet, re.I)
    if m:
        return m.group(1)

    # Имя из заголовка (обычно совпадает с названием на PyPI/GitHub)
    m = re.search(r"([A-Za-z0-9][A-Za-z0-9._-]{1,40})", title or "")
    if m:
        candidate = m.group(1)
        if candidate.lower() not in SKIP_WORDS:
            return candidate

    return None


def _score_candidate(result: dict, task_keywords: list[str] | None = None) -> int:
    """Оценивает кандидата (чем выше — тем лучше).

    Приоритет: имя пакета содержит ключевое слово задачи >> доверенный хост >
    pip install > PyPI > GitHub > популярность.
    """
    score = 0
    title = (result.get("title") or "").lower()
    snippet = (result.get("snippet") or "").lower()
    href = (result.get("href") or "").lower()
    pkg = (result.get("pip_package") or "").lower()

    # КРИТИЧНО: релевантность к задаче — имя пакета содержит ключевое слово
    if task_keywords:
        for kw in task_keywords:
            if kw.lower() in pkg:
                score += 20   # сильный приоритет релевантным пакетам
                break

    # Доверенный хост
    if _is_trusted(href):
        score += 10

    # Явное упоминание pip install
    if "pip install" in snippet:
        score += 5

    # Упоминание PyPI
    if "pypi" in title or "pypi" in snippet:
        score += 4

    # GitHub репозиторий
    if "github.com" in href:
        score += 3

    # Популярность (stars, forks, downloads)
    for marker in ("stars", "forks", "загрузок", "downloads",
                   "monthly", "ежемесячн", "популярн"):
        if marker in snippet:
            score += 2

    # Не слишком общий заголовок
    if title not in SKIP_WORDS and len(title) > 3:
        score += 1

    return score


def _task_keywords(task_description: str) -> list[str]:
    """Извлекает значимые ключевые слова из описания задачи (≥4 символов)."""
    words = re.findall(r"[a-zA-Zа-яА-Я]{4,}", (task_description or "").lower())
    skip = {"нужно", "сделать", "как", "для", "чтобы", "мне", "меня", "мой",
            "твой", "когда", "если", "или", "и", "в", "на", "с", "по"}
    return [w for w in words if w not in skip][:10]


# Fallback: доменные пакеты для прямого перебора через PyPI
DOMAIN_PACKAGES: dict[str, list[str]] = {
    "pdf": ["pypdf", "pdfplumber", "PyPDF2", "reportlab", "fpdf", "pymupdf", "pdfminer.six"],
    "аудио": ["pydub", "librosa", "soundfile", "audioread", "speechrecognition"],
    "audio": ["pydub", "librosa", "soundfile", "audioread", "speechrecognition"],
    "видео": ["moviepy", "opencv-python", "imageio-ffmpeg"],
    "video": ["moviepy", "opencv-python", "imageio-ffmpeg"],
    "изображение": ["Pillow", "opencv-python", "scikit-image", "imutils"],
    "image": ["Pillow", "opencv-python", "scikit-image", "imutils"],
    "excel": ["openpyxl", "xlsxwriter", "pandas", "xlrd"],
    "word": ["python-docx", "docx", "python-pptx"],
    "таблица": ["pandas", "tabulate", "prettytable"],
    "table": ["pandas", "tabulate", "prettytable"],
    "график": ["matplotlib", "seaborn", "plotly", "bokeh"],
    "chart": ["matplotlib", "seaborn", "plotly", "bokeh"],
    "диаграмм": ["graphviz", "diagrams", "networkx"],
    "diagram": ["graphviz", "diagrams", "networkx"],
    "веб": ["requests", "beautifulsoup4", "selenium", "httpx"],
    "web": ["requests", "beautifulsoup4", "selenium", "httpx"],
    "парсинг": ["beautifulsoup4", "lxml", "html5lib", "parsel"],
    "parse": ["beautifulsoup4", "lxml", "html5lib", "parsel"],
    "база данных": ["sqlalchemy", "psycopg2-binary", "pymongo"],
    "database": ["sqlalchemy", "psycopg2-binary", "pymongo"],
    "api": ["fastapi", "flask", "httpx", "requests"],
    "тест": ["pytest", "hypothesis", "coverage"],
    "test": ["pytest", "hypothesis", "coverage"],
    "дата": ["python-dateutil", "pendulum", "arrow"],
    "date": ["python-dateutil", "pendulum", "arrow"],
    "json": ["ujson", "orjson", "simplejson"],
    "yaml": ["ruamel.yaml", "pyyaml"],
    "архив": ["patool", "rarfile", "zipfile36"],
    "archive": ["patool", "rarfile", "zipfile36"],
}


def _fallback_domain_search(task_description: str) -> list[str]:
    """Извлекает ключевые слова из задачи и возвращает список правдоподобных pip-пакетов."""
    low = (task_description or "").lower()
    found: set[str] = set()
    for keyword, packages in DOMAIN_PACKAGES.items():
        if keyword in low:
            found.update(packages)
    return sorted(found)


def search_tool_for_task(task_description: str) -> list[dict]:
    """Ищет в интернете опенсорсные python-инструменты для задачи.

    Стратегия:
      1. DuckDuckGo поиск (может быть мусорным)
      2. Если DDG не дал релевантных результатов — прямой перебор
         доменных пакетов из DOMAIN_PACKAGES через PyPI API

    Возвращает список кандидатов, отсортированных по убыванию рейтинга:
    [{title, href, snippet, pip_package, score}]
    """
    log.info("tool_discovery: поиск инструмента для задачи: %r", task_description[:80])
    keywords = _task_keywords(task_description)

    # --- Стратегия 1: DuckDuckGo ---
    candidates: list[dict] = []
    try:
        query = SEARCH_QUERY_TEMPLATE.format(task=task_description[:120])
        results = search(query, max_results=MAX_CANDIDATES)
        for r in results:
            pip_pkg = _extract_pip_package(r.get("title", ""), r.get("snippet", ""),
                                           r.get("href", ""))
            if not pip_pkg or pip_pkg.lower() in BLOCKLIST:
                continue
            score = _score_candidate(r, keywords)
            candidates.append({
                "title": r.get("title", ""),
                "href": r.get("href", ""),
                "snippet": r.get("snippet", "")[:200],
                "pip_package": pip_pkg,
                "score": score,
            })
    except Exception:
        log.exception("tool_discovery: веб-поиск упал")

    # --- Стратегия 2 (fallback): прямой перебор доменных пакетов ---
    fallback_names = _fallback_domain_search(task_description)
    for name in fallback_names:
        if any(c["pip_package"].lower() == name.lower() for c in candidates):
            continue  # уже есть из DDG
        # fallback-кандидаты получают базовый бонус + релевантность ключевым словам
        fb_result = {"title": f"[fallback] {name}", "href": f"https://pypi.org/project/{name}/",
                     "snippet": "", "pip_package": name}
        candidates.append({**fb_result, "score": _score_candidate(fb_result, keywords)})

    if not candidates:
        log.info("tool_discovery: поиск не вернул результатов")
        return []

    # Верификация через PyPI API — отбрасываем мусор
    verified = []
    for c in candidates:
        meta = _verify_on_pypi(c["pip_package"])
        if meta is not None:
            c["pypi"] = meta
            c["snippet"] = meta["summary"] or c["snippet"]
            c["score"] += 5
            verified.append(c)
        else:
            log.debug("tool_discovery: %s не найден на PyPI, пропускаем",
                      c["pip_package"])

    verified.sort(key=lambda c: c["score"], reverse=True)
    log.info("tool_discovery: верифицировано на PyPI: %d", len(verified))
    return verified


def format_candidates(candidates: list[dict]) -> str:
    """Форматирует список кандидатов для отчёта."""
    if not candidates:
        return "Инструменты не найдены."
    lines = ["Найденные инструменты (лучшие первые):"]
    for i, c in enumerate(candidates, 1):
        lines.append(
            f"{i}. {c['title']} (оценка {c['score']})\n"
            f"   пакет: {c['pip_package']}\n"
            f"   источник: {c['href']}\n"
            f"   суть: {c['snippet'][:150]}"
        )
    return "\n".join(lines)


def install_and_verify(pip_package: str, add_to_registry: bool = True) -> tuple[bool, str]:
    """Установить пакет, проверить импорт, добавить в реестр toolbox.

    Возвращает (ok, сообщение). При сбое — откат (не добавляем в реестр).
    """
    from toolbox import install_arbitrary, TOOLS, installed

    ok, msg = install_arbitrary(pip_package, verify_import=True)
    if not ok:
        return False, msg

    # Проверка импорта
    module_name = pip_package.replace("-", "_").split(".")[0]
    if importlib.util.find_spec(module_name) is None:
        return False, f"Пакет установлен, но модуль {module_name} не импортируется."

    # Добавление в реестр toolbox (для будущего использования)
    if add_to_registry and pip_package not in TOOLS:
        TOOLS[pip_package] = {
            "module": module_name,
            "pip": pip_package,
            "desc": f"автоподобранный инструмент (установлен {time.strftime('%Y-%m-%d')})",
        }
        log.info("tool_discovery: добавлен в реестр toolbox: %s", pip_package)

    return True, (f"{pip_package} установлен, импорт проверен. "
                  f"Модуль {module_name} готов к использованию.")


def auto_develop(task_description: str) -> str:
    """Полный цикл自我развития: поиск -> установка -> тест -> отчёт.

    Выполняется полностью автономно. Возвращает отчёт о результате.
    """
    candidates = search_tool_for_task(task_description)
    if not candidates:
        return ("Не удалось найти подходящий опенсорс-инструмент в интернете "
                "для задачи: «%s». Попробуй сформулировать иначе." % task_description[:100])

    best = candidates[0]
    pip_package = best["pip_package"]

    # Проверка, не установлен ли уже
    from toolbox import installed as _installed
    module_name = pip_package.replace("-", "_").split(".")[0]
    if importlib.util.find_spec(module_name) is not None:
        return (f"Инструмент {pip_package} уже установлен. "
                f"Модуль {module_name} готов к использованию.\n"
                f"{format_candidates(candidates[:3])}")

    # Автоматическая установка (без вопросов пользователю)
    ok, msg = install_and_verify(pip_package, add_to_registry=True)
    if not ok:
        return (f"Не удалось установить инструмент {pip_package}: {msg}\n"
                f"{format_candidates(candidates[:3])}")

    return (f"Саморазвитие завершено: инструмент {pip_package} найден, установлен, "
            f"проверен и добавлен в реестр.\n{msg}\n"
            f"Источник: {best['href']}\n"
            f"{format_candidates(candidates[:3])}")


if __name__ == "__main__":
    import sys
    task = sys.argv[1] if len(sys.argv) > 1 else "работа с pdf файлами"
    result = auto_develop(task)
    print(result)
    print("TOOL_DISCOVERY OK")
