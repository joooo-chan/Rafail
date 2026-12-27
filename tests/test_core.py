import os
"""Оффлайн-тесты ядра Рафаила (без GPU/Qt/сети)."""
import time
from datetime import datetime
from pathlib import Path

import pytest

from brain import Brain, in_quiet_hours
from memory.store import Store
from sensors.audio_watcher import is_hallucination
from sensors.screen_watcher import ScreenWatcher

CFG = {
    "llm": {"base_url": "", "api_key_env": "X", "fast_model": "f", "heavy_model": "h",
            "max_tokens": 10, "max_tokens_heavy": 10, "system_prompt": "s"},
    "proactivity": {"enabled": True, "max_tips_per_hour": 2,
                    "cooldown_per_category_sec": {"negotiation": 60},
                    "quiet_hours": []},
    "sensors": {"audio_watcher": {"entities": ["бюджет"]}},
}


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "t.db")
    yield s
    s.close()


def test_quiet_hours():
    assert in_quiet_hours(["00:00-08:00"], datetime(2026, 11, 13, 3, 0))
    assert not in_quiet_hours(["00:00-08:00"], datetime(2026, 11, 13, 12, 0))
    assert in_quiet_hours(["22:00-06:00"], datetime(2026, 11, 13, 23, 0))  # через полночь
    assert not in_quiet_hours(["22:00-06:00"], datetime(2026, 11, 13, 12, 0))


def test_rate_limit_and_proactive_budget(store):
    b = Brain(CFG, store, None)
    b._dup = lambda e, n: False
    ev = {"source": "audio", "kind": "entity", "category": "negotiation",
          "text": "бюджет", "entity": "бюджет"}
    ok, _ = b._allowed("negotiation", time.time())
    assert ok
    # два проактивных совета исчерпывают бюджет
    store.log_tip("negotiation", "t1", "f")
    store.log_tip("screen_alert", "t2", "f")
    ok, reason = b._allowed("negotiation", time.time())
    assert not ok and "лимит" in reason
    # но ответы на запросы (voice_query) бюджет НЕ тратят
    store.log_tip("voice_query", "ответ", "f")
    ok, reason = b._allowed("negotiation", time.time())
    assert not ok, "бюджет всё ещё исчерпан — voice_query не должен был добавляться"


def test_cooldown(store):
    b = Brain(CFG, store, None)
    b._dup = lambda e, n: False
    now = time.time()
    assert b._allowed("negotiation", now)[0]
    b._last_tip_at["negotiation"] = now - 10   # 10 c назад < cooldown 60
    ok, reason = b._allowed("negotiation", now)
    assert not ok and "cooldown" in reason


def test_relay_state_persistence(tmp_path):
    """Очередь и журналы моста переживают перезапуск (reload из state-файла)."""
    from relay import Relay
    state = tmp_path / "bridge_state.json"
    r1 = Relay("127.0.0.1", 0, lambda t, short=None: None, state_path=state)
    r1.add_reply("[Рафаил] первая")
    r1.add_reply("[Рафаил] вторая")
    r1.push_outgoing("ответ мозга")
    assert state.exists()

    r2 = Relay("127.0.0.1", 0, lambda t, short=None: None, state_path=state)
    drained = []
    while True:
        try:
            drained.append(r2._pending.get_nowait())
        except Exception:
            break
    assert [e["text"] for e in drained] == ["[Рафаил] первая", "[Рафаил] вторая"]
    assert all(e["model"] is None for e in drained)
    assert r2.outbox()["replies"][0]["text"] == "ответ мозга"


def test_dedup_set(store):
    b = Brain(CFG, store, None)
    ev = {"source": "audio", "kind": "entity", "entity": "бюджет"}
    assert not b._dup(ev, time.time())
    assert b._dup(ev, time.time())                      # повтор сразу
    ev2 = {"source": "audio", "kind": "entity", "entity": "дедлайн"}
    assert not b._dup(ev2, time.time())                 # другой ключ — ок
    assert b._dup(dict(ev), time.time())                # чередование не обходит


def test_parse_alert():
    w = ScreenWatcher({"sensors": {"screen_watcher": {"enabled": True, "poll_sec": 2,
                                     "downscale_width": 1280, "ollama_url": "",
                                     "ollama_model": "", "claude_states": True}}})
    assert w.parse_alert("IGNORE") is None
    ev = w.parse_alert("ALERT: письмо от заказчика")
    assert ev["category"] == "screen_alert" and "письмо" in ev["text"]
    ev = w.parse_alert("ALERT: Claude ждёт ответа: удалить файл?")
    assert ev["category"] == "claude_help"


def test_hallucinations():
    assert is_hallucination("Продолжение следует...")
    assert not is_hallucination("обсудим бюджет и сроки поставки на следующей неделе, "
                                "потому что контракт требует согласования всех статей")
    assert is_hallucination("ок")


def test_interpret_freeform_directive_runs_tool(monkeypatch):
    """Указание в свободной форме маршрутизируется в каноническую команду."""
    import asyncio
    b = Brain(CFG, None, None)
    monkeypatch.setattr(b, "_ask", lambda *a, **kw: "инструменты")
    ev = {"kind": "text_query", "text": "проверь, всё ли с инструментами в порядке"}
    reply = asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        b._interpret_command(ev))
    assert reply and "Инструменты" in reply


def test_interpret_none_falls_through(monkeypatch):
    """NONE от маршрутизатора — исполнения нет, обычный ответ."""
    import asyncio
    b = Brain(CFG, None, None)
    monkeypatch.setattr(b, "_ask", lambda *a, **kw: "NONE")
    ev = {"kind": "text_query", "text": "проверь, всё ли с инструментами"}
    reply = asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        b._interpret_command(ev))
    assert reply is None


def test_webfetch_command(monkeypatch):
    """«webfetch <url>» скачивает страницу и возвращает пересказ."""
    import asyncio
    import tools_web
    monkeypatch.setattr(tools_web, "fetch",
                        lambda url: {"title": "Пример", "text": "текст страницы", "url": url})
    b = Brain(CFG, None, None)
    monkeypatch.setattr(b, "_ask", lambda *a, **kw: "Пересказ сути.")
    loop = asyncio.get_event_loop_policy().new_event_loop()
    ev = {"kind": "text_query", "text": "прочитай страницу https://example.com/news"}
    reply = loop.run_until_complete(b._webfetch_command(ev))
    assert reply and "Пример" in reply and "Пересказ" in reply
    # ошибка сети — вежливый отказ, без исключения
    monkeypatch.setattr(tools_web, "fetch", lambda url: {"error": "timeout"})
    reply = loop.run_until_complete(b._webfetch_command(ev))
    assert "Не удалось открыть" in reply


def test_followup_search_runs_and_refines(monkeypatch):
    """Ответ, завершённый строкой «поищи: …», доисполняется веб-поиском."""
    import asyncio
    import tools_web
    calls = []
    monkeypatch.setattr(tools_web, "search",
                        lambda q, max_results=3: [{"title": "Новость", "href": "https://a.b",
                                                   "snippet": "суть"}])
    b = Brain(CFG, None, None)
    def fake_ask(model, prompt):
        calls.append(prompt)
        return "свежий ответ"
    monkeypatch.setattr(b, "_ask", fake_ask)
    loop = asyncio.get_event_loop_policy().new_event_loop()
    reply = loop.run_until_complete(
        b._followup_search("f", "промпт", "не знаю, надо проверить.\nпоищи: релиз python"))
    assert reply == "свежий ответ"
    assert "Новость" in calls[-1]   # результаты добавлены в запрос доработки
    # без маркера «поищи:» — ответ проходит как есть, _ask не дёргается
    reply2 = loop.run_until_complete(b._followup_search("f", "промпт", "обычный ответ"))
    assert reply2 == "обычный ответ" and len(calls) == 1


def test_web_search_relevance_guard():
    """Мусорная выдача поиска отбраковывается: нет значимых слов запроса."""
    import tools_web
    junk = [{"title": "Did Twitch remove Picture-In-Picture",
             "href": "https://x", "snippet": "twitch stream"}]
    good = [{"title": "Состоялся релиз Python 3.14",
             "href": "https://y", "snippet": "что нового"}]
    assert not tools_web._relevant("релиз Python 3.14 новости", junk)
    assert tools_web._relevant("релиз Python 3.14 новости", good)
    assert not tools_web._relevant("релиз Python 3.14 новости", [])


def test_relay_chat_history_since(tmp_path):
    """Эндпоинт-логика /history: total — все строки, items — хвост с since."""
    from relay import Relay
    hist = tmp_path / "chat_history.jsonl"
    hist.write_text(
        chr(10).join('{"who": "Ты", "text": "%d"}' % i for i in range(5)) + chr(10),
        encoding="utf-8")
    r = Relay("127.0.0.1", 0, lambda t: None,
              state_path=tmp_path / "bridge_state.json")
    box = r.chat_history(0)
    assert box["total"] == 5 and len(box["items"]) == 5
    box = r.chat_history(3)
    assert box["total"] == 5 and len(box["items"]) == 2
    assert box["items"][0]["text"] == "3"


def test_output_overlay_chat_disabled_goes_to_event(tmp_path, monkeypatch):
    """Встроенный стелс-чат выключен по умолчанию: события — в on_chat_event,
    окно не создаётся, API-вызовы не падают."""
    from output import stealth_overlay as so
    cfg = {"output": {"overlay": {"enabled": False, "show_sec": 5,
                                  "hotkey_toggle": "Ctrl+Alt+Y",
                                  "hotkey_done": "Ctrl+Alt+A"}},
           "tray": {"enabled": False}}
    ov = so.StealthOverlay(cfg)
    assert ov.chat_enabled is False
    events = []
    ov.on_chat_event = lambda who, text: events.append((who, text))
    ov.chat_reply("ответ")
    ov.chat_user("вопрос")
    ov.set_chat_busy(True)
    ov.open_chat(); ov.close_chat()
    assert events == [("Рафаил", "ответ"), ("Ты", "вопрос")]
    assert ov.is_chat_open is False


def test_ui_overlay_polls_history_not_outbox(monkeypatch):
    """Оверлей-чат подхватывает новые строки общей истории через /history."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    import ui.stealth_overlay as uov
    win = uov.StealthOverlay()
    win._seen = 2
    hist = [{"who": "Ты", "text": "привет"}, {"who": "Рафаил", "text": "слушаю"}]
    monkeypatch.setattr(uov, "_get",
                        lambda p: {"total": 4, "items": hist})
    win._poll()
    assert win._seen == 4
    html = win.history.toHtml()
    assert "привет" in html and "слушаю" in html
    # мёртвый мост считает poll'ы, но не падает
    monkeypatch.setattr(uov, "_get", lambda p: (_ for _ in ()).throw(OSError()))
    win._poll()
    assert win._dead_polls == 1


def test_ui_overlay_quick_actions_and_assist(monkeypatch):
    """Quick actions и Assist шлют готовый промпт в /ask с префиксом [assist]."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    import ui.stealth_overlay as uov
    win = uov.StealthOverlay()

    posted = []
    monkeypatch.setattr(uov, "_post", lambda p, d: posted.append((p, d)))

    # Quick action: короткая метка в истории, полный промпт с [assist] в /ask
    payload, label = uov.QUICK_ACTIONS[0]
    win._quick(payload, label)
    assert posted[-1][0] == "/ask"
    assert posted[-1][1]["text"].startswith(uov.ASSIST_PREFIX)
    assert label in win.history.toHtml()

    # Assist (Ctrl+Enter): префикс [assist]; обычный Enter — без префикса
    win._assist("что сказать")
    assert posted[-1][1]["text"] == uov.ASSIST_PREFIX + "что сказать"
    win.input.setText("простой вопрос")
    win._send()
    assert posted[-1][1]["text"] == "простой вопрос"

    # поле ввода — AssistLineEdit (сигнал Ctrl+Enter подключён в _build)
    assert isinstance(win.input, uov.AssistLineEdit)
    # кнопка «—» (hide) — та же логика, что и Esc: окно скрывается
    assert win.hide is not None


def test_toolbox_registry_has_web_search():
    """Реестр инструментов включает поисковый пакет — самопроверка честная."""
    import toolbox
    names = [n for n, _, _ in toolbox.status()]
    assert "duckduckgo-search" in names


def test_weights_suppress_entities():
    """Самообучение: вес < 0.5 глушит сущность в _analyze."""
    import sensors.audio_watcher as aw
    p = aw._Pipeline.__new__(aw._Pipeline)
    p.entities = ["бюджет", "дедлайн"]
    p.negotiation_entities = set()
    p.user_name = ""
    p.wake_enabled = True
    p.wake_words = ["рафаил"]
    p.dialog_open_fn = None
    p.tts_busy_fn = None
    p.weights_fn = lambda: {"бюджет": {"weight": 0.3, "samples": 5}}
    p.on_text = lambda t, d: None
    events = []
    p.on_event = events.append
    p._in_meeting = False
    p._analyze = p._analyze  # bound method
    got = p._analyze("надо обсудить бюджет и дедлайн")
    entities = [e["entity"] for e in got]
    assert "дедлайн" in entities and "бюджет" not in entities


