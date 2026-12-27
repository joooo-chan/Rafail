from __future__ import annotations

import re
from pathlib import Path


SECRET_RES = (
    re.compile(r"(?i)\b(api[_-]?key|token|secret|password|пароль|секрет)\b\s*[:=]\s*[^\s,;]+"),
    re.compile(r"(?i)\b(bearer|basic)\s+[a-z0-9._~+/=-]{12,}"),
    re.compile(r"\b(?:sk|rk|pk|key)-[a-z0-9_-]{16,}\b", re.IGNORECASE),
    re.compile(r"\b[a-f0-9]{32,}\b", re.IGNORECASE),
    re.compile(r"(?<!\d)(?:\d[ -]*?){13,19}(?!\d)"),
)


def redact_text(text: str) -> str:
    result = str(text)
    for pattern in SECRET_RES:
        if pattern.pattern.startswith("(?i)\\b(api"):
            result = pattern.sub(lambda m: m.group(1) + "=[скрыто]", result)
        else:
            result = pattern.sub("[скрыто]", result)
    return result


class ActivityPolicy:
    def __init__(self, cfg: dict):
        ac = cfg.get("sensors", {}).get("activity_watcher", {})
        self.allowed_apps = {x.lower() for x in ac.get("allowed_apps", [])}
        self.denied_apps = {x.lower() for x in ac.get(
            "denied_apps", ["keepass.exe", "bitwarden.exe", "1password.exe"])}
        self.denied_title_patterns = [x.lower() for x in ac.get(
            "denied_title_patterns", ["пароль", "банк", "вход в аккаунт"])]
        self.redact_cloud = cfg.get("privacy", {}).get("cloud_redaction", True)

    @staticmethod
    def app_name(value: str) -> str:
        return Path(value).name.lower()

    def allows(self, app: str, title: str = "") -> bool:
        app = self.app_name(app)
        if app in self.denied_apps:
            return False
        if self.allowed_apps and app not in self.allowed_apps:
            return False
        low = title.lower()
        return not any(pattern in low for pattern in self.denied_title_patterns)

    def sanitize(self, app: str, title: str = "") -> str | None:
        if not self.allows(app, title):
            return None
        return redact_text(title)[:500]

    def cloud_text(self, text: str) -> str:
        return redact_text(text) if self.redact_cloud else text
