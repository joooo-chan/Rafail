"""Локальный мост Рафаил <-> Kimi с legacy API и надёжным протоколом v2.

Только 127.0.0.1. MCP и CLI используют один TaskStore: poll выдаёт временную
аренду, ack фиксирует terminal-результат, push пишет события в persistent Inbox.

Legacy API:
  GET  /pending?model=TAG — destructive drain; арендованные v2-задачи не забирает
  POST /say, /notify, /ask; GET /outbox, /history, /status

API v2:
  POST /v2/poll   {"model", "limit", "wait_sec", "lease_sec"}
  POST /v2/extend {"task_id", "lease_id", "lease_sec"}
  POST /v2/push   {"event_id", "task_id", "lease_id", "kind", "text", ...}
  POST /v2/ack    {"task_id", "lease_id", "status", "result", ...}
"""
from __future__ import annotations

import hashlib
import json
import logging
import queue
import re
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger("rafail.relay")

MODEL_MARK = re.compile(r"^\s*\[model:([A-Za-z0-9._-]+)\]\s*", re.IGNORECASE)
EFFORT_MARK = re.compile(r"^\s*\[effort:(low|high|max)\]\s*", re.IGNORECASE)
DEFAULT_TAG = "default"
PROTOCOL = "rafail-kimi/v2"
V2_MODELS = {"default", "k3", "k3d1"}
V2_STATUSES = {"done", "failed", "skipped"}
TERMINAL_RETENTION_SEC = 30 * 24 * 3600
MAX_TEXT_CHARS = 100_000


