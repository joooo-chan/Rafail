from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.parse
import urllib.request


BASE = "http://127.0.0.1:47352"


def call(path: str, payload: dict | None = None, timeout: int = 15) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json; charset=utf-8"} if data else {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            raise RuntimeError(f"HTTP {exc.code}: {raw[:300]}") from exc


def _required(args, parser, *names):
    for name in names:
        if not str(getattr(args, name, None) or "").strip():
            parser.error(f"Для действия {args.action} нужен --{name.replace('_', '-')}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Мост Рафаил ↔ Kimi Work: legacy и протокол v2")
    parser.add_argument("action", choices=(
        "status", "pending", "peek", "say", "notify", "ask", "outbox",
        "poll", "extend", "push", "ack"))
    parser.add_argument("text", nargs="?",
                        help="Текст say/notify/ask/push или результат ack")
    parser.add_argument("--short", help="Краткая русская суть для озвучки")
    parser.add_argument("--since", type=int, default=0,
                        help="outbox/ask: индекс ответов")
    parser.add_argument("--wait", type=int, default=0,
                        help="ask/poll: секунды ожидания")
    parser.add_argument("--model",
                        help="Маршрут status/peek/pending/poll: default, k3 или k3d1")
    parser.add_argument("--limit", type=int, default=1, help="poll: число задач, 1–10")
    parser.add_argument("--lease", type=int, default=300,
                        help="poll/extend: срок аренды в секундах")
    parser.add_argument("--task-id", help="Идентификатор задачи v2")
    parser.add_argument("--lease-id", help="Идентификатор текущей аренды v2")
    parser.add_argument("--event-id", help="Идентификатор события для дедупликации")
    parser.add_argument("--kind", choices=("progress", "message"), default="progress",
                        help="push: тип события")
    parser.add_argument("--delivery", choices=("notify", "say", "none"),
                        help="push/ack: способ доставки результата")
    parser.add_argument("--ack-status", choices=("done", "failed", "skipped"),
                        help="ack: terminal-статус")
    args = parser.parse_args()

    if args.action in ("status", "peek"):
        result = call("/status")
        if args.model:
            tag = args.model.strip().lower()
            result["pending"] = result.get("by_model", {}).get(tag, 0)
            result["model"] = tag
    elif args.action == "pending":
        path = "/pending"
        if args.model:
            path += "?model=" + urllib.parse.quote(args.model.strip().lower())
        result = call(path)
    elif args.action == "poll":
        _required(args, parser, "model")
        payload = {"model": args.model.strip().lower(), "limit": args.limit,
                   "wait_sec": args.wait, "lease_sec": args.lease}
        result = call("/v2/poll", payload, timeout=max(15, args.wait + 15))
    elif args.action == "extend":
        _required(args, parser, "task_id", "lease_id")
        result = call("/v2/extend", {"task_id": args.task_id,
                                     "lease_id": args.lease_id,
                                     "lease_sec": args.lease})
    elif args.action == "push":
        _required(args, parser, "event_id")
        if not args.text or not args.text.strip():
            parser.error("Для действия push нужен текст")
        if args.task_id:
            _required(args, parser, "lease_id")
        payload = {"event_id": args.event_id, "kind": args.kind,
                   "text": args.text.strip(), "delivery": args.delivery or "notify"}
        for name in ("task_id", "lease_id", "short"):
            value = getattr(args, name)
            if value:
                payload[name] = value
        result = call("/v2/push", payload)
    elif args.action == "ack":
        _required(args, parser, "task_id", "lease_id", "ack_status")
        text = args.text.strip() if args.text else ""
        if args.ack_status == "done" and not text:
            parser.error("Для ack done нужен текст результата")
        delivery = args.delivery or ("notify" if text else "none")
        if text and delivery != "none":
            _required(args, parser, "event_id")
        payload = {"task_id": args.task_id, "lease_id": args.lease_id,
                   "status": args.ack_status, "result": text,
                   "delivery": delivery}
        for name in ("event_id", "short"):
            value = getattr(args, name)
            if value:
                payload[name] = value
        result = call("/v2/ack", payload)
    elif args.action == "outbox":
        result = call(f"/outbox?since={max(0, args.since)}")
    elif args.action == "ask":
        if not args.text or not args.text.strip():
            parser.error("Для действия ask нужен текст вопроса")
        result = call("/ask", {"text": args.text.strip()})
        if args.wait > 0 and result.get("ok"):
            import time
            base_total = args.since
            deadline = time.time() + args.wait
            while time.time() < deadline:
                time.sleep(2)
                box = call(f"/outbox?since={base_total}")
                if box.get("replies"):
                    result = {"ask": "ok", "replies": box["replies"],
                              "next_since": box["total"]}
                    break
            else:
                result = {"ask": "ok", "replies": [],
                          "note": f"за {args.wait}с ответа не было; опроси outbox позже"}
    else:
        if not args.text or not args.text.strip():
            parser.error(f"Для действия {args.action} нужен текст")
        payload = {"text": args.text.strip()}
        if args.short and args.short.strip():
            payload["short"] = args.short.strip()
        result = call(f"/{args.action}", payload)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
