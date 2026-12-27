from __future__ import annotations

import json
import sys
import threading
import time

import pytest

from relay import BridgeError, PROTOCOL, Relay


def make_relay(tmp_path, said=None, notified=None):
    said = said if said is not None else []
    notified = notified if notified is not None else []
    relay = Relay(
        "127.0.0.1", 0,
        lambda text, short=None: said.append((text, short)),
        notified.append,
        state_path=tmp_path / "bridge_state.json",
    )
    return relay, said, notified


def lease_one(relay, text="сложная задача", model="k3d1", **kwargs):
    relay.add_reply(text, model=model, **kwargs)
    result = relay.poll_v2({"model": model})
    assert result["ok"] and len(result["tasks"]) == 1
    return result["tasks"][0]


def test_poll_leases_without_delete_and_preserves_metadata(tmp_path):
    relay, _, _ = make_relay(tmp_path)
    task = lease_one(relay, effort="high")
    assert task["protocol"] == PROTOCOL
    assert task["model"] == "k3d1" and task["effort"] == "high"
    assert task["attempt"] == 1 and task["task_id"] and task["lease_id"]
    assert task["allow_say"] is False
    assert relay.poll_v2({"model": "k3d1"})["tasks"] == []
    assert task["task_id"] in relay._tasks
    status = relay.status_v2()
    assert status["pending"] == 0 and status["leased"] == 1
    assert "model_filter" in status["capabilities"]


def test_model_filter_fifo_and_legacy_cannot_steal_lease(tmp_path):
    relay, _, _ = make_relay(tmp_path)
    relay.add_reply("default", model="default")
    relay.add_reply("hard-1", model="k3d1")
    relay.add_reply("hard-2", model="k3d1")
    leased = relay.poll_v2({"model": "k3d1", "limit": 2})["tasks"]
    assert [task["text"] for task in leased] == ["hard-1", "hard-2"]
    assert relay.pending_count("default") == 1
    assert relay.drain_pending("k3d1") == []
    assert relay.drain_pending("default") == ["default"]
    assert len(relay._tasks) == 2


def test_concurrent_poll_has_single_owner(tmp_path):
    relay, _, _ = make_relay(tmp_path)
    relay.add_reply("одна задача", model="k3d1")
    barrier = threading.Barrier(3)
    results = []

    def worker():
        barrier.wait()
        results.append(relay.poll_v2({"model": "k3d1"})["tasks"])

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=2)
    assert sum(len(items) for items in results) == 1


def test_ack_rejects_wrong_lease(tmp_path):
    relay, _, _ = make_relay(tmp_path)
    task = lease_one(relay)
    with pytest.raises(BridgeError) as caught:
        relay.ack_v2({"task_id": task["task_id"], "lease_id": "wrong",
                      "status": "done", "result": "ok", "delivery": "none"})
    assert caught.value.code == "LEASE_CONFLICT"
    result = relay.ack_v2({"task_id": task["task_id"], "lease_id": task["lease_id"],
                           "status": "done", "result": "ok", "delivery": "none"})
    assert result["acked"] and not result["duplicate"]


def test_expired_lease_redelivers_same_task_with_new_attempt(tmp_path):
    relay, _, _ = make_relay(tmp_path)
    first = lease_one(relay)
    relay._tasks[first["task_id"]]["lease_expires_ts"] = time.time() - 1
    second = relay.poll_v2({"model": "k3d1"})["tasks"][0]
    assert second["task_id"] == first["task_id"]
    assert second["attempt"] == 2
    assert second["lease_id"] != first["lease_id"]
    with pytest.raises(BridgeError) as caught:
        relay.ack_v2({"task_id": first["task_id"], "lease_id": first["lease_id"],
                      "status": "done", "result": "old", "delivery": "none"})
    assert caught.value.code == "LEASE_CONFLICT"


def test_extend_only_for_current_owner(tmp_path):
    relay, _, _ = make_relay(tmp_path)
    task = lease_one(relay)
    with pytest.raises(BridgeError):
        relay.extend_v2({"task_id": task["task_id"], "lease_id": "wrong"})
    result = relay.extend_v2({"task_id": task["task_id"],
                              "lease_id": task["lease_id"], "lease_sec": 600})
    assert result["ok"] and result["lease_expires_at"] > task["lease_expires_at"]


