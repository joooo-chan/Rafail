"""Самообучение Рафаила: сигналы фидбэка -> веса триггеров.

Сигналы (все локально, в SQLite):
  on_accepted(tip)      Ctrl+Alt+Y          -> +0.2 на каждое ключевое слово
  on_dismissed(tip)     быстрое скрытие     -> -0.3
  handle_speech(text)   ключевые слова свежего совета прозвучали в речи -> +0.5 и совет закрыт accepted
Веса клампятся 0.1..3.0 (store.adjust_weight), тюнинг активен после
min_samples_before_tune оценок; снапшот в memory/trigger_weights.json.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import yaml

log = logging.getLogger("rafail.learning")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DELTA_ACCEPTED = 0.2
DELTA_DISMISSED = -0.3
DELTA_SPEECH_MATCH = 0.5


class Learning:
    def __init__(self, cfg: dict, store):
        lc = cfg.get("learning", {})
        self.enabled: bool = lc.get("enabled", True)
        self.window_sec: float = lc.get("feedback_window_sec", 300)
        self.min_samples: int = lc.get("min_samples_before_tune", 10)
        self.weights_file: Path = PROJECT_ROOT / lc.get("weights_file", "memory/trigger_weights.json")
        self.store = store

    @property
    def tuning_active(self) -> bool:
        stats = self.store.feedback_stats()
        return stats["accepted"] + stats["dismissed"] + stats["wrong"] >= self.min_samples

    def _bump(self, keywords: list[str], delta: float, reason: str):
        if not self.enabled or not self.tuning_active:
            log.info("тюнинг выключен/рано (%s): %s не меняю", reason, keywords)
            return
        for kw in keywords:
            self.store.adjust_weight(kw, delta)
            log.info("вес %r: %+.2f (%s)", kw, delta, reason)
        self._snapshot()

    def _snapshot(self):
        self.weights_file.parent.mkdir(parents=True, exist_ok=True)
        self.weights_file.write_text(
            json.dumps(self.store.get_weights(), ensure_ascii=False, indent=1),
            encoding="utf-8")

    # --- сигналы ---
    def on_accepted(self, tip: dict):
        kws = json.loads(tip.get("keywords") or "[]")
        self._bump(kws, DELTA_ACCEPTED, f"accepted tip#{tip['id']}")

    def on_dismissed(self, tip: dict):
        kws = json.loads(tip.get("keywords") or "[]")
        self._bump(kws, DELTA_DISMISSED, f"dismissed tip#{tip['id']}")

    def handle_speech(self, text: str):
        """Речь пользователя: если повторяет ключевые слова свежего совета —
        совет принят (+вес). Зовётся из audio_watcher для каждой реплики."""
        tip = self.store.last_open_tip(self.window_sec)
        if not tip:
            return
        kws = json.loads(tip.get("keywords") or "[]")
        low = text.lower()
        hits = [k for k in kws if k and k.lower() in low]
        if hits:
            self.store.set_feedback(tip["id"], "accepted")
            self._bump(hits, DELTA_SPEECH_MATCH, f"речь подтвердила tip#{tip['id']}")
            log.info("совет #%d подтверждён речью: %s", tip["id"], hits)


if __name__ == "__main__":
    import argparse, tempfile
    parser = argparse.ArgumentParser(description="Самообучение Рафаила")
    parser.add_argument("--simulate", action="store_true",
                        help="прогон сценария на временной БД")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    if not args.simulate:
        print("Проверка: --simulate")
        raise SystemExit(0)

    cfg = yaml.safe_load(open(PROJECT_ROOT / "config.yaml", encoding="utf-8"))
    cfg["learning"]["min_samples_before_tune"] = 0   # в симуляции тюним сразу
    from memory.store import Store

    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "sim.db")
        lr = Learning(cfg, store)

        tid = store.log_trigger("audio", "entity", {"entity": "бюджет", "text": "бюджет..."})
        tip1 = store.log_tip("negotiation", "Не соглашайся сразу на бюджет.",
                             "k3-256k", keywords=["бюджет"], trigger_id=tid)
        lr.on_accepted(store.last_open_tip(300))
        print("веса после accepted:", store.get_weights())
        assert store.get_weights()["бюджет"]["weight"] > 1.0

        store.set_feedback(tip1, "accepted")
        tip2 = store.log_tip("negotiation", "Дедлайн — красная зона.",
                             "k3-256k", keywords=["дедлайн"])
        lr.on_dismissed({"id": tip2, "keywords": '["дедлайн"]'})
        print("веса после dismissed:", store.get_weights())
        assert store.get_weights()["дедлайн"]["weight"] < 1.0

        # речь подтверждает открытый совет
        tip3 = store.log_tip("negotiation", "Зафиксируй оффер письменно.",
                             "k3-256k", keywords=["оффер"])
        lr.handle_speech("давай зафиксируем оффер в письме")
        t = store.last_open_tip(300)
        assert t is None or t["id"] != tip3  # закрыт accepted'ом
        print("речь-фидбэк: ok, веса:", store.get_weights())
        assert store.get_weights()["оффер"]["weight"] > 1.0

        print("LEARNING OK")
        store.close()
