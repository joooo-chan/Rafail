from __future__ import annotations

import re
from pathlib import Path

import yaml


SETTING_PATHS = {
    "sensors": ("assistant_enabled",),
    "proactive": ("proactivity", "enabled"),
    "wake": ("sensors", "wake", "enabled"),
    "voice": ("output", "voice", "enabled"),
    "overlay": ("output", "overlay", "tips_enabled"),
    "voice_speed": ("output", "voice", "speed"),
    "voice_volume": ("output", "voice", "volume"),
    "entities": ("sensors", "audio_watcher", "entities"),
    "meeting_summary": ("sensors", "telemost", "auto_summary"),
    "meeting_facts": ("sensors", "telemost", "learn_facts"),
}


def apply_defaults(cfg: dict) -> dict:
    cfg.setdefault("assistant_enabled", True)
    cfg.setdefault("output", {}).setdefault("overlay", {}).setdefault("tips_enabled", True)
    cfg.setdefault("sensors", {}).setdefault("telemost", {}).setdefault("auto_summary", True)
    cfg["sensors"]["telemost"].setdefault("learn_facts", True)
    cfg["sensors"]["telemost"].setdefault("stop_grace_sec", 12)
    return cfg


def validate_config(cfg: dict) -> None:
    if not isinstance(cfg, dict):
        raise ValueError("config.yaml должен содержать объект настроек")

    # LLM: плоский формат (llm.base_url/fast_model) ИЛИ мультипровайдер
    # (llm.providers.<активный>). Согласовано с llm_providers.resolve: при наличии
    # providers плоские ключи не используются — не требуем их.
    llm = cfg.get("llm", {}) or {}
    provs = llm.get("providers")
    if isinstance(provs, dict) and provs:
        active = llm.get("active_provider")
        name = active if active in provs else next(iter(provs))
        p = provs.get(name, {}) or {}
        for key in ("base_url", "fast_model"):
            if not isinstance(p.get(key), str) or not str(p.get(key)).strip():
                raise ValueError(
                    f"llm.providers.{name}.{key} должен быть непустой строкой")
    else:
        for key in ("base_url", "fast_model"):
            if not isinstance(llm.get(key), str) or not str(llm.get(key)).strip():
                raise ValueError(f"llm.{key} должен быть непустой строкой")

    for path in (("memory", "sqlite_path"), ("memory", "transcripts_dir")):
        node = cfg
        for key in path:
            if not isinstance(node, dict) or key not in node:
                raise ValueError("В config.yaml нет параметра " + ".".join(path))
            node = node[key]
        if not isinstance(node, str) or not node.strip():
            raise ValueError("Параметр " + ".".join(path) + " должен быть непустой строкой")
    voice = cfg.get("output", {}).get("voice", {})
    for key, low, high in (("speed", 0.75, 1.5), ("volume", 0.0, 1.5)):
        value = voice.get(key, 1.0)
        if not isinstance(value, (int, float)) or not low <= value <= high:
            raise ValueError(f"output.voice.{key}: допустимо {low}..{high}")
    entities = cfg.get("sensors", {}).get("audio_watcher", {}).get("entities", [])
    if not isinstance(entities, list) or not all(isinstance(x, str) for x in entities):
        raise ValueError("sensors.audio_watcher.entities должен быть списком строк")


def _scalar(value) -> str:
    text = yaml.safe_dump(value, allow_unicode=True, default_flow_style=True).strip()
    return text.removesuffix("\n...").rstrip()


def _section(lines: list[str], key: str, start: int, end: int) -> tuple[int, int, int, int]:
    pattern = re.compile(rf"^(\s*){re.escape(key)}:\s*(?:#.*)?$")
    for i in range(start, end):
        match = pattern.match(lines[i])
        if not match:
            continue
        indent = len(match.group(1))
        section_end = end
        for j in range(i + 1, end):
            if lines[j].strip() and not lines[j].lstrip().startswith("#"):
                child_indent = len(lines[j]) - len(lines[j].lstrip())
                if child_indent <= indent:
                    section_end = j
                    break
        return i, section_end, indent, len(match.group(1))
    raise ValueError(f"Не нашёл раздел {key!r} в config.yaml")


def update_yaml_setting(path: Path, setting: str, value) -> None:
    keys = SETTING_PATHS[setting]
    lines = path.read_text(encoding="utf-8").splitlines()
    start, end, parent_indent = 0, len(lines), -2
    for key in keys[:-1]:
        start, end, parent_indent, _ = _section(lines, key, start, end)
        start += 1
    leaf = keys[-1]
    leaf_pattern = re.compile(rf"^(\s*){re.escape(leaf)}:")
    for i in range(start, end):
        match = leaf_pattern.match(lines[i])
        if not match or len(match.group(1)) <= parent_indent:
            continue
        indent = match.group(1)
        if isinstance(value, list):
            item_indent = indent + "  "
            replacement = [f"{indent}{leaf}:"]
            replacement.extend(f"{item_indent}- {_scalar(item)}" for item in value)
            block_end = i + 1
            while block_end < end:
                line = lines[block_end]
                if line.strip():
                    cur_indent = len(line) - len(line.lstrip())
                    if cur_indent <= len(indent):
                        # следующий ключ того же/меньшего уровня ИЛИ комментарий
                        # секции — не затираем его при замене списка
                        break
                block_end += 1
            lines[i:block_end] = replacement
        else:
            comment = ""
            if "#" in lines[i]:
                comment = "  # " + lines[i].split("#", 1)[1].strip()
            lines[i] = f"{indent}{leaf}: {_scalar(value)}{comment}"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return
    raise ValueError(f"Не нашёл параметр {'.'.join(keys)} в config.yaml")


def apply_setting(cfg: dict, config_path: Path, setting: str, value) -> None:
    if setting not in SETTING_PATHS:
        raise KeyError(setting)
    if setting == "entities":
        if isinstance(value, str):
            value = re.split(r"[,\n]", value)
        value = list(dict.fromkeys(x.strip().lower() for x in value if x.strip()))
        if not value:
            raise ValueError("Нужен хотя бы один триггер")
    update_yaml_setting(config_path, setting, value)
    node = cfg
    keys = SETTING_PATHS[setting]
    for key in keys[:-1]:
        node = node.setdefault(key, {})
    node[keys[-1]] = value