def test_duplicate_ack_does_not_deliver_twice(tmp_path):
    relay, said, notified = make_relay(tmp_path)
    task = lease_one(relay)
    args = {"task_id": task["task_id"], "lease_id": task["lease_id"],
            "status": "done", "result": "готово", "event_id": "event-1",
            "delivery": "notify"}
    first = relay.ack_v2(args)
    second = relay.ack_v2(args)
    assert first["duplicate"] is False and second["duplicate"] is True
    assert notified == ["готово"] and said == []
    conflicting = dict(args, result="другой результат")
    with pytest.raises(BridgeError) as caught:
        relay.ack_v2(conflicting)
    assert caught.value.code == "ACK_CONFLICT"
    assert notified == ["готово"]


def test_push_is_idempotent_and_detects_event_conflict(tmp_path):
    relay, _, notified = make_relay(tmp_path)
    task = lease_one(relay)
    args = {"event_id": "progress-1", "task_id": task["task_id"],
            "lease_id": task["lease_id"], "kind": "progress",
            "text": "половина работы", "delivery": "notify"}
    assert relay.push_v2(args)["duplicate"] is False
    assert relay.push_v2(args)["duplicate"] is True
    assert notified == ["половина работы"]
    with pytest.raises(BridgeError) as caught:
        relay.push_v2(dict(args, text="другое содержимое"))
    assert caught.value.code == "EVENT_CONFLICT"


def test_restart_preserves_terminal_and_redelivers_pending_inbox(tmp_path):
    def broken(_text):
        raise RuntimeError("UI недоступен")

    state = tmp_path / "bridge_state.json"
    relay1 = Relay("127.0.0.1", 0, lambda *a: None, broken, state_path=state)
    relay1.add_reply("задача", model="k3d1")
    task = relay1.poll_v2({"model": "k3d1"})["tasks"][0]
    args = {"task_id": task["task_id"], "lease_id": task["lease_id"],
            "status": "done", "result": "результат", "event_id": "result-1",
            "delivery": "notify"}
    assert relay1.ack_v2(args)["acked"]

    notified = []
    relay2 = Relay("127.0.0.1", 0, lambda *a: None, notified.append, state_path=state)
    assert relay2._inbox["result-1"]["status"] == "pending_delivery"
    relay2._dispatch_inbox()
    assert notified == ["результат"]
    assert relay2._inbox["result-1"]["status"] == "delivered"
    assert relay2.ack_v2(args)["duplicate"] is True
    assert notified == ["результат"]


def test_restart_preserves_active_lease(tmp_path):
    state = tmp_path / "bridge_state.json"
    relay1 = Relay("127.0.0.1", 0, lambda *a: None, state_path=state)
    relay1.add_reply("длинная", model="k3d1")
    task = relay1.poll_v2({"model": "k3d1"})["tasks"][0]
    relay2 = Relay("127.0.0.1", 0, lambda *a: None, state_path=state)
    assert relay2.poll_v2({"model": "k3d1"})["tasks"] == []
    assert relay2._tasks[task["task_id"]]["lease_id"] == task["lease_id"]
    relay2._tasks[task["task_id"]]["lease_expires_ts"] = time.time() - 1
    retry = relay2.poll_v2({"model": "k3d1"})["tasks"][0]
    assert retry["task_id"] == task["task_id"] and retry["attempt"] == 2


def start_http(relay):
    relay.start()
    for _ in range(200):
        if relay._server is not None:
            return f"http://127.0.0.1:{relay._server.server_address[1]}"
        time.sleep(0.01)
    raise RuntimeError("HTTP-сервер не запустился")


