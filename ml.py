"""Предиктивная модель Рафаила: какие советы примут + ритуалы пользователя.

Два локальных механизма без внешних ML-зависимостей (только numpy — он уже
приезжает с torch):

1. TipPredictor — логистическая регрессия поверх фич события (час, категория,
   источник, хэши слов). Обучается на фидбэке советов (accepted/dismissed/wrong)
   из SQLite, дообучается инкрементально после каждой оценки пользователем.
   Применение: мягкий буст приоритета и отсев советов, которые не примут.

2. detect_rituals — детектор периодичности: события, повторяющиеся в одном часу
   ≥ N раз за окно дней. Даёт Рафаилу предиктивные напоминания
   («сейчас обычно ты…») и отвечает на «мои ритуалы».

Всё локально, модель — JSON в memory/ml_model.json.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
from datetime import datetime
from pathlib import Path

import numpy as np

log = logging.getLogger("rafail.ml")

CATEGORIES = ("screen_alert", "entity", "meeting_summary", "ritual", "other")
SOURCES = ("screen", "audio", "activity", "telemost", "chat", "kimi", "other")
N_WORD_BUCKETS = 16
DIM = 3 + len(CATEGORIES) + len(SOURCES) + N_WORD_BUCKETS
MIN_TRAIN_SAMPLES = 20

WORD_RE = re.compile(r"[a-zа-яё0-9]+")


def featurize(ev: dict) -> np.ndarray:
    """Событие -> вектор фиксированной размерности (только локальные данные)."""
    ts = ev.get("ts") or time.time()
    t = datetime.fromtimestamp(ts)
    hour = t.hour + t.minute / 60.0
    feats = [math.sin(2 * math.pi * hour / 24.0),
             math.cos(2 * math.pi * hour / 24.0),
             1.0 if t.weekday() >= 5 else 0.0]
    cat = ev.get("category", "other")
    feats += [1.0 if cat == c else 0.0 for c in CATEGORIES]
    src = ev.get("source", "other")
    feats += [1.0 if src == s else 0.0 for s in SOURCES]
    words = [0.0] * N_WORD_BUCKETS
    for w in WORD_RE.findall(str(ev.get("text", "")).lower())[:50]:
        h = int(hashlib.md5(w.encode("utf-8")).hexdigest(), 16) % N_WORD_BUCKETS
        words[h] = min(1.0, words[h] + 0.25)
    return np.array(feats + words, dtype=float)


class LogReg:
    """Минимальная логистическая регрессия (полносвязный слой + сигмоида)."""

    def __init__(self, dim: int = DIM):
        self.w = np.zeros(dim)
        self.b = 0.0

    def prob(self, x: np.ndarray) -> float:
        z = float(x @ self.w + self.b)
        z = max(-30.0, min(30.0, z))
        return 1.0 / (1.0 + math.exp(-z))

    def fit(self, X: np.ndarray, y: np.ndarray, epochs: int = 200,
            lr: float = 0.5, l2: float = 1e-3) -> None:
        n = max(1, len(y))
        for _ in range(epochs):
            z = np.clip(X @ self.w + self.b, -30, 30)
            p = 1.0 / (1.0 + np.exp(-z))
            err = (p - y) / n
            self.w -= lr * (X.T @ err + l2 * self.w)
            self.b -= lr * float(err.sum())

    def to_json(self) -> dict:
        return {"w": self.w.tolist(), "b": self.b}

    @classmethod
    def from_json(cls, data: dict) -> "LogReg":
        m = cls()
        m.w = np.array(data["w"], dtype=float)
        m.b = float(data["b"])
        return m


class TipPredictor:
    """Предсказание P(пользователь примет совет). Обучение на фидбэке."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.model = LogReg()
        self.n_train = 0
        self.trained_at = 0.0
        self._replay: list[tuple[np.ndarray, int]] = []
        self._load()

    # --- состояние ---
    @property
    def ready(self) -> bool:
        return self.n_train >= MIN_TRAIN_SAMPLES

    def _load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.model = LogReg.from_json(data["model"])
            self.n_train = int(data.get("n_train", 0))
            self.trained_at = float(data.get("trained_at", 0))
            log.info("ML: модель загружена (n_train=%d)", self.n_train)
        except (OSError, ValueError, KeyError):
            log.info("ML: сохранённой модели нет, старт с нуля")

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(
            {"model": self.model.to_json(), "n_train": self.n_train,
             "trained_at": self.trained_at}), encoding="utf-8")

    # --- обучение ---
    def train(self, examples: list[tuple[dict, int]]) -> dict:
        """Полное переобучение на выборке [(событие, метка 1=принят/0=отклонён)]."""
        if not examples:
            return {"trained": 0}
        X = np.array([featurize(ev) for ev, _ in examples])
        y = np.array([label for _, label in examples], dtype=float)
        self.model.fit(X, y)
        preds = (X @ self.model.w + self.model.b) > 0
        acc = float((preds == (y > 0.5)).mean())
        self.n_train = len(examples)
        self.trained_at = time.time()
        self._replay = [(x, int(lbl)) for x, lbl in zip(X, y)][-500:]
        self.save()
        log.info("ML: переобучение на %d примерах, точность на выборке %.2f",
                 len(examples), acc)
        return {"trained": len(examples), "accuracy": round(acc, 3)}

    def partial_fit(self, ev: dict, label: int, epochs: int = 30):
        """Инкремент дообучения после каждой оценки пользователя."""
        x = featurize(ev)
        self._replay.append((x, int(label)))
        self._replay = self._replay[-500:]
        if len(self._replay) >= 4:
            X = np.array([rx for rx, _ in self._replay])
            y = np.array([ry for _, ry in self._replay], dtype=float)
            self.model.fit(X, y, epochs=epochs)
        self.n_train += 1
        self.trained_at = time.time()
        self.save()

    # --- предсказание ---
    def predict_proba(self, ev: dict) -> float:
        """P(совет по этому событию будет принят), 0..1."""
        return self.model.prob(featurize(ev))


