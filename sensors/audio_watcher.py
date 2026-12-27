"""Слух Рафаила: WASAPI loopback (системный звук) -> VAD -> faster-whisper (GPU).

Режимы:
  обычный       — детекты: ключевые сущности переговоров, вопрос по имени,
                  вопросительная реплика собеседника (после тишины)
  созвон        — детект живого звонка (Telemost/Zoom/Meet/Teams/...) по окну
                  + реальной речи на loopback -> вся речь транскрибируется в
                  transcripts/ГГГГ-ММ-ДД_ЧЧ-ММ_<app>.txt

Захват и распознавание — в двух потоках (whisper не душит запись).
События улетают в asyncio.Queue (через loop.call_soon_threadsafe).
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import logging
import queue as tqueue
import re
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import soundcard as sc
import webrtcvad
import yaml
from privacy import redact_text

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import cuda_bootstrap  # noqa: F401  (ДО faster_whisper/torch, см. cuda_bootstrap.py)
from faster_whisper import WhisperModel
from sensors.meeting_detector import detect_meeting, load_apps
from meeting_diarization import SpeakerDiarizer
from meeting_roster import MeetingRoster

log = logging.getLogger("rafail.audio")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

QUESTION_MARKERS = ["как думаешь", "согласен", "что скажешь", "твоё мнение",
                    "готов ли", "когда сможешь", "сколько возьмёшь"]

# Классические whisper-галлюцинации на музыке/шуме — в транскрипт не пишем.
HALLUCINATION_PHRASES = (
    "продолжение следует", "спасибо за просмотр", "подписывайтесь на канал",
    "редактор субтитров", "субтитры сделал", "dimatorzok",
)


def is_hallucination(text: str) -> bool:
    low = " ".join(text.lower().strip(" .,!…").split())
    if len(low) < 4:
        return True
    if len(low) < 80 and any(h in low for h in HALLUCINATION_PHRASES):
        return True
    if len(low) < 120 and re.search(r"dimatorzok|семкин|егорова", low):
        return True
    if len(low) < 100 and re.match(r"^(редактор субтитров|корректор)\s", low):
        return True
    return False


def strip_wake_word(text: str, wake_words: list[str]) -> str | None:
    for word in wake_words:
        match = re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, re.IGNORECASE)
        if match:
            return (text[:match.start()] + text[match.end():]).strip(" ,.:!—") or text
    return None


class AdaptiveUtteranceStitcher:
    """Склейка фрагментов речи с адаптивным endpointing.

    Реплика, закрытая по тишине, не уходит в распознавание сразу — ждёт
    gap_sec (который зависит от контекста: вопрос/диалог/обычный/wake).
    Если тот же источник заговорил снова в пределах окна, следующий
    фрагмент доклеивается; отдельные обрывы фразы собираются в одну реплику,
    и ассистент не отвечает до конца мысли пользователя.

    Pre-roll: хранит последние pre_roll_bytes аудио ДО начала речи, чтобы
    не отрезать начало фразы при срабатывании VAD.
    """

    def __init__(self, gap_sec: float = 2.5, max_sec: float = 30.0,
                 rate: int = 16000, pre_roll_ms: int = 400):
        self.default_gap_sec = gap_sec
        self.max_sec = max_sec
        self.rate = rate
        self.pre_roll_bytes = int(rate * 2 * pre_roll_ms / 1000)  # стерео-байты (int16 = 2 байта)
        # текущий адаптивный gap (может быть переопределён внешним кодом)
        self.gap_sec = gap_sec
        self._pending: dict[str, dict] = {}
        # pre-roll буферы по источникам: {tag: bytearray}
        self._preroll: dict[str, bytearray] = {}

    def _set_gap(self, tag: str, sec: float) -> None:
        p = self._pending.setdefault(tag, {"pcm": bytearray(), "closed_at": time.time(),
                                            "gap_sec": self.default_gap_sec})
        p["gap_sec"] = sec

    def get_gap(self, tag: str) -> float:
        p = self._pending.get(tag)
        if p:
            return p.get("gap_sec", self.default_gap_sec)
        return self.default_gap_sec

    def add_preroll(self, tag: str, pcm: bytes) -> None:
        """Накопить предзахват аудио до начала речи."""
        buf = self._preroll.setdefault(tag, bytearray())
        buf += pcm
        if len(buf) > self.pre_roll_bytes:
            del buf[:len(buf) - self.pre_roll_bytes]

    def take_preroll(self, tag: str) -> bytes:
        """Забрать и очистить предзахват для источника."""
        buf = self._preroll.pop(tag, None)
        return bytes(buf) if buf else b""

    def add(self, tag: str, pcm: bytes, now: float) -> bytes | None:
        """Фрагмент закрыт по тишине. Вернёт склеенный pcm (с pre-roll), если
        достигнут потолок max_sec, иначе None — ждём продолжения."""
        p = self._pending.setdefault(tag, {"pcm": bytearray(), "closed_at": now,
                                            "gap_sec": self.default_gap_sec})
        p["pcm"] += pcm
        p["closed_at"] = now
        if len(p["pcm"]) / 2 / self.rate >= self.max_sec:
            return self.pop(tag)
        return None

    def pop(self, tag: str) -> bytes | None:
        p = self._pending.pop(tag, None)
        if not p or not p["pcm"]:
            return None
        # добавляем pre-roll в начало реплики
        preroll = self.take_preroll(tag)
        pcm = preroll + bytes(p["pcm"])
        return pcm

    def due(self, now: float, active: set[str]) -> list[tuple[str, bytes]]:
        """Просроченные реплики (тишина дольше gap_sec); говорящие источники ждут."""
        out = []
        for tag, p in list(self._pending.items()):
            if tag in active:
                continue
            gap = p.get("gap_sec", self.default_gap_sec)
            if now - p["closed_at"] >= gap:
                pcm = self.pop(tag)
                if pcm:
                    out.append((tag, pcm))
        return out

    def flush_all(self) -> list[tuple[str, bytes]]:
        out = []
        for tag in list(self._pending):
            pcm = self.pop(tag)
            if pcm:
                out.append((tag, pcm))
        return out

    def set_context(self, tag: str, context: str) -> None:
        """Установить контекст для источника: 'question' | 'dialog' | 'wake' | 'default'."""
        gaps = {
            "question": self.default_gap_sec * 0.6,   # быстрее после вопроса
            "dialog": self.default_gap_sec * 0.5,      # максимально быстро в диалоге
            "wake": self.default_gap_sec * 1.25,       # даём время обдумать после wake
            "default": self.default_gap_sec,
        }
        sec = gaps.get(context, self.default_gap_sec)
        if tag in self._pending:
            self._pending[tag]["gap_sec"] = sec
        else:
            self._pending[tag] = {"pcm": bytearray(), "closed_at": time.time(),
                                   "gap_sec": sec}


# Alias для обратной совместимости с тестами и внешним кодом.
UtteranceStitcher = AdaptiveUtteranceStitcher

def load_config() -> dict:
    with open(PROJECT_ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


class _Pipeline:
    """Два потока: capture -> frames_q; process -> VAD -> utterances -> whisper."""

    def __init__(self, cfg: dict, on_text, on_event, on_barge_in=None):
        aw = cfg["sensors"]["audio_watcher"]
        self.rate: int = aw["sample_rate"]
        self.buffer_sec: int = aw["buffer_sec"]
        self.vad_aggr: int = aw["vad_aggressiveness"]
        self.silence_sec: float = aw["silence_after_question_sec"]
        self.entities: list[str] = aw["entities"]
        # переговорные хуки идут в category=negotiation (heavy-модель, выше приоритет)
        self.negotiation_entities: set[str] = set(aw.get("negotiation_entities", []))
        self.user_name: str = aw.get("user_name", "").strip().lower()
        self.min_segment_sec: float = cfg["sensors"]["telemost"].get("min_segment_sec", 3)
        # --- Адаптивный endpointing ---
        ae = cfg["sensors"]["audio_watcher"].get("adaptive_endpointing", {})
        self._adaptive_enabled: bool = ae.get("enabled", True)
        self._pre_roll_ms: int = int(ae.get("pre_roll_ms", 400))
        self._barge_in: bool = ae.get("barge_in", True)
        self._gaps: dict[str, float] = {
            "default": float(ae.get("default_sec", 2.0)),
            "question": float(ae.get("question_sec", 1.2)),
            "dialog": float(ae.get("dialog_sec", 1.0)),
            "wake": float(ae.get("wake_sec", 2.5)),
        }
        # склейка фрагментов с адаптивным gap и pre-roll
        self._stitcher = AdaptiveUtteranceStitcher(
            gap_sec=self._gaps["default"],
            max_sec=float(aw.get("stitch_max_sec", 30.0)),
            rate=self.rate,
            pre_roll_ms=self._pre_roll_ms)
        self.loopback_outside_meeting: bool = cfg["sensors"]["audio_watcher"].get(
            "loopback_outside_meeting", False)
        td = Path(cfg["memory"]["transcripts_dir"])
        self.transcripts_dir: Path = td if td.is_absolute() else PROJECT_ROOT / td
        self.full_record: bool = cfg["sensors"]["telemost"].get("full_record", True)
        self.stop_grace_sec: float = cfg["sensors"]["telemost"].get("stop_grace_sec", 12)
        # --- детект звонков (meeting_detector): мульти-клиент + речь-подтверждение ---
        mc = cfg["sensors"].get("meetings", {}) or {}
        self._meeting_enabled: bool = mc.get("enabled", True)
        self._meeting_apps: dict = load_apps(cfg)
        self._confirm_speech_sec: float = float(mc.get("confirm_speech_sec", 8.0))
        self._manual_app: str = str(mc.get("manual_app", "личная") or "личная")
        # диаризация спикеров (Speaker Clips): эмбеддинги голоса для loopback.
        # Создаём лениво — модель скачивается/грузится при первом identify().
        self._diarizer: SpeakerDiarizer | None = None
        if (mc.get("diarization", {}) or {}).get("enabled", True):
            try:
                self._diarizer = SpeakerDiarizer(cfg)
            except Exception:
                log.exception("диаризация недоступна, работаю без неё")
                self._diarizer = None
        self.roster = MeetingRoster()   # имена участников + «кто когда говорил»
        self.on_meeting_end = None
        self._transcript_lines = 0
        wk = cfg["sensors"].get("wake", {})
        self.wake_enabled: bool = wk.get("enabled", True)
        self.wake_words: list[str] = [w.lower() for w in wk.get("words", ["рафаил"])]
        self.initial_prompt: str = aw.get(
            "whisper_initial_prompt",
            "Совещание на русском языке: задачи, релизы, стенды, ревью, "
            "раннер, харнесс, симпл, бюджет, дедлайн, контракт.")
        self.dialog_open_fn = None      # brain.dialog_open — окно диалога после совета
        self.tts_busy_fn = None         # voice.is_speaking — не слышим саму себя
        self.weights_fn = None          # store.get_weights — самообучение давит триггеры
        self._last_frame: dict[str, float] = {}
        self._frames_seen: dict[str, int] = {}
        self._capture_stops: dict[str, threading.Event] = {}
        self._expected_tags: set[str] = set()
        self.on_text = on_text        # callback(transcript) в обоих режимах
        self.on_event = on_event      # callback(event_dict) только обычный режим
        self.on_barge_in = on_barge_in  # callback() — пользователь перебил TTS
        self.frames_q: tqueue.Queue = tqueue.Queue(maxsize=400)
        self.stop_event = threading.Event()
        self._process_thread: threading.Thread | None = None
        self.paused = threading.Event()
        self.model = WhisperModel(aw["whisper_model"],
                                  device=aw["whisper_device"],
                                  compute_type=aw["whisper_compute_type"])
        self._in_meeting = False
        self._transcript_file: Path | None = None
        self._meeting_app: str | None = None          # какое приложение в текущей встрече
        self._candidate_app: str | None = None        # кандидат от detect_meeting (обновляется раз в 2с)
        self._last_loopback_speech: float = 0.0       # когда в последний раз была речь на loopback
        self._manual_meeting = threading.Event()      # ручной режим записи (офлайн-встреча)
        # контекст endpointing по источникам: tag -> 'question'|'dialog'|'wake'|'default'
        self._utter_context: dict[str, str] = {}
        # флаг barge-in: если TTS играет и пошла речь — прерывать TTS и слушать
        self._barge_in_pending: set[str] = set()

    # --- поток захвата ---
    def _capture_device(self, mic, tag: str, stop: threading.Event):
        self._last_frame[tag] = time.time()   # метка ДО record: зависание внутри видно
        with mic.recorder(samplerate=self.rate, channels=1,
                          blocksize=int(self.rate * 0.12)) as rec:
            log.info("захват [%s]: %s", tag, mic.name)
            while not self.stop_event.is_set() and not stop.is_set():
                block = rec.record(int(self.rate * 0.12))  # 120 мс, кратно 30 мс-фреймам
                self._last_frame[tag] = time.time()
                self._frames_seen[tag] = self._frames_seen.get(tag, 0) + 1
                if self.paused.is_set():
                    continue
                # pre-roll: накапливаем последние N мс до начала речи
                if self._adaptive_enabled and self._pre_roll_ms > 0:
                    self._stitcher.add_preroll(tag, block)
                if self.tts_busy_fn is not None and self.tts_busy_fn():
                    # собственный голос не должен попадать в очередь,
                    # но если пришёл barge-in (пользователь говорит поверх TTS),
                    # мы заметим это в _process по реплике с микрофона
                    continue
                try:
                    self.frames_q.put((tag, block), timeout=1)   # тег источника — потоки не мешаем
                except tqueue.Full:
                    pass
            log.warning("захват [%s] остановлен", tag)

    def _start_captures(self):
        targets = []
        try:
            spk = sc.get_microphone(sc.default_speaker().name, include_loopback=True)
            targets.append((spk, "loopback"))
        except Exception:
            log.exception("loopback-устройство не найдено")
        try:
            mic = sc.default_microphone()
            targets.append((mic, "mic"))
        except Exception:
            log.exception("микрофон не найдено")
        for dev, tag in targets:
            stop = threading.Event()
            self._capture_stops[tag] = stop
            self._expected_tags.add(tag)
            threading.Thread(target=self._capture_device, args=(dev, tag, stop),
                             daemon=True, name=f"capture-{tag}").start()

    def restart_captures(self):
        """Возродить зависшие/умершие потоки захвата (WASAPI бывает зависает)."""
        for tag, stop in list(self._capture_stops.items()):
            stop.set()
        time.sleep(3)
        for t in range(3):  # дать потокам выйти
            alive = [tag for tag in self._capture_stops
                     if any(th.name == f"capture-{tag}" and th.is_alive()
                            for th in threading.enumerate())]
            if not alive:
                break
            time.sleep(1)
        self._capture_stops.clear()
        self._start_captures()
        log.warning("захваты перезапущены")

    # --- детекты по тексту ---
    def _analyze(self, text: str) -> list[dict]:
        low = text.lower()
        events = []
        weights = self.weights_fn() if self.weights_fn else {}
        for entity in self.entities:
            w = weights.get(entity, {}).get("weight", 1.0)
            if w < 0.5:
                continue   # самообучение подавило сущность (серия dismiss)
            if entity in low:
                events.append({"source": "audio", "kind": "entity",
                               "category": ("negotiation" if entity in self.negotiation_entities
                                            else "entity"),
                               "text": text, "entity": entity, "ts": time.time()})
        if self.user_name and self.user_name in low:
            events.append({"source": "audio", "kind": "name_question",
                           "category": "negotiation",
                           "text": text, "ts": time.time()})
        if any(low.rstrip().rstrip(".").endswith(m) for m in QUESTION_MARKERS):
            events.append({"source": "audio", "kind": "question",
                           "category": "negotiation",
                           "text": text, "ts": time.time()})
        elif self.user_name and any(m in low for m in QUESTION_MARKERS):
            events.append({"source": "audio", "kind": "question",
                           "category": "negotiation",
                           "text": text, "ts": time.time()})
        return events

    def _write_transcript(self, text: str, tag: str = "", speaker: str | None = None):
        now = datetime.now()
        if not self._in_meeting or self._transcript_file is None:
            return
        if speaker is None:
            speaker = "Я" if tag == "mic" else "Участники"
        with open(self._transcript_file, "a", encoding="utf-8") as f:
            f.write(f"[{now.strftime('%H:%M:%S')}] {speaker}: {text}\n")
        self._transcript_lines += 1
        # диаризованная реплика -> в ростер для склейки «Участник N -> имя»
        if speaker.startswith("Участник"):
            self.roster.add_speaker_event(time.time(), speaker)

    def _start_meeting(self, app: str | None = None):
        self._meeting_app = (app or "telemost").strip() or "телефон"
        # имя файла: санитизируем app, чтобы не было путей/спецсимволов
        safe_app = re.sub(r"[^0-9a-zA-Zа-яА-Я_-]+", "_", self._meeting_app) or "звонок"
        self._in_meeting = True
        self._transcript_lines = 0
        if self._diarizer is not None:
            self._diarizer.reset()   # спикеры считаются заново для каждой встречи
        self.roster.reset()          # имена участников — тоже с нуля
        if self.full_record:
            self.transcripts_dir.mkdir(parents=True, exist_ok=True)
            name = datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + f"_{safe_app}.txt"
            self._transcript_file = self.transcripts_dir / name
            self._transcript_file.write_text(
                f"# Транскрипция созвона ({self._meeting_app}), "
                f"начало {datetime.now():%Y-%m-%d %H:%M:%S}\n",
                encoding="utf-8")
            log.info("созвон [%s]: пишу полную транскрипцию -> %s",
                     self._meeting_app, self._transcript_file.name)

    def _stop_meeting(self):
        path = self._transcript_file
        has_speech = self._transcript_lines > 0
        if self._in_meeting:
            log.info("созвон [%s] завершён, транскрипция закрыта",
                     getattr(self, "_meeting_app", "?"))
        self._in_meeting = False
        self._transcript_file = None
        self._transcript_lines = 0
        self._meeting_app = None
        if path is not None and not has_speech:
            try:
                path.unlink()
                log.info("созвон: пустая расшифровка удалена")
            except OSError:
                log.exception("не удалось удалить пустую расшифровку")
        elif path is not None and self.on_meeting_end is not None:
            self._write_roster_sidecar(path)
            try:
                self.on_meeting_end(path)
            except Exception:
                log.exception("callback завершения созвона упал")

    def _write_roster_sidecar(self, path: Path):
        """Рядом с транскриптом — <stem>_roster.json: имена + «Участник N -> имя»."""
        try:
            import json
            data = self.roster.to_dict()
            if not data.get("participants") and not data.get("speaker_names"):
                return
            sidecar = path.with_name(path.stem + "_roster.json")
            sidecar.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                               encoding="utf-8")
            log.info("ростер встречи сохранён: %s", sidecar.name)
        except Exception:
            log.exception("не удалось сохранить ростер встречи")

    def _transcribe(self, pcm: bytes) -> str:
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        # initial_prompt подсказывает модели рабочую лексику (имена систем, термины)
        segs, _ = self.model.transcribe(audio, language="ru",
                                        beam_size=5,
                                        condition_on_previous_text=False,
                                        initial_prompt=self.initial_prompt)
        return " ".join(s.text for s in segs).strip()

    # --- поток обработки ---
    def _process(self):
        vad = webrtcvad.Vad(self.vad_aggr)
        frame_len = int(self.rate * 0.03)     # webrtcvad принимает только 10/20/30 мс
        frame_bytes = frame_len * 2
        frame_sec = frame_len / self.rate     # реальная длительность фрейма (0.03 с)
        # состояние VAD — отдельно на каждый источник (mic/loopback не перемешиваются)
        state: dict[str, dict] = {}
        last_meeting_check = 0.0
        meeting_missing_since: float | None = None

        def st(tag: str) -> dict:
            if tag not in state:
                state[tag] = {"utter": [], "in_speech": False,
                              "silence": 0.0, "started": 0.0}
            return state[tag]

        while not self.stop_event.is_set():
            try:
                tag, block = self.frames_q.get(timeout=1)
            except tqueue.Empty:
                continue
            s = st(tag)
            try:
                pcm = (np.clip(block, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
                frames = [pcm[i:i + frame_bytes]
                          for i in range(0, len(pcm) - frame_bytes + 1, frame_bytes)]
                # лимит длины: в созвоне — 30 с (полные мысли), иначе 12 с (скорость)
                max_utter = 30.0 if self._in_meeting else 12.0
                for fr in frames:
                    if len(fr) < frame_bytes:
                        continue
                    try:
                        speech = vad.is_speech(fr, self.rate)
                    except Exception:
                        speech = False
                    now_f = time.time()
                    # --- Barge-in: если TTS играет и пошла речь с микрофона —
                    # прерываем TTS, сбрасываем накопленное, начинаем новую реплику.
                    if self.tts_busy_fn is not None and self.tts_busy_fn():
                        if tag == "mic" and self._barge_in:
                            # речь пользователя поверх TTS — бarge-in
                            self._barge_in_pending.add(tag)
                            if self.on_barge_in is not None:
                                try:
                                    self.on_barge_in()
                                except Exception:
                                    log.exception("on_barge_in callback упал")
                            s.update(utter=[], in_speech=False, silence=0.0)
                            continue
                        # иначе — собственное эхо TTS, выбрасываем
                        s.update(utter=[], in_speech=False, silence=0.0)
                        continue
                    # закрытие реплики проверяем КАЖДЫЙ фрейм
                    # адаптивный gap: вопрос/диалог/обычный/wake
                    if hasattr(self, "_stitcher"):
                        gap_sec = self._stitcher.get_gap(tag)
                    else:
                        gap_sec = self.silence_sec
                    if s["in_speech"] and (s["silence"] >= gap_sec
                                           or now_f - s["started"] > max_utter):
                        self._close_utterance(b"".join(s["utter"]), tag)
                        s.update(utter=[], in_speech=False, silence=0.0)
                    if speech:
                        if not s["in_speech"]:
                            s["in_speech"] = True
                            s["started"] = now_f
                            s["utter"] = []
                        s["utter"].append(fr)
                        s["silence"] = 0.0
                        # речь на loopback — сигнал «идёт звонок»: стартуем запись
                        # сразу, не дожидаясь 2-секундного тика детекта (иначе
                        # теряем первые реплики созвона).
                        if tag == "loopback":
                            self._last_loopback_speech = now_f
                            if self._candidate_app and not self._in_meeting:
                                try:
                                    self._start_meeting(self._candidate_app)
                                except Exception:
                                    log.exception("_start_meeting (loopback) упал")
                    elif s["in_speech"]:
                        # честные секунды тишины (было: +0.04 на 30-мс фрейм —
                        # реплика закрывалась за ~0.75 от настроенного таймаута)
                        s["silence"] += frame_sec
            except Exception:
                log.exception("_process: итерация упала (живём дальше)")
                s.update(utter=[], in_speech=False, silence=0.0)

            # склейка: фрагменты, чьё окно ожидания истекло, уходят в распознавание
            active = {t for t, st_ in state.items() if st_["in_speech"]}
            for stag, spcm in self._stitcher.due(time.time(), active):
                self._emit_utterance(spcm, stag)

            now = time.time()
            if now - last_meeting_check > 2.0:
                last_meeting_check = now
                # Кандидат звонка: ручной режим — всегда активен; иначе детект по
                # окнам (meeting_detector). Старт записи — по речи на loopback,
                # стоп — по уходу окна приложения (stop_grace_sec).
                if self._manual_meeting.is_set():
                    self._candidate_app = self._manual_app
                elif self._meeting_enabled:
                    try:
                        self._candidate_app = detect_meeting(self._meeting_apps)
                    except Exception:
                        log.exception("detect_meeting упал")
                        self._candidate_app = None
                else:
                    self._candidate_app = None
                if self._candidate_app:
                    meeting_missing_since = None
                    # ручной режим стартует сразу; авто — по речи на loopback
                    # (не фактом открытия приложения, а реальным звонком)
                    if not self._in_meeting and (
                            self._manual_meeting.is_set()
                            or (now - self._last_loopback_speech <= self._confirm_speech_sec)):
                        try:
                            self._start_meeting(self._candidate_app)
                        except Exception:
                            log.exception("_start_meeting упал")
                elif self._in_meeting:
                    meeting_missing_since = meeting_missing_since or now
                    if now - meeting_missing_since >= self.stop_grace_sec:
                        for source_tag, source_state in state.items():
                            if source_state["utter"]:
                                self._close_utterance(b"".join(source_state["utter"]), source_tag)
                                source_state.update(utter=[], in_speech=False, silence=0.0)
                        # доклеенные фрагменты пишем в транскрипт до закрытия встречи
                        for stag, spcm in self._stitcher.flush_all():
                            self._emit_utterance(spcm, stag)
                        self._stop_meeting()

        for tag, s in state.items():
            if s["utter"]:
                self._close_utterance(b"".join(s["utter"]), tag)
        for stag, spcm in self._stitcher.flush_all():   # останов: доклеенное не теряем
            self._emit_utterance(spcm, stag)

    def _close_utterance(self, pcm: bytes, tag: str = ""):
        """Реплика закрыта по тишине -> в ститчер: ждём возможного продолжения."""
        if self.tts_busy_fn is not None and self.tts_busy_fn():
            log.info("реплика отброшена: идёт голос Рафаила")
            return
        # определить контекст для адаптивного gap (защита от тестов без __init__)
        ctx = "default"
        if hasattr(self, "_utter_context"):
            if tag in getattr(self, "_barge_in_pending", set()):
                ctx = "dialog"   # пользователь перебил — диалог
                self._barge_in_pending.discard(tag)
            elif tag in self._utter_context:
                ctx = self._utter_context[tag]   # оставляем предыдущий контекст
            else:
                self._utter_context[tag] = "default"
            if hasattr(self, "_stitcher"):
                self._stitcher.set_context(tag, ctx)
        ready = self._stitcher.add(tag, pcm, time.time())
        if ready:
            self._emit_utterance(ready, tag)

    def _emit_utterance(self, pcm: bytes, tag: str = ""):
        """Склеенная реплика -> фильтры -> whisper -> события/транскрипт."""
        if self.tts_busy_fn is not None and self.tts_busy_fn():
            log.info("реплика отброшена: идёт голос Рафаила")
            return
        if (tag == "loopback" and not self._in_meeting
                and not getattr(self, "loopback_outside_meeting", False)):
            return   # музыка/аниме/видео вне Telemost не уходят даже в Whisper
        dur = len(pcm) / 2 / self.rate
        if dur < 0.5:
            return
        # энергетический фильтр: шёпот шума в whisper не пускаем (GPU дорогой)
        mx = int(np.abs(np.frombuffer(pcm, dtype=np.int16)).max())
        if mx < 800:
            log.info("реплика (%.1fs) отброшена: тихо (max=%d)", dur, mx)
            return
        text = self._transcribe(pcm)
        if not text or is_hallucination(text):
            if text:
                log.info("галлюцинация пропущена: %r", text[:60])
            return
        log.debug("реплика (%.1fs): %s", dur, text[:100])   # текст — только в DEBUG
        self.on_text(text, dur)

        # --- Адаптивный контекст endpointing (защита от тестов без __init__) ---
        low = text.lower().strip()
        # wake-слово -> даём время обдумать (wake_sec)
        wake_hit = any(w in low for w in self.wake_words)
        # вопрос: заканчивается на ? или маркеры вопроса
        question_markers = ("как думаешь", "согласен", "что скажешь", "твоё мнение",
                            "готовый", "когда сможешь", "сколько возьмёшь", "че", "что")
        is_question = low.endswith("?") or any(m in low for m in question_markers)
        if hasattr(self, "_utter_context") and hasattr(self, "_stitcher"):
            if wake_hit:
                self._utter_context[tag] = "wake"
            elif is_question:
                self._utter_context[tag] = "question"
            elif tag in self._utter_context:
                # оставляем предыдущий контекст (dialog сохраняется)
                pass
            else:
                self._utter_context[tag] = "default"
            self._stitcher.set_context(tag, self._utter_context.get(tag, "default"))

        # голосовой вызов: wake-слово -> прямой запрос к brain (мимо лимитов);
        # без wake-слова — если открыто окно диалога (Рафаил только что говорила).
        # Пока TTS играет — не слушаем (иначе услышим саму себя через наушники/микрофон).
        self_talking = self.tts_busy_fn and self.tts_busy_fn()
        query = strip_wake_word(text, self.wake_words) \
            if (self.wake_enabled and not self_talking) else None
        if query is not None:
            self.on_event({"source": "audio", "kind": "voice_query",
                           "category": "voice_query",
                           "text": query, "ts": time.time()})
            log.info("голосовой вызов: %r", redact_text(query))
        elif (tag == "mic" and self.dialog_open_fn is not None and self.dialog_open_fn()
              and not (self.tts_busy_fn and self.tts_busy_fn())):
            self.on_event({"source": "audio", "kind": "voice_query",
                           "category": "voice_query",
                           "text": text, "ts": time.time()})
            if self.on_dialog_reply is not None and not self._in_meeting:
                self.on_dialog_reply(text)   # мост: Кими получит ответ (только вне созвона)
            log.info("ответ в диалоге: %r", text[:80])

        if self._in_meeting and dur >= self.min_segment_sec:
            speaker = None
            if tag == "loopback" and self._diarizer is not None:
                try:
                    speaker = self._diarizer.identify(pcm)
                except Exception:
                    log.exception("диаризация: identify упал")
                    speaker = None
            self._write_transcript(text, tag, speaker)
        if not self._in_meeting:
            for ev in self._analyze(text):
                self.on_event(ev)

    def start(self):
        self._start_captures()
        self._process_thread = threading.Thread(target=self._process, daemon=True,
                                                name="process")
        self._process_thread.start()

    def stop(self):
        self.stop_event.set()
        if self._in_meeting:
            self._stop_meeting()
        # дожидаемся потока обработки — иначе store.close() может закрыть SQLite
        # под живым потоком (_transcribe/on_text) и дать ProgrammingError
        t = getattr(self, "_process_thread", None)
        if t is not None and t.is_alive():
            t.join(timeout=3)


class AudioWatcher:
    """Асинхронная обёртка: pipeline в потоках, события — в asyncio.Queue."""

    def __init__(self, cfg: dict, queue: asyncio.Queue | None = None,
                 on_text=None, on_barge_in=None):
        self.enabled: bool = cfg["sensors"]["audio_watcher"]["enabled"]
        self.queue = queue
        self.on_text = on_text          # callback(text, dur) — фидбэк обучению
        self.dialog_open_fn = None      # brain.dialog_open (окно диалога)
        self.tts_busy_fn = None         # voice.is_speaking
        self.weights_fn = None          # store.get_weights
        self.on_dialog_reply = None     # relay: ответ юзера вне созвона
        self.on_meeting_end = None      # callback(Path) — итог после закрытия файла
        self.on_barge_in = on_barge_in  # callback() — пользователь перебил TTS
        self._wake_override: bool | None = None
        self.paused = asyncio.Event()
        self._pipeline: _Pipeline | None = None

    def set_wake(self, on: bool):
        """Вкл/выкл голосового вызова из настроек."""
        self._wake_override = on
        if self._pipeline is not None:
            self._pipeline.wake_enabled = on

    def set_entities(self, entities: list[str]):
        if self._pipeline is not None:
            self._pipeline.entities = entities

    def set_dialog_open(self, is_open: bool):
        """Установить контекст диалога на все источники аудио.
        В режиме диалога endpointing быстрее (dialog_sec)."""
        if self._pipeline is not None:
            ctx = "dialog" if is_open else "default"
            for tag in self._pipeline._utter_context:
                self._pipeline._utter_context[tag] = ctx
                self._pipeline._stitcher.set_context(tag, ctx)

    def in_meeting(self) -> bool:
        return bool(self._pipeline is not None and self._pipeline._in_meeting)

    def start_manual_meeting(self, app: str | None = None):
        """Ручная запись встречи (офлайн/любое приложение без авто-детекта).

        Включает ручной режим: запись стартует сразу (без подтверждения речью),
        приложение для имени файла — из аргумента или config manual_app.
        """
        if self._pipeline is None:
            return
        if app:
            self._pipeline._manual_app = app
        self._pipeline._manual_meeting.set()

    def stop_manual_meeting(self):
        """Остановить ручную запись: вернуться к авто-детекту по окнам."""
        if self._pipeline is None:
            return
        self._pipeline._manual_meeting.clear()

    def record_speaker_name(self, name: str):
        """Vision-ростер: имя активного спикера -> в ростер встречи (склейка имён)."""
        if self._pipeline is not None and name:
            self._pipeline.roster.add_name_event(time.time(), name)

    def record_participants(self, names):
        """Vision-ростер: видимые имена участников -> в ростер встречи."""
        if self._pipeline is not None and names:
            self._pipeline.roster.add_participants(names)

    def _emit(self, event: dict):
        if self.queue is not None:
            self._loop.call_soon_threadsafe(self.queue.put_nowait, event)

    async def run(self):
        if not self.enabled:
            log.info("audio_watcher выключен в конфиге")
            return
        self._loop = asyncio.get_running_loop()
        # WhisperModel грузится в конструкторе _Pipeline — выносим в поток,
        # чтобы не замораживать event loop (иначе старт всего пайплайна стоит
        # секунды-десятки секунд, блокируя brain_loop/sync_watchers/bridge).
        self._pipeline = await asyncio.to_thread(
            _Pipeline,
            load_config(),
            on_text=lambda text, dur: self.on_text and self.on_text(text, dur),
            on_event=self._emit,
            on_barge_in=self.on_barge_in,
        )
        if self._wake_override is not None:
            self._pipeline.wake_enabled = self._wake_override
        self._pipeline.dialog_open_fn = self.dialog_open_fn
        self._pipeline.tts_busy_fn = self.tts_busy_fn
        self._pipeline.weights_fn = self.weights_fn
        self._pipeline.on_dialog_reply = self.on_dialog_reply
        self._pipeline.on_meeting_end = self.on_meeting_end
        self._pipeline.start()
        log.info("audio_watcher стартовал")
        try:
            while True:
                await asyncio.sleep(1)
                if self.paused.is_set():
                    self._pipeline.paused.set()
                else:
                    self._pipeline.paused.clear()
                # здоровье захвата: circuit breaker — не более 5 рестартов за 5 мин,
                # дальше backoff 120с (иначе спам при пропавшем устройстве)
                p = self._pipeline
                if not self.paused.is_set():
                    now = time.time()
                    self._restart_ts = [t for t in getattr(self, "_restart_ts", [])
                                        if now - t < 300]
                    missing = [t for t in p._expected_tags if t not in p._last_frame]
                    stale = [tag for tag, ts in p._last_frame.items()
                             if now - ts > 10]
                    need_restart = missing or stale
                    if need_restart and len(self._restart_ts) >= 5:
                        if now - getattr(self, "_last_backoff_log", 0) > 120:
                            self._last_backoff_log = now
                            log.error("захват недоступен, рестарты в backoff "
                                      "(устройство пропало?)")
                    elif need_restart:
                        self._restart_ts.append(now)
                        log.error("захват пропал/завис (%s%s) — перезапускаю",
                                  ",".join(missing), ",".join(stale))
                        await asyncio.to_thread(p.restart_captures)
                    if now - getattr(self, "_last_hb", 0) > 60:
                        self._last_hb = now
                        log.info("пульс захвата: %s",
                                 {t: p._frames_seen.get(t, 0) for t in sorted(p._expected_tags)})
        finally:
            self._pipeline.stop()


def test_mic(seconds: int = 25):
    """Записать loopback N секунд, печатать реплики по мере распознавания."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    cfg = load_config()
    print(f"Динамик по умолчанию: {sc.default_speaker().name}")
    print(f"Говори/включи звук — слушаю {seconds} секунд...")
    heard: list[str] = []

    pipe = _Pipeline(cfg,
                     on_text=lambda text, dur: heard.append(text) or print(f"[{dur:.1f}s] {text}"),
                     on_event=lambda ev: print("СОБЫТИЕ:", ev["kind"], ev.get("entity", "")))
    pipe.start()
    time.sleep(seconds)
    pipe.stop()
    print(f"\nИтого реплик: {len(heard)}")
    print("Звонок сейчас:", detect_meeting() or "нет")
    print("TEST-MIC OK")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Слух Рафаила")
    parser.add_argument("--test-mic", action="store_true",
                        help="записать 25 сек системного звука и распечатать реплики")
    args = parser.parse_args()
    if args.test_mic:
        test_mic()
    else:
        print("Полный цикл — через main.py. Проверка: --test-mic")