def test_mcp_and_cli_share_one_lease(tmp_path):
    import kimi_work_bridge as cli
    import mcp_rafail_bridge as mcp

    relay, _, _ = make_relay(tmp_path)
    base = start_http(relay)
    old_cli, old_mcp = cli.BASE, mcp.BASE
    cli.BASE = mcp.BASE = base
    try:
        relay.add_reply("общая задача", model="k3d1")
        leased = mcp.run_tool("rafail_poll", {"model": "k3d1"})["tasks"][0]
        assert cli.call("/v2/poll", {"model": "k3d1"})["tasks"] == []
        result = cli.call("/v2/ack", {
            "task_id": leased["task_id"], "lease_id": leased["lease_id"],
            "status": "done", "result": "ok", "delivery": "none"})
        assert result["acked"]
        unknown = mcp.run_tool("rafail_ack", {
            "task_id": "missing", "lease_id": "missing", "status": "skipped"})
        assert unknown["ok"] is False
        assert unknown["error"]["code"] == "UNKNOWN_TASK"
    finally:
        cli.BASE, mcp.BASE = old_cli, old_mcp
        relay.stop()


def test_say_requires_permission_and_notify_never_calls_tts(tmp_path):
    relay, said, notified = make_relay(tmp_path)
    task = lease_one(relay)
    args = {"task_id": task["task_id"], "lease_id": task["lease_id"],
            "status": "done", "result": "полный текст", "event_id": "voice-1",
            "delivery": "say", "short": "кратко"}
    with pytest.raises(BridgeError) as caught:
        relay.ack_v2(args)
    assert caught.value.code == "VOICE_NOT_ALLOWED"
    relay.ack_v2(dict(args, delivery="notify"))
    assert said == [] and notified == ["полный текст"]

    allowed = lease_one(relay, "голосовая задача", allow_say=True)
    relay.ack_v2({"task_id": allowed["task_id"], "lease_id": allowed["lease_id"],
                  "status": "done", "result": "полный голосовой ответ",
                  "event_id": "voice-2", "delivery": "say", "short": "готово"})
    assert said == [("полный голосовой ответ", "готово")]


def test_long_poll_wakes_and_times_out(tmp_path):
    relay, _, _ = make_relay(tmp_path)
    result = []

    def worker():
        result.append(relay.poll_v2({"model": "k3d1", "wait_sec": 2}))

    thread = threading.Thread(target=worker)
    thread.start()
    time.sleep(0.05)
    relay.add_reply("разбудить", model="k3d1")
    thread.join(timeout=1)
    assert not thread.is_alive() and result[0]["tasks"][0]["text"] == "разбудить"
    started = time.monotonic()
    empty = relay.poll_v2({"model": "default", "wait_sec": 1})
    elapsed = time.monotonic() - started
    assert empty["tasks"] == [] and 0.8 <= elapsed < 2.5


def test_attempts_exhausted_becomes_failed(tmp_path):
    relay, _, _ = make_relay(tmp_path)
    task = lease_one(relay, max_attempts=1)
    relay._tasks[task["task_id"]]["lease_expires_ts"] = time.time() - 1
    assert relay.poll_v2({"model": "k3d1"})["tasks"] == []
    status = relay.status_v2()
    assert status["terminal_retained"] == 1
    assert relay._terminal[task["task_id"]]["status"] == "failed"
    with pytest.raises(BridgeError) as caught:
        relay.ack_v2({"task_id": task["task_id"], "lease_id": task["lease_id"],
                      "status": "done", "result": "late", "delivery": "none"})
    assert caught.value.code == "ACK_CONFLICT"


def test_legacy_routing_effort_and_persistence(tmp_path):
    state = tmp_path / "bridge_state.json"
    relay = Relay("127.0.0.1", 0, lambda *a: None, state_path=state)
    relay.add_reply("[model:k3d1] [effort:high] сложная")
    relay.add_reply("[effort:low] лёгкая")
    assert relay.pending_items() == [
        {"text": "сложная", "model": "k3d1", "effort": "high"},
        {"text": "лёгкая", "model": None, "effort": "low"},
    ]
    restored = Relay("127.0.0.1", 0, lambda *a: None, state_path=state)
    assert restored.pending_by_model() == {"default": 1, "k3d1": 1}
    assert restored.drain_pending("k3d1") == ["сложная"]
    assert restored.drain_pending("default") == ["лёгкая"]
    assert restored.pending_count() == 0


