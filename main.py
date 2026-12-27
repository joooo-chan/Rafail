"""Рафаил — точка входа. asyncio-пайплайн + Qt (overlay/трей) в потоке.

Схема:
  sensors (screen, audio, activity) --events--> brain --> overlay + voice
  audio on_text ----------> learning (речь подтвердила совет?)
  overlay Ctrl+Alt+Y/H ---> learning (accepted/dismissed)
  трей/горячие клавиши ---> мьют, старт/стоп сенсоров, выход
  pynvml -----------------> авто-пауза сенсоров при GPU > threshold
"""
from __future__ import annotations

import asyncio
import faulthandler
import logging
import logging.handlers
import os
import sys
import threading
import time
from pathlib import Path

faulthandler.enable()


def _thread_excepthook(args):
    logging.getLogger("rafail.thread").error(
        "непойманное исключение в потоке %s", args.threadname,
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback))


threading.excepthook = _thread_excepthook

import cuda_bootstrap  # noqa: F401  (первым — см. cuda_bootstrap.py)
import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent

log = logging.getLogger("rafail.main")


_MUTEX_HANDLE = None
_LOCK_FILE = None


def ensure_single_instance() -> bool:
    """Мьютекс + файловая блокировка: второй Python не запускает второй набор сенсоров."""
    global _MUTEX_HANDLE, _LOCK_FILE
    import ctypes
    import ctypes.wintypes as wt
    import msvcrt
    u32 = ctypes.WinDLL("kernel32", use_last_error=True)
    u32.CreateMutexW.argtypes = (wt.LPVOID, wt.BOOL, wt.LPCWSTR)
    u32.CreateMutexW.restype = wt.HANDLE
    u32.CloseHandle.argtypes = (wt.HANDLE,)
    _MUTEX_HANDLE = u32.CreateMutexW(None, True, "Global\\RafailSingleInstance")
    if not _MUTEX_HANDLE or ctypes.get_last_error() == 183:
        if _MUTEX_HANDLE:
            u32.CloseHandle(_MUTEX_HANDLE)
        return False
    lock_path = PROJECT_ROOT / "memory" / "instance.lock"
    lock_path.parent.mkdir(exist_ok=True)
    _LOCK_FILE = open(lock_path, "a+b")
    if not lock_path.stat().st_size:
        _LOCK_FILE.write(b"0")
        _LOCK_FILE.flush()
    _LOCK_FILE.seek(0)
    try:
        msvcrt.locking(_LOCK_FILE.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        u32.CloseHandle(_MUTEX_HANDLE)
        _LOCK_FILE.close()
        return False
    return True


def setup_logging(cfg: dict):
    lc = cfg["logging"]
    d = PROJECT_ROOT / lc["dir"]
    d.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(getattr(logging, lc.get("level", "INFO")))
    fmt = logging.Formatter("%(asctime)s %(name)s %(message)s")

    # avoid duplicate handlers if setup_logging called more than once
    for h in list(root.handlers):
        root.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass

    fh = logging.handlers.RotatingFileHandler(
        d / "rafail.log", maxBytes=lc.get("rotate_mb", 10) * 2**20,
        backupCount=lc.get("keep", 5), encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if sys.stderr is not None:  # pythonw — только файл
        stream = sys.stderr
        try:
            # keep console logs readable for Cyrillic on Windows terminals
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
            elif hasattr(stream, "buffer"):
                import io
                stream = io.TextIOWrapper(stream.buffer, encoding="utf-8",
                                          errors="replace", line_buffering=True)
        except Exception:
            pass
        sh = logging.StreamHandler(stream)
        sh.setFormatter(fmt)
        root.addHandler(sh)


_NVML_READY = False

# пауза перед graceful shutdown при самоперезапуске: ответ «перезапускаюсь»
# должен успеть уйти в озвучку/чат; помощник (restart_helper.ps1) в любом случае
# ждёт ухода процесса, поэтому торопиться некуда.
SELF_RESTART_DELAY_SEC = 10


def gpu_util_percent() -> float:
    """GPU-утилизация, %. NVML инициализируем ОДИН раз на процесс:
    nvmlShutdown() под загруженным torch убивает процесс (0x7F)."""
    global _NVML_READY
    import pynvml
    try:
        if not _NVML_READY:
            pynvml.nvmlInit()
            _NVML_READY = True
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        return float(pynvml.nvmlDeviceGetUtilizationRates(h).gpu)
    except Exception:
        return 0.0


async def main() -> None:
    load_dotenv(PROJECT_ROOT / ".env")
    with open(PROJECT_ROOT / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    from settings import apply_defaults, validate_config
    apply_defaults(cfg)
    validate_config(cfg)
    setup_logging(cfg)

    from memory.store import Store
    from memory.learning import Learning
    from brain import Brain
    from sensors.audio_watcher import AudioWatcher
    from sensors.screen_watcher import ScreenWatcher
    from sensors.activity_watcher import ActivityWatcher
    from output.stealth_overlay import StealthOverlay
    from output.voice import Voice, external_tts_text
    from artifact_maintenance import run as artifact_maintenance_run

    store = Store(PROJECT_ROOT / cfg["memory"]["sqlite_path"])
    learning = Learning(cfg, store)
    events: asyncio.Queue = asyncio.Queue()

    overlay = StealthOverlay(cfg)
    voice = Voice(cfg)
    brain = Brain(cfg, store, events, overlay=overlay, voice=voice, learning=learning)

    def _on_speech(text: str, dur: float):
        # не кормим обучение собственным эхом TTS (иначе советы себя принимают)
        if not voice.is_speaking():
            learning.handle_speech(text)

    audio = AudioWatcher(cfg, events, on_text=_on_speech)
    def _dialog_open() -> bool:
        result = brain.dialog_open()
        audio.set_dialog_open(result)
        return result

    audio.dialog_open_fn = _dialog_open
    audio.on_barge_in = voice.request_barge_in
    audio.tts_busy_fn = voice.is_speaking
    audio.weights_fn = store.get_weights
    brain.in_meeting_fn = lambda: bool(
        audio._pipeline is not None and audio._pipeline._in_meeting)
    brain.start_meeting_fn = audio.start_manual_meeting   # «начать запись встречи»
    brain.stop_meeting_fn = audio.stop_manual_meeting     # «закончить встречу»
    screen = ScreenWatcher(cfg, events, store=store)
    brain.on_screen_analyze = screen.analyze_once   # «что на экране» -> свежий снимок+OCR
    brain.on_meeting_context = screen.meeting_context  # «кто во встрече / кто говорит»
    activity = ActivityWatcher(cfg, events, store)
    watchers = [audio, screen, activity]

    loop = asyncio.get_running_loop()

    def _asyncio_exc_handler(l, ctx):
        log.error("asyncio: %s", ctx.get("message"),
                  exc_info=ctx.get("exception"))
    loop.set_exception_handler(_asyncio_exc_handler)

    def wire_callbacks():
        overlay.on_accepted = lambda: loop.call_soon_threadsafe(brain.mark_accepted)
        overlay.on_manual_hide = lambda: loop.call_soon_threadsafe(brain.mark_dismissed)
        overlay.on_feedback = lambda reason: loop.call_soon_threadsafe(brain.mark_feedback, reason)
        overlay.on_mute = lambda muted: loop.call_soon_threadsafe(_set_mute, muted)
        overlay.on_toggle_sensors = lambda on: loop.call_soon_threadsafe(apply_setting, "sensors", on)
        overlay.on_quit = lambda: loop.call_soon_threadsafe(_shutdown)
        overlay.on_settings = lambda k, v: loop.call_soon_threadsafe(apply_setting, k, v)
        overlay.on_chat_query = lambda t: loop.call_soon_threadsafe(
            _on_chat_query, t)
        brain.on_apply_setting = lambda k, v: loop.call_soon_threadsafe(
            apply_setting, k, v)

    ollama_state = {"managed_process": None, "started_by_rafail": False, "stopping": False}

    def _ollama_base_url() -> str | None:
        sc_cfg = cfg.get("sensors", {}).get("screen_watcher", {})
        if not sc_cfg.get("enabled", False):
            return None
        base = str(sc_cfg.get("ollama_url", "")).removesuffix("/v1").rstrip("/")
        return base or None

    def _ollama_reachable(base: str, timeout: float = 2.0) -> bool:
        import requests
        try:
            requests.get(base + "/api/tags", timeout=timeout)
            return True
        except Exception:
            return False

    def ensure_ollama_running() -> bool:
        """Запускает сервис/сервер Ollama, если он нужен Рафаилу и ещё не запущен."""
        import subprocess
        base = _ollama_base_url()
        if not base:
            return False
        if _ollama_reachable(base):
            log.info("Ollama уже запущена (%s)", base)
            return True

        creationflags = 0
        startupinfo = None
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            except Exception:
                startupinfo = None

        # Пытаемся запустить сервер Ollama (единый контур с Рафаилом)
        import shutil
        ollama_bin = shutil.which("ollama")
        candidates = []
        if ollama_bin:
            candidates.append(([ollama_bin, "serve"], f"Ollama serve ({ollama_bin})"))
        # Fallback на стандартные пути установки Windows
        if os.name == "nt":
            local_prog = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama"
            exe = local_prog / "ollama.exe"
            app = local_prog / "ollama app.exe"
            if exe.exists():
                candidates.append(([str(exe), "serve"], f"Ollama serve ({exe})"))
            if app.exists():
                candidates.append(([str(app)], f"Ollama app ({app})"))
        # Последняя попытка по имени из PATH
        candidates.append((["ollama", "serve"], "Ollama serve (PATH)"))

        seen = set()
        attempts = []
        for argv, label in candidates:
            key = tuple(str(x).lower() for x in argv)
            if key in seen:
                continue
            seen.add(key)
            attempts.append((argv, label))

        if not attempts:
            log.warning("Ollama: не найден исполняемый файл для запуска")
            return False

        for argv, label in attempts:
            try:
                use_shell = False
                proc = subprocess.Popen(
                    argv,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                    startupinfo=startupinfo,
                )
                ollama_state["managed_process"] = proc
                ollama_state["started_by_rafail"] = True
                log.info("Запуск %s для Рафаила (pid=%s)", label, proc.pid)
            except Exception:
                log.warning("Не удалось запустить %s автоматически", label, exc_info=True)
                continue

            deadline = time.time() + 45
            while time.time() < deadline:
                if ollama_state.get("stopping"):
                    log.info("Ollama: остановка запрошена — прерываем запуск")
                    return False
                if _ollama_reachable(base, timeout=1.5):
                    log.info("Ollama готова к работе (%s)", base)
                    return True
                time.sleep(0.5)
            log.warning("%s запущен, но API не стал доступен вовремя (%s)", label, base)
            # не оставляем зависший кандидат висеть и не плодим новые вслепую
            try:
                if proc.poll() is None:
                    proc.terminate()
            except Exception:
                pass

        ok = _ollama_reachable(base, timeout=2.0)
        if not ok:
            log.warning("Ollama так и не стала доступна после всех попыток запуска")
        return ok

    def stop_ollama_service():
        """Останавливает Ollama при завершении Рафаила (синхронно с жизненным циклом ассистента)."""
        import subprocess
        base = _ollama_base_url()
        if not base:
            return
        # Сигналим потоку загрузки/прогрева прекратить поллинг — иначе он может
        # «воскресить» Ollama уже после нашей остановки (гонка на выходе).
        ollama_state["stopping"] = True

        proc = ollama_state.get("managed_process")
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=8)
                    except Exception:
                        proc.kill()
                log.info("Управляемый процесс Ollama остановлен")
            except Exception:
                log.warning("Не удалось корректно остановить управляемый процесс Ollama", exc_info=True)

        # По имени убиваем ТОЛЬКО если Рафаил сама подняла Ollama. Чужую
        # (запущенную пользователем для своих задач) не трогаем — для неё
        # достаточно выгрузки модели (unload_local_model уже вызван).
        if not ollama_state.get("started_by_rafail"):
            log.info("Ollama запущена не Рафаилом — оставляем (модель уже выгружена)")
            return
        if os.name == "nt":
            for name in ("ollama.exe", "ollama app.exe"):
                try:
                    subprocess.run(
                        ["taskkill", "/IM", name, "/F", "/T"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                        check=False,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except Exception:
                    pass
            log.info("Ollama остановлена вместе с Рафаилом")
        else:
            try:
                subprocess.run(["pkill", "-f", "ollama"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=10, check=False)
            except Exception:
                pass

    def unload_local_model():
        """Выгрузка локальной модели Ollama (screen_watcher) — освобождает GPU/VRAM."""
        import requests
        sc_cfg = cfg.get("sensors", {}).get("screen_watcher", {})
        if not sc_cfg.get("enabled", False):
            return
        base = str(sc_cfg.get("ollama_url", "")).removesuffix("/v1")
        model = sc_cfg.get("ollama_model")
        if not base or not model:
            return
        try:
            requests.post(base + "/api/generate",
                          json={"model": model, "keep_alive": 0},
                          timeout=15)
            log.info("локальная модель Ollama %s выгружена", model)
        except Exception:
            log.warning("не удалось выгрузить локальную модель Ollama %s", model, exc_info=True)

    def load_local_model():
        """Прогрев/загрузка локальной модели Ollama при старте Рафаила."""
        import requests
        try:
            sc_cfg = cfg.get("sensors", {}).get("screen_watcher", {})
            if not sc_cfg.get("enabled", False):
                log.info("Ollama: screen_watcher выключен — пропуск запуска/прогрева")
                return
            base = str(sc_cfg.get("ollama_url", "")).removesuffix("/v1")
            model = sc_cfg.get("ollama_model")
            if not base or not model:
                log.warning("Ollama: не задан ollama_url/model — пропуск запуска/прогрева")
                return
            log.info("Ollama: проверка/запуск сервиса перед прогревом модели %s", model)
            # Сначала гарантируем, что сам сервис Ollama запущен
            if not ensure_ollama_running():
                log.warning("Пропуск прогрева модели: Ollama недоступна (%s)", base)
                return
            try:
                # Минимальный запрос, чтобы модель была загружена и готова (держим как в screen_watcher)
                r = requests.post(base + "/api/generate",
                                  json={"model": model, "prompt": "ping", "stream": False, "keep_alive": "10m"},
                                  timeout=120)
                r.raise_for_status()
                log.info("локальная модель Ollama %s загружена/прогрета", model)
            except Exception:
                log.warning("не удалось загрузить локальную модель Ollama %s при старте", model, exc_info=True)
        except Exception:
            log.exception("Ollama: сбой в задаче запуска/прогрева локальной модели")

    async def _speak_external(text: str, source: str = "Кими", short: str | None = None):
        """Голосом и в overlay — только short (краткая суть) или text.
        Полный text — в чат-панель (Ctrl+Alt+R) и лог, в overlay не показываем."""
        shown = short or text
        overlay.show_tip(f"{source}: {shown}")
        overlay.chat_reply(f"{source}: {text}")
        log.info("TTS: полный текст (%d симв.) скрыт из overlay; overlay: %s",
                 len(text), shown[:80])
        if voice.enabled and not muted.is_set():
            # на озвучку — только суть: без путей/кода/английских описаний
            # и не длиннее голосового лимита (output.voice.max_spoken_*)
            vc = cfg.get("output", {}).get("voice", {})
            spoken = external_tts_text(
                shown,
                int(vc.get("max_spoken_sentences", 4)),
                int(vc.get("max_spoken_chars", 400)))
            if voice.notify:
                log.info("TTS: chime…")
                await asyncio.to_thread(voice.play_chime)
            t0 = time.time()
            audio_tts = await asyncio.to_thread(voice.synthesize, spoken)
            log.info("TTS: синтез %.1fs (%d сэмплов)", time.time() - t0, len(audio_tts))
            await asyncio.to_thread(voice.play, audio_tts)
            log.info("TTS: play завершён")

    def apply_setting(key: str, value):
        log.info("настройка %s -> %s", key, value)
        from settings import SETTING_PATHS, apply_setting as persist_setting
        if key in SETTING_PATHS:
            try:
                persist_setting(cfg, PROJECT_ROOT / "config.yaml", key, value)
            except (ValueError, OSError) as exc:
                log.exception("настройка не сохранена")
                overlay.show_tip(f"Настройка не применена: {exc}")
                return
        if key == "sensors":
            _set_sensors(value)
            if not value:
                asyncio.ensure_future(asyncio.to_thread(unload_local_model))
        elif key == "proactive":
            brain.proactive = value
        elif key == "wake":
            audio.set_wake(value)
        elif key == "voice":
            voice.enabled = value
        elif key == "voice_speed":
            voice.speed = float(value)
        elif key == "voice_volume":
            voice.volume = float(value)
        elif key == "entities":
            audio.set_entities(value)
        elif key == "overlay":
            overlay.runtime_overlay_enabled = value
            if not value:
                overlay.hide_now()
        elif key == "unload_model":
            asyncio.ensure_future(asyncio.to_thread(unload_local_model))
        elif key == "open_transcripts":
            import os
            path = Path(cfg["memory"]["transcripts_dir"])
            path = path if path.is_absolute() else PROJECT_ROOT / path
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(path)
        elif key == "test_voice":
            if audio._pipeline is not None and audio._pipeline._in_meeting:
                overlay.show_tip("Проверка голоса во время созвона отключена.")
            else:
                asyncio.ensure_future(_speak_external(
                    "Проверка связи. Меня слышно в наушниках.", source="Рафаил"))

    muted = asyncio.Event()
    user_stopped = asyncio.Event()
    if not cfg.get("assistant_enabled", True):
        user_stopped.set()
    shutdown_ev = asyncio.Event()

    def _set_mute(m: bool):
        brain.output_muted = m
        if m:
            muted.set()
            overlay.set_status("Рафаил: мьют")
        else:
            muted.clear()
            overlay.set_status("Рафаил: работаю")
        log.info("мьют -> %s", m)

    def _set_sensors(on: bool):
        overlay.set_sensors_state(on)
        if on:
            user_stopped.clear()
            overlay.set_status("Рафаил: работаю")
        else:
            user_stopped.set()
            overlay.set_status("Рафаил: сенсоры остановлены")
        log.info("сенсоры -> %s", on)

    # --- мост Рафаил <-> Кими ---
    def _on_chat_query(t: str):
        """Текст обрабатывается локально; наружу уходит только явная команда «отправь в Kimi»."""
        overlay.set_chat_busy(True)
        events.put_nowait({"source": "chat", "kind": "text_query",
                           "category": "voice_query", "text": t, "ts": time.time()})

    relay = None
    rcfg = cfg.get("relay", {})
    if rcfg.get("enabled", False):
        from relay import Relay

        def _on_say(text: str, short: str | None = None):
            """Кими просит что-то передать. Вне созвона — голосом, в созвоне — текстом.
            Голосом читается short (краткая суть), если передан; overlay — полный text."""
            if muted.is_set():
                log.info("relay /say проигнорирован (мьют): %s", text[:60])
                return
            pipe = audio._pipeline
            in_meeting = pipe is not None and pipe._in_meeting
            if in_meeting:
                # созвон: только текстовое уведомление, ответ — текстом через чат
                loop.call_soon_threadsafe(
                    overlay.show_tip, f"Кими (текст): {text}")
                overlay.chat_reply(f"Кими: {text}")
                log.info("relay /say -> overlay (созвон): %s", text[:60])
                return
            loop.call_soon_threadsafe(asyncio.ensure_future,
                                      _speak_external(text, short=short))

        def _on_notify(text: str):
            """Кими передаёт служебный текст: мгновенно в мозг как событие.
            Пользователю не показываем и не озвучиваем; подтверждение Рафаил
            сам положит в очередь для Kimi Work."""
            log.info("relay /notify -> мозг (без показа): %s", text[:60])
            loop.call_soon_threadsafe(events.put_nowait,
                                      {"source": "kimi", "kind": "kimi_message",
                                       "category": "kimi_message", "text": text,
                                       "ts": time.time()})

        relay = Relay(rcfg.get("host", "127.0.0.1"), int(rcfg.get("port", 47352)),
                      _on_say, _on_notify, _on_chat_query,
                      state_path=PROJECT_ROOT / "memory" / "bridge_state.json")
        relay.start()
        brain.on_kimi_message = relay.add_reply
        brain.on_bridge = relay   # статус моста и лог входящих от Kimi Work
        brain.on_external_reply = relay.push_outgoing   # ответы мозга для UI-чата

        async def _bridge_poll_loop():
            """Фоновый опрос моста каждые BRIDGE_POLL_INTERVAL_SEC.
            Новые say/notify от Kimi Work попадают в очередь событий мозга."""
            interval = int(cfg.get("kimi_bridge", {}).get("poll_interval_sec", brain.BRIDGE_POLL_INTERVAL_SEC))
            while not shutdown_ev.is_set():
                await asyncio.sleep(interval)
                if shutdown_ev.is_set():
                    break
                try:
                    for ev in brain._bridge_poll():
                        loop.call_soon_threadsafe(events.put_nowait, ev)
                except Exception:
                    log.exception("bridge_poll_loop: ошибка опроса моста")

        brain._bridge_poll_task = asyncio.create_task(_bridge_poll_loop(), name="bridge-poll")

    def _on_brain_restart():
        """Мозг исполнил «перезапустись»: помощник (restart_helper.ps1) уже
        поднят self_restart'ом и ждёт ухода процесса; здесь — отложенный
        graceful shutdown, чтобы ответ успел прозвучать/уйти в чат."""
        log.info("самоперезапуск: завершение процесса через %d сек",
                 SELF_RESTART_DELAY_SEC)
        threading.Timer(
            SELF_RESTART_DELAY_SEC,
            lambda: loop.call_soon_threadsafe(shutdown_ev.set)).start()

    brain.on_restart = _on_brain_restart   # работает и при выключенном мосте

    def _on_meeting_end(path: Path):
        if not cfg["sensors"]["telemost"].get("auto_summary", True):
            return
        event = {"source": "telemost", "kind": "meeting_end",
                 "category": "meeting_summary", "path": str(path),
                 "text": path.name, "ts": time.time()}
        loop.call_soon_threadsafe(events.put_nowait, event)

    audio.on_meeting_end = _on_meeting_end

    def _shutdown():
        log.info("завершение по запросу")
        shutdown_ev.set()

    gpu_high = 0   # гистерезис: пауза только при 95%+ GPU 15 с подряд

    async def sync_watchers():
        """Сенсоры: audio паузится только по команде юзера; screen — ещё и по GPU
        (с гистерезисом). Голосовые/чат-запросы обрабатываются ВСЕГДА — бесшовно,
        как «окей, гугл»: пауза не должна рвать диалог."""
        nonlocal gpu_high
        while not shutdown_ev.is_set():
            util = gpu_util_percent()
            thr = cfg["tray"].get("gpu_pause_threshold", 95)
            gpu_high = gpu_high + 1 if util >= thr else 0
            gpu_paused = gpu_high >= 3
            user_paused = user_stopped.is_set()
            if user_paused:
                audio.paused.set()
                screen.paused.set()
                activity.paused.set()
            else:
                audio.paused.clear()          # слух не глушим никогда (кроме явного стоп)
                activity.paused.clear()
                if gpu_paused:
                    screen.paused.set()       # тяжёлый qwen отдыхает, whisper жив
                else:
                    screen.paused.clear()
            if user_paused:
                status = "Рафаил: сенсоры остановлены"
            elif gpu_paused:
                status = "Рафаил: цензор на паузе (GPU занят)"
            elif muted.is_set():
                status = "Рафаил: мьют"
            else:
                status = "Рафаил: работаю"
            overlay.set_status(status + " · " + brain.usage_status())
            stats = store.feedback_stats()
            usefulness = (f"{stats['usefulness'] * 100:.0f}%" if stats["usefulness"] is not None
                          else "пока нет оценок")
            overlay.set_metrics(
                f"Полезность советов: {usefulness} · принято {stats['accepted']}, "
                f"ошибочных {stats['wrong']}, скрыто {stats['dismissed']}\n"
                f"{brain.usage_status()} · задач активно: {len(store.tasks(100))}")
            await asyncio.sleep(5)

    async def memory_maintenance_loop():
        mc = cfg.get("memory", {}).get("maintenance", {})
        delay = mc.get("first_run_delay_sec", 300)
        interval = max(600, mc.get("interval_sec", 21600))
        while not shutdown_ev.is_set():
            await asyncio.sleep(delay)
            delay = interval
            try:
                stats = await brain.run_maintenance()
                log.info("плановое обслуживание памяти: %s", stats)
            except Exception:
                log.exception("плановое обслуживание памяти упало")
            # цикл свежести артефактов: дедуп автодосье + живой снимок квоты.
            # неблокирующий — сбой не трогает память и диалог.
            try:
                am = await asyncio.to_thread(artifact_maintenance_run, True)
                log.info("цикл свежести артефактов: %s", am)
            except Exception:
                log.exception("цикл свежести артефактов упал")

    async def meeting_roster_loop():
        """Во время созвона сэмплит vision-ростер (qwen3-vl): имена участников
        и активного спикера — для склейки «Участник N -> имя» в артефакте."""
        roster = ((cfg.get("sensors", {}) or {}).get("meetings", {}) or {}).get("roster", {}) or {}
        if not roster.get("enabled", True):
            return
        interval = max(15, int(roster.get("interval_sec", 30)))
        while not shutdown_ev.is_set():
            await asyncio.sleep(interval)
            if shutdown_ev.is_set():
                break
            if not audio.in_meeting():
                continue
            try:
                ctx = await asyncio.to_thread(screen.meeting_context)
            except Exception:
                log.exception("roster: снимок экрана упал")
                continue
            if not ctx:
                continue
            if ctx.get("participants"):
                audio.record_participants(ctx["participants"])
            if ctx.get("active_speaker"):
                audio.record_speaker_name(ctx["active_speaker"])

    async def ollama_watchdog():
        """Держит Ollama живой всё время жизни Рафаила.

        Экранный цензор зависит от Ollama: если сервис упал во время работы
        (краш, ручное убийство, сбой) — перезапускаем его, иначе сенсор экрана
        деградирует. Первая проверка — с задержкой, чтобы не мешать стартовому прогреву.
        """
        base = _ollama_base_url()
        if base is None:
            return  # screen_watcher выключен — Ollama не нужна
        await asyncio.sleep(60)
        while not shutdown_ev.is_set() and not ollama_state.get("stopping"):
            await asyncio.sleep(30)
            if shutdown_ev.is_set() or ollama_state.get("stopping"):
                break
            try:
                if not _ollama_reachable(base, timeout=2.0):
                    log.warning("Ollama недоступна — перезапускаю сервис")
                    await asyncio.to_thread(ensure_ollama_running)
            except Exception:
                log.exception("ollama_watchdog: сбой проверки/перезапуска")

    async def brain_loop():
        log.info("brain_loop стартовал")
        while not shutdown_ev.is_set():
            try:
                ev = await asyncio.wait_for(events.get(), timeout=1)
            except (asyncio.TimeoutError, TimeoutError):
                # мозг простаивает — окно для предиктивных напоминаний (ритуалов)
                ritual_ev = brain.ritual_event()
                if ritual_ev is not None:
                    await brain.handle_event(ritual_ev)
                continue
            is_query = ev.get("kind") in ("voice_query", "text_query")
            is_meeting_end = ev.get("kind") == "meeting_end"
            is_kimi = ev.get("kind") == "kimi_message"
            if user_stopped.is_set() and not (is_query or is_kimi):
                continue
            if muted.is_set() and not (is_query or is_meeting_end or is_kimi):
                continue
            try:
                await brain.handle_event(ev)
            except Exception as exc:
                log.exception("brain: ошибка обработки события")
                if is_query:
                    overlay.chat_reply(f"Не смогла ответить: {type(exc).__name__}. Подробности в logs/rafail.log.")
                    if ev.get("kind") != "text_query":
                        overlay.show_tip("Запрос не выполнен. Ответ с ошибкой сохранён в стелс-чате.")
                elif ev.get("kind") == "meeting_end":
                    overlay.show_tip("Не удалось разобрать созвон. Расшифровка сохранена; попробуй команду «итог последнего созвона».")
            finally:
                if ev.get("kind") == "text_query":
                    overlay.set_chat_busy(False)

    # мьют/стоп режут обработку полностью (событие не логируется — тишина)
    wire_callbacks()
    try:
        overlay.start()
    except Exception:
        # отказ UI не должен ронять весь контур и пропускать cleanup в finally
        log.exception("overlay не стартовал — продолжаю без UI")
    await asyncio.sleep(1)

    tasks = [
        asyncio.create_task(audio.run(), name="audio"),
        asyncio.create_task(screen.run(), name="screen"),
        asyncio.create_task(activity.run(), name="activity"),
        asyncio.create_task(brain_loop(), name="brain"),
        asyncio.create_task(sync_watchers(), name="gpu-pause"),
        asyncio.create_task(memory_maintenance_loop(), name="memory-maintenance"),
        asyncio.create_task(meeting_roster_loop(), name="meeting-roster"),
        asyncio.create_task(ollama_watchdog(), name="ollama-watchdog"),
    ]
    # Локальные модели как часть Рафаила: прогрев Ollama-модели (screen_watcher) на старте
    local_model_task = asyncio.create_task(asyncio.to_thread(load_local_model), name="local-model-load")
    local_model_task.add_done_callback(
        lambda t: log.exception("local-model-load task failed", exc_info=t.exception())
        if (not t.cancelled() and t.exception()) else None)
    tasks.append(local_model_task)
    if voice.enabled:
        tasks.append(asyncio.create_task(asyncio.to_thread(voice.warmup), name="tts-warmup"))
    if relay is not None and getattr(brain, "_bridge_poll_task", None) is not None:
        tasks.append(brain._bridge_poll_task)
    log.info("Рафаил запущен")

    try:
        await shutdown_ev.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        log.info("прерывание с клавиатуры")
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        audio._pipeline and audio._pipeline.stop()
        overlay.stop()
        if relay is not None:
            relay.stop()
        # Сигнал потоку загрузки: прекратить поллинг, чтобы не воскресить Ollama
        ollama_state["stopping"] = True
        # Выгружаем локальные модели и останавливаем Ollama при завершении Рафаила
        try:
            await asyncio.to_thread(unload_local_model)
        except Exception:
            log.exception("ошибка при выгрузке локальной модели на завершении")
        try:
            await asyncio.to_thread(stop_ollama_service)
        except Exception:
            log.exception("ошибка при остановке сервиса Ollama на завершении")
        store.close()
        await asyncio.sleep(0.5)


if __name__ == "__main__":
    if not ensure_single_instance():
        print("Рафаил уже запущен (мьютекс занят). Один экземпляр!")
        sys.exit(1)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except BaseException:
        # pythonw: traceback в файл, иначе диагностика невозможна
        import traceback
        (PROJECT_ROOT / "logs").mkdir(exist_ok=True)
        with open(PROJECT_ROOT / "logs" / "crash.log", "a", encoding="utf-8") as f:
            f.write(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
            traceback.print_exc(file=f)
        raise
