"""Runtime-поддержка OpenSpec-артефактов для Рафаила.

Назначение: дать ассистенту структурированную базу знаний (specs) и механизм
фиксации улучшений (changes) прямо в рабочем процессе.
"""
from __future__ import annotations

import re
from pathlib import Path
from datetime import datetime
from typing import Iterable

PROJECT_ROOT = Path(__file__).resolve().parent
OPENSPEC_DIR = PROJECT_ROOT / "openspec"
SPECS_DIR = OPENSPEC_DIR / "specs"
CHANGES_DIR = OPENSPEC_DIR / "changes"


def _read_text(path: Path, max_chars: int = 6000) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
    if len(text) > max_chars:
        return text[:max_chars] + "\n\n…(обрезано)"
    return text


def _slugify(name: str) -> str:
    s = (name or "").strip().lower()
    s = re.sub(r"[^\w\s-]", "", s, flags=re.UNICODE)
    s = re.sub(r"[\s_]+", "-", s, flags=re.UNICODE).strip("-")
    s = re.sub(r"-{2,}", "-", s)
    return s[:60] or f"change-{datetime.now().strftime('%Y%m%d-%H%M%S')}"


def list_specs() -> list[dict]:
    items = []
    if not SPECS_DIR.exists():
        return items
    for p in sorted(SPECS_DIR.glob("*/spec.md")):
        items.append({
            "id": p.parent.name,
            "path": str(p.relative_to(PROJECT_ROOT)),
            "title": _spec_title(p),
        })
    # support standalone spec files too
    for p in sorted(SPECS_DIR.glob("*.md")):
        if p.name.lower() == "readme.md":
            continue
        items.append({
            "id": p.stem,
            "path": str(p.relative_to(PROJECT_ROOT)),
            "title": _spec_title(p),
        })
    return items


def _spec_title(path: Path) -> str:
    text = _read_text(path, 1200)
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            return line.lstrip("#").strip()
    return path.parent.name if path.name == "spec.md" else path.stem


def read_spec(spec_id: str) -> str:
    sid = (spec_id or "").strip().strip("/\\")
    if not sid:
        return "Не указана спека."
    candidates = [
        SPECS_DIR / sid / "spec.md",
        SPECS_DIR / f"{sid}.md",
        SPECS_DIR / sid,
    ]
    for c in candidates:
        if c.exists() and c.is_file():
            return f"{c.relative_to(PROJECT_ROOT)}\n\n{_read_text(c)}"
    # fuzzy by folder name
    if SPECS_DIR.exists():
        for p in SPECS_DIR.glob("*/spec.md"):
            if sid.lower() in p.parent.name.lower():
                return f"{p.relative_to(PROJECT_ROOT)}\n\n{_read_text(p)}"
    return f"Спека «{spec_id}» не найдена. Доступно: {', '.join(s['id'] for s in list_specs()) or 'нет'}."


def _tokenize(text: str) -> list[str]:
    return [t for t in re.findall(r"[\w\-]{3,}", (text or "").lower(), flags=re.UNICODE)]


def search_specs(query: str, limit: int = 3) -> list[dict]:
    q = (query or "").strip()
    if not q:
        return []
    q_tokens = set(_tokenize(q))
    q_low = q.lower()
    scored = []
    for spec in list_specs():
        path = PROJECT_ROOT / spec["path"]
        content = _read_text(path, 12000)
        hay = (spec["id"] + "\n" + spec.get("title", "") + "\n" + content).lower()
        score = 0
        for tok in q_tokens:
            if tok in hay:
                score += 2
        # phrase/id boosts
        if spec["id"].lower() in q_low or q_low in spec["id"].lower():
            score += 5
        for key in ("автоном", "само", "обуч", "улучш", "консол", "систем", "ollama", "модел", "инструмент", "мост", "поиск", "веб", "файл"):
            if key in q_low and key in hay:
                score += 1
        if score > 0:
            scored.append((score, spec, content))
    scored.sort(key=lambda x: x[0], reverse=True)
    out = []
    for score, spec, content in scored[:max(1, limit)]:
        # compact excerpt: first meaningful lines
        lines = [ln.rstrip() for ln in content.splitlines() if ln.strip()]
        excerpt = "\n".join(lines[:28])
        if len(excerpt) > 1800:
            excerpt = excerpt[:1800] + "\n…"
        out.append({"id": spec["id"], "path": spec["path"], "title": spec.get("title", spec["id"]),
                    "score": score, "excerpt": excerpt})
    return out


def relevant_specs_context(query: str, limit: int = 2) -> str:
    hits = search_specs(query, limit=limit)
    if not hits:
        return ""
    parts = ["OpenSpec (релевантные спеки/процедуры):"]
    for h in hits:
        parts.append(f"\n[{h['id']}] {h['path']}\n{h['excerpt']}")
    return "\n".join(parts)


def skill_map_context(max_chars: int = 2400) -> str:
    """Маршрутная карта скиллов (openspec/specs/README.md) для ориентирования.

    Компактная таблица «намерение → спека → команда» + правила маршрутизации.
    Возвращает '' при отсутствии файла. Обрезается по max_chars для экономии
    контекста (карта — точка входа, не полный справочник).
    """
    path = SPECS_DIR / "README.md"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
    if not text.strip():
        return ""
    if max_chars and len(text) > max_chars:
        text = text[:max_chars] + "\n…(карта обрезана, детали в спеках)"
    return "OpenSpec skill map (маршрут «намерение → спека → команда»):\n" + text


