"""Тесты детекта звонков и HTML-артефакта встречи (без GPU/сети)."""

import pytest

from brain import Brain
from memory.store import Store


CFG = {
    "llm": {"base_url": "", "api_key_env": "X", "fast_model": "f", "heavy_model": "h",
            "max_tokens": 10, "max_tokens_heavy": 10, "system_prompt": "s"},
    "proactivity": {"enabled": True, "max_tips_per_hour": 2,
                    "cooldown_per_category_sec": {"negotiation": 60},
                    "quiet_hours": []},
    "sensors": {"audio_watcher": {"entities": ["бюджет"]}},
}


def test_match_meeting_detects_browser_and_native():
    from sensors.meeting_detector import match_meeting, DEFAULT_APPS
    # браузерная вкладка Телемоста / Meet — по заголовку
    assert match_meeting(DEFAULT_APPS, [("chrome.exe", "Телемост — встреча")]) == "telemost"
    assert match_meeting(DEFAULT_APPS, [("msedge.exe", "Команда — Meet")]) == "meet"
    # нативный Zoom: процесс + признак звонка в заголовке
    assert match_meeting(DEFAULT_APPS, [("zoom.exe", "Zoom Meeting")]) == "zoom"
    # процесс Zoom без признака звонка (фоновый трей) — не считается встречей
    assert match_meeting(DEFAULT_APPS, [("zoom.exe", "Zoom")]) is None
    # постороннее окно — не встреча
    assert match_meeting(DEFAULT_APPS, [("chrome.exe", "YouTube")]) is None


def test_meeting_artifact_builds_html(tmp_path):
    import meeting_artifact
    transcript = tmp_path / "2026-11-20_10-00-00_telemost.txt"
    transcript.write_text(
        "# Транскрипция созвона (telemost), начало 2026-11-20 10:00:00\n"
        "[10:00:00] Я: проверим релиз\n"
        "[10:00:05] Участники: давай в пятницу\n", encoding="utf-8")
    summary = ("ИТОГ:\n- обсудили релиз\nРЕШЕНИЯ:\n- выпустить в пятницу\n"
               "ЗАДАЧИ:\n- Иван: проверить стенд\nФАКТЫ ДЛЯ ДОСЬЕ:\n- нет")
    out = meeting_artifact.render_meeting_html(transcript, summary)
    assert out.exists() and out.suffix == ".html"
    html = out.read_text(encoding="utf-8")
    assert "telemost" in html and "проверим релиз" in html
    assert "Иван: проверить стенд" in html
    # id встречи и спикеры на месте
    assert "id " in html and "Участники" in html


def test_meeting_command_manual_start_stop(tmp_path):
    store = Store(tmp_path / "t.db")
    try:
        b = Brain(CFG, store, None)
        started = []
        stopped = []
        b.start_meeting_fn = lambda app: started.append(app)
        b.stop_meeting_fn = lambda: stopped.append(True)
        assert b._meeting_command({"kind": "voice_query", "text": "начать запись встречи"}) is not None
        assert started == [None]
        assert b._meeting_command({"kind": "voice_query", "text": "закончить встречу"}) is not None
        assert stopped == [True]
        # посторонний запрос — мимо
        assert b._meeting_command({"kind": "voice_query", "text": "как дела"}) is None
    finally:
        store.close()


