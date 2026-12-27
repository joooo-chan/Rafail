"""ContextScanner: один прицельный прогон скана локального компа → user_profile.md → досье.

Собирает факты о пользователе и окружении из локальных источников:
  - AGENTS.md (досье пользователя)
  - config.yaml (проекты, сущности, настройки)
  - memory/*.db (прошлые советы, задачи, веса триггеров)
  - transcripts/ (итоги созвонов, если есть)
  - reports/ (отчёты Kimi Work, если есть)

Результат: user_profile.md в memory/ + факты записываются в автодосье AGENTS.md
через memory.dossier.remember. Один прогон — без повторов (квота ~83%).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path

from memory import dossier
from memory.store import Store

log = logging.getLogger("rafail.context_scanner")

PROJECT_ROOT = Path(__file__).resolve().parent

# Папки, которые сканируем (относительно PROJECT_ROOT)
SCAN_DIRS = ["memory", "transcripts", "reports", "logs"]

# Максимум символов из каждого источника (защита от мусора)
MAX_CHARS_PER_SOURCE = 3000

# Паттерны извлечения фактов из текста
_FACT_PATTERNS = [
    re.compile(r"^(?:проект|проекты?)\s*[:=]\s*(.+)$", re.IGNORECASE | re.M),
    re.compile(r"^(?:цель|задача|миссия)\s*[:=]\s*(.+)$", re.IGNORECASE | re.M),
    re.compile(r"^(?:красный флаг|red.flag)\s*[:=]\s*(.+)$", re.IGNORECASE | re.M),
    re.compile(r"^(?:deadline|срок)\s*[:=]\s*(.+)$", re.IGNORECASE | re.M),
]


def _read_file(path: Path, max_chars: int = MAX_CHARS_PER_SOURCE) -> str:
    """Читает текстовый файл, обрезая до max_chars."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        if len(text) > max_chars:
            text = text[:max_chars] + "\n…(обрезано)"
        return text
    except OSError:
        return ""


def _scan_agents_md() -> list[str]:
    """Извлекает факты из AGENTS.md."""
    facts = []
    path = PROJECT_ROOT / "AGENTS.md"
    if not path.exists():
        return facts
    text = _read_file(path)
    # Извлекаем таблицу текущих проектов
    proj_match = re.search(
        r"## Текущие проекты.*?\n(.*?)\n(?=\n##|\Z)", text, re.S | re.I)
    if proj_match:
        facts.append("Проекты из досье: " + proj_match.group(1).strip()[:500])
    # Извлекаем техфакты
    tech_match = re.search(
        r"## Техфакты.*?\n(.*?)\n(?=\n##|\Z)", text, re.S | re.I)
    if tech_match:
        facts.append("Техфакты: " + tech_match.group(1).strip()[:500])
    # Извлекаем табу
    tabu_match = re.search(
        r"## Мои табу.*?\n(.*?)\n(?=\n##|\Z)", text, re.S | re.I)
    if tabu_match:
        facts.append("Табу: " + tabu_match.group(1).strip()[:300])
    # Извлекаем стиль общения
    style_match = re.search(
        r"## Стиль и свобода действий.*?\n(.*?)\n(?=\n##|\Z)", text, re.S | re.I)
    if style_match:
        facts.append("Стиль: " + style_match.group(1).strip()[:300])
    return facts


def _scan_config() -> list[str]:
    """Извлекает проекты и сущности из config.yaml."""
    facts = []
    path = PROJECT_ROOT / "config.yaml"
    if not path.exists():
        return facts
    text = _read_file(path)
    # Проекты из work_projects
    wp_match = re.search(
        r"work_projects:.*?\n((?:\s{2,}.*\n)+)", text, re.S)
    if wp_match:
        facts.append("Рабочие проекты: " + wp_match.group(1).strip()[:400])
    # Сущности аудио
    ent_match = re.search(
        r"entities:.*?\n((?:\s{4,}-\s.*\n)+)", text, re.S)
    if ent_match:
        facts.append("Сущности речи: " + ent_match.group(1).strip()[:400])
    return facts