TRACEABILITY_PATH = OPENSPEC_DIR / "traceability.md"


def _read_traceability_raw() -> str:
    try:
        return TRACEABILITY_PATH.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


def read_traceability() -> str:
    """Полный текст трассировочной карты (хуки/зависимости/команды→файлы)."""
    return _read_traceability_raw() or "Трассировочная карта отсутствует."


def traceability_context(max_chars: int = 1500) -> str:
    """Компактная инъекция трассировки (хуки + зависимости + команды→файлы).

    Подаётся в контекст при работе со спеками/правилами, чтобы модель знала,
    какие хуки существуют и что от чего зависит. Обрезается по max_chars.
    """
    text = _read_traceability_raw()
    if not text.strip():
        return ""
    if max_chars and len(text) > max_chars:
        text = text[:max_chars] + "\n…(трассировка обрезана, полный текст — команда «хуки»)"
    return "OpenSpec traceability (хуки/зависимости/команды→файлы):\n" + text


def list_changes() -> list[dict]:
    items = []
    if not CHANGES_DIR.exists():
        return items
    for p in sorted(CHANGES_DIR.iterdir()):
        if not p.is_dir():
            continue
        if p.name.lower() in ("archive",):
            continue
        proposal = p / "proposal.md"
        tasks = p / "tasks.md"
        title = p.name
        if proposal.exists():
            for line in _read_text(proposal, 800).splitlines():
                if line.strip().startswith("#"):
                    title = line.lstrip("#").strip()
                    break
        items.append({
            "id": p.name,
            "path": str(p.relative_to(PROJECT_ROOT)),
            "title": title,
            "has_proposal": proposal.exists(),
            "has_tasks": tasks.exists(),
        })
    return items


def read_change(change_id: str) -> str:
    cid = _slugify(change_id) if change_id else ""
    d = CHANGES_DIR / cid
    if not d.exists() or not d.is_dir():
        # try direct match
        d2 = CHANGES_DIR / (change_id or "")
        if d2.exists() and d2.is_dir():
            d = d2
        else:
            return f"Change «{change_id}» не найден. Доступно: {', '.join(c['id'] for c in list_changes()) or 'нет'}."
    parts = [f"{d.relative_to(PROJECT_ROOT)}/"]
    for name in ("proposal.md", "tasks.md", "notes.md"):
        p = d / name
        if p.exists():
            parts.append(f"\n--- {name} ---\n{_read_text(p)}")
    if len(parts) == 1:
        parts.append("\n(пусто)")
    return "\n".join(parts)


def create_change(title: str, problem: str = "", solution: str = "", rationale: str = "") -> str:
    CHANGES_DIR.mkdir(parents=True, exist_ok=True)
    base = _slugify(title)
    cid = base
    n = 2
    while (CHANGES_DIR / cid).exists():
        cid = f"{base}-{n}"
        n += 1
    d = CHANGES_DIR / cid
    d.mkdir(parents=True, exist_ok=False)
    today = datetime.now().strftime("%Y-%m-%d")
    problem = (problem or title or "Улучшение/исправление").strip()
    solution = (solution or "Определить и реализовать минимальную достаточную дельту.").strip()
    rationale = (rationale or "Повысить эффективность, надёжность или автономность Рафаила.").strip()
    (d / "proposal.md").write_text(
        f"# Change: {title or cid}\n\n"
        f"## Problem / Goal\n{problem}\n\n"
        f"## Proposed Change (Delta)\n{solution}\n\n"
        f"## Rationale\n{rationale}\n\n"
        f"## Risks / Constraints\n- Сохранить совместимость с текущим поведением.\n- Опора на факты и проверяемый результат.\n\n"
        f"## Status\n- proposed ({today})\n",
        encoding="utf-8",
    )
    (d / "tasks.md").write_text(
        "# Tasks\n\n"
        "- [ ] Уточнить контекст и затронутые файлы/модули\n"
        "- [ ] Реализовать изменение\n"
        "- [ ] Проверить результат (тест/команда/воспроизведение)\n"
        "- [ ] Обновить релевантные `openspec/specs/*` при необходимости\n"
        "- [ ] Зафиксировать итог в `notes.md`\n",
        encoding="utf-8",
    )
    (d / "notes.md").write_text(
        f"# Notes\n\n## {today}\n- Change создан.\n- Факты/наблюдения:\n  - \n",
        encoding="utf-8",
    )
    return str(d.relative_to(PROJECT_ROOT))


def openspec_status() -> str:
    specs = list_specs()
    changes = list_changes()
    lines = [f"OpenSpec: {len(specs)} specs, {len(changes)} active changes."]
    if specs:
        lines.append("Specs: " + ", ".join(s["id"] for s in specs))
    if changes:
        lines.append("Changes: " + ", ".join(c["id"] for c in changes))
    if not specs and not changes:
        lines.append("Каталог пуст или не инициализирован.")
    return "\n".join(lines)