"""HTML-артефакт созвона — локальный аналог shared meeting у Jamie.

Из транскрипта и итога собирает самодостаточный HTML-файл (инлайн-CSS, без
внешних зависимостей), который можно открыть/поделиться как страницу встречи:

  - заголовок: приложение, дата/время, длительность, id встречи (uuid)
  - разделы: ИТОГ / РЕШЕНИЯ / ЗАДАЧИ / ФАКТЫ ДЛЯ ДОСЬЕ
  - стенограмма с пометками спикеров («Я» — локально, «Участники» — удалённо)
    и таймкодами

Всё локально: файл пишется рядом с транскриптом в transcripts/.
"""
from __future__ import annotations

import html
import logging
import re
import uuid
from datetime import datetime, timedelta
from pathlib import Path

log = logging.getLogger("rafail.artifact")

SECTIONS = ("ИТОГ", "РЕШЕНИЯ", "ЗАДАЧИ", "ФАКТЫ ДЛЯ ДОСЬЕ")

_LINE_RE = re.compile(r"^\[(\d{1,2}):(\d{2}):(\d{2})\]\s*([^:]{1,20}?)\s*:\s*(.*)$")


def _section(text: str, title: str) -> list[str]:
    """Извлечь пункты раздела итога (маркированные/нумерованные строки)."""
    marker = re.escape(title)
    m = re.search(rf"(?im)^\s*{marker}\s*:\s*$", text)
    if not m:
        return []
    tail = text[m.end():]
    stop = re.search(r"(?im)^\s*(?:" + "|".join(map(re.escape, SECTIONS)) + r")\s*:\s*$", tail)
    if stop:
        tail = tail[:stop.start()]
    items = []
    for line in tail.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith(("-", "•", "*", "—")):
            line = line[1:].strip()
        elif re.match(r"^\d+[.)]\s*", line):
            line = re.sub(r"^\d+[.)]\s*", "", line)
        else:
            continue
        if line and line not in items:
            items.append(line)
    return items


def _parse_transcript(text: str) -> list[dict]:
    """Разобрать строки «[HH:MM:SS] Спикер: текст» в список записей."""
    rows = []
    for line in text.splitlines():
        line = line.rstrip()
        if not line or line.startswith("#"):
            continue
        m = _LINE_RE.match(line)
        if not m:
            continue
        h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3))
        speaker = m.group(4).strip()
        body = m.group(5).strip()
        if not body:
            continue
        rows.append({"ts": f"{h:02d}:{mi:02d}:{s:02d}",
                     "sec": h * 3600 + mi * 60 + s,
                     "speaker": speaker, "text": body})
    return rows


def _header_info(text: str) -> dict:
    """Из шапки транскрипта вытащить app и время начала (если есть)."""
    info = {"app": "", "started": ""}
    for line in text.splitlines():
        if not line.startswith("#"):
            break
        m = re.search(r"Транскрипция созвона \(([^)]*)\)", line)
        if m:
            info["app"] = m.group(1).strip()
        m = re.search(r"начало (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
        if m:
            info["started"] = m.group(1)
    return info


def _fmt_duration(sec: int | None) -> str:
    if not sec or sec <= 0:
        return "—"
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} ч {m:02d} мин"
    return f"{m} мин {s:02d} с"


