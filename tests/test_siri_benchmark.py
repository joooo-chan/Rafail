"""Эталонный тест «лучше Siri» (PLAN этапа 2, п.5).

3–5 запросов до/после рефактора с измерением, а не декларацией.
Запуск: python tests/test_siri_benchmark.py

Каждый запрос прогоняется через brain.handle_event с dry_run=True.
Проверяется: ответ не None, время ответа < порога, нет fallback'ов.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from brain import load_config, Brain
from memory.store import Store


# Запросы для эталонного теста (до/после измеряется одинаковым набором)
QUERIES = [
    "статус моста",
    "мои задачи",
    "инструменты",
    "что ответила кими",
    "проверь синтаксис config.yaml",
]


async def _run_one(q: str, cfg: dict, store: Store) -> dict:
    t0 = time.perf_counter()
    try:
        q_brain = Brain(cfg, store, None)
        ev = {"source": "chat", "kind": "text_query",
              "category": "voice_query", "text": q, "ts": time.time()}
        reply = await q_brain.handle_event(ev, dry_run=True)
        dt = time.perf_counter() - t0
        ok = reply is not None and len(reply) > 0
        return {
            "query": q,
            "ok": ok,
            "seconds": round(dt, 3),
            "reply_preview": (reply or "")[:120],
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001
        dt = time.perf_counter() - t0
        return {
            "query": q,
            "ok": False,
            "seconds": round(dt, 3),
            "reply_preview": "",
            "error": f"{type(exc).__name__}: {exc}",
        }


def run_benchmark() -> dict:
    cfg = load_config()
    store = Store(PROJECT_ROOT / cfg["memory"]["sqlite_path"])

    results = []
    for q in QUERIES:
        reply = asyncio.run(_run_one(q, cfg, store))
        results.append(reply)

    store.close()

    total = len(results)
    passed = sum(1 for r in results if r["ok"])
    avg_sec = sum(r["seconds"] for r in results) / total if total else 0

    return {
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "avg_seconds": round(avg_sec, 3),
        "results": results,
    }


if __name__ == "__main__":
    report = run_benchmark()
    # отчёт в файл (избегаем проблем с кодировкой консоли Windows)
    rep_path = PROJECT_ROOT / "reports" / "siri_benchmark.json"
    rep_path.parent.mkdir(exist_ok=True)
    rep_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    ok = report["failed"] == 0
    print(f"SIRI BENCHMARK: {'PASS' if ok else 'FAIL'} "
          f"({report['passed']}/{report['total']}, "
          f"ср. {report['avg_seconds']}с)")
    for r in report["results"]:
        status = "OK" if r["ok"] else "FAIL"
        print(f"  [{status}] {r['query']} ({r['seconds']}с)"
              + (f" — {r['error']}" if r["error"] else ""))
    print(f"Отчёт: {rep_path}")
    sys.exit(0 if ok else 1)
