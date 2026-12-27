"""Журнал проблем пользователя: осознанные жалобы -> issues.log -> мост Kimi Work.

Договорённость (2026-11-14): пользователь просто называет неудобство вслух или
в чате — команда не нужна. Реплика пользователя проходит детерминированный
детектор жалобы (без LLM, квота не тратится), пишется одной строкой в
C:/dev/rafail/issues.log, и копия уходит в очередь моста для Kimi Work.

Фильтр по построению пути: сюда попадают только voice_query/text_query — то, что
пользователь осознанно адресовал Рафаиле. Обрывы транскриптов, речь собеседников
и срабатывания триггеров журнала не касаются.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from pathlib import Path

log = logging.getLogger("rafail.issues")

PROJECT_ROOT = Path(__file__).resolve().parent
ISSUES_PATH = PROJECT_ROOT / "issues.log"

# Обращение к самой Рафаиле или к её функциям
_SELF_REF = r"(?:\bты\b|\bтебя\b|\bтебе\b|\bтобой\b|\bтво\w*\b|рафаил\w*)"
_FUNC = (r"(?:голос|озвуч\w*|ответ\w*|совет\w*|слыш\w*|мост|чат|оверле\w*|экран|"
         r"транскриб\w*|запис\w*|микрофон|триггер\w*|подсказк\w*)")
# Маркеры неисправности / неудобства
_PROBLEM = (r"(?:не\s+работа\w*|не\s+може\w*|не\s+слыш\w*|не\s+вид\w*|не\s+отвеча\w*|"
            r"обрыва\w*|обрыв\w*|перебива\w*|дослуш\w*|до\s+конца\s+фраз|"
            r"слишком\s+рано|слишком\s+поздно|раньше\s+времен\w*|неудобн\w*|"
            r"глюч\w*|глюк\w*|бесит|крив\w*|слома\w*|баг\w*|тормоз\w*|тупи\w*|"
            r"ерунд\w*|чушь|неправильн\w*|неверн\w*|ошиба\w*)")
_FIX = r"(?:поправ\w*|исправ\w*|почини\w*)"

_COMPLAINT = re.compile(rf"(?=.*(?:{_SELF_REF}|{_FUNC}))(?=.*{_PROBLEM})",
                        re.IGNORECASE | re.DOTALL)
_FIX_REQUEST = re.compile(rf"(?=.*{_FIX})(?=.*{_FUNC})", re.IGNORECASE | re.DOTALL)

DEDUP_SEC = 600        # одинаковая жалоба в окне 10 минут пишется один раз
_recent: dict[str, float] = {}


def detect_complaint(text: str) -> str | None:
    """Осознанная жалоба на работу Рафаилы -> вид ('жалоба'/'просьба исправить')."""
    t = " ".join(text.split())
    if len(t) < 8:
        return None
    if _COMPLAINT.search(t):
        return "жалоба"
    if _FIX_REQUEST.search(t):
        return "просьба исправить"
    return None


def record(text: str, source: str = "voice_query") -> str | None:
    """Одна строка в issues.log. Дубликат в окне DEDUP_SEC не пишется (None)."""
    key = " ".join(text.lower().split())[:120]
    now = time.time()
    for k, ts in list(_recent.items()):
        if now - ts > DEDUP_SEC:
            del _recent[k]
    if key in _recent:
        log.info("issues: дубликат в окне %d с, пропуск", DEDUP_SEC)
        return None
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] ({source}) {' '.join(text.split())}"
    try:
        with open(ISSUES_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        log.exception("issues: не удалось записать в %s", ISSUES_PATH)
        return None
    _recent[key] = now
    log.info("issues: зафиксирована проблема: %s", line[:120])
    return line