def test_negotiation_entities_route_to_heavy_category():
    """Переговорные хуки → category=negotiation (heavy), рабочие → entity (fast)."""
    import sensors.audio_watcher as aw
    p = aw._Pipeline.__new__(aw._Pipeline)
    p.entities = ["бюджет", "деплой"]
    p.negotiation_entities = {"бюджет"}
    p.user_name = ""
    p.wake_enabled = True
    p.wake_words = ["рафаил"]
    p.dialog_open_fn = None
    p.tts_busy_fn = None
    p.weights_fn = lambda: {}
    p.on_text = lambda t, d: None
    p.on_event = lambda e: None
    p._in_meeting = False
    got = p._analyze("бюджет сорван, деплой в пятницу")
    cats = {e["entity"]: e["category"] for e in got}
    assert cats.get("бюджет") == "negotiation"
    assert cats.get("деплой") == "entity"


def test_tool_commands(tmp_path, monkeypatch):
    monkeypatch.setenv("RAFAIL_AGENTS", str(tmp_path / "AGENTS.md"))
    b = Brain(CFG, None, None)
    ev = {"kind": "text_query", "text": "запомни: Михаил — инженер по стендам"}
    assert "Записала" in b._tool_command(ev)
    ev2 = {"kind": "text_query", "text": "забудь Михаил"}
    assert "1 строк" in b._tool_command(ev2)
    assert b._tool_command({"kind": "text_query", "text": "привет"}) is None
    assert b._tool_command({"kind": "entity", "text": "запомни х"}) is None


def test_web_context():
    b = Brain(CFG, None, None)
    assert asyncio_run(b._web_context({"kind": "text_query", "text": "как дела"})) == ""


def test_web_context_search(monkeypatch):
    import tools_web
    monkeypatch.setattr(tools_web, "search",
                        lambda q, max_results=3: [{"title": "T", "href": "H", "snippet": "S"}])
    b = Brain(CFG, None, None)
    ctx = asyncio_run(b._web_context({"kind": "text_query", "text": "поищи новости про релиз"}))
    assert "DuckDuckGo" in ctx and "T" in ctx


def test_noise_filter(monkeypatch):
    b = Brain(CFG, None, None)
    b._dup = lambda e, n: False
    b._allowed = lambda c, n: (True, "")
    monkeypatch.setattr(b, "_classify_noise", lambda t: "шум")
    ev = {"kind": "screen_alert", "category": "screen_alert", "source": "screen",
          "text": "не работает релиз: диабло и големы", "entity": "бюджет"}
    assert asyncio_run(b.handle_event(ev, dry_run=True)) is None
    monkeypatch.setattr(b, "_classify_noise", lambda t: "работа")
    monkeypatch.setattr(b, "_ask", lambda m, p: "совет")
    assert asyncio_run(b.handle_event(ev, dry_run=True)) == "совет"
    # пользовательские запросы фильтр не касаются
    ev_q = {"kind": "voice_query", "category": "voice_query", "text": "привет"}
    monkeypatch.setattr(b, "_classify_noise", lambda t: "шум")
    assert asyncio_run(b.handle_event(ev_q, dry_run=True)) == "совет"


def asyncio_run(coro):
    import asyncio
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def test_scout(tmp_path, monkeypatch):
    monkeypatch.setenv("RAFAIL_AGENTS", str(tmp_path / "AGENTS.md"))
    import tools_scout, brain
    monkeypatch.setattr(tools_scout, "gather",
                        lambda q: "[vk] Иван | Калининград | инженер")
    monkeypatch.setattr(brain.Brain, "_ask",
                        lambda self, m, p: "- Иван, Калининград\n- инженер-разработчик")
    b = Brain(CFG, None, None)
    assert b._scout_query({"kind": "text_query", "text": "изучи меня: vk.com/ivan"}) == "vk.com/ivan"
    assert b._scout_query({"kind": "text_query", "text": "привет"}) is None
    out = asyncio_run(b._scout_dossier("vk.com/ivan"))
    assert "2 новых" in out, out


def test_daily_usage_persists_and_limits(store):
    import copy
    cfg = copy.deepcopy(CFG)
    cfg["safety"] = {"daily_token_cap": 100}
    b = Brain(cfg, store, None)
    b._track_usage({"total_tokens": 60})
    assert store.daily_usage() == 60
    assert Brain(cfg, store, None)._tokens_today == 60
    b._track_usage({"total_tokens": 40})
    assert b._allowed("entity", time.time())[0] is False


def test_tasks_commands(store):
    b = Brain(CFG, store, None)
    added = b._task_command({"kind": "text_query", "text": "добавь задачу: проверить релиз"})
    assert "#1" in added
    assert "проверить релиз" in b._task_command({"kind": "text_query", "text": "мои задачи"})
    assert "уже есть" in b._task_command({"kind": "text_query", "text": "добавь задачу проверить релиз"})
    assert "Закрыла" in b._task_command({"kind": "text_query", "text": "закрой задачу #1"})
    assert "нет" in b._task_command({"kind": "text_query", "text": "мои задачи"})


def test_summary_sections():
    from brain import summary_section
    text = "ИТОГ:\n- обсудили релиз\nРЕШЕНИЯ:\n- нет\nЗАДАЧИ:\n- Иван: проверить стенд\nФАКТЫ ДЛЯ ДОСЬЕ:\n- нет"
    assert summary_section(text, "ЗАДАЧИ") == ["Иван: проверить стенд"]
    assert summary_section(text, "РЕШЕНИЯ") == []


def test_meeting_summary_saves_tasks(tmp_path, monkeypatch):
    import copy
    cfg = copy.deepcopy(CFG)
    cfg["memory"] = {"transcripts_dir": str(tmp_path)}
    transcript = tmp_path / "2026-11-13_10-00-00_telemost.txt"
    transcript.write_text("# Транскрипция\n[10:00:00] Я: проверим релиз\n", encoding="utf-8")
    store = Store(tmp_path / "summary.db")
    b = Brain(cfg, store, None)
    monkeypatch.setattr(b, "_ask", lambda *args: (
        "ИТОГ:\n- обсудили релиз\nРЕШЕНИЯ:\n- нет\n"
        "ЗАДАЧИ:\n- проверить стенд до пятницы\nФАКТЫ ДЛЯ ДОСЬЕ:\n- нет"))
    summary, path, tasks_added, facts_added, html_path = asyncio_run(
        b._summarize_transcript(transcript, learn=False))
    assert "обсудили релиз" in summary and path.exists()
    assert html_path is not None and html_path.exists()
    assert (tasks_added, facts_added) == (1, 0)
    assert store.tasks()[0]["text"] == "проверить стенд до пятницы"
    store.close()


def test_settings_preserve_yaml(tmp_path):
    import copy
    import yaml
    from settings import apply_setting
    path = tmp_path / "config.yaml"
    path.write_text(
        "assistant_enabled: true # keep\nproactivity:\n  enabled: true\n"
        "sensors:\n  wake:\n    enabled: true\n  audio_watcher:\n"
        "    entities:\n      - бюджет\n  telemost:\n    auto_summary: true\n"
        "    learn_facts: true\noutput:\n  voice:\n    enabled: true\n"
        "    speed: 1.0\n    volume: 1.0\n  overlay:\n    tips_enabled: true\n",
        encoding="utf-8")
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    apply_setting(cfg, path, "sensors", False)
    apply_setting(cfg, path, "voice_speed", 1.15)
    apply_setting(cfg, path, "entities", "Задача, харнесс, задача")
    saved = path.read_text(encoding="utf-8")
    assert "# keep" in saved
    assert cfg["assistant_enabled"] is False
    assert cfg["output"]["voice"]["speed"] == 1.15
    assert cfg["sensors"]["audio_watcher"]["entities"] == ["задача", "харнесс"]
    assert yaml.safe_load(saved)["output"]["voice"]["speed"] == 1.15
    # регрессия: список на диске остаётся списком (validate_config требует list[str])
    assert yaml.safe_load(saved)["sensors"]["audio_watcher"]["entities"] == ["задача", "харнесс"]


def test_validate_config_accepts_providers_or_flat():
    from settings import validate_config
    base = {"memory": {"sqlite_path": "m.db", "transcripts_dir": "t"},
            "output": {"voice": {}}, "sensors": {"audio_watcher": {"entities": []}}}
    # плоский формат (legacy)
    validate_config({"llm": {"base_url": "http://x", "fast_model": "f"}, **base})
    # мультипровайдер без плоских ключей — согласовано с llm_providers
    validate_config({"llm": {"active_provider": "kimi",
                             "providers": {"kimi": {"base_url": "http://k", "fast_model": "k3"}}},
                     **base})
    # пустой base_url активного провайдера — отказ
    with pytest.raises(ValueError):
        validate_config({"llm": {"active_provider": "kimi",
                                 "providers": {"kimi": {"base_url": "", "fast_model": "k3"}}},
                         **base})


def test_voice_speed_and_ssml_escape():
    from output.voice import Voice
    cfg = {"output": {"voice": {"enabled": True, "speed": 1.15}}}
    voice = Voice(cfg)
    voice.robotic = False
    captured = {}
    class FakeAudio:
        def cpu(self):
            return self

        def numpy(self):
            import numpy as np
            return np.zeros(480, dtype=np.float32)

    class FakeModel:
        def apply_tts(self, **kwargs):
            captured.update(kwargs)
            return FakeAudio()

    voice._model = FakeModel()
    voice.synthesize("а < б & в")
    assert 'rate="115%"' in captured["ssml_text"]
    assert "а &lt; б &amp; в" in captured["ssml_text"]


def test_text_query_still_answers_when_muted(store, monkeypatch):
    class Overlay:
        def __init__(self):
            self.replies = []

        def chat_reply(self, text):
            self.replies.append(text)

    overlay = Overlay()
    b = Brain(CFG, store, None, overlay=overlay)
    b.output_muted = True
    monkeypatch.setattr(b, "_ask", lambda *args: "Точный ответ")
    reply = asyncio_run(b.handle_event(
        {"kind": "text_query", "source": "chat", "text": "привет"}))
    assert reply == "Точный ответ"
    assert overlay.replies == ["Точный ответ"]


def test_empty_meeting_transcript_removed(tmp_path):
    from sensors.audio_watcher import _Pipeline
    pipeline = _Pipeline.__new__(_Pipeline)
    pipeline._in_meeting = True
    pipeline._transcript_lines = 0
    pipeline._transcript_file = tmp_path / "empty_telemost.txt"
    pipeline._transcript_file.write_text("# пусто\n", encoding="utf-8")
    pipeline.on_meeting_end = lambda path: pytest.fail("пустая встреча не должна запускать итог")
    pipeline._stop_meeting()
    assert not pipeline._transcript_file
    assert not (tmp_path / "empty_telemost.txt").exists()


def test_credit_hallucinations_and_real_phrase():
    assert is_hallucination("Субтитры создавал DimaTorzok")
    assert is_hallucination("Редактор субтитров А.Семкин Корректор А.Егорова")
    assert not is_hallucination("До встречи в следующий вторник, проверь задачи к этому сроку")


def test_learning_waits_for_real_feedback(store):
    from memory.learning import Learning
    cfg = {"learning": {"min_samples_before_tune": 2,
                        "weights_file": "memory/test_weights.json"}}
    learning = Learning(cfg, store)
    for _ in range(3):
        store.log_tip("entity", "без оценки", "f")
    assert not learning.tuning_active
    first = store.log_tip("entity", "оценён", "f")
    store.set_feedback(first, "accepted")
    assert not learning.tuning_active
    second = store.log_tip("entity", "оценён", "f")
    store.set_feedback(second, "dismissed")
    assert learning.tuning_active


def test_meeting_summary_independent_of_proactivity(store, monkeypatch):
    import copy
    cfg = copy.deepcopy(CFG)
    cfg["sensors"]["telemost"] = {"learn_facts": False}
    b = Brain(cfg, store, None)
    b.proactive = False

    async def fake_summary(path, learn=False):
        return "итог", Path("итог.txt"), 2, 0, None

    monkeypatch.setattr(b, "_summarize_transcript", fake_summary)
    reply = asyncio_run(b.handle_event(
        {"kind": "meeting_end", "source": "telemost", "path": "call.txt"}, dry_run=True))
    assert "Новых задач: 2" in reply


def test_tts_audio_is_dropped_before_transcription():
    from sensors.audio_watcher import _Pipeline
    pipeline = _Pipeline.__new__(_Pipeline)
    pipeline.tts_busy_fn = lambda: True
    pipeline.on_text = lambda *args: pytest.fail("голос Рафаила попал в распознавание")
    pipeline._close_utterance(b"\x01\x00" * 16000, "loopback")


def test_loopback_media_ignored_outside_meeting():
    from sensors.audio_watcher import _Pipeline
    pipeline = _Pipeline.__new__(_Pipeline)
    pipeline.tts_busy_fn = lambda: False
    pipeline._in_meeting = False
    pipeline.loopback_outside_meeting = False
    pipeline._transcribe = lambda pcm: pytest.fail("медиа вне созвона попало в Whisper")
    pipeline._emit_utterance(b"\x01\x00" * 16000, "loopback")