def _scan_memory_db() -> list[str]:
    """Извлекает факты из SQLite памяти."""
    facts = []
    db_path = PROJECT_ROOT / "memory" / "rafail.db"
    if not db_path.exists():
        return facts
    try:
        store = Store(db_path)
        # Проекты
        projects = store.projects()
        if projects:
            facts.append("Проекты в памяти: " + "; ".join(
                f"{p['name']} (цель: {p.get('goal','')[:80]}, "
                f"красные флаги: {p.get('red_flags','')[:80]})"
                for p in projects[:5]))
        # Задачи
        tasks = store.tasks(10)
        if tasks:
            facts.append("Активные задачи: " + "; ".join(
                f"#{t['id']} {t['text'][:80]}" for t in tasks[:5]))
        # Статистика фидбэка
        fb = store.feedback_stats()
        if fb["total"] > 0:
            facts.append(
                f"Фидбэк советов: принято {fb['accepted']}, "
                f"отклонено {fb['dismissed']}, ошибочных {fb['wrong']}, "
                f"полезность {fb['usefulness']:.0%}.")
        store.close()
    except Exception:
        log.exception("context_scanner: ошибка чтения memory.db")
    return facts


def _scan_transcripts() -> list[str]:
    """Извлекает итоги созвонов из transcripts/."""
    facts = []
    dir_path = PROJECT_ROOT / "transcripts"
    if not dir_path.exists():
        return facts
    files = sorted(dir_path.glob("*_итог.txt"), key=lambda p: p.stat().st_mtime,
                   reverse=True)[:3]
    for f in files:
        text = _read_file(f, max_chars=1000)
        facts.append(f"Итог созвона {f.name}: {text[:500]}")
    return facts


def _scan_reports() -> list[str]:
    """Извлекает ключевые отчёты из reports/."""
    facts = []
    dir_path = PROJECT_ROOT / "reports"
    if not dir_path.exists():
        return facts
    files = sorted(dir_path.glob("*.md"), key=lambda p: p.stat().st_mtime,
                   reverse=True)[:5]
    for f in files:
        text = _read_file(f, max_chars=1000)
        # Берём первые непустые строки как суть отчёта
        lines = [l.strip() for l in text.splitlines() if l.strip() and not l.startswith("#")]
        if lines:
            facts.append(f"Отчёт {f.name}: " + " | ".join(lines[:3])[:400])
    return facts


def _extract_facts(text: str) -> list[str]:
    """Извлекает структурированные факты из сырых текстов по паттернам."""
    facts = []
    for pat in _FACT_PATTERNS:
        for m in pat.finditer(text):
            val = m.group(1).strip().rstrip(".")
            if 3 <= len(val) <= 220:
                facts.append(val)
    return facts


def scan() -> dict:
    """Один прицельный прогон скана. Возвращает отчёт."""
    all_facts: list[str] = []
    sources: dict[str, int] = {}

    scanners = [
        ("AGENTS.md", _scan_agents_md),
        ("config.yaml", _scan_config),
        ("memory.db", _scan_memory_db),
        ("transcripts/", _scan_transcripts),
        ("reports/", _scan_reports),
    ]

    for name, fn in scanners:
        try:
            found = fn()
            sources[name] = len(found)
            all_facts.extend(found)
        except Exception:
            log.exception("context_scanner: источник %s упал", name)
            sources[name] = 0

    # Дополнительно: извлекаем факты из сырых текстов досье
    agents_text = (PROJECT_ROOT / "AGENTS.md").read_text(
        encoding="utf-8", errors="replace") if (PROJECT_ROOT / "AGENTS.md").exists() else ""
    inline_facts = _extract_facts(agents_text)
    sources["AGENTS.md_inline"] = len(inline_facts)
    all_facts.extend(inline_facts)

    # Пишем user_profile.md
    profile_path = PROJECT_ROOT / "memory" / "user_profile.md"
    lines = ["# Профиль пользователя (ContextScanner)"]
    lines.append(f"Сформировано: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append("")
    lines.append("## Источники скана")
    for name, count in sources.items():
        lines.append(f"- {name}: {count} фактов")
    lines.append("")
    lines.append("## Факт")
    if all_facts:
        for f in all_facts:
            lines.append(f"- {f}")
    else:
        lines.append("- конкретных фактов не найдено")
    lines.append("")
    profile_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Записываем факты в автодосье (без дублей)
    written = 0
    for fact in all_facts:
        if dossier.remember(fact):
            written += 1

    return {
        "profile_path": str(profile_path),
        "sources": sources,
        "total_facts": len(all_facts),
        "written_to_dossier": written,
    }


if __name__ == "__main__":
    import logging as _logging
    _logging.basicConfig(level=_logging.INFO, format="%(asctime)s %(name)s %(message)s")
    result = scan()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("CONTEXT_SCANNER OK")
