"""Сбор публичного профиля пользователя для досье (ВК/Инста/Google).

VK/Instagram отдают og-мету публичных страниц без логина (частично);
закрытые страницы дают что дадут — собираем крупицы. Поиск — DuckDuckGo.
Всё локально, только публичные данные.
"""
from __future__ import annotations

import logging
import re

import requests

log = logging.getLogger("rafail.scout")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

URL_RE = re.compile(r"(?:https?://)?(?:www\.)?((?:vk\.com|vk\.ru|instagram\.com|"
                    r"ok\.ru|facebook\.com|linkedin\.com|github\.com|t\.me)"
                    r"/[\w.\-]+)", re.I)


def fetch_og(url: str) -> str:
    """og:title + og:description страницы; '' если недоступно."""
    if not url.startswith("http"):
        url = "https://" + url
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=12)
        html = r.text[:300_000]
        parts = []
        for prop in ("og:title", "og:description"):
            m = re.search(prop + r'"?\s+content="([^"]+)"', html)
            if m:
                parts.append(m.group(1))
        return " | ".join(parts)
    except Exception:
        log.info("страница недоступна: %s", url[:60])
        return ""


def gather(query: str) -> str:
    """Ссылки -> og-мета; остаток -> поиск по имени. Сырые факты для LLM."""
    links = URL_RE.findall(query)
    rest = URL_RE.sub("", query).strip(" ,:")
    blocks = []
    for host_path in links:
        og = fetch_og(host_path)
        if og:
            blocks.append(f"[{host_path}] {og}")
    if len(rest) >= 3:
        from tools_web import search, format_results
        rs = search(rest, max_results=3)
        if rs:
            blocks.append(f"[поиск '{rest}']\n{format_results(rs)}")
    return "\n\n".join(blocks)


if __name__ == "__main__":
    raw = gather("python kaliningrad github")   # безопасный публичный запрос
    print(raw[:500] or "ничего не собралось")
    print("SCOUT OK" if raw else "SCOUT EMPTY")
