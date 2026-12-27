from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes as wt
import logging
import time

from privacy import ActivityPolicy


log = logging.getLogger("rafail.activity")


def active_window() -> tuple[str, str]:
    """Только metadata активного окна: имя процесса и заголовок, без ввода/содержимого."""
    u32 = ctypes.windll.user32
    hwnd = u32.GetForegroundWindow()
    if not hwnd:
        return "", ""
    title = ctypes.create_unicode_buffer(1024)
    u32.GetWindowTextW(hwnd, title, len(title))
    pid = wt.DWORD(0)
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    process = ""
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wt.HANDLE
    handle = kernel32.OpenProcess(0x0410, False, pid.value)  # QUERY_INFO | VM_READ
    if handle:
        buf = ctypes.create_unicode_buffer(260)
        ctypes.windll.psapi.GetModuleBaseNameW(handle, None, buf, len(buf))
        kernel32.CloseHandle(handle)
        process = buf.value
    return process, title.value


def visible_windows() -> list[dict]:
    """Все видимые top-level окна, включая свёрнутые; только metadata."""
    u32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wt.HANDLE
    result = []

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
        handle = kernel32.OpenProcess(0x0410, False, pid.value)
        app = ""
        if handle:
            buf = ctypes.create_unicode_buffer(260)
            ctypes.windll.psapi.GetModuleBaseNameW(handle, None, buf, len(buf))
            kernel32.CloseHandle(handle)
            app = buf.value
        if app:
            result.append({"app": app, "title": title.value,
                           "minimized": bool(u32.IsIconic(hwnd))})
        return True

    u32.EnumWindows(enum, None)
    return result


class ActivityWatcher:
    def __init__(self, cfg: dict, queue: asyncio.Queue | None, store):
        ac = cfg.get("sensors", {}).get("activity_watcher", {})
        self.enabled = ac.get("enabled", True)
        self.poll_sec = float(ac.get("poll_sec", 2.0))
        self.inventory_sec = float(ac.get("inventory_sec", 30.0))
        self.inventory_enabled = ac.get("observe_background_windows", True)
        self.queue = queue
        self.store = store
        self.policy = ActivityPolicy(cfg)
        self.paused = asyncio.Event()
        self._last_key: tuple[str, str] | None = None
        self._last_inventory = 0.0
        self._inventory_key = None

    def _record_inventory(self, now: float) -> None:
        if not self.inventory_enabled or now - self._last_inventory < self.inventory_sec:
            return
        self._last_inventory = now
        items = []
        for item in visible_windows():
            title = self.policy.sanitize(item["app"], item["title"])
            if title is not None:
                items.append({"app": item["app"], "title": title,
                              "minimized": item["minimized"]})
        key = tuple(sorted((x["app"], x["title"], x["minimized"]) for x in items))
        if not items or key == self._inventory_key:
            return
        self._inventory_key = key
        if self.store:
            title = " | ".join(
                f"{x['app']}{' (свёрнуто)' if x['minimized'] else ''}: {x['title']}"
                for x in items[:5])
            self.store.log_activity("windows", "window_inventory", f"{len(items)} windows",
                                    title, {"windows": items})
        log.info("инвентарь окон: %d (свёрнуто %d)", len(items),
                 sum(x["minimized"] for x in items))

    async def run(self) -> None:
        if not self.enabled:
            log.info("activity_watcher выключен в конфиге")
            return
        log.info("activity_watcher стартовал, poll=%ss", self.poll_sec)
        while True:
            await asyncio.sleep(self.poll_sec)
            if self.paused.is_set():
                continue
            try:
                app, raw_title = active_window()
                if app:
                    title = self.policy.sanitize(app, raw_title)
                    if title is None:
                        self._last_key = None
                    else:
                        key = (app.lower(), title)
                        if key != self._last_key:
                            self._last_key = key
                            payload = {"app": app, "title": title}
                            if self.store:
                                self.store.log_activity("window", "active_window", app, title, payload)
                            if self.queue is not None:
                                await self.queue.put({
                                    "source": "activity", "kind": "activity_change", "category": "activity",
                                    "text": f"{app}: {title}" if title else app,
                                    "app": app, "title": title, "confidence": 0.95,
                                })
                            log.info("активность: %s | %s", app, title[:100])
                self._record_inventory(time.time())
            except Exception:
                log.exception("activity_watcher итерация упала")
