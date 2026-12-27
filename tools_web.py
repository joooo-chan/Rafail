"""Веб-поиск и чтение страниц для Рафаил (DuckDuckGo, без API-ключей)."""
from __future__ import annotations

import logging
import re

log = logging.getLogger("rafail.web")

FETCH_TIMEOUT_SEC = 15
FETCH_MAX_CHARS = 6000
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/124.0 Safari/537.36"}


def _relevant(query: str, rs: list[dict]) -> bool:
    """Хотя бы одно значимое слово запроса (≥4 букв) встречается в результатах.

    Бэкенд DDG через Bing иногда отдаёт посторонний мусор вместо выдачи —
    такую партию считаем пустой, честнее сообщить «не нашлось»."""
    if not rs:
        return False
    words = [re.sub(r"[^\w]+", "", w.lower(), flags=re.UNICODE)
             for w in query.split()]
    sig = [w for w in words if len(w) >= 4]
    if not sig:
        return True
    blob = " ".join((r.get("title", "") + " " + r.get("snippet", "")).lower()
                    for r in rs)
    return any(w in blob for w in sig)


def search(query: str, max_results: int = 3) -> list[dict]:
    """-> [{'title','href','snippet'}]; при ошибке/мусоре — пустой список.

    До двух попыток: бэкенд нестабилен, первая может дать пустоту или
    нерелевантный мусор — тогда пробуем ещё раз."""
    for attempt in range(2):
        try:
            from duckduckgo_search import DDGS
            with DDGS() as ddgs:
                rs = [
                    {"title": r.get("title", ""), "href": r.get("href", ""),
                     "snippet": r.get("body", "")}
                    for r in ddgs.text(query, max_results=max_results)
                ]
        except Exception:
            log.exception("веб-поиск не удался: %r", query[:60])
            return []
        if _relevant(query, rs):
            return rs
        log.info("веб-поиск: попытка %d по %r пуста/нерелевантна",
                 attempt + 1, query[:60])
    return []


def fetch(url: str) -> dict:
    """Скачать страницу и вытащить читаемый текст.

    -> {'title', 'text', 'url'}; при ошибке -> {'error': <короткая причина>}.
    Только http/https; текст режется до FETCH_MAX_CHARS."""
    from urllib.parse import urlparse
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {"error": "нужен URL с http:// или https://"}
    try:
        import requests
        r = requests.get(url, headers=_UA, timeout=FETCH_TIMEOUT_SEC)
        r.raise_for_status()
    except requests.Timeout:
        return {"error": "сервер не ответил за 15 секунд"}
    except requests.RequestException as e:
        return {"error": f"запрос не удался: {type(e).__name__}"}
    html = r.text
    title = ""
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(("script", "style", "noscript")):
            tag.decompose()
        if soup.title and soup.title.string:
            title = soup.title.string.strip()
        text = soup.get_text("\n")
    except ImportError:   # bs4 не должен отсутствовать, но не упадём
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
        title = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
        text = re.sub(r"<[^>]+>", " ", html)
    lines = [ln.strip() for ln in text.splitlines()]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(ln for ln in lines if ln))
    if len(text) > FETCH_MAX_CHARS:
        text = text[:FETCH_MAX_CHARS] + "\n…(обрезано)"
    if not text.strip():
        return {"error": "страница без читаемого текста"}
    return {"title": title or parsed.netloc, "text": text, "url": url}


def format_results(results: list[dict]) -> str:
    lines = []
    for i, r in enumerate(results, 1):
        lines.append(f"{i}. {r['title']}\n   {r['snippet'][:220]}\n   {r['href']}")
    return "\n".join(lines)


if __name__ == "__main__":
    rs = search("погода калининград")
    print(format_results(rs) if rs else "поиск пуст/ошибка")
    print("WEB OK" if rs else "WEB FAIL")
