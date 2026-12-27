from __future__ import annotations

from dataclasses import dataclass, field


ADVISE = "advise"
DIGEST = "digest"
IGNORE = "ignore"


@dataclass(frozen=True)
class PriorityDecision:
    action: str
    score: float
    reasons: tuple[str, ...] = field(default_factory=tuple)

    @property
    def reason(self) -> str:
        return ", ".join(self.reasons) or "низкий приоритет"


RULES = (
    (("срочно", "дедлайн", "горит", "asap"), 0.25, "срочность"),
    (("договорились", "обещал", "обещаю", "нужно подготовить", "надо подготовить"), 0.25, "обязательство"),
    (("ждёт ответа", "ждет ответа", "заблокирован", "блокирует", "не работает", "упал", "ошибка", "зациклился"), 0.30, "блокер"),
    (("решили", "согласовали", "зафиксировали"), 0.20, "решение"),
    (("бюджет", "контракт", "оплата", "релиз", "инцидент", "прод"), 0.15, "влияние на работу"),
)
NOISE = ("аниме", "субтитры", "продолжение следует", "музыка", "сериал")
CATEGORY_BASE = {
    "activity": 0.0,
    "entity": 0.15,
    "screen_alert": 0.25,
    "claude_help": 0.65,
    "negotiation": 0.45,
    "meeting_note": 0.45,
}
SOURCE_CONFIDENCE = {"audio": 0.65, "screen": 0.70, "activity": 0.95, "telemost": 0.75}


def evaluate(event: dict) -> PriorityDecision:
    category = event.get("category", "screen_alert")
    if category == "activity" or event.get("kind") == "activity_change":
        return PriorityDecision(IGNORE, 0.0, ("фоновая смена окна",))
    text = event.get("text", "").lower()
    source = event.get("source", "")
    confidence = float(event.get("confidence", SOURCE_CONFIDENCE.get(source, 0.65)))
    base = CATEGORY_BASE.get(category, 0.20)
    score = base
    reasons: list[str] = []
    for markers, weight, reason in RULES:
        if any(marker in text for marker in markers):
            score += weight
            reasons.append(reason)
    noisy = any(marker in text for marker in NOISE)
    if noisy and not any(reason == "блокер" for reason in reasons):
        return PriorityDecision(IGNORE, 0.0, ("признаки медиа/шума",))
    score = max(0.0, min(1.0, score * confidence))
    if not reasons:
        reasons.append("контекстное событие")
    if score >= 0.42:
        return PriorityDecision(ADVISE, score, tuple(reasons))
    if score >= 0.18:
        return PriorityDecision(DIGEST, score, tuple(reasons))
    return PriorityDecision(IGNORE, score, tuple(reasons))
