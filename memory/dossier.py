"""Досье AGENTS.md, которое Рафаил правит сама (саморазвитие).

Команды из диалога: «запомни: …» / «запиши …» — добавить факт,
«забудь …» — убрать строки с упоминанием. Только секция «Автодосье»,
ручные разделы юзера не трогаем.

Защита от раздувания: `remember` не добавляет near-дубликаты (нормализованное
совпадение или высокая доля общих токенов с уже записанной строкой автодосье).
Это корневой фикс раздувания автодосье: вариация одного факта («дубли
архивируются молча» и т.п.) пишется один раз, а не десятками строк.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
import os

log = logging.getLogger("rafail.dossier")

MARKER = "## Автодосье (пополняет Рафаил)"

_WORD_RE = re.compile(r"[a-zа-яё0-9]+")


def _path() -> Path:
    override = os.environ.get("RAFAIL_AGENTS")
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent / "AGENTS.md"


def _ensure_section(text: str) -> str:
    if MARKER in text:
        return text
    return text.rstrip() + f"\n\n{MARKER}\n"


def normalize_fact(s: str) -> str:
    """Каноническая форма факта для сравнения (строчные, только буквы/цифры)."""
    return " ".join(_WORD_RE.findall((s or "").lower()))


def _tokens(s: str) -> set[str]:
    return {t for t in normalize_fact(s).split() if len(t) >= 3}


def near_duplicate(a: str, b: str) -> bool:
    """Похожи ли два факта (для дедупа): равенство нормы, вложенность
    или ≥80% общих значимых токенов. Служебные частицы («не», «в», «и»)
    отбрасываются — поэтому «мост v2 завершён» и «мост v2 не завершён»
    считаются одним фактом (противоречивый статус схлопывается)."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    na, nb = normalize_fact(a), normalize_fact(b)
    if na == nb or na in nb or nb in na:
        return True
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if len(small) < 3:
        return False
    return len(small & big) / len(small) >= 0.8


def autodossier_lines(text: str) -> list[str]:
    """Строки-факты секции автодосье (без маркера и ручных разделов)."""
    if MARKER in text:
        text = text.partition(MARKER)[2]
    facts = []
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("-"):
            s = s.lstrip("-• ").strip().rstrip(".")
            if s:
                facts.append(s)
    return facts


def remember(fact: str) -> bool:
    """Добавить факт в автодосье. True — записано (False — уже знаем/дубль)."""
    fact = fact.strip().strip(".")
    if len(fact) < 3:
        return False
    p = _path()
    text = p.read_text(encoding="utf-8") if p.exists() else "# Досье\n"
    text = _ensure_section(text)
    if fact.lower() in text.lower():
        return False   # уже знаем (точная подстрока)
    for existing in autodossier_lines(text):
        if near_duplicate(fact, existing):
            log.info("досье: near-дубль, пропускаю %r", fact[:60])
            return False
    line = f"- {fact}."
    p.write_text(text.rstrip() + f"\n{line}\n", encoding="utf-8")
    log.info("досье: запомнила %r", fact[:60])
    return True


def forget(keyword: str) -> int:
    """Убрать строки автодосье, содержащие keyword. Возвращает число удалённых."""
    keyword = keyword.strip().lower()
    if len(keyword) < 2:
        return 0
    p = _path()
    if not p.exists():
        return 0
    text = p.read_text(encoding="utf-8")
    if MARKER not in text:
        return 0
    head, _, tail = text.partition(MARKER)
    kept = [ln for ln in tail.splitlines()
            if not (ln.strip().startswith("-") and keyword in ln.lower())]
    removed = len(tail.splitlines()) - len(kept)
    if removed:
        p.write_text(head + MARKER + "\n" + "\n".join(kept).lstrip("\n") + "\n",
                      encoding="utf-8")
        log.info("досье: забыла %d строк по %r", removed, keyword[:40])
    return removed


if __name__ == "__main__":
    import tempfile, os
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["RAFAIL_AGENTS"] = str(Path(tmp) / "AGENTS.md")
        assert remember("тестовый факт про харнесс")
        assert not remember("тестовый факт про харнесс")   # дубль
        assert not remember("тестовый факт про харнесс и его настройку")  # near-дубль
        assert remember("мост v2 завершён")
        assert not remember("мост v2 не завершён")          # противоречие схлопывается
        assert forget("харнесс") == 1
        assert forget("несуществующее") == 0
    print("DOSSIER OK")