def test_followup_only_from_microphone():
    import numpy as np
    from sensors.audio_watcher import _Pipeline
    pipeline = _Pipeline.__new__(_Pipeline)
    pipeline.tts_busy_fn = lambda: False
    pipeline.dialog_open_fn = lambda: True
    pipeline.wake_enabled = False
    pipeline.wake_words = ["рафаил"]
    pipeline.on_text = lambda *args: None
    pipeline.on_dialog_reply = None
    pipeline._in_meeting = False
    pipeline.min_segment_sec = 3
    pipeline.rate = 16000
    pipeline.entities = []
    pipeline.user_name = ""
    pipeline.weights_fn = lambda: {}
    pipeline._transcribe = lambda pcm: "продолжай"
    events = []
    pipeline.on_event = events.append
    pcm = (np.ones(16000, dtype=np.int16) * 1000).tobytes()
    pipeline._emit_utterance(pcm, "loopback")
    assert events == []
    pipeline._emit_utterance(pcm, "mic")
    assert [event["kind"] for event in events] == ["voice_query"]


def test_wake_word_preserves_query_and_boundaries():
    from sensors.audio_watcher import strip_wake_word
    words = ["рафаил", "рафаэл", "рафаэль"]
    assert strip_wake_word("Рафаэл, найди Kimi API", words) == "найди Kimi API"
    assert strip_wake_word("расскажи о Рафаиле", words) is None


def test_length_response_retried_with_larger_budget(monkeypatch):
    import brain
    calls = []

    class Response:
        status_code = 200

        def __init__(self, finish, text):
            self.finish = finish
            self.text = text

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": self.text},
                                 "finish_reason": self.finish}], "usage": {"total_tokens": 5}}

    responses = iter([Response("length", "обрезано"), Response("stop", "полный ответ")])
    monkeypatch.setattr(brain.requests, "post", lambda *args, **kwargs: calls.append(kwargs) or next(responses))
    monkeypatch.setattr(brain.time, "sleep", lambda seconds: None)
    b = Brain(CFG, None, None)
    assert b._ask("f", "вопрос") == "полный ответ"
    assert calls[1]["json"]["max_tokens"] == CFG["llm"]["max_tokens"] * 2


def test_direct_query_uses_fast_model_without_old_trigger_noise(store, monkeypatch):
    store.log_trigger("audio", "entity", {"text": "СТАРЫЙ ШУМ НЕ НУЖЕН"})
    b = Brain(CFG, store, None)
    calls = []
    monkeypatch.setattr(b, "_ask", lambda model, prompt: calls.append((model, prompt)) or "ответ")
    reply = asyncio_run(b.handle_event(
        {"kind": "voice_query", "source": "audio", "text": "что с бюджетом"}, dry_run=True))
    assert reply == "ответ"
    assert calls[0][0] == "f"
    assert "СТАРЫЙ ШУМ НЕ НУЖЕН" not in calls[0][1]


def test_long_tts_text_is_split_without_loss():
    from output.voice import split_tts_text
    text = "Первое полное предложение. Второе полное предложение!\nТретье полное предложение?"
    chunks = split_tts_text(text, max_chars=35)
    assert len(chunks) == 3
    assert all(len(chunk) <= 35 for chunk in chunks)
    assert " ".join(chunks) == text.replace("\n", " ")


def test_external_tts_text_strips_paths_and_english():
    """Озвучка мостовых текстов: суть без путей, кода и английских описаний."""
    from output.voice import external_tts_text
    text = ("Готово: исправила озвучку в main.py и записала отчёт в "
            "C:/dev/rafail/reports/voice.md. Added external_tts_text filter with "
            "path regex and latin-sentence detection. Теперь голосом читается только суть.")
    spoken = external_tts_text(text)
    assert "C:" not in spoken and ".md" not in spoken and ".py" not in spoken
    assert "external_tts_text" not in spoken and "regex" not in spoken
    assert "озвучку" in spoken and "только суть" in spoken
    # обрезка по лимиту предложений с отсылкой в чат
    long_text = " ".join(f"Предложение номер {i} с русским текстом." for i in range(1, 10))
    spoken = external_tts_text(long_text, max_sentences=2, max_chars=1000)
    assert spoken.count("Предложение") == 2 and "Полный текст" in spoken
    # полностью латиницей — не пусто, но обрезано
    assert external_tts_text("some english only sentence here", max_chars=10)


def test_external_tts_text_empty_fallback():
    from output.voice import external_tts_text
    assert external_tts_text("") == "Сообщение без озвучиваемого текста."
    assert external_tts_text("C:/dev/rafail/a.py") == "Сообщение без озвучиваемого текста."


def test_explicit_kimi_code_message():
    b = Brain(CFG, None, None)
    sent = []
    b.on_kimi_message = lambda text, model=None, effort=None: sent.append(text)
    reply = b._kimi_command({"kind": "text_query",
                             "text": "отправь в Kimi Code: обрываются ответы Рафаила"})
    assert "очередь" in reply
    assert sent == ["[Рафаил] обрываются ответы Рафаила"]
    b._conversation = [("Пользователь", "разберись"), ("Рафаил", "Последняя реплика полностью.")]
    assert b._kimi_command({"kind": "voice_query", "text": "скинь в киме в чат"}) == \
        "Сообщение поставлено в очередь для Kimi Code."
    assert sent[-1] == "[Рафаил] Последняя реплика полностью."
    assert b._kimi_command({"kind": "text_query", "text": "привет"}) is None


def test_privacy_redaction_and_activity_policy():
    from privacy import ActivityPolicy, redact_text
    text = redact_text("api_key=sk-abcdefghijklmnopqr пароль: секрет123")
    assert "sk-abcdefghijklmnopqr" not in text
    assert "секрет123" not in text
    policy = ActivityPolicy({"sensors": {"activity_watcher": {
        "allowed_apps": [], "denied_apps": ["keepass.exe"],
        "denied_title_patterns": ["банк"]}}})
    assert policy.sanitize("chrome.exe", "Рабочий документ") == "Рабочий документ"
    assert policy.sanitize("keepass.exe", "Пароли") is None
    assert policy.sanitize("chrome.exe", "Мой банк") is None


def test_activity_timeline_persists(store):
    store.log_activity("window", "active_window", "code.exe", "Харнесс — main.py")
    store.log_activity("window", "active_window", "chrome.exe", "Симпл — задача")
    rows = store.recent_activities(2)
    assert rows[0]["app"] == "chrome.exe"
    assert "Симпл" in rows[0]["title"]


def test_working_memory_dedup_recall_and_restart(tmp_path):
    from memory.working_memory import WorkingMemory
    db_path = tmp_path / "memory.db"
    store = Store(db_path)
    memory = WorkingMemory({"work_projects": {"Харнесс": ["харнесс"]}}, store)
    memory.observe({"source": "telemost", "text": "Договорились выпустить Харнесс до пятницы"})
    memory.observe({"source": "telemost", "text": "Договорились выпустить Харнесс до пятницы"})
    rows = store.memories("Харнесс пятница")
    assert len(rows) == 2
    assert all(row["project"] == "Харнесс" for row in rows)
    assert {row["kind"] for row in rows} == {"decision", "deadline"}
    assert "Харнесс" in memory.context("что по Харнессу")
    store.close()
    reopened = Store(db_path)
    assert reopened.memories("Харнесс")[0]["text"].endswith("до пятницы")
    reopened.close()


def test_priority_modes():
    from priority import ADVISE, DIGEST, IGNORE, evaluate
    assert evaluate({"kind": "activity_change", "category": "activity"}).action == IGNORE
    assert evaluate({"source": "audio", "category": "entity", "kind": "entity",
                     "text": "аниме и субтитры"}).action == IGNORE
    assert evaluate({"source": "audio", "category": "entity", "kind": "entity",
                     "text": "дедлайн по задаче"}).action == DIGEST
    important = evaluate({"source": "screen", "category": "claude_help", "kind": "screen_alert",
                          "text": "Claude ждёт ответа: релиз заблокирован"})
    assert important.action == ADVISE
    assert "блокер" in important.reasons


def test_brain_noise_to_digest_and_important_once(store, monkeypatch):
    b = Brain(CFG, store, None)
    monkeypatch.setattr(b, "_allowed", lambda category, now: (True, ""))
    monkeypatch.setattr(b, "_ask", lambda *args: "Назначь ответственного и срок.")
    noise = {"source": "audio", "kind": "entity", "category": "entity",
             "text": "дедлайн по задаче", "entity": "дедлайн"}
    assert asyncio_run(b.handle_event(noise, dry_run=True)) is None
    assert len(store.digest_since(0)) == 1
    important = {"source": "screen", "kind": "screen_alert", "category": "claude_help",
                 "text": "Claude ждёт ответа: релиз заблокирован"}
    assert asyncio_run(b.handle_event(important, dry_run=True)) == "Назначь ответственного и срок."
    assert asyncio_run(b.handle_event(dict(important), dry_run=True)) is None
    assert store.feedback_stats()["total"] == 1
    assert "блокер" in b._last_tip_reason


def test_feedback_reason_and_metrics(store):
    tip_id = store.log_tip("claude_help", "Проверить блокер", "f")
    store.record_feedback(tip_id, "wrong", "не та деталь")
    stats = store.feedback_stats()
    assert stats["wrong"] == 1
    assert stats["usefulness"] == 0.0
    with store._lock:
        row = store._conn.execute("SELECT reason FROM feedback_events WHERE tip_id=?", (tip_id,)).fetchone()
    assert row["reason"] == "wrong"


def test_no_external_message_without_explicit_command(store):
    b = Brain(CFG, store, None)
    sent = []
    b.on_kimi_message = lambda text, model=None, effort=None: sent.append(text)
    assert b._kimi_command({"kind": "text_query", "text": "обычный рабочий вопрос"}) is None
    assert sent == []
    b._kimi_command({"kind": "text_query", "text": "отправь в Kimi Code: нужен разбор"})
    assert sent == ["[Рафаил] нужен разбор"]


def test_cloud_prompt_is_redacted(monkeypatch):
    import brain
    captured = {}

    class Response:
        status_code = 200
        def raise_for_status(self):
            return None
        def json(self):
            return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                    "usage": {"total_tokens": 1}}

    monkeypatch.setattr(brain.requests, "post",
                        lambda *args, **kwargs: captured.update(kwargs) or Response())
    b = Brain(CFG, None, None)
    assert b._ask("f", "мой пароль: оченьсекретный") == "ok"
    assert "оченьсекретный" not in captured["json"]["messages"][0]["content"]
    assert "оченьсекретный" not in captured["json"]["messages"][1]["content"]


def test_sentence_buffer_streaming():
    from streaming import SentenceBuffer
    buffer = SentenceBuffer()
    assert buffer.feed("Привет. Как") == ["Привет."]
    assert buffer.feed(" дела?\nХорошо") == ["Как дела?"]
    assert buffer.flush() == "Хорошо"
    assert buffer.flush() == ""