def build_meeting_html(*, app: str, started: str, duration_sec: int | None,
                       meeting_id: str, summary: str,
                       transcript_rows: list[dict],
                       participants: list[str] | None = None,
                       speaker_names: dict[str, str] | None = None) -> str:
    """Собрать HTML-документ встречи (самодостаточный)."""
    esc = html.escape
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    title = f"{app or 'Созвон'} — {started[:16] if started else now}"

    def section_card(name: str) -> str:
        items = _section(summary, name)
        if not items:
            return ""
        body = "".join(f"<li>{esc(i)}</li>" for i in items)
        return (f'<section class="card"><h2>{esc(name)}</h2>'
                f'<ul class="items">{body}</ul></section>')

    cards = "".join(section_card(s) for s in SECTIONS)
    if not cards.strip():
        cards = '<section class="card"><h2>ИТОГ</h2><p class="empty">Итог ещё не готов.</p></section>'

    roster_html = ""
    if participants:
        roster_html = ('<section class="card"><h2>Участники</h2><p>'
                       + esc(", ".join(participants)) + "</p></section>")

    tr_rows = []
    for r in transcript_rows:
        speaker = r["speaker"]
        label = (speaker_names or {}).get(speaker, speaker)
        cls = "me" if speaker == "Я" else "remote"
        tr_rows.append(
            f'<div class="line {cls}">'
            f'<span class="ts">{esc(r["ts"])}</span>'
            f'<span class="who">{esc(label or "Участники")}</span>'
            f'<span class="txt">{esc(r["text"])}</span></div>')
    transcript_html = "".join(tr_rows) or '<p class="empty">Стенограмма пуста.</p>'

    return f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<style>
  :root {{ color-scheme: light dark; --bg:#0f1115; --card:#171a21; --fg:#e6e8ee;
          --muted:#8a90a0; --accent:#4c8dff; --line:#262b36; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font:15px/1.6 -apple-system,Segoe UI,Roboto,Arial,sans-serif;
         background:var(--bg); color:var(--fg); }}
  .wrap {{ max-width:860px; margin:0 auto; padding:32px 20px 64px; }}
  header {{ border-bottom:1px solid var(--line); padding-bottom:20px; margin-bottom:24px; }}
  h1 {{ font-size:24px; margin:0 0 8px; letter-spacing:-.01em; }}
  .meta {{ color:var(--muted); font-size:13px; }}
  .meta span {{ margin-right:14px; }}
  .badge {{ display:inline-block; background:var(--card); border:1px solid var(--line);
           border-radius:6px; padding:2px 8px; font-size:12px; color:var(--accent); }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:12px;
          padding:18px 20px; margin-bottom:16px; }}
  .card h2 {{ font-size:13px; text-transform:uppercase; letter-spacing:.06em;
             color:var(--muted); margin:0 0 12px; }}
  .items {{ margin:0; padding-left:20px; }}
  .items li {{ margin:6px 0; }}
  .empty {{ color:var(--muted); margin:0; }}
  .line {{ display:grid; grid-template-columns:56px 96px 1fr; gap:12px; padding:9px 0;
          border-bottom:1px solid var(--line); align-items:baseline; }}
  .line:last-child {{ border-bottom:none; }}
  .ts {{ color:var(--muted); font-size:12px; font-variant-numeric:tabular-nums; }}
  .who {{ font-size:12px; font-weight:600; }}
  .me .who {{ color:var(--accent); }}
  .remote .who {{ color:#d08aff; }}
  .txt {{ }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>{esc(title)}</h1>
    <div class="meta">
      <span>Встреча</span>
      <span>Длительность: {esc(_fmt_duration(duration_sec))}</span>
      <span class="badge">id {esc(meeting_id[:12])}</span>
    </div>
  </header>
  {roster_html}
  {cards}
  <section class="card">
    <h2>Стенограмма</h2>
    <div class="transcript">{transcript_html}</div>
  </section>
</div>
</body>
</html>
"""


def render_meeting_html(transcript_path: Path, summary: str,
                        meeting_id: str | None = None) -> Path:
    """Собрать и записать HTML-артефакт рядом с транскриптом. Вернуть путь."""
    import json
    text = transcript_path.read_text(encoding="utf-8", errors="replace")
    info = _header_info(text)
    app = info["app"] or _app_from_filename(transcript_path.stem)
    rows = _parse_transcript(text)
    duration = (rows[-1]["sec"] - rows[0]["sec"]) if rows else None
    started = info["started"] or _started_from_filename(transcript_path.stem)
    # ростер встречи (имена + «Участник N -> имя»), если диаризация+vision писали
    participants: list[str] = []
    speaker_names: dict[str, str] = {}
    sidecar = transcript_path.with_name(transcript_path.stem + "_roster.json")
    if sidecar.exists():
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8"))
            participants = list(data.get("participants", []))
            speaker_names = dict(data.get("speaker_names", {}))
        except (ValueError, json.JSONDecodeError):
            log.warning("не смог разобрать ростер встречи: %s", sidecar.name)
    html_doc = build_meeting_html(
        app=app,
        started=started,
        duration_sec=duration,
        meeting_id=meeting_id or uuid.uuid4().hex,
        summary=summary,
        transcript_rows=rows,
        participants=participants,
        speaker_names=speaker_names,
    )
    out = transcript_path.with_suffix(".html")
    out.write_text(html_doc, encoding="utf-8")
    return out


def _app_from_filename(stem: str) -> str:
    # имя: ГГГГ-ММ-ДД_ЧЧ-ММ-СС_<app>
    m = re.search(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_(.+)$", stem)
    return m.group(1) if m else ""


def _started_from_filename(stem: str) -> str:
    m = re.search(r"^(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})", stem)
    if not m:
        return ""
    return f"{m.group(1)} {m.group(2).replace('-', ':')}"
