"""MCP-сервер моста Рафаил <-> Kimi Work (stdio, JSON-RPC, без зависимостей).

Legacy: status/pending/say/notify/ask/outbox.
V2: poll/extend/push/ack с арендой, идемпотентностью и фильтром модели.
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:47352"


def call(path: str, payload: dict | None = None, timeout: int = 15) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json; charset=utf-8"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # Доменные ошибки v2 возвращаются структурировано, а не теряются в HTTPError.
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            raise RuntimeError(f"HTTP {exc.code}: {raw[:300]}") from exc


def _schema(properties: dict, required: list[str] | None = None) -> dict:
    result = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        result["required"] = required
    return result


TASK_IDS = {
    "task_id": {"type": "string", "description": "Стабильный идентификатор задачи"},
    "lease_id": {"type": "string", "description": "Идентификатор текущей аренды"},
}

TOOLS = [
    {
        "name": "rafail_status",
        "description": "Состояние моста, возможности v2 и счётчики очереди без изъятия задач.",
        "inputSchema": _schema({}),
    },
    {
        "name": "rafail_poll",
        "description": ("Арендует задачи выбранного маршрута, НЕ удаляя их. "
                        "Сохраните task_id и lease_id; завершение — через rafail_ack."),
        "inputSchema": _schema({
            "model": {"type": "string", "enum": ["default", "k3", "k3d1"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 1},
            "wait_sec": {"type": "integer", "minimum": 0, "maximum": 25, "default": 0},
            "lease_sec": {"type": "integer", "minimum": 30, "maximum": 3600, "default": 300},
        }, ["model"]),
    },
    {
        "name": "rafail_extend",
        "description": "Продлевает текущую аренду длинной задачи.",
        "inputSchema": _schema({
            **TASK_IDS,
            "lease_sec": {"type": "integer", "minimum": 30, "maximum": 3600, "default": 300},
        }, ["task_id", "lease_id"]),
    },
    {
        "name": "rafail_push",
        "description": ("Идемпотентно передаёт Рафаилу промежуточное событие. "
                        "event_id обязателен; say доступен только при разрешении задачи."),
        "inputSchema": _schema({
            "event_id": {"type": "string", "description": "Уникальный идентификатор события"},
            **TASK_IDS,
            "kind": {"type": "string", "enum": ["progress", "message"]},
            "text": {"type": "string", "description": "Полный текст события"},
            "delivery": {"type": "string", "enum": ["notify", "say"], "default": "notify"},
            "short": {"type": "string", "description": "Краткая русская суть для say"},
        }, ["event_id", "kind", "text"]),
    },
    {
        "name": "rafail_ack",
        "description": ("Атомарно завершает арендованную задачу и доставляет результат. "
                        "Повтор с теми же идентификаторами не создаёт дубль."),
        "inputSchema": _schema({
            **TASK_IDS,
            "status": {"type": "string", "enum": ["done", "failed", "skipped"]},
            "result": {"type": "string", "description": "Итог или причина завершения"},
            "event_id": {"type": "string", "description": "Идентификатор результата"},
            "delivery": {"type": "string", "enum": ["notify", "say", "none"]},
            "short": {"type": "string", "description": "Краткая русская суть для say"},
        }, ["task_id", "lease_id", "status"]),
    },
    {
        "name": "rafail_pending",
        "description": "LEGACY: необратимо забирает очередь. Для протокола v2 используйте rafail_poll.",
        "inputSchema": _schema({}),
    },
    {
        "name": "rafail_say",
        "description": "Legacy-сообщение с озвучкой; для задач v2 используйте ack/push.",
        "inputSchema": _schema({
            "text": {"type": "string"},
            "short": {"type": "string"},
        }, ["text"]),
    },
    {
        "name": "rafail_notify",
        "description": "Legacy тихое сообщение без озвучки; для задач v2 используйте ack/push.",
        "inputSchema": _schema({"text": {"type": "string"}}, ["text"]),
    },
    {
        "name": "rafail_ask",
        "description": "Вопрос мозгу Рафаила; ответ читается через rafail_outbox.",
        "inputSchema": _schema({"text": {"type": "string"}}, ["text"]),
    },
    {
        "name": "rafail_outbox",
        "description": "Legacy-ответы мозга для UI с индекса since.",
        "inputSchema": _schema({"since": {"type": "integer", "default": 0}}),
    },
]


def _payload(args: dict, names: tuple[str, ...]) -> dict:
    return {name: args[name] for name in names if name in args and args[name] is not None}


def run_tool(name: str, args: dict) -> dict:
    if name == "rafail_status":
        return call("/status")
    if name == "rafail_poll":
        payload = _payload(args, ("model", "limit", "wait_sec", "lease_sec"))
        wait = int(payload.get("wait_sec", 0))
        return call("/v2/poll", payload, timeout=wait + 15)
    if name == "rafail_extend":
        return call("/v2/extend", _payload(args, ("task_id", "lease_id", "lease_sec")))
    if name == "rafail_push":
        return call("/v2/push", _payload(
            args, ("event_id", "task_id", "lease_id", "kind", "text", "delivery", "short")))
    if name == "rafail_ack":
        return call("/v2/ack", _payload(
            args, ("task_id", "lease_id", "status", "result", "event_id", "delivery", "short")))
    if name == "rafail_pending":
        return call("/pending")
    if name == "rafail_say":
        return call("/say", _payload(args, ("text", "short")))
    if name == "rafail_notify":
        return call("/notify", _payload(args, ("text",)))
    if name == "rafail_ask":
        return call("/ask", _payload(args, ("text",)))
    if name == "rafail_outbox":
        return call(f"/outbox?since={max(0, int(args.get('since', 0)))}")
    raise ValueError(f"неизвестный инструмент: {name}")


def send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "rafail-bridge", "version": "2.0.0"}}})
        elif method == "notifications/initialized":
            continue
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            try:
                result = run_tool(msg["params"]["name"],
                                  msg["params"].get("arguments") or {})
                send({"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text",
                                 "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                    "isError": isinstance(result, dict) and result.get("ok") is False}})
            except Exception as exc:
                send({"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                    "isError": True}})
        elif mid is not None:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32601, "message": f"method not found: {method}"}})


if __name__ == "__main__":
    main()