def test_meeting_transcript_discovery_generalized(tmp_path, monkeypatch):
    """_meeting_transcripts находит транскрипты любого клиента, не только telemost."""
    b = Brain(CFG, None, None)
    b.cfg["memory"] = {"transcripts_dir": str(tmp_path)}
    (tmp_path / "2026-11-20_10-00-00_zoom.txt").write_text("x", encoding="utf-8")
    (tmp_path / "2026-11-20_11-00-00_meet.txt").write_text("x", encoding="utf-8")
    (tmp_path / "2026-11-20_10-00-00_zoom_итог.txt").write_text("x", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    names = sorted(p.name for p in b._meeting_transcripts())
    assert names == ["2026-11-20_10-00-00_zoom.txt", "2026-11-20_11-00-00_meet.txt"]
    assert b._latest_transcript().name == "2026-11-20_11-00-00_meet.txt"


# --- диаризация спикеров (Speaker Clips) ---

def test_diarizer_clusters_similar_embeddings():
    import numpy as np
    from meeting_diarization import SpeakerDiarizer
    d = SpeakerDiarizer.__new__(SpeakerDiarizer)
    d.enabled = True
    d.threshold = 0.6
    d.max_speakers = 12
    d._centroids = []
    d._labels = []
    d._counts = []
    v1 = np.array([1, 0, 0, 0], dtype=np.float32)
    v2 = np.array([0.99, 0.1, 0, 0], dtype=np.float32)
    v3 = np.array([0, 0, 1, 0], dtype=np.float32)
    assert d._assign(v1) == "Участник 1"
    assert d._assign(v2) == "Участник 1"   # похожий голос — тот же спикер
    assert d._assign(v3) == "Участник 2"
    assert d.speakers() == ["Участник 1", "Участник 2"]


def test_diarizer_disabled_returns_none():
    from meeting_diarization import SpeakerDiarizer
    d = SpeakerDiarizer({"sensors": {"meetings": {"diarization": {"enabled": False}}}})
    assert d.identify(b"\x00" * 16000) is None


def test_fbank_shape_and_mean_subtracted():
    import numpy as np
    pytest.importorskip("torchaudio")
    from meeting_diarization import fbank_features
    pcm = np.zeros(16000 * 2, dtype=np.int16).tobytes()
    feats = fbank_features(pcm)
    assert feats is not None
    assert feats.ndim == 2 and feats.shape[1] == 80 and feats.shape[0] > 10


def test_roster_command_uses_vision(tmp_path):
    import asyncio
    store = Store(tmp_path / "t.db")
    try:
        b = Brain(CFG, store, None)
        b.on_meeting_context = lambda: {"participants": ["Иван", "Мария"],
                                        "active_speaker": "Иван"}
        reply = asyncio.run(b._roster_command({"kind": "voice_query", "text": "кто во встрече"}))
        assert "Иван" in reply and "Мария" in reply and "Сейчас говорит: Иван" in reply
        assert asyncio.run(b._roster_command({"kind": "voice_query", "text": "как дела"})) is None
    finally:
        store.close()


# --- ростер: склейка «Участник N -> имя» ---

def test_meeting_roster_resolves_names():
    from meeting_roster import MeetingRoster
    r = MeetingRoster()
    r.add_participants(["Иван", "Мария"])
    # диаризация: «Участник 1» говорил около t=10 и t=100; «Участник 2» около t=50
    r.add_speaker_event(10.0, "Участник 1")
    r.add_speaker_event(50.0, "Участник 2")
    r.add_speaker_event(100.0, "Участник 1")
    # vision: в t=12 и t=102 активный спикер — Иван; в t=48 — Мария
    r.add_name_event(12.0, "Иван")
    r.add_name_event(48.0, "Мария")
    r.add_name_event(102.0, "Иван")
    names = r.resolve_names(tolerance=15.0)
    assert names == {"Участник 1": "Иван", "Участник 2": "Мария"}
    assert r.to_dict()["participants"] == ["Иван", "Мария"]


def test_meeting_artifact_uses_roster_sidecar(tmp_path):
    import json
    import meeting_artifact
    transcript = tmp_path / "2026-11-20_10-00-00_telemost.txt"
    transcript.write_text(
        "# Транскрипция созвона (telemost), начало 2026-11-20 10:00:00\n"
        "[10:00:00] Участник 1: проверим релиз\n", encoding="utf-8")
    sidecar = tmp_path / "2026-11-20_10-00-00_telemost_roster.json"
    sidecar.write_text(json.dumps(
        {"participants": ["Иван"], "speaker_names": {"Участник 1": "Иван"}},
        ensure_ascii=False), encoding="utf-8")
    summary = "ИТОГ:\n- обсудили релиз\nРЕШЕНИЯ:\n- нет\nЗАДАЧИ:\n- нет\nФАКТЫ ДЛЯ ДОСЬЕ:\n- нет"
    out = meeting_artifact.render_meeting_html(transcript, summary)
    html = out.read_text(encoding="utf-8")
    assert "Иван" in html
    assert "Участник 1" not in html          # диаризованная метка заменена именем
    assert "<h2>Участники</h2>" in html      # карточка участников на месте