class BridgeError(ValueError):
    """Ошибка протокола с машинным кодом для MCP/CLI."""

    def __init__(self, code: str, message: str, http_status: int = 400):
        super().__init__(message)
        self.code = code
        self.http_status = http_status

    def as_dict(self) -> dict:
        return {"ok": False, "error": {"code": self.code, "message": str(self)}}


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def _fingerprint(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _int_arg(value, default: int, minimum: int, maximum: int, name: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise BridgeError("INVALID_ARGUMENT", f"{name} должен быть целым")
    try:
        result = int(value)
    except (TypeError, ValueError):
        raise BridgeError("INVALID_ARGUMENT", f"{name} должен быть целым")
    if not minimum <= result <= maximum:
        raise BridgeError("INVALID_ARGUMENT",
                          f"{name} должен быть в диапазоне {minimum}..{maximum}")
    return result


def _id_arg(value, name: str, required: bool = True) -> str:
    result = str(value or "").strip()
    if required and not result:
        raise BridgeError("INVALID_ARGUMENT", f"Нужен {name}")
    if len(result) > 128:
        raise BridgeError("INVALID_ARGUMENT", f"{name} слишком длинный")
    return result


class Relay:
    def __init__(self, host: str, port: int, on_say, on_notify=None, on_ask=None,
                 state_path: "Path | None" = None):
        self._host = host
        self._port = port
        self._on_say = on_say
        self._on_notify = on_notify or on_say
        self._on_ask = on_ask
        self._kimi_log: deque[dict] = deque(maxlen=20)
        self._outbox: deque[dict] = deque(maxlen=100)
        self._pending: queue.Queue = queue.Queue()
        self._tasks: dict[str, dict] = {}
        self._terminal: dict[str, dict] = {}
        self._inbox: dict[str, dict] = {}
        self._server: ThreadingHTTPServer | None = None
        self._state_path = Path(state_path) if state_path else None
        # Порядок блокировок: state_lock -> pending.mutex. Callback вызываются вне lock.
        self._state_lock = threading.RLock()
        self._condition = threading.Condition(self._state_lock)
        self._dispatch_lock = threading.Lock()
        self._load_state()

    @staticmethod
    def _norm_tag(tag: "str | None") -> "str | None":
        if not tag:
            return None
        tag = str(tag).strip().lower()
        return None if tag in ("", DEFAULT_TAG) else tag

    @staticmethod
    def _norm_entry(item) -> dict:
        """Легаси-запись -> полный конверт; старые элементы получают task_id один раз."""
        source = dict(item) if isinstance(item, dict) else {"text": str(item)}
        state = source.get("state") if source.get("state") in ("queued", "leased") else "queued"
        lease_id = str(source.get("lease_id") or "") or None
        lease_expires_ts = source.get("lease_expires_ts")
        try:
            lease_expires_ts = float(lease_expires_ts) if lease_expires_ts is not None else None
        except (TypeError, ValueError):
            lease_expires_ts = None
        if state == "leased" and (not lease_id or lease_expires_ts is None):
            state, lease_id, lease_expires_ts = "queued", None, None
        try:
            created_ts = float(source.get("created_ts", time.time()))
        except (TypeError, ValueError):
            created_ts = time.time()
        return {
            "text": str(source.get("text", "")),
            "model": source.get("model"),
            "effort": source.get("effort"),
            "task_id": str(source.get("task_id") or uuid.uuid4().hex),
            "state": state,
            "created_ts": created_ts,
            "attempt": max(0, int(source.get("attempt", 0) or 0)),
            "max_attempts": min(100, max(1, int(source.get("max_attempts", 3) or 3))),
            "lease_id": lease_id,
            "lease_expires_ts": lease_expires_ts,
            "allow_say": bool(source.get("allow_say", False)),
        }

    # --- состояние на диске ---
    def _load_state(self):
        if self._state_path is None or not self._state_path.exists():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            with self._state_lock:
                for item in data.get("pending", []):
                    entry = self._norm_entry(item)
                    if entry["task_id"] in self._tasks:
                        continue
                    self._pending.put(entry)
                    self._tasks[entry["task_id"]] = entry
                for item in data.get("terminal", []):
                    if isinstance(item, dict) and item.get("task_id"):
                        self._terminal[str(item["task_id"])] = item
                for item in data.get("inbox", []):
                    if isinstance(item, dict) and item.get("event_id"):
                        self._inbox[str(item["event_id"])] = item
                for item in data.get("outbox", []):
                    self._outbox.append(item)
                for item in data.get("kimi_log", []):
                    self._kimi_log.append(item)
                self._prune_terminal_locked(time.time())
            log.info("мост: восстановлено из %s (pending=%d, terminal=%d, inbox=%d)",
                     self._state_path, self._pending.qsize(),
                     len(self._terminal), len(self._inbox))
        except Exception:
            log.exception("мост: не удалось прочитать %s, начинаю с чистого листа",
                          self._state_path)

    def _save_state(self, strict: bool = False):
        if self._state_path is None:
            return
        try:
            with self._state_lock:
                self._state_path.parent.mkdir(parents=True, exist_ok=True)
                with self._pending.mutex:
                    pending = list(self._pending.queue)
                payload = {
                    "pending": pending,
                    "terminal": list(self._terminal.values()),
                    "inbox": list(self._inbox.values()),
                    "outbox": list(self._outbox),
                    "kimi_log": list(self._kimi_log),
                }
                tmp = self._state_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                               encoding="utf-8")
                tmp.replace(self._state_path)
        except Exception as exc:
            log.exception("мост: не удалось сохранить состояние")
            if strict:
                raise BridgeError("STORE_UNAVAILABLE",
                                  "Не удалось сохранить состояние моста", 503) from exc

    def _prune_terminal_locked(self, now: float) -> bool:
        cutoff = now - TERMINAL_RETENTION_SEC
        old = [key for key, value in self._terminal.items()
               if float(value.get("acked_at", 0)) < cutoff]
        for key in old:
            del self._terminal[key]
        return bool(old)

    def _terminal_record(self, entry: dict, status: str, result: str,
                         lease_id: str, event_id: str, delivery: str,
                         short: str, now: float, legacy: bool = False) -> dict:
        fingerprint = _fingerprint({
            "lease_id": lease_id, "status": status, "result": result,
            "event_id": event_id, "delivery": delivery, "short": short,
        })
        return {
            "task_id": entry["task_id"], "task": dict(entry), "status": status,
            "result": result, "lease_id": lease_id, "event_id": event_id,
            "delivery": delivery, "short": short, "fingerprint": fingerprint,
            "acked_at": now, "legacy": legacy,
        }

    def _reap_expired_locked(self, now: float) -> bool:
        changed = False
        keep, exhausted = [], []
        with self._pending.mutex:
            items = list(self._pending.queue)
        for entry in items:
            expires = entry.get("lease_expires_ts")
            if entry.get("state") != "leased" or expires is None or expires > now:
                keep.append(entry)
                continue
            changed = True
            old_lease = entry.get("lease_id") or ""
            entry["lease_id"] = None
            entry["lease_expires_ts"] = None
            if int(entry.get("attempt", 0)) >= int(entry.get("max_attempts", 3)):
                entry["state"] = "failed"
                self._terminal[entry["task_id"]] = self._terminal_record(
                    entry, "failed", "Исчерпаны попытки выполнения", old_lease,
                    "", "none", "", now)
                self._tasks.pop(entry["task_id"], None)
                exhausted.append(entry)
            else:
                entry["state"] = "queued"
                keep.append(entry)
        if changed:
            self._replace_pending_locked(keep)
            self._condition.notify_all()
        if exhausted:
            log.warning("мост: исчерпаны попытки задач: %s",
                        ", ".join(e["task_id"] for e in exhausted))
        return changed

    def _replace_pending_locked(self, entries: list):
        replacement: queue.Queue = queue.Queue()
        for entry in entries:
            replacement.put(entry)
        self._pending = replacement

    def _remove_active_locked(self, task_id: str):
        with self._pending.mutex:
            entries = [e for e in self._pending.queue if e.get("task_id") != task_id]
        self._replace_pending_locked(entries)
        self._tasks.pop(task_id, None)

    # --- legacy очередь ---
    def pending_count(self, model: "str | None" = None) -> int:
        tag = self._norm_tag(model)
        with self._state_lock:
            if self._reap_expired_locked(time.time()):
                self._save_state()
            with self._pending.mutex:
                return sum(1 for e in self._pending.queue
                           if e.get("state") == "queued"
                           and (model is None or e.get("model") == tag))

    def pending_by_model(self) -> dict:
        counts: dict[str, int] = {}
        with self._state_lock:
            if self._reap_expired_locked(time.time()):
                self._save_state()
            with self._pending.mutex:
                for entry in self._pending.queue:
                    if entry.get("state") != "queued":
                        continue
                    key = entry.get("model") or DEFAULT_TAG
                    counts[key] = counts.get(key, 0) + 1
        return counts

    def drain_pending(self, model: "str | None" = None) -> list:
        """Legacy destructive drain; leased v2-задачи намеренно пропускаются."""
        tag = self._norm_tag(model)
        taken, rest = [], []
        with self._state_lock:
            if self._reap_expired_locked(time.time()):
                self._save_state()
            with self._pending.mutex:
                items = list(self._pending.queue)
            for entry in items:
                matches = model is None or entry.get("model") == tag
                if entry.get("state") == "queued" and matches:
                    taken.append(entry)
                else:
                    rest.append(entry)
            self._replace_pending_locked(rest)
            now = time.time()
            for entry in taken:
                entry["state"] = "done"
                self._terminal[entry["task_id"]] = self._terminal_record(
                    entry, "done", "", "", "", "none", "", now, legacy=True)
                self._tasks.pop(entry["task_id"], None)
            if taken:
                self._save_state()
        return [entry["text"] for entry in taken]

    def add_reply(self, text: str, model: "str | None" = None,
                  effort: "str | None" = None, allow_say: bool = False,
                  max_attempts: int = 3):
        tag = self._norm_tag(model)
        match = MODEL_MARK.match(text)
        if match:
            if tag is None:
                tag = self._norm_tag(match.group(1))
            text = text[match.end():]
        eff = effort.strip().lower() if effort else None
        match = EFFORT_MARK.match(text)
        if match:
            if eff is None:
                eff = match.group(1).lower()
            text = text[match.end():]
        if eff not in ("low", "high", "max"):
            eff = None
        entry = self._norm_entry({
            "text": text, "model": tag, "effort": eff,
            "allow_say": allow_say, "max_attempts": max_attempts,
        })
        with self._condition:
            self._pending.put(entry)
            self._tasks[entry["task_id"]] = entry
            try:
                self._save_state(strict=True)
            except Exception:
                self._remove_active_locked(entry["task_id"])
                raise
            self._condition.notify_all()
        return entry["task_id"]

    def pending_items(self, model: "str | None" = None) -> list:
        tag = self._norm_tag(model)
        with self._state_lock:
            with self._pending.mutex:
                items = [e for e in self._pending.queue
                         if tag is None or e.get("model") == tag]
            return [{"text": e["text"], "model": e.get("model"),
                     "effort": e.get("effort")} for e in items]

    # --- протокол v2 ---
    @staticmethod
    def _external_task(entry: dict) -> dict:
        result = {
            "protocol": PROTOCOL,
            "task_id": entry["task_id"],
            "text": entry["text"],
            "model": entry.get("model") or DEFAULT_TAG,
            "created_at": _utc(entry["created_ts"]),
            "attempt": int(entry.get("attempt", 0)),
            "max_attempts": int(entry.get("max_attempts", 3)),
            "allow_say": bool(entry.get("allow_say", False)),
        }
        if entry.get("effort") is not None:
            result["effort"] = entry["effort"]
        if entry.get("state") == "leased":
            result["lease_id"] = entry["lease_id"]
            result["lease_expires_at"] = _utc(float(entry["lease_expires_ts"]))
        return result

    def poll_v2(self, args: dict) -> dict:
        model = str(args.get("model") or "").strip().lower()
        if model not in V2_MODELS:
            raise BridgeError("INVALID_ARGUMENT",
                              "model обязателен: default, k3 или k3d1")
        limit = _int_arg(args.get("limit"), 1, 1, 10, "limit")
        wait_sec = _int_arg(args.get("wait_sec"), 0, 0, 25, "wait_sec")
        lease_sec = _int_arg(args.get("lease_sec"), 300, 30, 3600, "lease_sec")
        tag = self._norm_tag(model)
        deadline = time.monotonic() + wait_sec
        with self._condition:
            while True:
                now = time.time()
                if self._reap_expired_locked(now) or self._prune_terminal_locked(now):
                    self._save_state(strict=True)
                selected = []
                with self._pending.mutex:
                    candidates = [e for e in self._pending.queue
                                  if e.get("state") == "queued" and e.get("model") == tag]
                for entry in candidates[:limit]:
                    entry["state"] = "leased"
                    entry["attempt"] = int(entry.get("attempt", 0)) + 1
                    entry["lease_id"] = uuid.uuid4().hex
                    entry["lease_expires_ts"] = now + lease_sec
                    selected.append(entry)
                if selected:
                    try:
                        self._save_state(strict=True)
                    except Exception:
                        for entry in selected:
                            entry["state"] = "queued"
                            entry["attempt"] = int(entry.get("attempt", 1)) - 1
                            entry["lease_id"] = None
                            entry["lease_expires_ts"] = None
                        raise
                    tasks = [self._external_task(e) for e in selected]
                    return {"ok": True, "protocol": PROTOCOL, "tasks": tasks,
                            "server_time": _utc(now)}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"ok": True, "protocol": PROTOCOL, "tasks": [],
                            "server_time": _utc(time.time())}
                self._condition.wait(remaining)

    def _leased_entry_locked(self, task_id: str, lease_id: str) -> dict:
        entry = self._tasks.get(task_id)
        if entry is None:
            raise BridgeError("UNKNOWN_TASK", "Задача не найдена или уже завершена", 404)
        if entry.get("state") != "leased" or not entry.get("lease_id"):
            raise BridgeError("LEASE_EXPIRED", "Аренда задачи истекла", 409)
        if entry.get("lease_id") != lease_id:
            raise BridgeError("LEASE_CONFLICT", "Аренда принадлежит другой попытке", 409)
        if float(entry.get("lease_expires_ts", 0)) <= time.time():
            raise BridgeError("LEASE_EXPIRED", "Аренда задачи истекла", 409)
        return entry

    def extend_v2(self, args: dict) -> dict:
        task_id = _id_arg(args.get("task_id"), "task_id")
        lease_id = _id_arg(args.get("lease_id"), "lease_id")
        lease_sec = _int_arg(args.get("lease_sec"), 300, 30, 3600, "lease_sec")
        with self._state_lock:
            if self._reap_expired_locked(time.time()):
                self._save_state(strict=True)
            entry = self._leased_entry_locked(task_id, lease_id)
            entry["lease_expires_ts"] = time.time() + lease_sec
            self._save_state(strict=True)
            return {"ok": True, "task_id": task_id, "lease_id": lease_id,
                    "lease_expires_at": _utc(entry["lease_expires_ts"])}

    @staticmethod
    def _delivery_args(args: dict, entry: dict | None) -> tuple[str, str, str]:
        delivery = str(args.get("delivery") or "notify").strip().lower()
        if delivery not in ("notify", "say", "none"):
            raise BridgeError("INVALID_ARGUMENT", "delivery: notify, say или none")
        short = str(args.get("short") or "").strip()
        if delivery == "say":
            if entry is None or not entry.get("allow_say"):
                raise BridgeError("VOICE_NOT_ALLOWED",
                                  "Озвучка не разрешена исходной задачей", 403)
            if not short:
                raise BridgeError("INVALID_ARGUMENT", "Для say нужен short")
        return delivery, short, str(args.get("event_id") or "").strip()

    def _inbox_event(self, event_id: str, task_id: str, kind: str, text: str,
                     delivery: str, short: str, fingerprint: str) -> dict:
        return {
            "event_id": event_id, "task_id": task_id, "kind": kind,
            "text": text, "delivery": delivery, "short": short,
            "fingerprint": fingerprint, "status": "pending_delivery",
            "created_ts": time.time(), "delivery_attempts": 0,
        }

    def push_v2(self, args: dict) -> dict:
        event_id = _id_arg(args.get("event_id"), "event_id")
        task_id = _id_arg(args.get("task_id"), "task_id", required=False)
        lease_id = _id_arg(args.get("lease_id"), "lease_id", required=bool(task_id))
        kind = str(args.get("kind") or "").strip().lower()
        if kind not in ("progress", "message"):
            raise BridgeError("INVALID_ARGUMENT", "kind: progress или message")
        text = str(args.get("text") or "").strip()
        if not text or len(text) > MAX_TEXT_CHARS:
            raise BridgeError("INVALID_ARGUMENT", "text пуст или слишком длинный")
        delivery = str(args.get("delivery") or "notify").strip().lower()
        request = {"event_id": event_id, "task_id": task_id, "kind": kind,
                   "text": text, "delivery": delivery,
                   "short": str(args.get("short") or "").strip()}
        fingerprint = _fingerprint(request)
        with self._state_lock:
            existing = self._inbox.get(event_id)
            if existing is not None:
                if existing.get("fingerprint") != fingerprint:
                    raise BridgeError("EVENT_CONFLICT",
                                      "event_id уже использован с другим содержимым", 409)
                result = {"ok": True, "event_id": event_id, "accepted": True,
                          "duplicate": True,
                          "delivery_status": existing.get("status")}
            else:
                entry = (self._leased_entry_locked(task_id, lease_id)
                         if task_id else None)
                delivery, short, _ = self._delivery_args(
                    {**args, "delivery": delivery}, entry)
                if delivery == "none":
                    raise BridgeError("INVALID_ARGUMENT", "push требует notify или say")
                request["delivery"] = delivery
                request["short"] = short
                fingerprint = _fingerprint(request)
                self._inbox[event_id] = self._inbox_event(
                    event_id, task_id, kind, text, delivery, short, fingerprint)
                try:
                    self._save_state(strict=True)
                except Exception:
                    self._inbox.pop(event_id, None)
                    raise
                result = {"ok": True, "event_id": event_id, "accepted": True,
                          "duplicate": False, "delivery_status": "pending_delivery"}
        self._dispatch_inbox()
        result["delivery_status"] = self._inbox[event_id]["status"]
        return result

    def ack_v2(self, args: dict) -> dict:
        task_id = _id_arg(args.get("task_id"), "task_id")
        lease_id = _id_arg(args.get("lease_id"), "lease_id")
        status = str(args.get("status") or "").strip().lower()
        if status not in V2_STATUSES:
            raise BridgeError("INVALID_ARGUMENT", "status: done, failed или skipped")
        result_text = str(args.get("result") or "").strip()
        if status == "done" and not result_text:
            raise BridgeError("INVALID_ARGUMENT", "Для done нужен result")
        if len(result_text) > MAX_TEXT_CHARS:
            raise BridgeError("INVALID_ARGUMENT", "result слишком длинный")
        delivery = str(args.get("delivery") or
                       ("notify" if result_text else "none")).strip().lower()
        event_id = _id_arg(args.get("event_id"), "event_id",
                           required=bool(result_text and delivery != "none"))
        short = str(args.get("short") or "").strip()
        fingerprint = _fingerprint({
            "lease_id": lease_id, "status": status, "result": result_text,
            "event_id": event_id, "delivery": delivery, "short": short,
        })
        dispatch = False
        with self._state_lock:
            now = time.time()
            if self._reap_expired_locked(now):
                self._save_state(strict=True)
            terminal = self._terminal.get(task_id)
            if terminal is not None:
                if terminal.get("fingerprint") != fingerprint:
                    raise BridgeError("ACK_CONFLICT",
                                      "Задача уже завершена с другим результатом", 409)
                return {"ok": True, "task_id": task_id, "status": status,
                        "acked": True, "duplicate": True,
                        "event_id": terminal.get("event_id") or None}
            entry = self._leased_entry_locked(task_id, lease_id)
            delivery, short, _ = self._delivery_args(
                {**args, "delivery": delivery, "event_id": event_id}, entry)
            fingerprint = _fingerprint({
                "lease_id": lease_id, "status": status, "result": result_text,
                "event_id": event_id, "delivery": delivery, "short": short,
            })
            existing_event = self._inbox.get(event_id) if event_id else None
            if (result_text and delivery != "none" and existing_event is not None
                    and existing_event.get("fingerprint") != fingerprint):
                raise BridgeError("EVENT_CONFLICT",
                                  "event_id уже использован другим событием", 409)
            with self._pending.mutex:
                original_entries = list(self._pending.queue)
            created_event = False
            try:
                if result_text and delivery != "none":
                    if existing_event is None:
                        self._inbox[event_id] = self._inbox_event(
                            event_id, task_id, "result", result_text,
                            delivery, short, fingerprint)
                        created_event = True
                    dispatch = True
                entry["state"] = status
                self._terminal[task_id] = self._terminal_record(
                    entry, status, result_text, lease_id, event_id,
                    delivery, short, now)
                self._remove_active_locked(task_id)
                self._save_state(strict=True)
            except Exception:
                entry["state"] = "leased"
                self._terminal.pop(task_id, None)
                if created_event:
                    self._inbox.pop(event_id, None)
                self._replace_pending_locked(original_entries)
                self._tasks[task_id] = entry
                raise
        if dispatch:
            self._dispatch_inbox()
        return {"ok": True, "task_id": task_id, "status": status,
                "acked": True, "duplicate": False, "event_id": event_id or None}

    def status_v2(self) -> dict:
        with self._state_lock:
            now = time.time()
            if (self._reap_expired_locked(now) or self._prune_terminal_locked(now)):
                self._save_state()
            with self._pending.mutex:
                entries = list(self._pending.queue)
            counts: dict[str, int] = {}
            for entry in entries:
                if entry.get("state") == "queued":
                    key = entry.get("model") or DEFAULT_TAG
                    counts[key] = counts.get(key, 0) + 1
            return {
                "ok": True, "protocol": PROTOCOL,
                "capabilities": ["poll", "lease", "ack", "push", "model_filter"],
                "pending": sum(counts.values()), "by_model": counts,
                "leased": sum(1 for e in entries if e.get("state") == "leased"),
                "terminal_retained": len(self._terminal),
            }

    # --- входящие события Kimi -> Рафаил ---
    def _dispatch_inbox(self):
        if not self._dispatch_lock.acquire(blocking=False):
            return
        try:
            with self._state_lock:
                events = [dict(e) for e in self._inbox.values()
                          if e.get("status") == "pending_delivery"]
            for event in events:
                try:
                    if event["delivery"] == "say":
                        self._on_say(event["text"], event.get("short") or None)
                    else:
                        self._on_notify(event["text"])
                except Exception:
                    log.exception("мост: доставка события %s не удалась; оставлено в Inbox",
                                  event["event_id"])
                    continue
                with self._state_lock:
                    current = self._inbox.get(event["event_id"])
                    if current is None or current.get("status") != "pending_delivery":
                        continue
                    current["status"] = "delivered"
                    current["delivered_at"] = time.time()
                    current["delivery_attempts"] = int(current.get("delivery_attempts", 0)) + 1
                    self._kimi_log.append({
                        "ts": time.time(), "kind": current["delivery"],
                        "text": current["text"], "event_id": current["event_id"],
                        "task_id": current.get("task_id") or None,
                    })
                    self._save_state()
        finally:
            self._dispatch_lock.release()

    def kimi_log(self, n: int = 5) -> list[dict]:
        with self._state_lock:
            return list(self._kimi_log)[-n:]

    def push_outgoing(self, text: str, who: str = "Рафаил"):
        with self._state_lock:
            self._outbox.append({"ts": time.time(), "who": who, "text": text})
            self._save_state()

    def outbox(self, since: int = 0) -> dict:
        with self._state_lock:
            items = list(self._outbox)
        return {"total": len(items), "replies": items[since:]}

    def chat_history(self, since: int = 0) -> dict:
        if self._state_path is not None:
            path = self._state_path.parent / "chat_history.jsonl"
        else:
            path = Path(__file__).resolve().parent / "memory" / "chat_history.jsonl"
        lines: list[str] = []
        if path.exists():
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
        items = []
        for line in lines[since:]:
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return {"total": len(lines), "items": items}

    def start(self):
        self._dispatch_inbox()
        threading.Thread(target=self._serve, daemon=True, name="relay-http").start()
        log.info("relay на %s:%s (legacy + %s)", self._host, self._port, PROTOCOL)

    def _serve(self):
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, code: int, obj: dict):
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)

            @staticmethod
            def _query_param(path: str, name: str) -> "str | None":
                if "?" not in path:
                    return None
                for pair in path.split("?", 1)[1].split("&"):
                    if pair.startswith(name + "="):
                        return pair.split("=", 1)[1]
                return None

            def _body(self) -> dict:
                size = int(self.headers.get("Content-Length", 0))
                if size > 1_000_000:
                    raise BridgeError("INVALID_ARGUMENT", "Слишком большой запрос", 413)
                data = json.loads(self.rfile.read(size) or b"{}")
                if not isinstance(data, dict):
                    raise BridgeError("INVALID_ARGUMENT", "Ожидался JSON-объект")
                return data

            def do_GET(self):
                if self.path.startswith("/pending"):
                    model = self._query_param(self.path, "model")
                    self._json(200, {"replies": relay.drain_pending(model)})
                elif self.path.startswith("/outbox"):
                    since = self._since()
                    self._json(200, relay.outbox(since))
                elif self.path.startswith("/history"):
                    since = self._since()
                    self._json(200, relay.chat_history(since))
                elif self.path == "/status":
                    self._json(200, relay.status_v2())
                else:
                    self._json(404, {"error": "not found"})

            def _since(self) -> int:
                raw = self._query_param(self.path, "since")
                try:
                    return max(0, int(raw or 0))
                except ValueError:
                    return 0

            def do_POST(self):
                v2_methods = {
                    "/v2/poll": relay.poll_v2, "/v2/extend": relay.extend_v2,
                    "/v2/push": relay.push_v2, "/v2/ack": relay.ack_v2,
                }
                if self.path in v2_methods:
                    try:
                        result = v2_methods[self.path](self._body())
                        self._json(200, result)
                    except BridgeError as exc:
                        self._json(exc.http_status, exc.as_dict())
                    except Exception:
                        log.exception("мост: внутренняя ошибка %s", self.path)
                        self._json(500, {"ok": False, "error": {
                            "code": "INTERNAL_ERROR", "message": "Внутренняя ошибка моста"}})
                    return
                if self.path in ("/say", "/notify", "/ask"):
                    try:
                        data = self._body()
                    except Exception:
                        self._json(400, {"error": "bad json"})
                        return
                    text = str(data.get("text", "")).strip()
                    short = str(data.get("short", "")).strip() or None
                    if not text:
                        self._json(400, {"error": "empty text"})
                        return
                    if self.path == "/ask":
                        if relay._on_ask is None:
                            self._json(503, {"error": "brain offline"})
                            return
                        relay._on_ask(text)
                        self._json(200, {"ok": True})
                        return
                    if self.path == "/say":
                        relay._on_say(text, short)
                    else:
                        relay._on_notify(text)
                    with relay._state_lock:
                        relay._kimi_log.append({"ts": time.time(),
                                                "kind": self.path.lstrip("/"), "text": text})
                        relay._save_state()
                    self._json(200, {"ok": True})
                else:
                    self._json(404, {"error": "not found"})

        self._server = ThreadingHTTPServer((self._host, self._port), Handler)
        self._server.serve_forever()

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    r = Relay("127.0.0.1", 47399, lambda t, short=None: print("SAY:", short or t))
    r.start()
    r.add_reply("пользователь ответил так-то")
    time.sleep(1)
    import urllib.request
    print(urllib.request.urlopen("http://127.0.0.1:47399/pending").read().decode())
    req = urllib.request.Request("http://127.0.0.1:47399/say",
                                 data=json.dumps({"text": "привет"}).encode(),
                                 headers={"Content-Type": "application/json"})
    print(urllib.request.urlopen(req).read().decode())
    print("RELAY OK")
