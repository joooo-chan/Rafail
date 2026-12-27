"""Хранилище Рафаила: SQLite.

Таблицы:
  triggers        — лог всех событий от сенсоров
  tips            — советы, выданные brain, с фидбэком (accepted/dismissed)
  projects        — текущие проекты (зеркало AGENTS.md, редактируется вручную)
  trigger_weights — веса сущностей для самообучения (memory/learning.py)
  activities     — хронология metadata активных окон
  memories       — структурированные факты, решения и сроки
  feedback_events — причины оценок советов
  digest_items   — события для дневной сводки

Синхронный API с блокировкой; из asyncio вызывать через asyncio.to_thread.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS triggers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    source      TEXT NOT NULL,          -- claude|audio|screen|telemost
    kind        TEXT NOT NULL,          -- question_timeout|repeat_error|session_fail|
                                        -- entity|name_question|silence|screen_alert|meeting_note
    payload     TEXT NOT NULL,          -- JSON с деталями события
    tip_id      INTEGER                 -- какой совет из этого события вырос (NULL пока нет)
);

CREATE TABLE IF NOT EXISTS tips (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    category    TEXT NOT NULL,          -- negotiation|claude_help|screen_alert|meeting_note
    text        TEXT NOT NULL,
    model       TEXT NOT NULL,
    keywords    TEXT NOT NULL DEFAULT '[]',  -- сущности совета для фидбэка по речи
    feedback    TEXT,                   -- NULL | accepted | dismissed | not_now | wrong
    feedback_ts REAL,
    reason      TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS projects (
    name        TEXT PRIMARY KEY,
    goal        TEXT DEFAULT '',
    deadline    TEXT DEFAULT '',
    red_flags   TEXT DEFAULT '',
    updated_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS trigger_weights (
    entity      TEXT PRIMARY KEY,
    weight      REAL NOT NULL DEFAULT 1.0,
    samples     INTEGER NOT NULL DEFAULT 0,
    updated_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    text        TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT 'chat',
    done        INTEGER NOT NULL DEFAULT 0,
    done_ts     REAL
);

CREATE TABLE IF NOT EXISTS daily_usage (
    day         TEXT PRIMARY KEY,
    tokens      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS activities (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    source      TEXT NOT NULL,
    app         TEXT NOT NULL DEFAULT '',
    title       TEXT NOT NULL DEFAULT '',
    kind        TEXT NOT NULL,
    payload     TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS memories (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    updated_at  REAL NOT NULL,
    kind        TEXT NOT NULL,
    project     TEXT NOT NULL DEFAULT 'Общее',
    text        TEXT NOT NULL,
    normalized  TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT '',
    confidence  REAL NOT NULL DEFAULT 0.7,
    active      INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_memories_lookup ON memories(active, kind, project);

CREATE TABLE IF NOT EXISTS feedback_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    tip_id      INTEGER,
    reason      TEXT NOT NULL,
    comment     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS digest_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    source      TEXT NOT NULL,
    text        TEXT NOT NULL,
    reason      TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS maintenance_state (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_triggers_ts ON triggers(ts);
CREATE INDEX IF NOT EXISTS idx_tips_ts ON tips(ts);
"""


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            tip_columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(tips)")}
            if "reason" not in tip_columns:
                self._conn.execute("ALTER TABLE tips ADD COLUMN reason TEXT NOT NULL DEFAULT ''")
            self._conn.commit()

    # --- триггеры ---
    def log_trigger(self, source: str, kind: str, payload: dict) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO triggers(ts, source, kind, payload) VALUES (?, ?, ?, ?)",
                (time.time(), source, kind, json.dumps(payload, ensure_ascii=False)),
            )
            self._conn.commit()
            return cur.lastrowid

    def recent_triggers(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM triggers ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def trigger(self, trigger_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM triggers WHERE id = ?", (trigger_id,)
            ).fetchone()
        return dict(row) if row else None

    def trigger_for_tip(self, tip_id: int) -> dict | None:
        """Триггер, породивший совет (связь: triggers.tip_id -> tips.id)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM triggers WHERE tip_id = ?", (tip_id,)
            ).fetchone()
        return dict(row) if row else None

    def triggers_since(self, since_ts: float, limit: int = 2000) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM triggers WHERE ts > ? ORDER BY id DESC LIMIT ?",
                (since_ts, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def ml_examples(self, limit: int = 2000) -> list[dict]:
        """Обучающая выборка для ML: советы с фидбэком + их триггеры."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.ts, t.category, t.feedback,"
                "       tr.source, tr.kind, tr.payload"
                " FROM tips t JOIN triggers tr ON tr.tip_id = t.id"
                " WHERE t.feedback IN ('accepted', 'dismissed', 'wrong')"
                " ORDER BY t.id DESC LIMIT ?", (limit,),
            ).fetchall()
        examples = []
        for r in rows:
            try:
                payload = json.loads(r["payload"] or "{}")
            except json.JSONDecodeError:
                payload = {}
            examples.append({
                "ev": {"ts": r["ts"], "category": r["category"],
                       "source": r["source"] or "other",
                       "text": str(payload.get("text", ""))[:300]},
                "label": 1 if r["feedback"] == "accepted" else 0,
                "feedback": r["feedback"],
            })
        return examples

    # --- советы ---
    def log_tip(self, category: str, text: str, model: str,
                keywords: list[str] | None = None, trigger_id: int | None = None,
                reason: str = "") -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO tips(ts, category, text, model, keywords, reason) VALUES (?, ?, ?, ?, ?, ?)",
                (time.time(), category, text, model,
                 json.dumps(keywords or [], ensure_ascii=False), reason),
            )
            if trigger_id is not None:
                self._conn.execute(
                    "UPDATE triggers SET tip_id = ? WHERE id = ?",
                    (cur.lastrowid, trigger_id),
                )
            self._conn.commit()
            return cur.lastrowid

    def set_feedback(self, tip_id: int, feedback: str) -> None:
        assert feedback in ("accepted", "dismissed", "not_now", "wrong")
        with self._lock:
            self._conn.execute(
                "UPDATE tips SET feedback = ?, feedback_ts = ? WHERE id = ?",
                (feedback, time.time(), tip_id),
            )
            self._conn.commit()

    def last_open_tip(self, max_age_sec: float) -> dict | None:
        """Последний совет без фидбэка в пределах окна — кандидат на оценку."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tips WHERE feedback IS NULL AND ts > ? ORDER BY id DESC LIMIT 1",
                (time.time() - max_age_sec,),
            ).fetchone()
        return dict(row) if row else None

    def dismiss_recent_unfeedbacked(self, max_age_sec: float) -> int | None:
        """Пометить свежий совет отклонённым (быстрое скрытие по Ctrl+Alt+H/M).
        Возвращает id совет или None."""
        tip = self.last_open_tip(max_age_sec)
        if tip is None:
            return None
        self.set_feedback(tip["id"], "dismissed")
        return tip["id"]

    def tips_in_window(self, window_sec: float, category: str | None = None,
                       proactive_only: bool = False) -> int:
        """Сколько советов выдано за окно. proactive_only — без учёта ответов
        на голосовые/чат-запросы (они не должны съедать проактивный бюджет)."""
        sql = "SELECT COUNT(*) c FROM tips WHERE ts > ?"
        args: list = [time.time() - window_sec]
        if category is not None:
            sql += " AND category = ?"
            args.append(category)
        if proactive_only:
            sql += " AND category != 'voice_query'"
        with self._lock:
            return self._conn.execute(sql, tuple(args)).fetchone()["c"]

    def feedback_stats(self) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) total,"
                " SUM(CASE WHEN feedback='accepted' THEN 1 ELSE 0 END) accepted,"
                " SUM(CASE WHEN feedback='dismissed' THEN 1 ELSE 0 END) dismissed,"
                " SUM(CASE WHEN feedback='not_now' THEN 1 ELSE 0 END) not_now,"
                " SUM(CASE WHEN feedback='wrong' THEN 1 ELSE 0 END) wrong"
                " FROM tips"
            ).fetchone()
        accepted = row["accepted"] or 0
        dismissed = row["dismissed"] or 0
        wrong = row["wrong"] or 0
        judged = accepted + dismissed + wrong
        return {"total": row["total"] or 0, "accepted": accepted,
                "dismissed": dismissed, "not_now": row["not_now"] or 0,
                "wrong": wrong, "usefulness": round(accepted / judged, 3) if judged else None}

    def record_feedback(self, tip_id: int, reason: str, comment: str = "") -> None:
        self.set_feedback(tip_id, reason)
        with self._lock:
            self._conn.execute(
                "INSERT INTO feedback_events(ts, tip_id, reason, comment) VALUES (?, ?, ?, ?)",
                (time.time(), tip_id, reason, comment[:500]),
            )
            self._conn.commit()

    # --- хронология, память и сводка ---
    def log_activity(self, source: str, kind: str, app: str = "", title: str = "",
                     payload: dict | None = None) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO activities(ts, source, app, title, kind, payload) VALUES (?, ?, ?, ?, ?, ?)",
                (time.time(), source, app[:120], title[:500], kind,
                 json.dumps(payload or {}, ensure_ascii=False)),
            )
            self._conn.commit()
            return cur.lastrowid

    def recent_activities(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM activities ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def normalize_memory(text: str) -> str:
        return " ".join(text.lower().split())[:500]

    def remember(self, kind: str, text: str, project: str = "Общее",
                 source: str = "", confidence: float = 0.7) -> tuple[int, bool] | None:
        text = " ".join(text.strip().split())[:500]
        if len(text) < 3:
            return None
        normalized = self.normalize_memory(text)
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM memories WHERE kind=? AND project=? AND normalized=?",
                (kind, project, normalized),
            ).fetchone()
            if row:
                self._conn.execute(
                    "UPDATE memories SET updated_at=?, source=?, confidence=MAX(confidence, ?), active=1"
                    " WHERE id=?", (now, source, confidence, row["id"]),
                )
                self._conn.commit()
                return row["id"], False
            cur = self._conn.execute(
                "INSERT INTO memories(ts, updated_at, kind, project, text, normalized, source, confidence)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (now, now, kind, project, text, normalized, source, confidence),
            )
            self._conn.commit()
            return cur.lastrowid, True

    def memories(self, query: str = "", limit: int = 12) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM memories WHERE active=1 ORDER BY updated_at DESC LIMIT 300"
            ).fetchall()
        tokens = {t for t in self.normalize_memory(query).split() if len(t) >= 3}
        scored = []
        for row in rows:
            text = row["normalized"]
            score = sum(1 for token in tokens
                        if token in text or (len(token) >= 6 and token[:6] in text))
            if not tokens or score:
                scored.append((score, row["updated_at"], dict(row)))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in scored[:limit]]

    def forget_memories(self, keyword: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE memories SET active=0, updated_at=? WHERE active=1 AND normalized LIKE ?",
                (time.time(), f"%{self.normalize_memory(keyword)}%"),
            )
            self._conn.commit()
            return cur.rowcount

    def add_digest(self, source: str, text: str, reason: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO digest_items(ts, source, text, reason) VALUES (?, ?, ?, ?)",
                (time.time(), source, text[:1000], reason[:300]),
            )
            self._conn.commit()

    def digest_since(self, since_ts: float, limit: int = 30) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM digest_items WHERE ts>=? ORDER BY id DESC LIMIT ?",
                (since_ts, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def maintenance_state(self, key: str, default: float = 0.0) -> float:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM maintenance_state WHERE key=?", (key,)).fetchone()
        return float(row["value"]) if row else default

    def set_maintenance_state(self, key: str, value: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO maintenance_state(key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            self._conn.commit()

    def cleanup_memory(self, now: float | None = None) -> dict[str, int]:
        now = now or time.time()
        day = 86400
        with self._lock:
            activities = self._conn.execute(
                "DELETE FROM activities WHERE ts<?", (now - 14 * day,)).rowcount
            triggers = self._conn.execute(
                "DELETE FROM triggers WHERE ts<? AND tip_id IS NULL", (now - 30 * day,)).rowcount
            digest = self._conn.execute(
                "DELETE FROM digest_items WHERE ts<?", (now - 14 * day,)).rowcount
            inactive = self._conn.execute(
                "DELETE FROM memories WHERE active=0 AND updated_at<?", (now - 30 * day,)).rowcount
            deadlines = self._conn.execute(
                "UPDATE memories SET active=0 WHERE kind='deadline' AND active=1 AND updated_at<?",
                (now - 45 * day,)).rowcount
            tasks = self._conn.execute(
                "DELETE FROM tasks WHERE done=1 AND done_ts<?", (now - 30 * day,)).rowcount
            self._conn.commit()
        return {"activities": activities, "triggers": triggers, "digest": digest,
                "inactive_memories": inactive, "expired_deadlines": deadlines, "done_tasks": tasks}

    def deactivate_memory_guarded(self, memory_id: int, older_than: float,
                                  max_confidence: float = 0.75) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE memories SET active=0, updated_at=?"
                " WHERE id=? AND active=1 AND updated_at<? AND confidence<=?"
                " AND kind NOT IN ('decision', 'fact')",
                (time.time(), memory_id, older_than, max_confidence),
            )
            self._conn.commit()
            return cur.rowcount == 1

    # --- задачи и дневной расход ---
    def add_task(self, text: str, source: str = "chat") -> int | None:
        text = " ".join(text.strip().split())[:300]
        if len(text) < 3:
            return None
        with self._lock:
            duplicate = self._conn.execute(
                "SELECT id FROM tasks WHERE done=0 AND LOWER(text)=LOWER(?)", (text,)
            ).fetchone()
            if duplicate:
                return None
            cur = self._conn.execute(
                "INSERT INTO tasks(ts, text, source) VALUES (?, ?, ?)",
                (time.time(), text, source),
            )
            self._conn.commit()
            return cur.lastrowid

    def tasks(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE done=0 ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def complete_task(self, ref: str) -> dict | None:
        ref = ref.strip()
        with self._lock:
            if ref.isdigit():
                row = self._conn.execute(
                    "SELECT * FROM tasks WHERE id=? AND done=0", (int(ref),)
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM tasks WHERE done=0 AND LOWER(text) LIKE LOWER(?)"
                    " ORDER BY id DESC LIMIT 1", (f"%{ref}%",)
                ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE tasks SET done=1, done_ts=? WHERE id=?", (time.time(), row["id"])
            )
            self._conn.commit()
            return dict(row)

    def daily_usage(self, day: str | None = None) -> int:
        from datetime import datetime
        day = day or datetime.now().date().isoformat()
        with self._lock:
            row = self._conn.execute("SELECT tokens FROM daily_usage WHERE day=?", (day,)).fetchone()
        return int(row["tokens"]) if row else 0

    def add_daily_usage(self, tokens: int, day: str | None = None) -> int:
        from datetime import datetime
        day = day or datetime.now().date().isoformat()
        with self._lock:
            self._conn.execute(
                "INSERT INTO daily_usage(day, tokens) VALUES (?, ?)"
                " ON CONFLICT(day) DO UPDATE SET tokens=tokens+excluded.tokens",
                (day, max(0, int(tokens))),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT tokens FROM daily_usage WHERE day=?", (day,)).fetchone()
            return int(row["tokens"])

    # --- проекты ---
    def upsert_project(self, name: str, goal: str = "", deadline: str = "",
                       red_flags: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO projects(name, goal, deadline, red_flags, updated_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(name) DO UPDATE SET goal=excluded.goal,"
                " deadline=excluded.deadline, red_flags=excluded.red_flags,"
                " updated_at=excluded.updated_at",
                (name, goal, deadline, red_flags, time.time()),
            )
            self._conn.commit()

    def projects(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM projects ORDER BY updated_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    # --- веса обучения ---
    def get_weights(self) -> dict[str, dict]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM trigger_weights").fetchall()
        return {r["entity"]: {"weight": r["weight"], "samples": r["samples"]}
                for r in rows}

    def adjust_weight(self, entity: str, delta: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO trigger_weights(entity, weight, samples, updated_at)"
                " VALUES (?, 1.0 + ?, 1, ?)"
                " ON CONFLICT(entity) DO UPDATE SET"
                " weight = MAX(0.1, MIN(3.0, weight + ?)),"
                " samples = samples + 1, updated_at = ?",
                (entity, delta, time.time(), delta, time.time()),
            )
            self._conn.commit()

    def weighted_keywords(self, keywords: list[str]) -> dict[str, float]:
        """Ключевые слова с текущими весами (для фидбэка по речи)."""
        weights = self.get_weights()
        return {k: weights.get(k, {}).get("weight", 1.0) for k in keywords}

    def close(self) -> None:
        with self._lock:
            self._conn.close()


if __name__ == "__main__":
    # самопроверка: временная БД, полный цикл событие → совет → фидбэк → веса
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        db = Store(Path(tmp) / "test.db")

        tid = db.log_trigger("audio", "entity", {"entity": "бюджет", "text": "...бюджет..."})
        print("trigger id:", tid)

        tip_id = db.log_tip("negotiation", "Бюджет назвали. Рекомендую не соглашаться сразу.",
                            "k3-256k", keywords=["бюджет"], trigger_id=tid)
        print("tip id:", tip_id)

        open_tip = db.last_open_tip(60)
        print("open tip:", open_tip["text"][:40], "| keywords:", open_tip["keywords"])

        db.set_feedback(tip_id, "accepted")
        print("feedback stats:", db.feedback_stats())
        print("tips in hour:", db.tips_in_window(3600))

        db.adjust_weight("бюджет", +1.0)
        db.adjust_weight("оффер", -0.5)
        print("weights:", db.get_weights())

        db.upsert_project("Рафаил", goal="фоновый ассистент", red_flags="слив квоты")
        print("projects:", [p["name"] for p in db.projects()])

        print("recent:", [(t["source"], t["kind"]) for t in db.recent_triggers(5)])
        db.close()
        print("SELF-TEST OK")
