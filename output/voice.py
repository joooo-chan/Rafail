"""Голос Рафаила: Silero TTS (ru, v5_5) строго на устройство из конфига.

При первом запуске (device_index = -1) показывает список выходов и просит
выбрать — чтобы TTS шёл в наушники, а не в колонки/микшер записи.
"""
from __future__ import annotations

import logging
import re
import threading
import time
import wave
from io import BytesIO
from pathlib import Path

import numpy as np
import requests
import soundcard as sc
import yaml

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import cuda_bootstrap  # noqa: F401  (ДО torch, см. cuda_bootstrap.py)
import torch

log = logging.getLogger("rafail.voice")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_MODEL_ID = "v5_5_ru"

EN_WORDS = {
    "kimi": "Кими", "claude": "Клод", "code": "код", "python": "Пайтон",
    "windows": "Виндоус", "api": "АПИ", "github": "Гитхаб", "git": "гит",
    "ollama": "Оллама", "whisper": "Виспер", "silero": "Силеро",
    "telemost": "Телемост", "horizon": "Хорайзн", "harness": "Харнесс",
    "simple": "Симпл", "fastapi": "ФастАПИ", "openclaw": "Опенкло",
    "chrome": "Хром", "edge": "Эдж", "linux": "Линукс", "cpu": "ЦПУ",
    "gpu": "ГПУ", "vram": "ВРАМ", "llm": "ЛЛМ", "tts": "ТТС", "stt": "СТТ",
    "sql": "СКЛ", "sqlite": "СКЛайт", "json": "Джейсон", "yaml": "Ямл",
    "markdown": "Маркдаун", "dev": "дев", "prod": "прод", "review": "ревью",
    "deploy": "деплой", "merge": "мерж", "debug": "дебаг", "release": "релиз",
}
# Русские имена латинских букв (HTTPS -> «аш тэ тэ пэ эс», URL -> «ю эр эль»).
ACRONYMS = {
    "a": "а", "b": "бэ", "c": "цэ", "d": "дэ", "e": "е", "f": "эф",
    "g": "гэ", "h": "аш", "i": "и", "j": "джей", "k": "ка", "l": "эль",
    "m": "эм", "n": "эн", "o": "о", "p": "пэ", "q": "ку", "r": "эр",
    "s": "эс", "t": "тэ", "u": "ю", "v": "вэ", "w": "дабл-ю",
    "x": "икс", "y": "игрек", "z": "зэт",
}
LATIN_GROUPS = (("sh", "ш"), ("ch", "ч"), ("th", "т"), ("ph", "ф"), ("ck", "к"),
                ("ee", "и"), ("oo", "у"), ("ea", "и"), ("qu", "кв"), ("x", "кс"))
LATIN_CHARS = str.maketrans({
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г",
    "h": "х", "i": "и", "j": "дж", "k": "к", "l": "л", "m": "м", "n": "н",
    "o": "о", "p": "п", "q": "к", "r": "р", "s": "с", "t": "т", "u": "у",
    "v": "в", "w": "в", "x": "кс", "y": "й", "z": "з",
})


def _pronounce_latin(token: str) -> str:
    if token.lower() in EN_WORDS:
        return EN_WORDS[token.lower()]
    if token.isalpha() and token.isupper() and 2 <= len(token) <= 6:
        return " ".join(ACRONYMS[char.lower()] for char in token)
    if any(c.isupper() for c in token[1:]):
        # смешанные слова (PyQt6, OAuth2): буква за буквой русскими именами;
        # обычные капитализированные (Telegram) — прежним транслитом ниже
        spelled = re.sub(
            r"[A-Za-z]",
            lambda m: f" {ACRONYMS[m.group(0).lower()]} ", token)
        return " ".join(spelled.split())
    low = token.lower()
    for source, target in LATIN_GROUPS:
        low = low.replace(source, target)
    return low.translate(LATIN_CHARS)


def prepare_tts_text(text: str) -> str:
    """Silero RU не видит латинский алфавит и цифры: латиницу озвучиваем
    кириллическим приближением, числа — словами (num2words, со склонением)."""
    from num2words import numbers_to_words
    text = numbers_to_words(text)
    return re.sub(r"[A-Za-z][A-Za-z0-9_-]*", lambda m: _pronounce_latin(m.group(0)), text)