def test_sse_stream_collects_sentences(monkeypatch):
    import brain
    chunks = [
        {"choices": [{"delta": {"content": "Первое."}}]},
        {"choices": [{"delta": {"content": " Второе!"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {"total_tokens": 8}},
    ]

    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return None
        def raise_for_status(self):
            return None
        def iter_lines(self, decode_unicode=True):
            for chunk in chunks:
                yield "data: " + __import__("json").dumps(chunk, ensure_ascii=False)
            yield "data: [DONE]"

    monkeypatch.setattr(brain.requests, "post", lambda *args, **kwargs: Response())
    b = Brain(CFG, None, None)
    import queue
    sentences = queue.Queue()
    reply = b._ask_stream("f", "вопрос", sentences)
    assert reply == "Первое. Второе!"
    assert [sentences.get(), sentences.get()] == ["Первое.", "Второе!"]


def test_voice_stream_does_not_duplicate_playback(monkeypatch):
    import numpy as np

    class Voice:
        enabled = True
        notify = False
        def __init__(self):
            self.synthesized = []
            self.played = 0
        def synthesize(self, text):
            self.synthesized.append(text)
            return np.zeros(480, dtype=np.float32)
        def play(self, audio):
            self.played += 1
        def play_chime(self):
            return None

    class Overlay:
        show_sec = 10
        def __init__(self):
            self.replies = []
        def chat_reply(self, text):
            self.replies.append(text)
        def chat_user(self, text):
            return None
        def show_tip(self, *args, **kwargs):
            return None

    voice = Voice()
    overlay = Overlay()
    b = Brain(CFG, None, None, overlay=overlay, voice=voice)

    def fake_stream(model, prompt, sentences):
        sentences.put("Первое.")
        sentences.put("Второе!")
        return "Первое. Второе!"

    monkeypatch.setattr(b, "_ask_stream", fake_stream)
    reply = asyncio_run(b.handle_event(
        {"source": "chat", "kind": "text_query", "text": "расскажи"}))
    assert reply == "Первое. Второе!"
    assert voice.synthesized == ["Первое.", "Второе!"]
    assert voice.played == 2
    assert overlay.replies == ["Первое. Второе!"]


def test_memory_cleanup_preserves_important(store):
    now = time.time()
    old = now - 60 * 86400
    store.log_activity("window", "active_window", "chrome.exe", "старый шум")
    store.log_trigger("audio", "entity", {"text": "старый триггер"})
    store.add_digest("audio", "старая сводка")
    store.remember("fact", "важный факт", source="test")
    store.remember("decision", "важное решение", source="test")
    store.remember("deadline", "истёкший срок", source="test")
    task_id = store.add_task("старая завершённая задача")
    store.complete_task(str(task_id))
    with store._lock:
        store._conn.execute("UPDATE activities SET ts=?", (old,))
        store._conn.execute("UPDATE triggers SET ts=?", (old,))
        store._conn.execute("UPDATE digest_items SET ts=?", (old,))
        store._conn.execute("UPDATE memories SET updated_at=? WHERE kind='deadline'", (old,))
        store._conn.execute("UPDATE tasks SET done_ts=?", (old,))
        store._conn.commit()
    stats = store.cleanup_memory(now)
    assert stats["activities"] == 1
    assert stats["triggers"] == 1
    assert stats["digest"] == 1
    assert stats["expired_deadlines"] == 1
    assert stats["done_tasks"] == 1
    remaining = store.memories("")
    assert {m["kind"] for m in remaining} == {"fact", "decision"}


def test_consolidation_guard_and_state(store, monkeypatch):
    old = time.time() - 10 * 86400
    summary = store.remember("summary", "старый шумный вывод", confidence=0.5)
    fact = store.remember("fact", "неизменный факт", confidence=0.5)
    with store._lock:
        store._conn.execute("UPDATE memories SET updated_at=?", (old,))
        store._conn.commit()
    b = Brain(CFG, store, None)
    monkeypatch.setattr(b, "_ask", lambda *args: (
        '{"summaries":[{"text":"Харнесс остаётся текущим проектом","project":"Харнесс"}],'
        f'"deactivate_ids":[{summary[0]},{fact[0]}]}}'))
    stats = asyncio_run(b.run_maintenance(force=True))
    assert stats["summaries_added"] == 1
    assert stats["memories_deactivated"] == 1
    remaining = store.memories("")
    assert any(m["text"] == "неизменный факт" and m["active"] for m in remaining)
    assert not any(m["text"] == "старый шумный вывод" for m in remaining)
    assert store.maintenance_state("last_consolidation") > 0


def test_kimi_work_bridge_script():
    import kimi_work_bridge
    from relay import Relay
    said, notified = [], []
    relay = Relay("127.0.0.1", 47399,
                  lambda t, short=None: said.append((t, short)), notified.append)
    relay.start()
    kimi_work_bridge.BASE = "http://127.0.0.1:47399"
    try:
        relay.add_reply("[Рафаил] проверочная задача")
        time.sleep(0.1)
        result = kimi_work_bridge.call("/pending")
        assert result["replies"] == ["[Рафаил] проверочная задача"]
        assert kimi_work_bridge.call("/pending")["replies"] == []
        assert kimi_work_bridge.call("/notify", {"text": "тихо"})["ok"]
        assert notified == ["тихо"] and said == []
        assert kimi_work_bridge.call(
            "/say", {"text": "полный текст", "short": "суть"})["ok"]
        time.sleep(0.1)
        assert said == [("полный текст", "суть")]
    finally:
        relay.stop()


def test_bridge_status_and_inbox_commands():
    from relay import Relay
    b = Brain(CFG, None, None)
    assert b._bridge_command({"kind": "text_query", "text": "привет"}) is None
    assert "выключен" in b._bridge_command({"kind": "text_query", "text": "статус моста"})
    assert "выключен" in b._bridge_command({"kind": "text_query", "text": "что ответила кими"})

    relay = Relay("127.0.0.1", 47399,
                  lambda t, short=None: None, lambda t: None)
    b.on_bridge = relay
    assert "Мост жив" in b._bridge_command({"kind": "text_query", "text": "статус моста"})
    relay.add_reply("[Рафаил] тестовая задача")
    relay._kimi_log.append({"ts": time.time(), "kind": "notify", "text": "правка внесена"})
    status = b._bridge_command({"kind": "text_query", "text": "проверь мост"})
    assert "В очереди на отправку Kimi: 1" in status and "правка внесена" in status
    inbox = b._bridge_command({"kind": "text_query", "text": "что ответила кими"})
    assert "правка внесена" in inbox and "notify" in inbox


def test_toolbox_registry_and_commands():
    import toolbox
    # реестр: имена уникальны, модуль и pip заданы
    assert len(toolbox.TOOLS) >= 5
    for name, t in toolbox.TOOLS.items():
        assert t["module"] and t["pip"] and t["desc"]
    # неизвестное имя не ставит ничего, а предлагает похожее
    ok, msg, kind = toolbox.install("psutill")
    assert not ok and kind == "unknown" and "похожие" in msg and "psutil" in msg

    b = Brain(CFG, None, None)
    assert b._toolbox_install_query({"kind": "text_query", "text": "привет"}) is None
    assert b._toolbox_install_query({"kind": "text_query", "text": "установи psutil"}) == "psutil"
    assert b._toolbox_install_query({"kind": "text_query", "text": "доставь beautifulsoup4"}) \
        == "beautifulsoup4"
    assert b._toolbox_install_query({"kind": "text_query", "text": "установи два слова"}) is None
    listing = b._toolbox_list_command({"kind": "text_query", "text": "инструменты"})
    assert "Инструменты" in listing and "psutil" in listing and "установи" in listing
    assert b._toolbox_list_command({"kind": "text_query", "text": "привет"}) is None
    # полный путь: text_query «инструменты» отвечает без вызова LLM
    reply = asyncio_run(b.handle_event(
        {"source": "chat", "kind": "text_query", "text": "инструменты"}, dry_run=True))
    assert "Инструменты" in reply


def test_unknown_tool_auto_escalates_to_kimi():
    """Неизвестный инструмент: сначала попытка получить локально, при неудаче — эскалация в мост."""
    b = Brain(CFG, None, None)
    sent = []
    b.on_kimi_message = lambda text, model=None, effort=None: sent.append((text, model))
    b._self_acquire_tool = lambda name: (False, f"не удалось получить {name}")
    reply = b._fast_command({"kind": "text_query", "text": "установи httpx"})
    assert sent, "запрос в мост не ушёл"
    assert "httpx" in sent[0][0] and "AGENTS.md" in sent[0][0]
    assert "без обращения в мост" in reply or "Kimi Code" in reply
    # без моста эскалации нет — ответ честный
    b2 = Brain(CFG, None, None)
    b2._self_acquire_tool = lambda name: (False, f"не удалось получить {name}")
    reply2 = b2._fast_command({"kind": "text_query", "text": "установи httpx"})
    assert "Kimi Code" not in reply2 and "httpx" in reply2 and "не удалось" in reply2.lower()


def test_kimi_message_goes_to_bridge_queue():
    b = Brain(CFG, None, None)
    # мост выключен — сообщение просто проглатывается
    assert asyncio_run(b._handle_kimi_message(
        {"kind": "kimi_message", "text": "ping"})) is None
    out = []
    b.on_kimi_message = lambda text, model=None, effort=None: out.append(text)
    b._ask = lambda *a, **k: "Принято: начну с файла задания"
    reply = asyncio_run(b.handle_event(
        {"kind": "kimi_message", "source": "kimi", "text": "задание: прочитать файл"},
        dry_run=True))
    assert reply == "Принято: начну с файла задания"
    assert out == ["[Рафаил] Принято: начну с файла задания"]


def test_ml_predictor_and_rituals(tmp_path):
    import ml
    now = time.time()
    examples = []
    for i in range(25):
        examples.append(({"category": "entity", "source": "audio",
                          "text": "бюджет контракт", "ts": now - 86400 * (i % 10)}, 1))
        examples.append(({"category": "screen_alert", "source": "screen",
                          "text": "anime серия", "ts": now - 86400 * (i % 10) + 11 * 3600}, 0))
    model = ml.TipPredictor(tmp_path / "m.json")
    stats = model.train(examples)
    assert stats["trained"] == 50 and stats["accuracy"] >= 0.7
    assert model.ready
    p_work = model.predict_proba({"category": "entity", "source": "audio",
                                  "text": "дедлайн", "ts": now})
    p_noise = model.predict_proba({"category": "screen_alert", "source": "screen",
                                   "text": "anime", "ts": now + 11 * 3600})
    assert p_work > p_noise
    model2 = ml.TipPredictor(tmp_path / "m.json")   # персистентность
    assert model2.ready and abs(model2.predict_proba(
        {"category": "entity", "source": "audio", "text": "дедлайн", "ts": now})
        - p_work) < 1e-6
    # инкремент дообучения не падает
    model.partial_fit({"category": "entity", "source": "audio",
                       "text": "оффер", "ts": now}, 1)
    # ритуалы: повторяющийся час выявляется, разовое событие — нет
    triggers = []
    for i in range(4):
        triggers.append({"source": "audio", "kind": "entity",
                         "ts": now - i * 86400})                 # один и тот же час
    triggers.append({"source": "screen", "kind": "screen_alert",
                     "ts": now - 3 * 86400 - 5 * 3600})          # разовое
    patterns = ml.detect_rituals(triggers, days=14, min_count=3)
    assert any(p["key"] == "audio/entity" for p in patterns)
    assert all(p["key"] != "screen/screen_alert" for p in patterns)


def test_ml_commands_wiring(tmp_path):
    b = Brain(CFG, None, None)
    # без store — команды отвечают отказом, а не падают
    b.ml = object()          # заглушка: не None, но ready отсутствует
    assert asyncio_run(b._ml_command({"kind": "text_query", "text": "обучи модель"})) \
        == "База данных недоступна."
    b.ml = None
    assert "выключена" in asyncio_run(
        b._ml_command({"kind": "text_query", "text": "обучи модель"}))
    assert "Ритуалов" in asyncio_run(
        b._ml_command({"kind": "text_query", "text": "мои ритуалы"}))
    assert asyncio_run(b._ml_command({"kind": "text_query", "text": "привет"})) is None


def test_kimi_message_zafiksirovano_writes_dossier(tmp_path, monkeypatch):
    agents = tmp_path / "AGENTS.md"
    agents.write_text("# Досье\n", encoding="utf-8")
    monkeypatch.setenv("RAFAIL_AGENTS", str(agents))
    b = Brain(CFG, None, None)
    out = []
    b.on_kimi_message = lambda text, model=None, effort=None: out.append(text)
    b._ask = lambda *a, **k: "Зафиксировано: правило о мосте"
    reply = asyncio_run(b.handle_event(
        {"kind": "kimi_message", "source": "kimi", "text": "вот разбор"},
        dry_run=True))
    assert reply.startswith("Зафиксировано")
    assert "правило о мосте" in agents.read_text(encoding="utf-8")
    assert out == ["[Рафаил] Зафиксировано: правило о мосте"]
    # «Принято: …» не пишет в досье
    b._ask = lambda *a, **k: "Принято: начну"
    asyncio_run(b._handle_kimi_message({"kind": "kimi_message", "text": "задача"}))
    assert agents.read_text(encoding="utf-8").count("- ") == 1


def test_relay_ask_and_outbox_endpoints():
    import json
    import urllib.error
    import urllib.request
    from relay import Relay
    asked = []
    relay = Relay("127.0.0.1", 47399,
                  lambda t, short=None: None, lambda t: None, asked.append)
    relay.start()
    time.sleep(0.1)
    base = "http://127.0.0.1:47399"

    def post(path, payload):
        req = urllib.request.Request(
            base + path, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req, timeout=3).read())

    def get(path):
        return json.loads(urllib.request.urlopen(base + path, timeout=3).read())

    try:
        assert post("/ask", {"text": "привет"})["ok"]
        assert asked == ["привет"]
        relay.push_outgoing("ответ один")
        relay.push_outgoing("ответ два")
        box = get("/outbox")
        assert box["total"] == 2 and len(box["replies"]) == 2
        tail = get("/outbox?since=2")
        assert tail["total"] == 2 and tail["replies"] == []
        relay.push_outgoing("ответ три")
        tail = get("/outbox?since=2")
        assert len(tail["replies"]) == 1 and tail["replies"][0]["text"] == "ответ три"
        assert tail["replies"][0]["who"] == "Рафаил"
        # пустой текст — 400
        try:
            post("/ask", {"text": "  "})
            raise AssertionError("ожидалась 400")
        except urllib.error.HTTPError as e:
            assert e.code == 400
    finally:
        relay.stop()

    # без on_ask — 503
    relay2 = Relay("127.0.0.1", 47399, lambda t, short=None: None, lambda t: None)
    relay2.start()
    time.sleep(0.1)
    try:
        try:
            post("/ask", {"text": "x"})
            raise AssertionError("ожидалась 503")
        except urllib.error.HTTPError as e:
            assert e.code == 503
    finally:
        relay2.stop()


def test_reasoning_effort_routing():
    cfg = {"llm": dict(CFG["llm"], fast_reasoning_effort="low",
                        heavy_reasoning_effort="high")}
    b = Brain(cfg, None, None)
    assert b._reasoning_effort("f") == "low"
    assert b._reasoning_effort("h") == "high"


def test_english_tts_words_are_not_dropped():
    from output.voice import prepare_tts_text
    text = prepare_tts_text("Kimi Code: API release for Windows")
    assert "Kimi" in text or "Кими" in text
    assert "Кими" in text
    assert "АПИ" in text
    assert "Виндоус" in text
    assert not __import__("re").search(r"[A-Za-z]", text)


def test_screen_json_observation_and_alert():
    w = ScreenWatcher({"sensors": {"screen_watcher": {"enabled": True, "poll_sec": 2,
                                     "downscale_width": 1280, "ollama_url": "",
                                     "ollama_model": "", "claude_states": True}}})
    observation = w.parse_alert('{"alert":false,"description":"Открыт документ проекта Харнесс"}')
    assert observation["kind"] == "screen_observation"
    alert = w.parse_alert('{"alert":true,"kind":"claude_help","summary":"Claude ждёт ответа",'
                          '"description":"В терминале виден вопрос о запуске тестов"}')
    assert alert["category"] == "claude_help"
    assert alert["description"] == "В терминале виден вопрос о запуске тестов"


def test_screen_observation_saved_to_memory(store):
    from memory.working_memory import WorkingMemory
    w = ScreenWatcher({"sensors": {"screen_watcher": {"enabled": True, "poll_sec": 2,
                                     "downscale_width": 1280, "ollama_url": "",
                                     "ollama_model": ""}}}, store=store)
    w._record_observation({"kind": "screen_observation", "description": "Виден Харнесс и ошибка релиза"})
    context = WorkingMemory({}, store).context("что на экране")
    assert "Виден Харнесс и ошибка релиза" in context


def test_screen_command_fresh_ocr(store):
    """«че на экране видишь?» — свежий снимок+OCR до ответа; разговорные триггеры."""
    import copy
    cfg = copy.deepcopy(CFG)
    cfg["sensors"]["screen_watcher"] = {"enabled": True, "poll_sec": 2.5,
                                        "ollama_model": "qwen3-vl:8b",
                                        "ollama_url": "http://localhost:11434/v1"}
    b = Brain(cfg, store, None)
    calls = []

    async def fake_analyze():
        calls.append(1)
        return {"kind": "screen_observation",
                "description": "Открыт редактор с кодом, ошибка в строке 12"}

    b.on_screen_analyze = fake_analyze
    ev = {"kind": "text_query", "text": "че на экране видишь?"}
    reply = asyncio_run(b._screen_command(ev))
    assert calls and "Открыт редактор с кодом" in reply and "Свежий снимок" in reply
    # свободный порядок слов и «чё»
    assert asyncio_run(b._screen_command(
        {"kind": "text_query", "text": "чё у меня на экране творится"}))
    # падение OCR — честный fallback по сохранённым наблюдениям, без выдумки
    async def bad_analyze():
        raise RuntimeError("ollama down")
    b.on_screen_analyze = bad_analyze
    reply = asyncio_run(b._screen_command(ev))
    assert reply and "Открыт редактор" not in reply
    # вопрос не про экран — команда не срабатывает
    b.on_screen_analyze = fake_analyze
    assert asyncio_run(b._screen_command(
        {"kind": "text_query", "text": "как дела"})) is None


def test_ai_chat_description_is_preserved_without_alert():
    cfg = {"sensors": {"screen_watcher": {"enabled": True, "poll_sec": 2,
                        "downscale_width": 1280, "ollama_url": "", "ollama_model": ""}}}
    watcher = ScreenWatcher(cfg)
    event = watcher.parse_alert('{"alert":false,"description":"В Kimi Code идёт обсуждение Рафаила"}')
    assert event["kind"] == "screen_observation"
    assert event["category"] == "activity"
    assert "обсуждение Рафаила" in event["description"]


def test_utterance_stitcher_glues_close_fragments():
    """Фикс короткого endpointing: фрагменты одной фразы склеиваются до ответа."""
    from sensors.audio_watcher import UtteranceStitcher
    rate = 16000
    st = UtteranceStitcher(gap_sec=2.0, max_sec=30.0, rate=rate)
    sec = lambda n: b"\x01\x00" * rate * n   # n секунд pcm16
    t0 = 1000.0
    assert st.add("mic", sec(2), t0) is None                 # первая часть закрылась по тишине
    assert st.due(t0 + 1.0, set()) == []                     # окно склейки ещё открыто
    assert st.add("mic", sec(3), t0 + 1.5) is None           # продолжение доклеилось
    due = st.due(t0 + 1.5 + 2.0, set())
    assert len(due) == 1 and due[0][0] == "mic"
    assert len(due[0][1]) == len(sec(5))                     # эмит одной склеенной репликой
    # без продолжения: одиночная реплика уходит по истечении окна
    st.add("mic", sec(1), t0 + 10)
    due = st.due(t0 + 12.0, set())
    assert len(due) == 1 and len(due[0][1]) == len(sec(1))
    # источник снова говорит — не флашим, даже если окно вышло
    st.add("mic", sec(1), t0 + 20)
    assert st.due(t0 + 30, {"mic"}) == []
    assert len(st.flush_all()) == 1
    # потолок max_sec: эмит сразу при закрытии, не ждём окна
    big = st.add("mic", sec(31), t0 + 40)
    assert big is not None and len(big) == len(sec(31))
    # разные источники не перемешиваются
    st.add("mic", sec(1), t0 + 50)
    st.add("loopback", sec(2), t0 + 50)
    due = sorted(st.due(t0 + 52.0, set()), key=lambda x: x[0])
    assert [t for t, _ in due] == ["loopback", "mic"]
    assert len(due[0][1]) == len(sec(2)) and len(due[1][1]) == len(sec(1))


def test_issues_detect_complaint():
    """Фильтр: только осознанные жалобы на Рафаилу, не вопросы и не транскрипты."""
    import issues
    assert issues.detect_complaint(
        "ты отвечаешь, не дослушав до конца фразы") == "жалоба"
    assert issues.detect_complaint(
        "твой голос почему-то не может озвучивать цифры, поправь это") == "жалоба"
    assert issues.detect_complaint(
        "поправь озвучку, цифры проглатываются") == "просьба исправить"
    assert issues.detect_complaint(
        "ты меня перебиваешь, это бесит") == "жалоба"
    # обычные вопросы и команды — не жалобы
    assert issues.detect_complaint("какая погода в калининграде") is None
    assert issues.detect_complaint("ты тут?") is None
    assert issues.detect_complaint("скинь в киме в чат последнее замечание") is None
    assert issues.detect_complaint("horizon не работает уже час") is None  # не про Рафаилу
    assert issues.detect_complaint("да") is None


def test_issues_record_and_bridge_forward(store, tmp_path, monkeypatch):
    """Жалоба пишется в issues.log и уходит в очередь моста; дубликат — один раз."""
    import issues
    monkeypatch.setattr(issues, "ISSUES_PATH", tmp_path / "issues.log")
    issues._recent.clear()
    b = Brain(CFG, store, None)
    sent = []
    b.on_kimi_message = lambda text, model=None, effort=None: sent.append(text)
    ev = {"kind": "voice_query",
          "text": "ты перебиваешь меня, отвечаешь раньше конца фразы"}
    b._maybe_log_issue(ev)
    assert len(sent) == 1 and "Проблема пользователя (жалоба)" in sent[0]
    lines = (tmp_path / "issues.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and "перебиваешь" in lines[0] and "(voice_query)" in lines[0]
    # дубликат в окне 10 минут — не пишется и не шлётся повторно
    b._maybe_log_issue(dict(ev))
    assert len(sent) == 1
    assert len((tmp_path / "issues.log").read_text(encoding="utf-8").splitlines()) == 1
    # обычный вопрос — мимо журнала
    b._maybe_log_issue({"kind": "voice_query", "text": "какая завтра погода?"})
    assert len(sent) == 1
    # без моста — журнал всё равно ведётся, диалог не падает
    issues._recent.clear()
    b.on_kimi_message = None
    b._maybe_log_issue({"kind": "text_query", "text": "советы приходят криво сформулированные"})
    assert len((tmp_path / "issues.log").read_text(encoding="utf-8").splitlines()) == 2


# --- файловые инструменты toolbox (read_file/grep) ---

def test_toolbox_read_file_inside_and_outside():
    from toolbox import read_file
    out = read_file("toolbox.py")
    assert "TOOLS" in out and "toolbox.py" in out
    # доступ только внутрь проекта
    assert "Нет доступа" in read_file("C:/Windows/system.ini")
    assert "Нет доступа" in read_file("../../Windows/system.ini")
    # папка — листинг вместо чтения
    assert "Это папка" in read_file("sensors")


def test_toolbox_grep():
    from toolbox import grep
    out = grep(r"def install", "toolbox.py")
    assert "toolbox.py" in out and "def install" in out
    assert grep("zz_never_" + "zz_qq", ".") == "Не найдено."
    assert "Плохой шаблон" in grep(r"(", "toolbox.py")


# --- команды чтения проекта в brain ---

def test_file_commands(store):
    b = Brain(CFG, store, None)
    ev = {"kind": "text_query", "text": "прочитай файл toolbox.py"}
    assert "TOOLS" in b._file_command(ev)
    ev = {"kind": "text_query", "text": "найди def install в toolbox.py"}
    assert "def install" in b._file_command(ev)
    ev = {"kind": "text_query", "text": "грепни KIMI_REQUEST_RE"}
    assert "brain.py" in b._file_command(ev)
    # «найди» без пути — НЕ локальный grep (это зона веб-поиска)
    ev = {"kind": "text_query", "text": "найди хороший ресторан"}
    assert b._file_command(ev) is None
    # «покажи» без слова «файл» и без расширения — не команда чтения
    ev = {"kind": "text_query", "text": "покажи что на экране"}
    assert b._file_command(ev) is None


# --- намерение «иди в кими» ---

def test_kimi_intent_regex():
    from brain import kimi_request_match
    assert kimi_request_match("идешь в кими по всем правилам")
    assert kimi_request_match("давай в kimi сделаем это")
    assert kimi_request_match("отправь в Kimi Code: почини мост")
    assert not kimi_request_match("что ответила кими")
    assert not kimi_request_match("покажи статус моста")


def test_kimi_command_fluff_fallback(store):
    b = Brain(CFG, store, None)
    sent = []
    b.on_kimi_message = lambda text, model=None, effort=None: sent.append((text, model))
    b._conversation = [("Пользователь", "ок"),
                       ("Рафаил", "Добавить в toolbox read_file и grep, "
                                  "затем починить детектор статуса Claude.")]
    ev = {"kind": "text_query", "text": "идешь в кими по всем правилам"}
    reply = b._kimi_command(ev)
    assert reply and "поставлено" in reply.lower()
    assert sent and "read_file" in sent[0][0] and sent[0][1] is None


# --- хук «декларация без механизма» ---

def test_declaration_marker():
    from brain import declaration_marker
    assert declaration_marker("Добавляю в toolbox.py инструменты read_file и grep.")
    assert declaration_marker("Исправлю завтра детектор")
    assert declaration_marker("Поставлю кулдаун на повторы")
    assert declaration_marker("Сделаю так, чтобы мост не падал")
    assert not declaration_marker("В Claude Code агент ждёт ответа.")
    assert not declaration_marker("Статус: мост работает.")


# --- гейт claude_help ---

def _watcher():
    return ScreenWatcher({"sensors": {"screen_watcher": {
        "enabled": True, "poll_sec": 2, "downscale_width": 640,
        "ollama_url": "http://x", "ollama_model": "m", "claude_states": True}}})


def test_claude_gate_process_check():
    w = _watcher()
    ev = {"category": "claude_help", "text": "В Claude Code агент ждёт ответа", "ts": 0}
    # активное окно — Хром: ложное срабатывание зрительной модели, алерт режется
    assert w._claude_gate(dict(ev), ("chrome.exe", "Google Chrome")) is None
    # активное окно — Claude: пропускает
    assert w._claude_gate(dict(ev), ("Claude.exe", "Claude — чат")) is not None


def test_claude_gate_app_name_and_cooldown():
    w = _watcher()
    ev = {"category": "claude_help", "text": "В Claude Code агент ждёт ответа", "ts": 0}
    # процесс Claude, но заголовок форка: реальное имя подставляется в текст
    out = w._claude_gate(dict(ev), ("claude-fork.exe", "Horizon Agent"))
    assert out is not None and "Horizon Agent" in out["text"]
    # повтор того же статуса в пределах cooldown — режется
    assert w._claude_gate(dict(ev), ("claude-fork.exe", "Horizon Agent")) is None
    # не-claude_help не трогаем (даже если окно — Хром)
    obs = {"category": "screen_alert", "text": "что-то ещё"}
    assert w._claude_gate(dict(obs), ("chrome.exe", "x")) is not None


# --- хуки честности: пост-верификация, блокировка ложного «сделано», лог обещаний ---

def test_declaration_done_regex():
    from brain import DECLARATION_DONE_RE
    assert DECLARATION_DONE_RE.search("Добавил «read_file» в toolbox.py.")
    assert DECLARATION_DONE_RE.search("Я исправила детектор вчера.")
    assert DECLARATION_DONE_RE.search("Создал файл reports/x.md.")
    # честные отчёты о чужой работе и пассив — не трогаем
    assert not DECLARATION_DONE_RE.search("Отчёт: Kimi Code починил мост.")
    assert not DECLARATION_DONE_RE.search("Детектор исправлен, мост настроен.")
    assert not DECLARATION_DONE_RE.search("Исправлю завтра.")


def test_verify_claim():
    from brain import verify_claim
    # изменение без фрагмента — непроверяемо
    assert verify_claim("toolbox.py") != "verified"
    # фрагмент реально в файле — подтверждено
    assert verify_claim("toolbox.py", "def install", "добавил") == "verified"
    # фрагмента нет — отказ
    assert "не найден" in verify_claim("toolbox.py", "zz_magic_qq", "добавил")
    # создание: файла нет — отказ; глагол создания + файл есть — ок
    assert verify_claim("nope12345.py", None, "создал") == "файл не существует"
    assert verify_claim("toolbox.py", None, "создал") == "verified"
    # за пределами проекта — отказ
    assert verify_claim("C:/Windows/system.ini", None, "создал") == "путь вне проекта"


def test_enforce_declaration_honesty():
    from brain import enforce_declaration_honesty
    # реальное изменение подтверждено фрагментом в коде — не блокируем
    reply, rec = enforce_declaration_honesty("Добавил «read_file» в toolbox.py.")
    assert rec is None and reply.startswith("Добавил")
    # выдуманный фрагмент — блокировка и честный статус
    reply, rec = enforce_declaration_honesty("Добавил «zz_magic_qq» в toolbox.py.")
    assert rec and rec["kind"] == "past_claim" and "не найден" in rec["reason"]
    assert reply.startswith("Статус: действие не подтверждено")
    # нет проверяемой цели — блокировка
    reply, rec = enforce_declaration_honesty("Исправил детектор, всё готово.")
    assert rec and "проверяемой цели" in rec["reason"]
    # обещание будущего — пометка, а не блокировка
    reply, rec = enforce_declaration_honesty("Исправлю завтра детектор.")
    assert rec and rec["kind"] == "promise" and "не исполнено" in reply
    # отчёт о чужой работе — без изменений
    reply, rec = enforce_declaration_honesty("Отчёт: Kimi Code починил мост.")
    assert rec is None


def test_broken_promises_log(store, tmp_path, monkeypatch):
    from brain import PROMISES_LOG
    monkeypatch.setattr("brain.PROMISES_LOG", tmp_path / "bp.jsonl")
    b = Brain(CFG, store, None)
    b._log_broken_promise({"kind": "past_claim", "verb": "добавил", "reason": "тест"})
    import json as _json
    lines = (tmp_path / "bp.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert _json.loads(lines[0])["verb"] == "добавил"


def test_restart_command_spawns_helper_and_hook(monkeypatch):
    """«перезапустись» — поднят helper, вызван хук завершения, ответ честный."""
    import self_restart
    monkeypatch.setattr(self_restart, "_requested", False)
    spawned, exited = [], []
    monkeypatch.setattr(self_restart, "spawn_helper", lambda: spawned.append(1) or True)
    b = Brain(CFG, None, None)
    b.on_restart = lambda: exited.append(1)
    ev = {"kind": "voice_query", "text": "перезапустись"}
    reply = b._restart_command(ev)
    assert reply and "Перезапускаюсь" in reply
    assert spawned and exited, "helper и хук завершения должны быть задействованы"
    # повторная команда — без второго helper
    reply2 = b._restart_command(ev)
    assert "уже идёт" in reply2 and len(spawned) == 1


def test_restart_command_ignores_other_events():
    """Не-запросы и посторонний текст команду перезапуска не включают."""
    b = Brain(CFG, None, None)
    assert b._restart_command({"kind": "screen_alert", "text": "перезапустись"}) is None
    assert b._restart_command({"kind": "voice_query", "text": "расскажи про рестарт"}) is None


def test_restart_command_synonyms(monkeypatch):
    """Синонимы канонической команды тоже ведут в перезапуск."""
    import self_restart
    monkeypatch.setattr(self_restart, "_requested", False)
    monkeypatch.setattr(self_restart, "spawn_helper", lambda: True)
    b = Brain(CFG, None, None)
    b.on_restart = lambda: None
    for text in ("перезагрузись", "перезапусти себя", "рестарт"):
        self_restart._requested = False
        assert b._restart_command({"kind": "text_query", "text": text}) is not None


def test_restart_without_hook_reports_honestly(monkeypatch):
    """Без on_restart процесс не умрёт сам — ответ обязан это сказать."""
    import self_restart
    monkeypatch.setattr(self_restart, "_requested", False)
    monkeypatch.setattr(self_restart, "spawn_helper", lambda: True)
    b = Brain(CFG, None, None)
    reply = b._restart_command({"kind": "text_query", "text": "перезапустись"})
    assert reply and "хук завершения не подключён" in reply


def test_spawn_helper_missing_file(monkeypatch, tmp_path):
    """Нет restart_helper.ps1 — честный отказ, без исключения."""
    import self_restart
    monkeypatch.setattr(self_restart, "HELPER_PS1", tmp_path / "nope.ps1")
    assert self_restart.spawn_helper() is False
    monkeypatch.setattr(self_restart, "_requested", False)
    reply = self_restart.request_restart(on_exit=lambda: None)
    assert "start_rafail.bat" in reply


def test_relay_model_routing(tmp_path):
    """Маршрутизация очереди моста по моделям Kimi Work."""
    from relay import Relay
    state = tmp_path / "bridge_state.json"
    r = Relay("127.0.0.1", 0, lambda t, short=None: None, state_path=state)
    r.add_reply("[Рафаил] обычная задача")
    r.add_reply("[model:k3d1] [Рафаил] задача для k3d1")
    r.add_reply("[Рафаил] задача для k3", model="k3")
    r.add_reply("[Model:DEFAULT] [Рафаил] явный default")
    # метки сняты, тексты чистые; счётчики по маршрутам
    assert r.pending_count() == 4
    assert r.pending_count("default") == 2
    assert r.pending_count("k3d1") == 1
    assert r.pending_by_model() == {"default": 2, "k3": 1, "k3d1": 1}
    # выборочный слив: k3d1 забирает только своё, порядок остальных сохранён
    assert r.drain_pending("k3d1") == ["[Рафаил] задача для k3d1"]
    assert r.drain_pending() == [
        "[Рафаил] обычная задача",
        "[Рафаил] задача для k3",
        "[Рафаил] явный default",
    ]
    assert r.pending_count() == 0
    # персистентность с тегами
    r.add_reply("[model:k3] [Рафаил] переживёт рестарт")
    r2 = Relay("127.0.0.1", 0, lambda t, short=None: None, state_path=state)
    assert r2.pending_by_model() == {"k3": 1}
    assert r2.drain_pending("k3") == ["[Рафаил] переживёт рестарт"]


def test_relay_model_routing_http(tmp_path):
    """HTTP-слой: /status отдаёт by_model, /pending?model=... фильтрует."""
    import kimi_work_bridge
    from relay import Relay
    state = tmp_path / "bridge_state.json"
    relay = Relay("127.0.0.1", 47398, lambda t, short=None: None, state_path=state)
    relay.start()
    kimi_work_bridge.BASE = "http://127.0.0.1:47398"
    try:
        relay.add_reply("[Рафаил] для default")
        relay.add_reply("[model:k3] [Рафаил] для k3")
        time.sleep(0.1)
        status = kimi_work_bridge.call("/status")
        assert status["pending"] == 2
        assert status["by_model"] == {"default": 1, "k3": 1}
        res = kimi_work_bridge.call("/pending?model=k3")
        assert res["replies"] == ["[Рафаил] для k3"]
        assert kimi_work_bridge.call("/status")["by_model"] == {"default": 1}
        assert kimi_work_bridge.call("/pending")["replies"] == ["[Рафаил] для default"]
    finally:
        relay.stop()


# --- фильтр пустых подтверждений в мост (по указанию 2026-11-14) ---

def test_is_noop_ack():
    from brain import is_noop_ack
    # пустые подтверждения — глушим
    assert is_noop_ack("Очередь моста пуста, новых задач нет.")
    assert is_noop_ack("Зафиксировано: дублирующая запись не требуется — действий нет.")
    assert is_noop_ack("Служебные статусы приняты и заархивированы, действий не требуется.")
    # содержательные ответы — отправляем
    assert not is_noop_ack("Принято: добавлю read_file и grep в toolbox.py.")
    assert not is_noop_ack("Зафиксировано: хуки честности в brain.py, тесты 83 passed.")
    assert not is_noop_ack("Отчёт: детектор исправлен Kimi Work, приёмка пройдена.")
    # длинные тексты с такими фразами — не «пустые» подтверждения
    assert not is_noop_ack("Длинный отчёт о работе. " * 20 + "действий не требуется")


def test_unsourced_numbers_detects_and_marks():
    from brain import unsourced_numbers, guard_unsourced_numbers
    # число без источника — флаг и мягкая пометка
    assert "87%" in unsourced_numbers("Квота Kimi сейчас 87%.")
    out = guard_unsourced_numbers("Квота Kimi сейчас 87%.")
    assert "число без источника" in out
    # деньги и проценты тоже ловятся
    assert "1500 ₽" in unsourced_numbers("Подписка стоит 1500 ₽ в месяц.")
    # число с маркером источника — не трогаем
    assert unsourced_numbers("По данным снимка quota.py квота 87%.") == []
    assert guard_unsourced_numbers("По данным снимка quota.py квота 87%.") \
        == "По данным снимка quota.py квота 87%."
    # без числовых единиц — не трогаем (общие советы не шумим)
    assert unsourced_numbers("Сделай перерыв каждые 45 минут.") == []
    assert guard_unsourced_numbers("Сделай перерыв каждые 45 минут.") \
        == "Сделай перерыв каждые 45 минут."


def test_kimi_message_noop_not_sent(store, monkeypatch):
    import asyncio as _asyncio
    from brain import Brain
    b = Brain(CFG, store, None)
    sent = []
    b.on_kimi_message = lambda text, model=None, effort=None: sent.append((text, model))
    monkeypatch.setattr(Brain, "_ask", lambda self, *a, **k: "Очередь моста пуста, задач нет.")
    ev = {"kind": "kimi_message", "text": "Статус: архивация без дублей подтверждена."}
    reply = _asyncio.run(b._handle_kimi_message(ev))
    assert reply is None and sent == []   # в мост ушло ничего
    # содержательный ответ — уходит в мост
    monkeypatch.setattr(Brain, "_ask", lambda self, *a, **k: "Принято: начинаю.")
    reply = _asyncio.run(b._handle_kimi_message(ev))
    assert reply and len(sent) == 1 and sent[0][1] is None


# --- маршрутизация задач в Kimi Work по тяжести (2026-11-14) ---

def test_choose_kimi_model():
    from brain import choose_kimi_model
    # сложное -> k3d1
    assert choose_kimi_model("Проведи рефакторинг brain.py и перепиши роутинг команд.") == "k3d1"
    assert choose_kimi_model("задача " * 600) == "k3d1"   # >1500 символов
    assert choose_kimi_model("Нужна миграция памяти на новую схему хранения.") == "k3d1"
    # лёгкое/среднее -> default (k2.8 исполняет)
    assert choose_kimi_model("поставь пакет psutil") is None
    assert choose_kimi_model("проверь статус моста") is None
    assert choose_kimi_model("Статус: мост работает.") is None


def test_choose_kimi_model_from_config():
    """Настройки маршрутизации читаются из config.yaml (kimi_bridge.routing)."""
    import copy
    from brain import choose_kimi_model
    cfg = copy.deepcopy(CFG)
    cfg["kimi_bridge"] = {"routing": {
        "hard": "k3d1", "medium": None,
        "hard_min_chars": 100, "hard_markers": ["мегасложно"],
    }}
    routing = cfg["kimi_bridge"]["routing"]
    assert choose_kimi_model("мегасложно сделай разбор", routing) == "k3d1"
    assert choose_kimi_model("x" * 101, routing) == "k3d1"      # свой порог длины
    assert choose_kimi_model("короткая задача", routing) is None
    # своя модель на сложный тир
    routing2 = {**routing, "hard": "k9-agent"}
    assert choose_kimi_model("мегасложно", routing2) == "k9-agent"
    # Brain подхватывает routing из cfg
    b = Brain(cfg, None, None)
    sent = []
    b.on_kimi_message = lambda text, model=None, effort=None: sent.append((text, model))
    b._kimi_command({"kind": "text_query",
                     "text": "отправь в Kimi Code: мегасложно почини детектор"})
    assert sent and sent[0][1] == "k3d1"


def test_kimi_command_routes_hard_payload(store):
    b = Brain(CFG, store, None)
    sent = []
    b.on_kimi_message = lambda text, model=None, effort=None: sent.append((text, model))
    b._conversation = [("Рафаил", "Нужно провести рефакторинг детектора.")]
    ev = {"kind": "text_query", "text": "отправь в кими по всем правилам"}
    reply = b._kimi_command(ev)
    assert "k3d1" in reply and sent and sent[0][1] == "k3d1"
    # простая задача — маршрут default
    sent.clear()
    b._conversation = [("Рафаил", "Проверь статус моста.")]
    reply = b._kimi_command(ev)
    assert sent and sent[0][1] is None


def test_relay_model_routing():
    """relay: метка [model:TAG] снимается и становится маршрутом; add_reply(model=...)."""
    from relay import Relay
    r = Relay("127.0.0.1", 0, lambda *a, **k: None)
    r.add_reply("[model:k3d1] сложная задача")
    r.add_reply("обычная задача")
    r.add_reply("явный маршрут", model="k3d1")
    assert r.pending_count() == 3
    assert r.pending_count("k3d1") == 2
    assert r.pending_count("default") == 1
    hard = r.drain_pending("k3d1")
    assert hard == ["сложная задача", "явный маршрут"]
    assert r.pending_count("default") == 1   # default не украден
    rest = r.drain_pending("default")
    assert rest == ["обычная задача"]
    assert r.pending_count() == 0


def test_relay_effort_tag():
    """relay: метка [effort:X] снимается и хранится; effort=... в add_reply; pending_items."""
    from relay import Relay
    r = Relay("127.0.0.1", 0, lambda *a, **k: None)
    r.add_reply("[model:k3d1] [effort:high] сложная задача")
    r.add_reply("[effort:low] лёгкая задача")
    r.add_reply("явное усилие", model="k3d1", effort="max")
    items = r.pending_items()
    assert items[0] == {"text": "сложная задача", "model": "k3d1", "effort": "high"}
    assert items[1] == {"text": "лёгкая задача", "model": None, "effort": "low"}
    assert items[2] == {"text": "явное усилие", "model": "k3d1", "effort": "max"}
    # метки сняты, drain отдаёт чистые тексты
    assert r.drain_pending("k3d1") == ["сложная задача", "явное усилие"]
    assert r.drain_pending("default") == ["лёгкая задача"]
    # невалидное усилие -> None
    r.add_reply("кривое усилие", effort="ultra")
    assert r.pending_items()[0]["effort"] is None
    r.drain_pending()


def test_kimi_route_effort_and_heavy_reply():
    """Усилие по тиру из config; сложная задача моста отвечается heavy-моделью."""
    import copy
    from brain import choose_kimi_model, kimi_route_effort
    routing = {"hard": "k3d1", "medium": None,
               "efforts": {"light": "low", "medium": "low", "hard": "high"}}
    hard = choose_kimi_model("сделай рефакторинг моста", routing)
    assert hard == "k3d1" and kimi_route_effort(hard, routing) == "high"
    assert kimi_route_effort(None, routing) == "low"
    cfg = copy.deepcopy(CFG)
    cfg["kimi_bridge"] = {"routing": routing}
    b = Brain(cfg, None, None)
    sent = []
    b.on_kimi_message = lambda text, model=None, effort=None: sent.append((text, model, effort))
    models_used = []
    b._ask = lambda model, *a, **k: (models_used.append(model), "Принято: начну")[1]
    asyncio_run(b._handle_kimi_message(
        {"kind": "kimi_message", "source": "kimi",
         "text": "задание: провести рефакторинг модуля памяти"}))
    assert models_used == [b.heavy_model]          # hard -> heavy-модель
    assert sent and sent[0][1] == "k3d1" and sent[0][2] == "high"


def test_followup_kimi_send_executes_declared_command():
    """Строка «отправь в Kimi Code: …» в свободном ответе модели исполняется —
    декларация превращается в реальную постановку задачи в очередь моста."""
    b = Brain(CFG, None, None)
    sent = []
    b.on_kimi_message = lambda text, model=None, effort=None: sent.append((text, model, effort))
    ev = {"kind": "text_query", "text": "ага делай"}
    reply = ("Принято. Отправляю постановку в Kimi Code через мост:\n\n"
             "`отправь в Kimi Code: реализуй вкладку Провайдеры в оверлее с формой CRUD`.")
    out = b._followup_kimi_send(ev, reply)
    assert len(sent) == 1 and "вкладку Провайдеры" in sent[0][0]
    assert "фактически поставлена" in out
    # строка с префиксом «Команда к исполнению:» тоже исполняется
    sent.clear()
    out = b._followup_kimi_send(
        ev, "Команда к исполнению: `отправь в Kimi Code: добавь отчёт по задачам в оверлей`.")
    assert len(sent) == 1 and "отчёт по задачам" in sent[0][0]
    # без строки-команды — ничего не отправляется, ответ не меняется
    sent.clear()
    plain = "Просто ответ без команды."
    assert b._followup_kimi_send(ev, plain) == plain and not sent
    # исходный запрос сам команда моста — самоисполнение не дублирует tool-путь
    ev2 = {"kind": "text_query", "text": "отправь в кими: сделай отчёт по проекту"}
    assert b._followup_kimi_send(ev2, reply) == reply and not sent
    # мост выключен — ответ проходит как есть
    b.on_kimi_message = None
    assert b._followup_kimi_send(ev, reply) == reply


def test_num2words_int_and_plural():
    """Базовая конвертация целых и склонение (в т.ч. жен. род тысячи)."""
    from num2words import int_to_words, _plural
    assert int_to_words(0) == "ноль"
    assert int_to_words(5) == "пять"
    assert int_to_words(21) == "двадцать один"
    assert int_to_words(659) == "шестьсот пятьдесят девять"
    assert int_to_words(1000) == "одна тысяча"
    assert int_to_words(2000) == "две тысячи"
    assert int_to_words(5659) == "пять тысяч шестьсот пятьдесят девять"
    assert int_to_words(1_000_000) == "один миллион"
    rouble = ("рубль", "рубля", "рублей")
    assert _plural(1, rouble) == "рубль"
    assert _plural(3, rouble) == "рубля"
    assert _plural(11, rouble) == "рублей"
    assert _plural(21, rouble) == "рубль"


def test_num2words_text_units():
    """Единицы и десятичные: рубли, проценты, м², секунды, версии."""
    from num2words import numbers_to_words as n2w
    assert n2w("5659₽") == "пять тысяч шестьсот пятьдесят девять рублей"
    assert n2w("83%") == "восемьдесят три процента"
    assert n2w("50 м²") == "пятьдесят квадратных метров"
    assert n2w("4.5") == "четыре целых пять десятых"
    assert n2w("Python 3.14") == "Python три точка четырнадцать"
    assert n2w("2 сек") == "две секунды"
    assert n2w("5659 рублей") == "пять тысяч шестьсот пятьдесят девять рублей"
    # склеенные с буквами идентификаторы не трогаем
    assert "PyQt6" in n2w("баг PyQt6")


def test_prepare_tts_text_speaks_numbers():
    """prepare_tts_text: числа уходят в TTS словами, латиница — кириллицей."""
    from output.voice import prepare_tts_text
    out = prepare_tts_text("CADR 500+ м³/ч, цена 5659₽")
    assert "500" not in out and "5659" not in out
    assert "пятьсот" in out and "пять тысяч шестьсот пятьдесят девять рублей" in out


def _fake_voice():
    import numpy as np
    class FakeVoice:
        notify = False
        def __init__(self):
            self.played = []
        def synthesize(self, text):
            self.played.append(text)
            return np.zeros(4800, dtype=np.float32)
        def play(self, audio):
            pass
    return FakeVoice()


def test_voice_stream_truncates_long_reply():
    """Длинный ответ: голосом первые 4 фразы + «Полный текст — в чате»."""
    import queue as tq
    b = Brain(CFG, None, None)
    b.voice = _fake_voice()
    q = tq.Queue()
    for s in ["раз.", "два.", "три.", "четыре.", "пять.", "шесть."]:
        q.put(s)
    q.put(None)
    b._voice_stream_worker(q)
    assert b.voice.played == ["раз.", "два.", "три.", "четыре.",
                              "Полный текст — в чате."]


def test_voice_stream_short_reply_untouched():
    """Короткий ответ (≤4 фраз) озвучивается целиком, без обрезки."""
    import queue as tq
    b = Brain(CFG, None, None)
    b.voice = _fake_voice()
    q = tq.Queue()
    for s in ["Факт.", "Оценка.", "Рекомендация."]:
        q.put(s)
    q.put(None)
    b._voice_stream_worker(q)
    assert b.voice.played == ["Факт.", "Оценка.", "Рекомендация."]


def test_voice_stream_char_limit():
    """Кап по символам: за пределом max_spoken_chars — обрезка с уведомлением."""
    import queue as tq
    cfg = {**CFG, "output": {"voice": {"max_spoken_sentences": 99,
                                       "max_spoken_chars": 100}}}
    b = Brain(cfg, None, None)
    b.voice = _fake_voice()
    q = tq.Queue()
    for s in ["а" * 60, "б" * 60, "в" * 60]:
        q.put(s)
    q.put(None)
    b._voice_stream_worker(q)
    assert b.voice.played == ["а" * 60, "б" * 60, "Полный текст — в чате."]


# --- LLM-провайдеры: data-driven смена модели/провайдера/усилия ---

def test_llm_providers_resolve_flat_format():
    """Плоский формат (без providers) резолвится в провайдер 'default'."""
    import llm_providers
    cfg = {"llm": {"base_url": "http://x/v1", "api_key_env": "K",
                   "fast_model": "f", "heavy_model": "h",
                   "max_tokens": 10, "system_prompt": "s"}}
    r = llm_providers.resolve(cfg)
    assert r["name"] == "default"
    assert r["base_url"] == "http://x/v1"
    assert r["fast_model"] == "f" and r["heavy_model"] == "h"
    # дефолты усилия и токенов
    assert r["fast_reasoning_effort"] == "low"
    assert r["heavy_reasoning_effort"] == "high"
    assert r["max_tokens_heavy"] == 1536


def test_llm_providers_resolve_active_provider():
    """Активный провайдер выбирается по llm.active_provider."""
    import llm_providers
    cfg = {"llm": {
        "active_provider": "b",
        "providers": {
            "a": {"base_url": "http://a", "fast_model": "fa", "heavy_model": "ha"},
            "b": {"base_url": "http://b", "fast_model": "fb", "heavy_model": "hb",
                  "fast_reasoning_effort": "high", "max_tokens": 99},
        },
        "system_prompt": "s",
    }}
    r = llm_providers.resolve(cfg)
    assert r["name"] == "b"
    assert r["base_url"] == "http://b" and r["fast_model"] == "fb"
    assert r["fast_reasoning_effort"] == "high" and r["max_tokens"] == 99


def test_llm_providers_write_and_switch(tmp_path):
    """Смена модели/усилия/провайдера пишет в config.yaml и перечитывается."""
    import yaml
    import llm_providers
    p = tmp_path / "config.yaml"
    p.write_text(
        "llm:\n  active_provider: kimi\n"
        "  providers:\n"
        "    kimi:\n"
        "      base_url: \"http://kimi\"\n      api_key_env: KIMI_API_KEY\n"
        "      fast_model: \"k3\"\n      heavy_model: \"k3.1\"\n"
        "      fast_reasoning_effort: \"low\"\n      heavy_reasoning_effort: \"high\"\n"
        "      max_tokens: 768\n      max_tokens_heavy: 1536\n"
        "    opencode-go:\n"
        "      base_url: \"http://opencode\"\n      api_key_env: OPENCODE_API_KEY\n"
        "      fast_model: \"deepseek\"\n      heavy_model: \"deepseek\"\n"
        "  system_prompt: |\n    s\n",
        encoding="utf-8",
    )
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    ok, _ = llm_providers.set_model(cfg, p, "k3-new", "fast")
    assert ok
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert llm_providers.resolve(cfg)["fast_model"] == "k3-new"
    # усилие на heavy — ключ отсутствует у opencode-go, создаётся заново
    ok, _ = llm_providers.switch_provider(cfg, p, "opencode-go")
    assert ok
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert llm_providers.resolve(cfg)["name"] == "opencode-go"
    ok, _ = llm_providers.set_effort(cfg, p, "max", "heavy")
    assert ok
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert llm_providers.resolve(cfg)["heavy_reasoning_effort"] == "max"
    # неизвестный провайдер — отказ
    ok, msg = llm_providers.switch_provider(cfg, p, "nope")
    assert not ok and "не найден" in msg


def test_llm_providers_add_provider(tmp_path):
    """«подключи провайдера» создаёт блок в config.yaml, ключ в .env, делает активным."""
    import yaml
    import llm_providers
    p = tmp_path / "config.yaml"
    p.write_text(
        "llm:\n  active_provider: kimi\n  providers:\n    kimi:\n"
        "      base_url: \"http://kimi\"\n      api_key_env: KIMI_API_KEY\n"
        "      fast_model: \"k3\"\n      heavy_model: \"k3.1\"\n",
        encoding="utf-8",
    )
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    ok, msg = llm_providers.add_provider(
        cfg, p, "anthropic", "https://api.anthropic.com/v1",
        fast_model="claude-sonnet", api_key="sk-secret")
    assert ok, msg
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert "anthropic" in llm_providers.providers(cfg)
    assert llm_providers.active(cfg) == "anthropic"
    assert llm_providers.resolve(cfg)["fast_model"] == "claude-sonnet"
    # ключ — в .env, НЕ в config.yaml (секрет)
    env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "ANTHROPIC_API_KEY=sk-secret" in env
    assert "sk-secret" not in p.read_text(encoding="utf-8")
    # валидация имени и base_url
    assert not llm_providers.add_provider(cfg, p, "bad name", "http://x")[0]
    assert not llm_providers.add_provider(cfg, p, "ok", "not-a-url")[0]


def test_reasoning_effort_omitted_for_plain_provider(tmp_path):
    """Провайдер без reasoning_effort (DeepSeek/OpenRouter) не шлёт незнакомый параметр."""
    import yaml
    import llm_providers
    p = tmp_path / "config.yaml"
    p.write_text(
        "llm:\n  active_provider: deepseek\n  providers:\n    deepseek:\n"
        "      base_url: \"https://api.deepseek.com\"\n      api_key_env: DEEPSEEK_API_KEY\n"
        "      fast_model: \"deepseek-chat\"\n      heavy_model: \"deepseek-reasoner\"\n",
        encoding="utf-8")
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert llm_providers.resolve(cfg)["supports_reasoning_effort"] is False
    # объявили effort явно — провайдер его поддерживает
    cfg["llm"]["providers"]["deepseek"]["fast_reasoning_effort"] = "low"
    assert llm_providers.resolve(cfg)["supports_reasoning_effort"] is True


def test_add_provider_key_available_at_runtime(tmp_path, monkeypatch):
    """Ключ из «подключи провайдера» доступен сразу (os.environ), без перезапуска."""
    import os
    import yaml
    import llm_providers
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    p = tmp_path / "config.yaml"
    p.write_text(
        "llm:\n  providers:\n    kimi:\n      base_url: \"http://k\"\n"
        "      api_key_env: K\n      fast_model: \"k\"\n", encoding="utf-8")
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    ok, _ = llm_providers.add_provider(cfg, p, "deepseek", "https://api.deepseek.com",
                                       fast_model="deepseek-chat", api_key="sk-ds")
    assert ok
    assert os.environ.get("DEEPSEEK_API_KEY") == "sk-ds"
    assert llm_providers.api_key(cfg) == "sk-ds"


def test_llm_connect_command_parsing(monkeypatch):
    """Команда «подключи провайдера …» парсит опции и зовёт add_provider."""
    b = Brain(CFG, None, None)
    opts = b._parse_connect_opts(" ключ sk-abc модель deepseek heavy big env MY_KEY")
    assert opts == {"api_key": "sk-abc", "fast_model": "deepseek",
                    "heavy_model": "big", "api_key_env": "MY_KEY"}
    m = b.LLM_CONNECT_RE.match("подключи провайдера opencode-go https://x.io ключ k")
    assert m and m.group(1) == "opencode-go" and m.group(2) == "https://x.io"
    # полный путь команды
    import llm_providers
    called = {}
    monkeypatch.setattr(llm_providers, "add_provider",
                        lambda *a, **k: called.update(k) or (True, ""))
    monkeypatch.setattr(b, "_config_path", None)
    monkeypatch.setattr(b, "_reload_llm", lambda: "переключено")
    reply = b._llm_command({"kind": "text_query",
                            "text": "подключи провайдера opencode-go https://x.io модель deepseek"})
    assert reply == "переключено"
    assert called.get("fast_model") == "deepseek"


def test_llm_command_routes(monkeypatch):
    """Команды «модель», «смени модель», «смени провайдера», «усилие» детерминированы."""
    b = Brain(CFG, None, None)
    # статус — без записи
    reply = b._llm_command({"kind": "text_query", "text": "модель"})
    assert reply and "Провайдер" in reply
    # смена модели/провайдера/усилия — эмулируем, что конфиг неизменяем в тесте
    monkeypatch.setattr(b, "_config_path", None)
    import llm_providers
    monkeypatch.setattr(llm_providers, "set_model", lambda cfg, p, m, tier: (True, ""))
    monkeypatch.setattr(llm_providers, "set_effort", lambda cfg, p, e, tier: (True, ""))
    monkeypatch.setattr(llm_providers, "switch_provider", lambda cfg, p, n: (True, ""))
    monkeypatch.setattr(b, "_reload_llm", lambda: "переключено")
    assert b._llm_command({"kind": "text_query", "text": "смени модель на k3-256k"}) == "переключено"
    assert b._llm_command({"kind": "text_query", "text": "смени провайдера на opencode-go"}) == "переключено"
    assert b._llm_command({"kind": "text_query", "text": "усилие high"}) == "переключено"
    assert b._llm_command({"kind": "text_query", "text": "привет"}) is None


def test_apply_setting_command(monkeypatch):
    """«примени настройку <key> <value>» парсит значение и зовёт on_apply_setting."""
    b = Brain(CFG, None, None)
    calls = []
    monkeypatch.setattr(b, "on_apply_setting", lambda k, v: calls.append((k, v)))
    assert b._setting_command(
        {"kind": "text_query", "text": "примени настройку voice true"}
    ) == "Настройка применена: voice."
    assert calls == [("voice", True)]
    assert b._setting_command(
        {"kind": "text_query", "text": "примени настройку voice_speed 1.15"}
    ) == "Настройка применена: voice_speed."
    assert calls[-1] == ("voice_speed", 1.15)
    # без обработчика — честный отказ
    monkeypatch.setattr(b, "on_apply_setting", None)
    assert "не подключён" in b._setting_command(
        {"kind": "text_query", "text": "примени настройку voice false"})
    # не-команда — None
    assert b._setting_command({"kind": "text_query", "text": "привет"}) is None
    # маршрут через детерминированный _fast_command
    monkeypatch.setattr(b, "on_apply_setting", lambda k, v: calls.append((k, v)))
    assert b._fast_command(
        {"kind": "text_query", "text": "примени настройку proactive false"}
    ) == "Настройка применена: proactive."
    assert calls[-1] == ("proactive", False)


def test_artifact_maintenance_dedup(tmp_path, monkeypatch):
    """Цикл свежести: near-дубли и противоречия автодосье схлопываются."""
    import artifact_maintenance as am
    agents = tmp_path / "AGENTS.md"
    agents.write_text(
        "# Досье\n\n## Автодосье (пополняет Рафаил)\n"
        "- дубли от Kimi архивируются молча, без записи.\n"
        "- дубли от Kimi архивируются молча.\n"
        "- миграция моста v2 завершена.\n"
        "- миграция моста v2 не завершена.\n"
        "- уникальный факт про поиск.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(am, "AGENTS_PATH", agents)
    report = am.dedup_autodossier()
    assert report["removed"] == 2
    text = agents.read_text(encoding="utf-8")
    assert text.count("дубли от Kimi") == 1
    assert text.count("миграция моста v2") == 1
    assert "уникальный факт" in text


def test_dossier_near_duplicate_dedup(tmp_path, monkeypatch):
    """dossier.remember не пишет near-дубликаты (корень раздувания)."""
    from memory import dossier
    agents = tmp_path / "AGENTS.md"
    monkeypatch.setenv("RAFAIL_AGENTS", str(agents))
    assert dossier.remember("миграция моста v2 завершена, патч применён")
    # точный и near-дубль (вариация) не пишутся
    assert not dossier.remember("миграция моста v2 завершена, патч применён")
    assert not dossier.remember("миграция моста v2 завершена — патч применён")
    # противоречивый статус («не завершена») — тоже дубль той же темы
    assert not dossier.remember("миграция моста v2 не завершена")
    # другой факт — пишется
    assert dossier.remember("уникальный факт про поиск")
    assert "уникальный факт" in agents.read_text(encoding="utf-8")


def test_skill_map_context():
    """Маршрутная карта скиллов читается и не попадает в список спек."""
    import openspec_runtime
    map_ctx = openspec_runtime.skill_map_context()
    assert map_ctx and "skill map" in map_ctx.lower()
    assert "поищи" in map_ctx and "смени модель" in map_ctx
    # README.md не считается спекой в list_specs
    ids = [s["id"] for s in openspec_runtime.list_specs()]
    assert "README" not in ids


def test_traceability_map_and_hooks():
    """Трассировочная карта читается: хуки, зависимости, команды→файлы."""
    import openspec_runtime
    full = openspec_runtime.read_traceability()
    assert "enforce_declaration_honesty" in full
    assert "guard_unsourced_numbers" in full
    assert "Зависимости спек" in full
    # компактная инъекция обрезается, но сохраняет заголовок
    ctx = openspec_runtime.traceability_context(max_chars=300)
    assert "traceability" in ctx.lower()
    assert len(ctx) <= 300 + 120   # заголовок + обрезка
    # traceability.md не попадает в список спек (лежит в корне openspec, не specs/)
    ids = [s["id"] for s in openspec_runtime.list_specs()]
    assert "traceability" not in ids


def test_openspec_hooks_command(monkeypatch):
    """Команда «хуки»/«карта спек» отдаёт трассировочную карту."""
    b = Brain(CFG, None, None)
    import openspec_runtime
    monkeypatch.setattr(openspec_runtime, "read_traceability",
                        lambda: "КАРТА ХУКОВ")
    assert b._openspec_command({"kind": "text_query", "text": "хуки"}) == "КАРТА ХУКОВ"
    assert b._openspec_command({"kind": "text_query", "text": "карта спек"}) == "КАРТА ХУКОВ"
    assert b._openspec_command({"kind": "text_query", "text": "трассировка"}) == "КАРТА ХУКОВ"


def test_llm_provider_commands_help_text(monkeypatch):
    """Команды модели/провайдера перечислены в «помощь»."""
    b = Brain(CFG, None, None)
    help_text = b._help_command({"kind": "text_query", "text": "помощь"})
    assert "смени провайдера" in help_text and "смени модель" in help_text


def test_acronyms_spelled_with_russian_letter_names():
    """Неизвестные акронимы — русскими именами букв; словарь известных сохранён."""
    from output.voice import prepare_tts_text
    assert prepare_tts_text('HTTPS') == 'аш тэ тэ пэ эс'
    assert prepare_tts_text('URL') == 'ю эр эль'
    # известные аббревиатуры из словаря — прежние формы
    assert prepare_tts_text('API') == 'АПИ'
    assert prepare_tts_text('SQL') == 'СКЛ'
    assert prepare_tts_text('TTS') == 'ТТС'
    # смешанные слова — буква за буквой русскими именами
    assert prepare_tts_text('PyQt6') == 'пэ игрек ку тэ 6'
    # обычные капитализированные слова — транслитом, как раньше
    assert prepare_tts_text('Telegram') == 'телеграм'


def test_llm_providers_update_and_remove():
    """update_provider сливает поля (api_key_env/усилия сохраняются), ключ
    только в .env; remove_provider удаляет блок и переключает активного."""
    import tempfile
    from pathlib import Path
    import yaml
    import llm_providers as lp
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "config.yaml"
        p.write_text(
            "llm:\n  active_provider: kimi\n  providers:\n    kimi:\n"
            "      base_url: \"https://a/1\"\n      api_key_env: KIMI_API_KEY\n"
            "      fast_model: f1\n      heavy_model: h1\n"
            "      fast_reasoning_effort: low\n      max_tokens: 768\n"
            "    aux:\n      base_url: \"https://b/2\"\n"
            "      api_key_env: AUX_API_KEY\n      fast_model: f2\n  x: 1\n",
            encoding="utf-8")
        cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
        ok, _ = lp.update_provider(cfg, p, "aux", fast_model="f2x",
                                   api_key="sk-1")
        assert ok
        cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
        aux = cfg["llm"]["providers"]["aux"]
        assert aux["fast_model"] == "f2x"            # обновилось
        assert aux["api_key_env"] == "AUX_API_KEY"   # сохранилось
        assert aux["base_url"] == "https://b/2"      # сохранилось
        assert cfg["llm"]["active_provider"] == "kimi"  # не тронуто
        assert "sk-1" not in p.read_text(encoding="utf-8")
        assert "AUX_API_KEY=sk-1" in (p.parent / ".env").read_text(encoding="utf-8")
        # удаление активного -> переключение на оставшегося
        ok, _ = lp.remove_provider(cfg, p, "kimi")
        assert ok
        cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
        assert "kimi" not in cfg["llm"]["providers"]
        assert cfg["llm"]["active_provider"] == "aux"
        assert "x: 1" in p.read_text(encoding="utf-8")  # соседние ключи целы
        # повторное удаление — отказ
        ok, msg = lp.remove_provider(cfg, p, "kimi")
        assert not ok and "не найден" in msg


def test_screen_query_enqueues_kimi_task():
    """Вопрос о содержимом экрана автоматически ставит задачу в мост Kimi Work."""
    import asyncio
    cfg = {**CFG, "sensors": {**CFG["sensors"],
           "screen_watcher": {"enabled": True, "ollama_model": "qwen3-vl",
                              "poll_sec": 30,
                              "ollama_url": "http://127.0.0.1:11434/v1"}}}

    class FakeBridge:
        def __init__(self):
            self.tasks = []

        def add_reply(self, text, model=None, effort=None,
                      allow_say=False, max_attempts=3):
            self.tasks.append((text, model, effort))
            return "tid"

    b = Brain(cfg, None, None)
    bridge = FakeBridge()
    b.on_bridge = bridge
    loop = asyncio.get_event_loop_policy().new_event_loop()
    ev = {"kind": "text_query", "text": "че на экране видишь?"}
    reply = loop.run_until_complete(b._screen_command(ev))
    assert reply is not None
    assert len(bridge.tasks) == 1
    text, model, effort = bridge.tasks[0]
    assert model == "default" and effort == "low"
    assert "скриншот" in text
    assert "Kimi Work" in reply
    # повтор в пределах кулдауна — без новой постановки
    loop.run_until_complete(b._screen_command(ev))
    assert len(bridge.tasks) == 1
    # запрос статуса сенсора — в мост не ставим
    ev3 = {"kind": "text_query", "text": "статус экранного сенсора"}
    loop.run_until_complete(b._screen_command(ev3))
    assert len(bridge.tasks) == 1
    # без моста — тихий False, без исключения
    b2 = Brain(cfg, None, None)
    assert b2._enqueue_screen_kimi_task("че на экране") is False