def detect_rituals(triggers: list[dict], days: int = 14,
                   min_count: int = 3, limit: int = 8) -> list[dict]:
    """Периодичность: (источник/вид, час) с ≥ min_count повторов за days дней.

    triggers — строки из store.triggers_since(). Возвращает
    [{"key", "hour", "count"}] по убыванию устойчивости.
    """
    cutoff = time.time() - days * 86400
    from collections import Counter
    groups: dict[str, Counter] = {}
    for tr in triggers:
        if tr.get("ts", 0) < cutoff:
            continue
        key = f"{tr.get('source', '?')}/{tr.get('kind', '?')}"
        hour = datetime.fromtimestamp(tr["ts"]).hour
        groups.setdefault(key, Counter())[hour] += 1
    patterns = []
    for key, hours in groups.items():
        hour, n = hours.most_common(1)[0]
        if n >= min_count:
            patterns.append({"key": key, "hour": hour, "count": n})
    patterns.sort(key=lambda p: (-p["count"], p["key"]))
    return patterns[:limit]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    # синтетическая проверка: утренние рабочие события принимают, ночной шум — нет
    now = time.time()
    examples = []
    for i in range(30):
        examples.append(({"category": "entity", "source": "audio",
                          "text": "бюджет согласовать", "ts": now - 86400 * (i % 14)}, 1))
        examples.append(({"category": "screen_alert", "source": "screen",
                          "text": "anime серия", "ts": now - 86400 * (i % 14) + 11 * 3600}, 0))
    p = TipPredictor(Path("memory/ml_model.json"))
    stats = p.train(examples)
    good = p.predict_proba({"category": "entity", "source": "audio",
                            "text": "дедлайн по контракту", "ts": now})
    bad = p.predict_proba({"category": "screen_alert", "source": "screen",
                           "text": "anime", "ts": now + 11 * 3600})
    print("train:", stats)
    print(f"P(принят|работа)={good:.2f}  P(принят|аниме)={bad:.2f}")
    ok = stats.get("accuracy", 0) >= 0.7 and good > bad
    print("ML OK" if ok else "ML WEAK")