# Пути/URL/код, которые не должны звучать голосом (Silero их всё равно
# читает буквами — «си двоеточие слеш...»).
_PATH_RE = re.compile(
    r"([A-Za-z]:[\\/][^\s)\]\"']+"          # C:\dev\rafail\brain.py
    r"|https?://\S+"                          # URL
    r"|[`~]?/(?:[\w.-]+/)*[\w.-]+\.\w{1,6}"  # /abs/path/file.ext
    r"|[\w.-]+\.[A-Za-z]{1,4}(?=/|\b))")     # имя.расширение в пути


def _mostly_latin(s: str) -> bool:
    lat = sum(1 for c in s if "A" <= c <= "z")
    cyr = sum(1 for c in s if "Ѐ" <= c <= "ӿ")
    return lat > cyr * 2 and lat > 8


# Английские токены внутри предложений с кириллицей — не озвучиваем.
_LATIN_TOKEN_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9_.-]{2,}\b")


def _strip_latin_tokens(piece: str) -> str:
    """Убирает английские токены из куска текста, оставляя кириллицу и знаки."""
    return _LATIN_TOKEN_RE.sub("", piece)


def external_tts_text(text: str, max_sentences: int = 4,
                      max_chars: int = 400) -> str:
    """Голосовая суть внешнего (мостового) текста: без путей/кода/URL,
    без предложений, где перевес латиницы (описания файлов на английском),
    без отдельных английских токенов внутри русскоязычных фраз,
    обрезка по границе предложения. Обрезали — добавляем отсылку в чат."""
    text = re.sub(r"[ \t]*\n[ \t]*", " ", text).strip()
    if not text:
        return "Сообщение без озвучиваемого текста."
    # сначала делим на предложения, потом чистим пути в каждом — иначе
    # регулярка пути съедает точку на границе и склеивает предложения
    raw_pieces = re.split(r"(?<=[.!?…])\s+", text)
    pieces = []
    for piece in raw_pieces:
        stripped = _PATH_RE.sub("", piece).strip(" \t,;:—-")
        if stripped:
            pieces.append(stripped)
    if not pieces:
        return "Сообщение без озвучиваемого текста."
    kept: list[str] = []
    total = 0
    truncated = False
    for piece in pieces:
        if len(kept) >= max_sentences:
            truncated = True
            break
        if _mostly_latin(piece):
            continue                      # английское описание — мимо голоса
        cleaned = _strip_latin_tokens(piece).strip(" ,;:.-")
        if not cleaned:
            continue                      # весь кусок был английским мусором
        if total and total + len(cleaned) + 1 > max_chars:
            truncated = True
            break
        kept.append(cleaned)
        total += len(cleaned) + 1
    if not kept:                          # всё было латиницей — берём как есть
        kept = [pieces[0][:max_chars]]
        truncated = len(pieces[0]) > max_chars
    spoken = " ".join(kept).strip()
    if truncated:
        spoken = spoken.rstrip(" ,;:") + ". Полный текст — в чате."
    return spoken


