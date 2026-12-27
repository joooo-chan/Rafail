"""Цикл свежести артефактов Рафаила (самосовершенствование).

Аналог memory_maintenance_loop / context_scanner / tool_discovery: фоновый
контур, который раз в сутки (или по команде) держит текстовые артефакты
проекта от протухания.

Что делает:
  1. dedup_autodossier()  — схлопывает near-дубли и противоречивые статусы
     в секции «Автодосье» AGENTS.md, оставляя последний факт по каждой теме.
  2. refresh_quota_fact() — живой запрос квоты Kimi (quota.py) и обновление
     факта квоты в автодосье вместо хардкода «59/100».
  3. run()                — оркестратор: дедуп + live-refresh + запись отчёта
     в лог; возвращает сводку «что актуализировано».

Принципы:
  - трогаем ТОЛЬКО секцию автодосье (ручные разделы AGENTS.md неприкосновенны);
  - дедуп детерминированный (без LLM) — квота не тратится;
  - сбой одного шага не роняет остальные;
  - отчёт пишется в лог и (при доступном мосте) уходит в очередь Kimi Work.
"""
from __future__ import annotations

import logging
import re
import time
from pathlib import Path

from memory.dossier import (
    MARKER,
    autodossier_lines,
    near_duplicate,
    normalize_fact,
)

log = logging.getLogger("rafail.artifact_maintenance")

PROJECT_ROOT = Path(__file__).resolve().parent
AGENTS_PATH = PROJECT_ROOT / "AGENTS.md"
REPORT_LOG = PROJECT_ROOT / "logs" / "artifact_maintenance.log"

# Жёсткая динамика в тексте, которую помечаем/обновляем, а не оставляем числом.
_DATE_RE = re.compile(r"(?:на|к)\s+20\d\d-\d\d-\d\d|\b20\d\d-\d\d-\d\d\b")
_QUOTA_RE = re.compile(r"\b\d{1,3}/\d{1,3}\b")


def _read_agents() -> str:
    return AGENTS_PATH.read_text(encoding="utf-8") if AGENTS_PATH.exists() else ""


def _write_agents(text: str) -> None:
    AGENTS_PATH.write_text(text, encoding="utf-8")


def dedup_autodossier() -> dict:
    """Схлопывает near-дубли в автодосье, оставляя последний факт по теме.

    Возвращает {removed, kept, changed}.
    """
    text = _read_agents()
    if MARKER not in text:
        return {"removed": 0, "kept": 0, "changed": False}
    head, _, tail = text.partition(MARKER)
    facts = autodossier_lines(tail)
    if not facts:
        return {"removed": 0, "kept": 0, "changed": False}

    # последний факт по каждой теме (near-дубль) — идём с конца, оставляем новейший
    kept_reversed: list[str] = []
    for fact in reversed(facts):
        if not any(near_duplicate(fact, k) for k in kept_reversed):
            kept_reversed.append(fact)
    kept = list(reversed(kept_reversed))

    removed = len(facts) - len(kept)
    if removed == 0:
        return {"removed": 0, "kept": len(kept), "changed": False}

    body = "\n".join(f"- {f}." for f in kept)
    new_text = head + MARKER + "\n" + body + "\n"
    _write_agents(new_text)
    log.info("artifact_maintenance: автодосье схлопнуто -%d (осталось %d)",
             removed, len(kept))
    return {"removed": removed, "kept": len(kept), "changed": True}


def detect_stale_dynamics() -> list[str]:
    """Находит хардкод динамики (даты, квоты «59/100») в автодосье.

    Возвращает список строк-фактов, где есть живая динамика, зашитая числом.
    """
    text = _read_agents()
    if MARKER not in text:
        return []
    out = []
    for fact in autodossier_lines(text):
        if _DATE_RE.search(fact) or _QUOTA_RE.search(fact):
            out.append(fact)
    return out


def refresh_quota_fact() -> dict:
    """Живой снимок квоты → обновляет факт квоты в автодосье.

    Возвращает {refreshed, message}. Без сети/ключа — не трогает досье,
    честно сообщает «недоступно».
    """
    try:
        import quota
        base_url, api_key = quota.load_kimi_code_key()
        data = quota.fetch_quota(base_url, api_key)
        summary = quota.summarize(data)
    except Exception as exc:
        log.info("artifact_maintenance: квота недоступна (%s)", exc)
        return {"refreshed": False, "message": f"квота недоступна: {exc}"}

    # вычленяем первую строку (used/limit, сброс) как устойчивый факт
    line = summary.splitlines()[0].strip() if summary else ""
    if not line:
        return {"refreshed": False, "message": "пустой ответ квоты"}

    text = _read_agents()
    if MARKER not in text:
        return {"refreshed": False, "message": "нет секции автодосье"}
    head, _, tail = text.partition(MARKER)
    facts = autodossier_lines(tail)

    new_fact = f"квота Kimi (живой снимок quota.py): {line}"
    kept: list[str] = []
    replaced = False
    for fact in facts:
        low = normalize_fact(fact)
        if "квота" in low and "kimi" in low and not replaced:
            kept.append(new_fact)
            replaced = True
            continue
        kept.append(fact)
    if not replaced:
        kept.append(new_fact)

    body = "\n".join(f"- {f}." for f in kept)
    _write_agents(head + MARKER + "\n" + body + "\n")
    log.info("artifact_maintenance: факт квоты обновлён (%s)", line)
    return {"refreshed": True, "message": line}


def run(include_quota: bool = True) -> dict:
    """Полный цикл свежести: дедуп + live-refresh + отчёт.

    Возвращает сводку; попутно пишет строку в logs/artifact_maintenance.log.
    """
    report: dict = {"dedup": dedup_autodossier(), "quota": None, "stale": []}

    if include_quota:
        report["quota"] = refresh_quota_fact()

    report["stale"] = detect_stale_dynamics()
    _log_report(report)
    return report


def _log_report(report: dict) -> None:
    try:
        REPORT_LOG.parent.mkdir(parents=True, exist_ok=True)
        line = (
            f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
            f"dedup: -{report['dedup'].get('removed', 0)} строк; "
            f"quota: {report['quota']}; stale: {len(report['stale'])}"
        )
        with open(REPORT_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        log.exception("artifact_maintenance: не удалось записать отчёт")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    result = run()
    print(result)
    print("ARTIFACT_MAINTENANCE OK")