def test_mcp_tool_schemas_expose_v2():
    import mcp_rafail_bridge as mcp

    tools = {tool["name"]: tool for tool in mcp.TOOLS}
    assert {"rafail_poll", "rafail_extend", "rafail_push", "rafail_ack"} <= set(tools)
    assert tools["rafail_poll"]["inputSchema"]["required"] == ["model"]
    assert tools["rafail_ack"]["inputSchema"]["required"] == ["task_id", "lease_id", "status"]
    assert len(tools) == 10


def test_cli_poll_and_ack_fallback(monkeypatch, capsys):
    import kimi_work_bridge as cli

    calls = []

    def fake_call(path, payload=None, timeout=15):
        calls.append((path, payload, timeout))
        if path == "/v2/poll":
            return {"ok": True, "tasks": [{"task_id": "t", "lease_id": "l"}]}
        return {"ok": True, "acked": True}

    monkeypatch.setattr(cli, "call", fake_call)
    monkeypatch.setattr(sys, "argv", ["bridge", "poll", "--model", "k3d1", "--wait", "2"])
    cli.main()
    assert json.loads(capsys.readouterr().out)["ok"]
    assert calls[-1] == ("/v2/poll", {"model": "k3d1", "limit": 1,
                                      "wait_sec": 2, "lease_sec": 300}, 17)
    monkeypatch.setattr(sys, "argv", [
        "bridge", "ack", "готово", "--task-id", "t", "--lease-id", "l",
        "--ack-status", "done", "--event-id", "e"])
    cli.main()
    assert json.loads(capsys.readouterr().out)["acked"]
    assert calls[-1][0] == "/v2/ack"
    assert calls[-1][1]["delivery"] == "notify"


def test_push_duplicate_normalizes_delivery_case(tmp_path):
    relay, _, notified = make_relay(tmp_path)
    task = lease_one(relay)
    args = {"event_id": "progress-case", "task_id": task["task_id"],
            "lease_id": task["lease_id"], "kind": "progress",
            "text": "работаю", "delivery": "notify"}
    relay.push_v2(args)
    repeated = relay.push_v2(dict(args, delivery="NOTIFY"))
    assert repeated["duplicate"] is True
    assert notified == ["работаю"]


def test_ack_cannot_reuse_event_id_from_another_task(tmp_path):
    relay, _, _ = make_relay(tmp_path)
    first = lease_one(relay, "первая")
    second = lease_one(relay, "вторая")
    relay.ack_v2({"task_id": first["task_id"], "lease_id": first["lease_id"],
                  "status": "done", "result": "первый результат",
                  "event_id": "shared-event", "delivery": "notify"})
    with pytest.raises(BridgeError) as caught:
        relay.ack_v2({"task_id": second["task_id"], "lease_id": second["lease_id"],
                      "status": "done", "result": "второй результат",
                      "event_id": "shared-event", "delivery": "notify"})
    assert caught.value.code == "EVENT_CONFLICT"
    assert second["task_id"] in relay._tasks


def test_ack_store_failure_rolls_back_memory(tmp_path, monkeypatch):
    relay, _, notified = make_relay(tmp_path)
    task = lease_one(relay)
    original_save = relay._save_state

    def fail_save(strict=False):
        if strict:
            raise BridgeError("STORE_UNAVAILABLE", "диск недоступен", 503)
        return original_save(strict=strict)

    monkeypatch.setattr(relay, "_save_state", fail_save)
    args = {"task_id": task["task_id"], "lease_id": task["lease_id"],
            "status": "done", "result": "готово", "event_id": "store-1",
            "delivery": "notify"}
    with pytest.raises(BridgeError) as caught:
        relay.ack_v2(args)
    assert caught.value.code == "STORE_UNAVAILABLE"
    assert task["task_id"] in relay._tasks
    assert task["task_id"] not in relay._terminal
    assert "store-1" not in relay._inbox
    assert relay._tasks[task["task_id"]]["state"] == "leased"
    monkeypatch.setattr(relay, "_save_state", original_save)
    assert relay.ack_v2(args)["acked"]
    assert notified == ["готово"]
