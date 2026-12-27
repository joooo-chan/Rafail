"""Детектор звонков — любые конференц-клиенты, а не только Telemost.

Подход (в духе meetjamie.ai): Рафаил не подключается ботом к звонку — она
слушает системный звук (WASAPI loopback) и микрофон на устройстве мастера.

Ключевое отличие от старого детекта: раньше запись стартовала по одному
заголовку окна Chrome («telemost» в тайтле), т.е. простым заходом на главную
telemost.yandex.ru. Теперь `detect_meeting` выдаёт только КАНДИДАТА (какое
приложение похоже на звонок), а фактический старт/стоп встречи решает
audio_watcher по реальной речи на loopback и уходу окна (см. ниже).

- Браузерные клиенты (Telemost / Meet / Zoom web / Teams web / Webex web /
  Jitsi / VK) детектятся по заголовку видимой вкладки.
- Нативные клиенты (Zoom / Teams / Webex / Skype / Discord / Telegram /
  Slack / TrueConf) — по процессу + признаку звонка в заголовке окна.
- Для веб-Телемоста признак живого звонка — путь `/j/<id>` в URL
  (https://telemost.yandex.ru/j/6100156477). В заголовке окна Chrome этого пути
  нет, поэтому надёжный сигнал «идёт звонок» — речь на loopback, которую и
  использует audio_watcher для включения записи.

Никакого чтения содержимого или пикселей — только метаданные окон, как у
остальных сенсоров.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging

log = logging.getLogger("rafail.meetings")

# Процессы-браузеры: встреча в них определяется ТОЛЬКО по заголовку вкладки.
BROWSER_PROCESSES = (
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe",
    "opera.exe", "yandex.exe", "vivaldi.exe", "chromium.exe",
)

# Каталог клиентов. Ключ — короткое имя (идёт в имя файла транскрипции/итога).
#   processes — имена процессов нативного клиента (пусто = браузерная вкладка).
#   titles    — подстроки заголовков (нижний регистр), признак звонка.
DEFAULT_APPS: dict[str, dict] = {
    # браузерные вкладки
    "telemost":  {"processes": (), "titles": ("telemost", "телемост")},
    "meet":      {"processes": (), "titles": ("meet.google.com", "google meet", "— meet", "- meet")},
    "zoom_web":  {"processes": (), "titles": ("zoom.us", "zoom meeting")},
    "teams_web": {"processes": (), "titles": ("teams.microsoft.com", "teams.live.com", "microsoft teams")},
    "webex_web": {"processes": (), "titles": ("webex.com", "cisco webex")},
    "jitsi":     {"processes": (), "titles": ("meet.jit.si", "jitsi meet")},
    "vkcall":    {"processes": (), "titles": ("calls.vk", "vk звонок", "vk calls", "звонок vk")},
    # нативные клиенты: процесс + признак звонка в заголовке окна
    "zoom":     {"processes": ("zoom.exe",), "titles": ("zoom meeting", "zoom - ", "zoom — ", "zoom conference")},
    "teams":    {"processes": ("teams.exe", "ms-teams.exe"), "titles": ("| microsoft teams", "teams meeting", "teams.microsoft")},
    "webex":    {"processes": ("webex.exe", "webexmeet.exe"), "titles": ("webex", "cisco webex")},
    "skype":    {"processes": ("skype.exe",), "titles": ("skype - ", "skype — ", "skype call")},
    "discord":  {"processes": ("discord.exe",), "titles": ("voice connected", "голосовой канал", "discord —", "discord - ")},
    "telegram": {"processes": ("telegram.exe",), "titles": ("telegram — ", "telegram - ", "voice chat", "в звонке")},
    "slack":    {"processes": ("slack.exe",), "titles": ("huddle", "slack —", "slack call")},
    "trueconf": {"processes": ("trueconf.exe",), "titles": ("trueconf",)},
}


def load_apps(cfg: dict | None) -> dict:
    """Каталог клиентов: из config (sensors.meetings.apps) или DEFAULT_APPS."""
    mc = ((cfg or {}).get("sensors", {}) or {}).get("meetings", {}) or {}
    apps = mc.get("apps")
    if isinstance(apps, dict) and apps:
        return apps
    return DEFAULT_APPS


def match_meeting(apps: dict, windows: list[tuple[str, str]]) -> str | None:
    """Чистая функция: по списку (процесс, заголовок) вернуть имя клиента или None.

    Первое совпадение в порядке каталога. Браузерные вкладки матчатся только
    для приложений с пустым processes; нативные — по процессу + подстроке
    заголовка (признак звонка).
    """
    for proc, title in windows:
        p = (proc or "").lower()
        t = (title or "").lower()
        if not t:
            continue
        is_browser = p in BROWSER_PROCESSES
        for app, spec in apps.items():
            procs = tuple(x.lower() for x in (spec.get("processes") or ()))
            titles = tuple(x.lower() for x in (spec.get("titles") or ()))
            if procs:
                # нативный клиент: окно не браузер + процесс совпал
                if is_browser:
                    continue
                if not any(p == x or p.endswith(x) for x in procs):
                    continue
            else:
                # браузерная вкладка: матчим только браузерные окна
                if not is_browser:
                    continue
            if any(h in t for h in titles):
                return app
    return None


def visible_windows() -> list[tuple[str, str]]:
    """Все видимые top-level окна: (процесс, заголовок). Только метаданные."""
    u32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wt.HANDLE
    out: list[tuple[str, str]] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def enum(hwnd, _):
        if not u32.IsWindowVisible(hwnd):
            return True
        title = ctypes.create_unicode_buffer(1024)
        u32.GetWindowTextW(hwnd, title, len(title))
        if not title.value:
            return True
        pid = wt.DWORD(0)
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        handle = kernel32.OpenProcess(0x0410, False, pid.value)  # QUERY_INFO | READ
        proc = ""
        if handle:
            buf = ctypes.create_unicode_buffer(260)
            ctypes.windll.psapi.GetModuleBaseNameW(handle, None, buf, len(buf))
            kernel32.CloseHandle(handle)
            proc = buf.value
        out.append((proc, title.value))
        return True

    u32.EnumWindows(enum, None)
    return out


def detect_meeting(apps: dict | None = None,
                   windows: list[tuple[str, str]] | None = None) -> str | None:
    """Кандидат звонка: имя клиента или None. Старт/стоп решает audio_watcher."""
    if windows is None:
        windows = visible_windows()
    return match_meeting(apps or DEFAULT_APPS, windows)
