"""Самоперезапуск Рафаила по команде «перезапустись».

Зачем так: раньше «перезапуск через start_rafail.bat — на стороне Рафаила»
означал ручное действие. Теперь Рафаил делает это сама:

1. Поднимается detached-помощник restart_helper.ps1. Он НЕ убивает процесс:
   taskkill /T по дереву main.py убил бы и самого помощника (он — дочерний
   процесс; см. AGENTS.md: venv-редиректор, убивать только всем деревом).
   Вместо этого помощник ждёт, пока main.py завершится сам, и вызывает
   start_rafail.bat (идемпотентен: main.py + оверлей, дублей не будет).
2. Мозг через хук on_restart просит main.py завершиться: shutdown_ev с
   задержкой, чтобы ответ «перезапускаюсь» успел уйти в озвучку/чат.
   Завершение штатное — мьютекс единственного экземпляра освобождается ОС.

Если main.py не ушёл за 120 сек, помощник всё равно вызывает bat — тот
отвечает «already running» и ничего не ломает (факт пишется в logs/restart.log).
"""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path

log = logging.getLogger("rafail.self_restart")

PROJECT_ROOT = Path(__file__).resolve().parent
HELPER_PS1 = PROJECT_ROOT / "restart_helper.ps1"

_requested = False  # защита от двойного запуска: второй помощник не нужен


def spawn_helper() -> bool:
    """Detached PowerShell-помощник: ждёт ухода main.py и поднимает start_rafail.bat."""
    if not HELPER_PS1.exists():
        log.error("self_restart: нет файла помощника %s", HELPER_PS1)
        return False
    # DETACHED_PROCESS здесь НЕЛЬЗЯ: powershell.exe — консольное приложение и
    # с этим флагом умирает мгновенно, не исполнив скрипт (матрица вариантов
    # 2026-11-14: живут CREATE_NO_WINDOW и наследование консоли, умирает всё
    # с DETACHED_PROCESS). CREATE_NO_WINDOW + NEW_PROCESS_GROUP достаточно:
    # окна нет, помощник переживает graceful-выход родителя (job-объектов нет).
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        # stdin=DEVNULL обязателен: у detached-процесса нет консоли, и с
        # унаследованным/невалидным stdin powershell.exe завершается мгновенно,
        # не исполнив скрипт (проверено на живом инциденте 2026-11-14).
        subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-WindowStyle", "Hidden", "-File", str(HELPER_PS1)],
            cwd=str(PROJECT_ROOT), creationflags=flags, close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        log.exception("self_restart: не удалось поднять помощника")
        return False
    log.info("self_restart: помощник запущен (%s)", HELPER_PS1.name)
    return True


def request_restart(on_exit=None) -> str:
    """Точка входа команды «перезапустись».

    on_exit — callable мозга (main.py): отложенный graceful shutdown.
    Возвращает честный ответ пользователю (что реально произошло)."""
    global _requested
    if _requested:
        return "Перезапуск уже идёт — поднимусь через полминуты."
    if not spawn_helper():
        return ("Не смогла запустить помощника перезапуска — "
                "перезапусти меня вручную через start_rafail.bat.")
    _requested = True
    if on_exit is None:
        log.warning("self_restart: on_exit не подключён — процесс не завершится сам")
        return ("Помощник перезапуска запущен, но хук завершения не подключён — "
                "старый процесс не уйдёт сам. Перезапусти через start_rafail.bat.")
    try:
        on_exit()
    except Exception:
        log.exception("self_restart: on_exit упал — процесс не завершится сам")
        return ("Помощник перезапуска запущен, но завершение процесса дало ошибку — "
                "перезапусти через start_rafail.bat.")
    return ("Перезапускаюсь: завершаю текущий процесс и поднимаюсь заново. "
            "Вернусь через полминуты.")