def split_tts_text(text: str, max_chars: int = 700) -> list[str]:
    """Делим по предложениям/строкам, не теряя ни символа из длинного ответа."""
    text = text.strip()
    if not text:
        return []
    pieces = [p.strip() for p in re.split(r"(?<=[.!?…])\s+|\n+", text) if p.strip()]
    chunks: list[str] = []
    current = ""
    for piece in pieces:
        while len(piece) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            cut = piece.rfind(" ", 0, max_chars + 1)
            if cut < max_chars // 2:
                cut = max_chars
            chunks.append(piece[:cut].strip())
            piece = piece[cut:].strip()
        candidate = f"{current} {piece}".strip()
        if current and len(candidate) > max_chars:
            chunks.append(current)
            current = piece
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def load_config() -> dict:
    with open(PROJECT_ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


class Voice:
    def __init__(self, cfg: dict | None = None):
        cfg = cfg or load_config()
        v = cfg["output"]["voice"]
        self.enabled: bool = v["enabled"]
        self.model_id: str = v.get("model_id", DEFAULT_MODEL_ID)
        self.device_name: str = v.get("device", "cpu")
        self.volume: float = v.get("volume", 1.0)
        self.speed: float = v.get("speed", 1.0)
        self._device_index: int = v.get("device_index", -1)
        self.speaker: str = v.get("speaker", "xenia")
        self.robotic: bool = v.get("robotic", True)
        self.notify: bool = v.get("notify", True)
        self.ring_hz: float = v.get("robotic_ring_hz", 43.0)
        self.ring_depth: float = v.get("robotic_ring_depth", 0.22)
        self.echo_ms: float = v.get("robotic_echo_ms", 34.0)
        self.echo_mix: float = v.get("robotic_echo_mix", 0.18)
        self.bitcrush: float = v.get("robotic_bitcrush", 0.12)
        self._speaker = None
        self._model = None
        self._load_lock = threading.Lock()
        self._inference_lock = threading.Lock()
        self._play_lock = threading.Lock()
        # barge-in: пользователь перебил Рафаила — прервать TTS и слушать
        self._barge_in_requested = False

    def _load_model(self):
        with self._load_lock:
            if self._model is not None:
                return
            model_path = Path.home() / ".cache" / "rafail" / f"{self.model_id}.pt"
            model_path.parent.mkdir(parents=True, exist_ok=True)
            if not model_path.exists():
                url = f"https://models.silero.ai/models/tts/ru/{self.model_id}.pt"
                log.info("качаю Silero TTS %s...", self.model_id)
                r = requests.get(url, timeout=300)
                r.raise_for_status()
                model_path.write_bytes(r.content)
            device = torch.device(self.device_name)
            if device.type == "cuda" and not torch.cuda.is_available():
                device = torch.device("cpu")
            from torch.package import PackageImporter
            self._model = PackageImporter(str(model_path)).load_pickle("tts_models", "model")
            self._model.to(device)
            self._device = device
            log.info("Silero TTS %s загружена на %s", self.model_id, device.type)

    def warmup(self):
        self._load_model()
        with self._inference_lock:
            t0 = time.perf_counter()
            self._model.apply_tts(text="Готово.", speaker=self.speaker, sample_rate=48000)
            log.info("Silero прогрета на %s за %.2fs", self._device.type, time.perf_counter() - t0)

    def pick_device_interactive(self) -> int:
        """Показать выходы, вернуть выбранный индекс (пишется в config)."""
        speakers = sc.all_speakers()
        for i, sp in enumerate(speakers):
            print(f"  [{i}] {sp.name}")
        while True:
            raw = input("Куда выводить голос Рафаила? Введи номер: ").strip()
            if raw.isdigit() and 0 <= int(raw) < len(speakers):
                return int(raw)
            print("Нет такого номера, попробуй ещё.")

    def _get_speaker(self):
        if self._speaker is not None:
            return self._speaker
        speakers = sc.all_speakers()
        idx = self._device_index
        if idx is None or idx < 0:
            import sys
            if sys.stdin.isatty():
                idx = self.pick_device_interactive()
            else:
                # фоновый запуск (main.py): без вопросов берём умолчание
                idx = speakers.index(sc.default_speaker())
                log.info("TTS-устройство не выбрано, беру умолчание: %s",
                         speakers[idx].name)
            self._write_device_index(idx)
        self._speaker = speakers[idx]
        log.info("TTS-устройство: %s", self._speaker.name)
        return self._speaker

    def _write_device_index(self, idx: int):
        """Запомнить выбор в config.yaml (только поле device_index)."""
        path = PROJECT_ROOT / "config.yaml"
        text = path.read_text(encoding="utf-8")
        text = re.sub(r"(device_index:\s*)-?\d+",
                      rf"\g<1>{idx}", text, count=1)
        path.write_text(text, encoding="utf-8")
        self._device_index = idx

    def _robotize(self, audio: np.ndarray, sr: int = 48000) -> np.ndarray:
        """Эффект «EDI/Рафаил»: кольцевая модуляция + эхо + лёгкий биткраш."""
        if not self.robotic:
            return audio
        n = len(audio)
        t = np.arange(n) / sr
        # кольцевая модуляция — металлический «синтетический» призвук
        ring = 1.0 - self.ring_depth + self.ring_depth * np.sin(2 * np.pi * self.ring_hz * t)
        out = audio * ring
        # короткое эхо — «процессорная» глубина
        d = int(sr * self.echo_ms / 1000)
        if d < n:
            echo = np.concatenate([np.zeros(d), out[: n - d]])
            out = out + self.echo_mix * echo
        # лёгкий биткраш — цифровая зернистость
        crushed = np.round(out * 31) / 31
        out = (1 - self.bitcrush) * out + self.bitcrush * crushed
        peak = np.abs(out).max()
        return out / peak if peak > 1.0 else out

    def synthesize(self, text: str) -> np.ndarray:
        """Полный текст -> float32 mono 48000; длинные ответы синтезируются частями."""
        import html
        text = prepare_tts_text(text)
        self._load_model()
        rate = round(self.speed * 100)
        rendered = []
        with self._inference_lock:
            for chunk in split_tts_text(text):
                ssml = f'<speak><prosody rate="{rate}%">{html.escape(chunk)}</prosody></speak>'
                try:
                    audio = self._model.apply_tts(ssml_text=ssml, speaker=self.speaker,
                                                  sample_rate=48000)
                except Exception:
                    audio = self._model.apply_tts(text=chunk, speaker=self.speaker,
                                                  sample_rate=48000)
                rendered.append(audio.cpu().numpy())
        if not rendered:
            return np.zeros(0, dtype=np.float32)
        pause = np.zeros(int(48000 * 0.12), dtype=np.float32)
        audio = rendered[0]
        for part in rendered[1:]:
            audio = np.concatenate([audio, pause, part])
        audio = self._robotize(audio)
        return audio * self.volume

    def play_chime(self):
        """Короткий двухтоновый «бинг» перед репликой — чтобы голос не пугал."""
        sr = 48000
        def tone(freq: float, dur: float, amp: float, t0: float) -> np.ndarray:
            n = int(sr * dur)
            t = np.arange(n) / sr
            env = np.exp(-4 * t / dur)
            return np.concatenate([np.zeros(int(sr * t0)), amp * env * np.sin(2 * np.pi * freq * t)])
        a = tone(880, 0.18, 0.35, 0.0)
        b = tone(1318, 0.22, 0.3, 0.12)
        n = max(len(a), len(b))
        chime = (np.pad(a, (0, n - len(a))) + np.pad(b, (0, n - len(b))))
        self.play(chime.astype(np.float32))

    def play(self, audio: np.ndarray):
        """Проиграть сэмпл. winsound (WinMM) вместо soundcard: WASAPI-захват
        в capture-потоках больше не блокирует вывод (soundcard player
        дедлокился рядом с собственными recorder'ами). Строго на default output."""
        # barge-in: если пользователь перебил — не начинать воспроизведение
        if self._barge_in_requested:
            self._barge_in_requested = False
            self._speaking_until = 0.0
            log.info("TTS play отменён: barge-in пользователя")
            return
        import winsound
        pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)
        buf = BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(pcm.tobytes())
        dur = len(audio) / 48000.0
        with self._play_lock:
            self._speaking_until = time.time() + dur + 1.5   # не слушаем саму себя
            winsound.PlaySound(buf.getvalue(), winsound.SND_MEMORY)

    def request_barge_in(self) -> None:
        """Пользователь перебил Рафаила — прервать воспроизведение TTS."""
        self._barge_in_requested = True
        # пытаемся остановить текущее воспроизведение winsound
        try:
            import winsound
            winsound.PlaySound(None, winsound.SND_PURGE)
        except Exception:
            pass

    def is_speaking(self) -> bool:
        if self._barge_in_requested:
            return False
        return time.time() < getattr(self, "_speaking_until", 0.0)

    def say(self, text: str) -> float:
        """Озвучить текст. Возвращает длительность в секундах."""
        if not self.enabled:
            log.info("TTS выключен, текст: %s", text)
            return 0.0
        audio = self.synthesize(text)
        self.play(audio)
        log.info("сказал: %s", text[:80])
        return len(audio) / 48000.0


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Голос Рафаила")
    parser.add_argument("--demo", nargs="?", const="Рафаил на связи. Системы работают штатно.",
                        metavar="ТЕКСТ", help="озвучить фразу (по умолчанию — тестовая)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    Voice().say(args.demo)
    print("VOICE OK")
