"""Сбор и склейка ростера встречи: имена участников + «кто когда говорил».

Во время созвона два источника пишут в один объект:
  - диаризация (audio_watcher) — события «(время, Участник N)»;
  - vision-ростер (screen_watcher.meeting_context) — имена видимых участников и
    «(время, имя активного спикера)».

На выходе `to_dict()` отдаёт список участников и приблизительное сопоставление
«Участник N -> имя» (по совпадению таймкодов с допуском, голосованием). Сопоставление
лучший-эффорт: vision-сэмплы редкие, активный спикер меняется — имена приблизительные.
"""
from __future__ import annotations

import threading
import time
from collections import Counter


class MeetingRoster:
    def __init__(self):
        self._lock = threading.Lock()
        self.participants: set[str] = set()
        self.speaker_events: list[tuple[float, str]] = []   # (ts, label) от диаризации
        self.name_events: list[tuple[float, str]] = []      # (ts, name) от vision

    def add_speaker_event(self, ts: float, label: str) -> None:
        with self._lock:
            self.speaker_events.append((ts, label))

    def add_name_event(self, ts: float, name: str) -> None:
        with self._lock:
            self.name_events.append((ts, name))

    def add_participants(self, names) -> None:
        with self._lock:
            for n in names:
                n = str(n).strip()
                if n:
                    self.participants.add(n)

    def resolve_names(self, tolerance: float = 15.0) -> dict[str, str]:
        """«Участник N -> имя»: голосование имён рядом с событиями диаризации."""
        with self._lock:
            speaker_events = list(self.speaker_events)
            name_events = list(self.name_events)
        votes: dict[str, Counter] = {}
        for ts, label in speaker_events:
            if label in ("Я", "Участники"):
                continue
            for nts, name in name_events:
                if abs(ts - nts) <= tolerance:
                    votes.setdefault(label, Counter())[name] += 1
        mapping: dict[str, str] = {}
        for label, counter in votes.items():
            name, _count = counter.most_common(1)[0]
            mapping[label] = name
        return mapping

    def to_dict(self, tolerance: float = 15.0) -> dict:
        with self._lock:
            participants = sorted(self.participants)
        return {"participants": participants,
                "speaker_names": self.resolve_names(tolerance)}

    def reset(self) -> None:
        with self._lock:
            self.participants.clear()
            self.speaker_events.clear()
            self.name_events.clear()
