"""Экранный цензор: mss-захват -> хеш-дифф -> qwen3-vl:8b (локальный Ollama).

Отвечает строго IGNORE или "ALERT: <2 строки>". Кадры наружу не уходят —
Ollama крутится на этой же машине. Дополнительно (claude_states) детектит
состояния Claude-в-Horizon: вопрос ждёт, зацикливание на ошибке, фейл сессии.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import io
import logging
import re
import time
from pathlib import Path

import numpy as np
import requests
import yaml
from mss import MSS
from PIL import Image
from privacy import ActivityPolicy

log = logging.getLogger("rafail.screen")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

CENSOR_PROMPT = """Ты наблюдатель экрана. Верни СТРОГО один JSON-объект без markdown:
{"alert": false, "kind": "screen_alert", "summary": "", "description": "что видно на экране"}
description заполняй ВСЕГДА: приложения, страница/документ, состояние и важный видимый текст,
1–3 коротких предложения. Описывай только видимое, не домысливай.
alert=true только если пользователю нужно обратить внимание. Тогда summary — одна короткая строка.
kind=claude_help только для Claude Code, иначе screen_alert.

Если это обычный чат с ИИ (Kimi Code, Claude Desktop, ChatGPT), alert=false,
но описание сцены сохрани. Это НЕ повод для проактивного совета.
Claude Code (включая Horizon): alert=true если агент ждёт ответа, повторяет ошибку или сессия упала."""

MEETING_ROSTER_PROMPT = """Ты смотришь на окно видеозвонка (Zoom/Teams/Meet/Телемост).
Верни СТРОГО один JSON без markdown:
{"participants": ["имя1", "имя2"], "active_speaker": "имя"}
participants — имена участников, которые реально видны на экране (плитки, список).
active_speaker — имя того, кто СЕЙЧАС говорит (подсвеченная/крупная плитка, зелёная
рамка, индикатор звука). Если говорящего не определить — пустая строка "".
Не выдумывай имена, которых нет на экране. Если никого не видно — пустые списки."""

# хеш-дифф: считаем значимым изменение >2% пикселей маленькой копии кадра
DIFF_SIZE = (64, 36)
DIFF_THRESHOLD = 0.02
ANALYZE_COOLDOWN_SEC = 8        # между вызовами Ollama
FORCE_ANALYZE_SEC = 120         # даже если картинка статична
CLAUDE_REPEAT_SEC = 300         # тот же статус Claude — не чаще раза в 5 минут


def foreground_app() -> tuple[str, str]:
    """(имя процесса, заголовок окна) активного окна; («», «») при сбое. Windows."""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return "", ""
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        name = ""
        if pid.value:
            try:
                import psutil
                name = psutil.Process(pid.value).name()
            except Exception:
                name = ""
        return name, buf.value
    except Exception:
        return "", ""


def load_config() -> dict:
    with open(PROJECT_ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def grab_frame(mss: MSS, downscale_width: int, monitor_index: int = 1) -> tuple[Image.Image, np.ndarray]:
    shot = mss.grab(mss.monitors[monitor_index])
    img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    if img.width > downscale_width:
        h = round(img.height * downscale_width / img.width)
        img = img.resize((downscale_width, h), Image.BILINEAR)
    small = np.asarray(img.resize(DIFF_SIZE, Image.BILINEAR).convert("L"), dtype=np.int16)
    return img, small


def significant_change(prev: np.ndarray | None, cur: np.ndarray) -> bool:
    if prev is None or prev.shape != cur.shape:
        return True
    changed = np.mean(np.abs(cur - prev) > 12)
    return changed > DIFF_THRESHOLD


class ScreenWatcher:
    def __init__(self, cfg: dict, queue: asyncio.Queue | None = None, store=None):
        sc = cfg["sensors"]["screen_watcher"]
        self.enabled: bool = sc["enabled"]
        self.store = store
        self.privacy = ActivityPolicy(cfg)
        self.poll_sec: float = sc["poll_sec"]
        self.downscale_width: int = sc["downscale_width"]
        self.ollama_url: str = sc["ollama_url"]
        self.model: str = sc["ollama_model"]
        self.claude_states: bool = sc.get("claude_states", False)
        self.capture_all_monitors: bool = sc.get("capture_all_monitors", True)
        self.queue = queue
        self.paused = asyncio.Event()   # main/tray ставит/снимает
        self.paused.clear()
        self._prev_small: dict[int, np.ndarray] = {}
        self._last_analyze = 0.0
        self._claude_fired: dict[str, float] = {}   # сигнатура -> ts последнего алерта

    # --- Ollama (синхронно, вызывается через to_thread) ---
    def _ask_ollama(self, img: Image.Image) -> str:
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        b64 = base64.b64encode(buf.getvalue()).decode()
        prompt = CENSOR_PROMPT if self.claude_states else CENSOR_PROMPT.split("Дополнительно")[0]
        # qwen3-vl:8b игнорирует think=False — модель ВСЕГДА генерирует скрытую
        # цепочку рассуждений (поле reasoning), а max_tokens считается на оба поля.
        # Поэтому на сложных кадрах reasoning съедает бюджет и content пустой.
        # Лечится только запасом по max_tokens: лесенка до 8192.
        for max_tokens in (2048, 4096, 8192):
            try:
                r = requests.post(
                    self.ollama_url + "/chat/completions",
                    json={
                        "model": self.model,
                        "think": False,
                        "messages": [{"role": "user", "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url",
                             "image_url": {"url": "data:image/jpeg;base64," + b64}},
                        ]}],
                        "max_tokens": max_tokens,
                        "temperature": 0,
                        "keep_alive": "10m",
                    },
                    timeout=120,
                )
                r.raise_for_status()
            except requests.exceptions.ConnectionError:
                # Ollama ещё не поднялась (гонка старта) или сервис упал:
                # молча пропускаем кадр — не роняем цикл и не спамим traceback'ом.
                log.info("qwen: Ollama недоступна (%s), пропуск кадра", self.ollama_url)
                return ""
            except requests.exceptions.RequestException:
                log.warning("qwen: ошибка запроса к Ollama (%s)", self.ollama_url, exc_info=True)
                return ""
            choice = r.json()["choices"][0]
            content = choice["message"].get("content", "").strip()
            if content:
                return content
            if choice.get("finish_reason") != "length":
                break
            log.warning("qwen: пустой content, reasoning съел лимит %d", max_tokens)
        log.warning("qwen не вернула описание экрана после ретраев, пропуск кадра")
        return ""

    def parse_alert(self, text: str) -> dict | None:
        """JSON наблюдения -> событие; старый ALERT поддержан для совместимости."""
        import json
        text = text.strip()
        if text.upper().startswith("ALERT"):
            alert = text.split(":", 1)[1].strip() if ":" in text else text
            return {"source": "screen", "kind": "screen_alert",
                    "category": "claude_help" if "claude" in alert.lower() else "screen_alert",
                    "text": alert, "description": alert, "ts": time.time()}
        try:
            data = json.loads(text[text.find("{"):text.rfind("}") + 1])
        except (ValueError, json.JSONDecodeError):
            return None
        description = str(data.get("description", "")).strip()
        if not description:
            return None
        if not data.get("alert"):
            return {"source": "screen", "kind": "screen_observation", "category": "activity",
                    "text": description, "description": description, "confidence": 0.8,
                    "ts": time.time()}
        summary = str(data.get("summary", "")).strip() or description
        kind = str(data.get("kind", "screen_alert"))
        return {"source": "screen", "kind": "screen_alert",
                "category": "claude_help" if kind == "claude_help" else "screen_alert",
                "text": summary, "description": description, "confidence": 0.8,
                "ts": time.time()}

    def _claude_gate(self, event: dict, app: tuple[str, str] | None = None) -> dict | None:
        """claude_help: 1) активное окно — реально Claude? (защита от галлюцинаций
        зрительной модели); 2) реальное имя приложения в тексте уведомления;
        3) cooldown на повтор того же статуса."""
        if event.get("category") != "claude_help":
            return event
        if app is None:
            app = foreground_app()
        proc, title = (app[0] or ""), (app[1] or "")
        # имя процесса известно и это НЕ Claude — ложное срабатывание, режем
        if proc and "claude" not in proc.lower():
            log.info("claude_help отброшен: активное окно %r (%r) — не Claude",
                     proc, title[:60])
            return None
        real = (title or proc).strip()
        text = event.get("text", "")
        if real and "claude" not in real.lower() and "claude code" in text.lower():
            event["text"] = re.sub(r"(?i)\bclaude code\b", real, text)
        key = " ".join(event.get("text", "").lower().split())[:80]
        now = time.time()
        if now - self._claude_fired.get(key, 0) < CLAUDE_REPEAT_SEC:
            log.info("claude_help: повтор статуса в пределах cooldown")
            return None
        self._claude_fired[key] = now
        return event

    def _record_observation(self, event: dict | None) -> dict | None:
        if event and event.get("kind") == "screen_observation" and self.store:
            description = self.privacy.cloud_text(event.get("description", ""))
            self.store.log_activity("screen", "screen_observation", "screen", description,
                                    {"description": description, "monitor": event.get("monitor", 1)})
        return event

    async def analyze_once(self) -> dict | None:
        """Один кадр -> событие или None. Для --once и внутри цикла."""
        with MSS() as mss:
            img, small = grab_frame(mss, self.downscale_width)
        self._prev_small[1] = small
        self._last_analyze = time.time()
        raw = await asyncio.to_thread(self._ask_ollama, img)
        if not raw:
            return None
        log.info("censor: %r", raw[:120])
        return self._record_observation(self.parse_alert(raw))

    # --- «кто во встрече / кто сейчас говорит» (vision, best-effort) ---
    def meeting_context(self) -> dict | None:
        """Снимок экрана -> {participants: [имена], active_speaker: имя|None}.

        Читает видимых участников звонка и подсвеченного активного спикера
        (зелёная рамка/крупный тайл с именем в Zoom/Teams/Meet/Telemost).
        Лучший-эффорт: зрительная модель может ошибаться на мелком тексте —
        пустой результат честнее выдумки.
        """
        import json
        with MSS() as mss:
            img, _ = grab_frame(mss, self.downscale_width)
        raw = self._ask_ollama_with_prompt(img, MEETING_ROSTER_PROMPT)
        if not raw:
            return None
        try:
            data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        except (ValueError, json.JSONDecodeError):
            return None
        participants = [str(x).strip() for x in data.get("participants", [])
                        if str(x).strip()][:30]
        speaker = str(data.get("active_speaker", "")).strip() or None
        if not participants and not speaker:
            return None
        return {"participants": participants, "active_speaker": speaker}

    def _ask_ollama_with_prompt(self, img: Image.Image, prompt: str) -> str:
        import base64
        import io
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        b64 = base64.b64encode(buf.getvalue()).decode()
        for max_tokens in (2048, 4096):
            try:
                r = requests.post(
                    self.ollama_url + "/chat/completions",
                    json={
                        "model": self.model,
                        "think": False,
                        "messages": [{"role": "user", "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url",
                             "image_url": {"url": "data:image/jpeg;base64," + b64}},
                        ]}],
                        "max_tokens": max_tokens,
                        "temperature": 0,
                        "keep_alive": "10m",
                    },
                    timeout=120,
                )
                r.raise_for_status()
            except requests.exceptions.RequestException:
                log.info("qwen: ошибка запроса к Ollama (%s)", self.ollama_url)
                return ""
            choice = r.json()["choices"][0]
            content = choice["message"].get("content", "").strip()
            if content:
                return content
        return ""

    async def run(self) -> None:
        if not self.enabled:
            log.info("screen_watcher выключен в конфиге")
            return
        log.info("screen_watcher стартовал, poll=%ss", self.poll_sec)
        while True:
            await asyncio.sleep(self.poll_sec)
            if self.paused.is_set():
                continue
            try:
                cooldown_ok = time.time() - self._last_analyze >= ANALYZE_COOLDOWN_SEC
                force = time.time() - self._last_analyze >= FORCE_ANALYZE_SEC
                if not cooldown_ok:
                    continue
                with MSS() as mss:
                    indexes = (list(range(1, len(mss.monitors))) if self.capture_all_monitors else [1])
                    frames = {index: grab_frame(mss, self.downscale_width, index) for index in indexes}
                for index, (img, small) in frames.items():
                    if not (significant_change(self._prev_small.get(index), small) or force):
                        continue
                    raw = await asyncio.to_thread(self._ask_ollama, img)
                    if not raw:
                        continue
                    # эталон обновляем только после успешного разбора — иначе
                    # неудачный кадр помечается «разобранным» и статичный экран
                    # ждёт до FORCE_ANALYZE_SEC после восстановления Ollama
                    self._prev_small[index] = small
                    self._last_analyze = time.time()
                    log.info("censor[%d]: %r", index, raw[:120])
                    event = self.parse_alert(raw)
                    if event:
                        event = self._claude_gate(event)
                    if event:
                        event["monitor"] = index
                        self._record_observation(event)
                        if self.queue is not None:
                            await self.queue.put(event)
            except Exception:
                log.exception("screen_watcher итерация упала")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Экранный цензор Рафаила")
    parser.add_argument("--once", action="store_true", help="один кадр, один ответ, выход")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    cfg = load_config()
    watcher = ScreenWatcher(cfg)

    async def once():
        t0 = time.time()
        event = await watcher.analyze_once()
        print(f"{time.time()-t0:.1f}s | событие: {event if event else 'IGNORE (ничего важного)'}")

    if args.once:
        asyncio.run(once())
    else:
        print("Демо-режим: 3 итерации с анализом. Полный цикл — через main.py.")
        async def demo():
            for i in range(3):
                await once()
        asyncio.run(demo())
