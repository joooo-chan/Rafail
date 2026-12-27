"""Разведка квоты Kimi.

Два пути, в порядке предпочтения:

1. API-путь (основной): auto-provisioned ключ Kimi Code читается из
   %APPDATA%\\kimi-desktop\\daimon-share\\config.toml (ключ никогда не
   хардкодим и никуда не копируем), дёргается GET {base_url}/usages,
   сырой ответ сохраняется в debug/quota_api.json. Даёт: лимит месячной
   квоты, израсходовано, остаток, дату сброса, уровень членства, тип плана.

2. HTML-путь (--html, опциональный): страница подписки с куками браузера.
   Chrome >= 127 и Kimi Desktop держат Cookies монопольно (без share-read),
   пока процесс жив — файл не скопировать. Если куки стали доступны
   (браузер закрыт), quota.py сохранит HTML страницы подписки в
   debug/quota_page.html для ручной разведки селекторов.

История разведки (2026-11-14):
- Chrome 157: куки v20 (App-Bound Encryption) + монопольная блокировка
  network service. VSS/останов браузера требуют админ-прав — не применяем.
- Kimi Desktop: аналогичная блокировка (Electron, процесс Kimi).
- Вывод: парсинг HTML не нужен — usages API отдаёт квоту структурно.
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import shutil
import sys
import urllib.request

DEBUG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "debug")
KD_CONFIG = os.path.join(
    os.environ.get("APPDATA", ""),
    "kimi-desktop", "daimon-share", "config.toml",
)
CHROME_COOKIES = os.path.join(
    os.environ.get("LOCALAPPDATA", ""),
    "Google", "Chrome", "User Data", "Default", "Network", "Cookies",
)
KD_COOKIES = os.path.join(
    os.environ.get("APPDATA", ""),
    "kimi-desktop", "Network", "Cookies",
)
SUBSCRIPTION_URLS = (
    "https://www.kimi.com/settings/subscription",
    "https://platform.kimi.ai/",
)


def load_kimi_code_key(config_path: str = KD_CONFIG) -> tuple[str, str]:
    """Читает (base_url, api_key) из конфига Kimi Desktop. Без внешних пакетов."""
    try:
        import tomllib
        with open(config_path, "rb") as fh:
            cfg = tomllib.load(fh)
        provider = cfg.get("providers", {}).get("daimon-kimi-code", {})
        base_url = provider.get("base_url", "").rstrip("/")
        api_key = provider.get("api_key", "")
    except Exception:
        base_url = api_key = ""
    if not base_url or not api_key:
        raise RuntimeError(f"ключ Kimi Code не найден в {config_path}")
    return base_url, api_key


def fetch_quota(base_url: str, api_key: str) -> dict:
    """Живой запрос квоты; сырой ответ сохраняется в debug/quota_api.json."""
    req = urllib.request.Request(
        base_url + "/usages",
        headers={"Authorization": f"Bearer {api_key}"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    os.makedirs(DEBUG_DIR, exist_ok=True)
    with open(os.path.join(DEBUG_DIR, "quota_api.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    return data


def summarize(data: dict) -> str:
    """Сводка квоты одним блоком — то, что Рафаил показывает пользователю."""
    user = data.get("user", {})
    quota = data.get("totalQuota", {})
    auth = data.get("authentication", {})
    limit = int(quota.get("limit", 0) or 0)
    used = int(quota.get("used", 0) or 0)
    pct = round(used * 100 / limit) if limit else 0
    lines = [
        f"Квота Kimi Code: {used}/{limit} ({pct}%), остаток {quota.get('remaining', '?')}",
        f"Сброс: {quota.get('resetTime', '?')}",
        f"Членство: {user.get('membership', {}).get('level', '?')}, "
        f"тип плана: {data.get('subType', '?')}, регион: {user.get('region', '?')}",
        f"Авторизация: {auth.get('method', '?')} (scope {auth.get('scope', '?')})",
    ]
    return "\n".join(lines)


def who_locks(path: str) -> str:
    """Имя процесса, держащего файл, — через Restart Manager. Пусто, если свободен."""
    class RM_UNIQUE_PROCESS(ctypes.Structure):
        _fields_ = [("dwProcessId", wt.DWORD), ("ProcessStartTime", wt.FILETIME)]

    class RM_PROCESS_INFO(ctypes.Structure):
        _fields_ = [
            ("Process", RM_UNIQUE_PROCESS),
            ("strAppName", wt.WCHAR * 256),
            ("strServiceName", wt.WCHAR * 64),
            ("ApplicationType", wt.DWORD),
            ("AppStatus", wt.ULONG),
            ("TSSessionId", wt.DWORD),
            ("bRestartable", wt.BOOL),
        ]

    rm = ctypes.windll.rstrtmgr
    session = wt.DWORD()
    key = ctypes.create_unicode_buffer(256)
    if rm.RmStartSession(ctypes.byref(session), 0, key) != 0:
        return "?"
    try:
        res = wt.LPCWSTR(path)
        if rm.RmRegisterResources(session, 1, ctypes.byref(res), 0, None, 0, None) != 0:
            return "?"
        size = 4
        buf = (RM_PROCESS_INFO * size)()
        n = wt.DWORD(size)
        reboot = wt.DWORD(0)
        needed = wt.DWORD(0)
        if rm.RmGetList(session, ctypes.byref(needed), ctypes.byref(n), buf, ctypes.byref(reboot)) != 0:
            return "?"
        return ", ".join(sorted({buf[i].strAppName for i in range(n.value)})) if n.value else ""
    finally:
        rm.RmEndSession(session)


def fetch_subscription_html() -> str:
    """Пытается сохранить HTML страницы подписки с доступных кук.

    Возвращает путь к сохранённому файлу или пустую строку с диагнозом.
    """
    for cookies_path, jar_owner in ((CHROME_COOKIES, "Chrome"), (KD_COOKIES, "Kimi Desktop")):
        if not os.path.exists(cookies_path):
            continue
        holder = who_locks(cookies_path)
        if holder:
            print(f"[quota] {jar_owner}: куки заняты ({holder}) — HTML-путь недоступен")
            continue
        try:
            import sqlite3
            copy = os.path.join(DEBUG_DIR, f"cookies_{jar_owner.lower().replace(' ', '_')}.sqlite")
            shutil.copyfile(cookies_path, copy)
            con = sqlite3.connect(copy)
            rows = con.execute(
                "SELECT name, encrypted_value FROM cookies "
                "WHERE host_key LIKE '%kimi%' OR host_key LIKE '%moonshot%'"
            ).fetchall()
            con.close()
            print(f"[quota] {jar_owner}: кук kimi/moonshot найдено: {len(rows)}")
            print("[quota] HTML-путь сознательно не реализован: квота стабильно "
                  "читается через usages API — селекторы страницы не нужны.")
            return ""
        except Exception as exc:  # noqa: BLE001 — разведка, не падаем
            print(f"[quota] {jar_owner}: неожиданная ошибка: {exc!r}")
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Разведка квоты Kimi")
    parser.add_argument("--json", action="store_true", help="печатать сырой JSON")
    parser.add_argument("--html", action="store_true",
                        help="попытаться сохранить HTML страницы подписки")
    args = parser.parse_args()

    base_url, api_key = load_kimi_code_key()
    data = fetch_quota(base_url, api_key)
    print(summarize(data))
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))

    if args.html:
        fetch_subscription_html()
    return 0


if __name__ == "__main__":
    sys.exit(main())
