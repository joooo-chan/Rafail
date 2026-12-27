"""Data-driven слой LLM-провайдеров Рафаила.

Позволяет держать несколько провайдеров (Kimi, opencode-go и др.) в конфиге,
переключать активного на лету, менять модель тира (fast/heavy) и уровень
усилия — без правки кода. Всё живёт в config.yaml, секция `llm.providers`.

Формат (config.yaml):
  llm:
    active_provider: kimi
    providers:
      kimi:
        base_url: "https://api.kimi.ai/coding/v1"
        api_key_env: KIMI_API_KEY
        fast_model: "k3-256k"
        heavy_model: "k3.1-pro"
        fast_reasoning_effort: "low"
        heavy_reasoning_effort: "high"
        max_tokens: 768
        max_tokens_heavy: 1536
      opencode-go:
        base_url: "..."            # OpenAI-совместимый endpoint
        api_key_env: OPENCODE_API_KEY
        ...
    system_prompt: | ...

Обратная совместимость: если `providers` отсутствует, используется плоский
формат `llm.base_url` / `llm.fast_model` / ... как раньше (провайдер "default").

Ключи провайдера (все опциональны, есть дефолты):
  base_url, api_key_env, fast_model, heavy_model,
  fast_reasoning_effort ("low"), heavy_reasoning_effort ("high"),
  max_tokens (768), max_tokens_heavy (1536)

Принцип: модуль не знает про brain — он только резолвит и пишет конфиг.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path

log = logging.getLogger("rafail.llm_providers")

DEFAULTS = {
    "fast_reasoning_effort": "low",
    "heavy_reasoning_effort": "high",
    "max_tokens": 768,
    "max_tokens_heavy": 1536,
}

# --- Каталог готовых провайдеров (шаблоны «одним кликом») ---
# Вкладка «Провайдеры» оверлея и команда «подключи провайдера из шаблона <имя>»
# подключают эти эндпоинты без ручного ввода base_url/моделей. Локальные
# (ollama/lmstudio) ключа не требуют: OpenAI-совместимый API на localhost
# игнорирует Authorization. reasoning_effort не прописывается — resolve() сам
# решает, слать ли его (шлёт только провайдерам, объявившим его в конфиге).
PRESETS = {
    "kimi": {
        "label": "Kimi (Moonshot)",
        "base_url": "https://api.kimi.ai/coding/v1",
        "api_key_env": "KIMI_API_KEY",
        "fast_model": "k3-256k",
        "heavy_model": "k3.1-pro",
        "needs_key": True,
        "hint": "ключ — platform.kimi.ai",
    },
    "deepseek": {
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com",
        "api_key_env": "DEEPSEEK_API_KEY",
        "fast_model": "deepseek-chat",
        "heavy_model": "deepseek-reasoner",
        "needs_key": True,
        "hint": "ключ — platform.deepseek.com (API, не веб-подписка)",
    },
    "openai": {
        "label": "OpenAI (GPT)",
        "base_url": "https://api.openai.com/v1",
        "api_key_env": "OPENAI_API_KEY",
        "fast_model": "gpt-4o-mini",
        "heavy_model": "gpt-4o",
        "needs_key": True,
        "hint": "ключ — platform.openai.com",
    },
    "ollama": {
        "label": "Ollama (локально)",
        "base_url": "http://localhost:11434/v1",
        "api_key_env": "OLLAMA_API_KEY",
        "fast_model": "qwen3:8b",
        "heavy_model": "qwen3:8b",
        "needs_key": False,
        "hint": "Ollama запущена локально, ключ не нужен. Модель: `ollama pull <имя>`",
    },
    "lmstudio": {
        "label": "LM Studio (локально)",
        "base_url": "http://localhost:1234/v1",
        "api_key_env": "LMSTUDIO_API_KEY",
        "fast_model": "",
        "heavy_model": "",
        "needs_key": False,
        "hint": "LM Studio → Developer → Start Server; модель выбирается в самой LM Studio",
    },
}


def preset(name: str) -> dict | None:
    """Шаблон провайдера по имени (None, если нет)."""
    return PRESETS.get((name or "").strip().lower())


def list_presets() -> list[str]:
    """Имена всех шаблонов (для выпадающего списка UI)."""
    return sorted(PRESETS)


def connect_preset(cfg: dict, config_path, preset_name: str,
                   api_key: str | None = None,
                   make_active: bool = True) -> tuple[bool, str]:
    """Подключает провайдера из каталога PRESETS — как «/connect», но без ручного
    ввода base_url/моделей. Локальным (ollama/lmstudio) ключ не нужен.

    Если провайдер уже существует — обновляет его СЛИЯНИЕМ (update_provider),
    чтобы не потерять усилия/max_tokens существующего блока. Возвращает (ok, msg).
    """
    p = preset(preset_name)
    if not p:
        return False, (f"Шаблон «{preset_name}» не найден. Доступно: "
                       + ", ".join(list_presets()) + ".")
    name = preset_name.strip().lower()
    if name in providers(cfg):
        ok, msg = update_provider(
            cfg, config_path, name,
            base_url=p["base_url"],
            fast_model=p.get("fast_model") or None,
            heavy_model=p.get("heavy_model") or None,
            api_key=api_key or None,
        )
        if not ok:
            return False, msg
        if make_active:
            ok2, msg2 = switch_provider(cfg, config_path, name)
            return ok2, (msg + " " + msg2)
        return True, msg
    return add_provider(
        cfg, config_path, name,
        base_url=p["base_url"],
        api_key_env=p.get("api_key_env") or None,
        fast_model=p.get("fast_model") or None,
        heavy_model=p.get("heavy_model") or None,
        api_key=api_key or None,
        make_active=make_active,
    )


def test_connection(base_url: str, api_key: str = "", model: str | None = None,
                    timeout: float = 8.0) -> tuple[bool, str]:
    """Лёгкая проверка OpenAI-совместимого endpoint: один запрос /chat/completions
    с max_tokens=1. Ловит отсутствие сети, неверный ключ и несуществующую модель.
    Возвращает (ok, message); исключений наружу не кидает."""
    import requests
    base_url = (base_url or "").strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        return False, "base_url должен начинаться с http:// или https://"
    if not model:
        return False, "Модель не указана"
    try:
        r = requests.post(
            base_url + "/chat/completions",
            headers={"Authorization": "Bearer " + (api_key or "")},
            json={"model": model, "max_tokens": 1,
                  "messages": [{"role": "user", "content": "ping"}]},
            timeout=timeout,
        )
    except requests.Timeout:
        return False, f"Таймаут {timeout:.0f} с"
    except requests.ConnectionError as exc:
        return False, f"Нет соединения: {exc}"
    except Exception as exc:  # noqa: BLE001 — диагностика, не управление
        return False, f"Ошибка: {type(exc).__name__}: {exc}"
    if r.status_code == 200:
        return True, "OK — endpoint и модель отвечают"
    detail = ""
    try:
        ctype = (r.headers.get("content-type") or "").lower()
        if "json" in ctype:
            err = r.json().get("error")
            if isinstance(err, dict):
                detail = err.get("message") or ""
            elif isinstance(err, str):
                detail = err
    except Exception:
        detail = ""
    return False, f"HTTP {r.status_code}" + (f" — {detail}" if detail else "")


def list_models(base_url: str, api_key: str = "",
                timeout: float = 8.0) -> tuple[bool, list[str]]:
    """Список доступных моделей OpenAI-совместимого endpoint (GET /models).

    Возвращает (ok, sorted_ids). Пустой список и ok=False при недоступности
    сети/ключа. Используется UI для выбора модели из списка вместо ручного ввода.
    """
    import requests
    base_url = (base_url or "").strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        return False, []
    try:
        r = requests.get(
            base_url + "/models",
            headers={"Authorization": "Bearer " + (api_key or "")},
            timeout=timeout,
        )
        if r.status_code != 200:
            return False, []
        data = r.json().get("data", [])
        ids = sorted({m.get("id") for m in data
                      if isinstance(m, dict) and m.get("id")})
        return True, ids
    except Exception:
        return False, []


def providers(cfg: dict) -> dict:
    """Словарь провайдеров {name: settings}. Пусто, если плоский формат."""
    return (cfg.get("llm", {}) or {}).get("providers", {}) or {}


def active(cfg: dict) -> str:
    """Имя активного провайдера ('default' при плоском формате)."""
    provs = providers(cfg)
    if not provs:
        return "default"
    name = (cfg.get("llm", {}) or {}).get("active_provider")
    return name if name in provs else next(iter(provs))


def resolve(cfg: dict) -> dict:
    """Активный провайдер → полные настройки (с дефолтами и именем).

    Возвращает словарь с ключами:
      name, base_url, api_key_env, fast_model, heavy_model,
      fast_reasoning_effort, heavy_reasoning_effort, max_tokens, max_tokens_heavy,
      supports_reasoning_effort.
    """
    llm = cfg.get("llm", {}) or {}
    provs = providers(cfg)
    name = active(cfg)
    if provs:
        src = dict(provs.get(name, {}))
    else:
        src = dict(llm)   # плоский формат
    out = dict(DEFAULTS)
    out.update({k: v for k, v in src.items() if v not in (None, "")})
    # reasoning_effort шлём ТОЛЬКО провайдерам, которые его явно объявили в конфиге
    # (Kimi — да; DeepSeek/OpenRouter/Groq и др. возвращают 400 на незнакомый параметр).
    supports = bool(
        (src.get("fast_reasoning_effort") not in (None, ""))
        or (src.get("heavy_reasoning_effort") not in (None, "")))
    out.update({
        "name": name,
        "base_url": (out.get("base_url") or "").rstrip("/"),
        "api_key_env": out.get("api_key_env") or "",
        "fast_model": out.get("fast_model") or "",
        "heavy_model": out.get("heavy_model") or "",
        "supports_reasoning_effort": supports,
    })
    return out


def api_key(cfg: dict) -> str:
    """Ключ API активного провайдера.

    Читает os.environ; если ключа там нет (добавили через UI-оверлей — отдельный
    процесс, или только что в .env) — дочитывает .env и кэширует в окружение.
    """
    env = resolve(cfg).get("api_key_env") or ""
    if not env:
        return ""
    val = os.environ.get(env, "")
    if val:
        return val
    try:
        from dotenv import dotenv_values
        env_path = Path(__file__).resolve().parent / ".env"
        val = dotenv_values(env_path).get(env, "") or ""
        if val:
            os.environ[env] = val
    except Exception:
        log.exception("llm_providers: не удалось дочитать .env")
    return val


def list_names(cfg: dict) -> list[str]:
    """Имена всех провайдеров (включая 'default' при плоском формате)."""
    provs = providers(cfg)
    return sorted(provs) if provs else ["default"]


# --- точечная правка config.yaml без потери комментариев ---
def _dump_scalar(value) -> str:
    import yaml
    text = yaml.safe_dump(value, allow_unicode=True, default_flow_style=True).strip()
    # safe_dump добавляет «...» (конец документа) — срезаем
    return text.removesuffix("\n...").rstrip()


def _find_nested(lines: list[str], keys: list[str]) -> tuple[int, int, bool]:
    """Ищет лист `keys[-1]` по пути `keys`.

    Возвращает (индекс строки, отступ листа, создан_ли_заново). Если листа нет,
    он вставляется сразу после родительского блока (created=True), что позволяет
    ставить ключи, отсутствующие у минимально описанного провайдера.
    """
    import re
    pos = 0
    parent_indent = -1
    parent_idx = 0
    for key in keys:
        rx = re.compile(rf"^(\s*){re.escape(key)}:")
        found = None
        for i in range(pos, len(lines)):
            m = rx.match(lines[i])
            if not m:
                continue
            indent = len(m.group(1))
            if indent <= parent_indent:
                continue   # тот же/меньший уровень — это чужой блок
            found = (i, indent)
            break
        if found is None:
            # ключ не найден: для промежуточного — ошибка, для листа — создаём
            if key == keys[-1]:
                new_indent = parent_indent + 2
                insert_at = parent_idx + 1
                lines.insert(insert_at, f"{' ' * new_indent}{key}: ")
                return insert_at, new_indent, True
            raise ValueError(f"не найден путь {'.'.join(keys)} в config.yaml")
        parent_idx, parent_indent = found
        pos = parent_idx + 1
    return parent_idx, parent_indent, False


def _set_nested(lines: list[str], keys: list[str], value) -> list[str]:
    """Заменяет значение по пути ключей в списке строк YAML. Не найдено — raise."""
    idx, indent, _created = _find_nested(lines, keys)
    leaf = keys[-1]
    if isinstance(value, list):
        item_indent = " " * (indent + 2)
        replacement = [f"{' ' * indent}{leaf}:"]
        replacement.extend(f"{item_indent}- {_dump_scalar(item)}" for item in value)
        block_end = idx + 1
        while block_end < len(lines):
            line = lines[block_end]
            if line.strip():
                cur = len(line) - len(line.lstrip())
                if cur <= indent:
                    break
            block_end += 1
        lines[idx:block_end] = replacement
    else:
        comment = ""
        if "#" in lines[idx]:
            comment = "  # " + lines[idx].split("#", 1)[1].strip()
        lines[idx] = f"{' ' * indent}{leaf}: {_dump_scalar(value)}{comment}"
    return lines


def write_setting(config_path: Path, keys: list[str], value) -> None:
    """Точечно записывает значение по пути ключей в config.yaml."""
    path = Path(config_path)
    lines = path.read_text(encoding="utf-8").splitlines()
    lines = _set_nested(lines, keys, value)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def switch_provider(cfg: dict, config_path: Path, name: str) -> tuple[bool, str]:
    """Переключает активного провайдера и перечитывает cfg из файла.

    Возвращает (ok, message). При плоском формате — вежливый отказ.
    """
    provs = providers(cfg)
    if not provs:
        return False, "Провайдеры не заданы (config.yaml, llm.providers) — плоский формат."
    if name not in provs:
        return False, f"Провайдер «{name}» не найден. Доступно: {', '.join(sorted(provs))}."
    try:
        write_setting(config_path, ["llm", "active_provider"], name)
    except (ValueError, OSError) as exc:
        log.exception("llm_providers: не удалось переключить провайдера")
        return False, f"Не удалось переключить провайдера: {exc}"
    cfg.setdefault("llm", {})["active_provider"] = name
    return True, f"Активный провайдер: {name}."


def set_model(cfg: dict, config_path: Path, model: str,
              tier: str = "fast") -> tuple[bool, str]:
    """Меняет модель тира (fast/heavy) активного провайдера."""
    model = model.strip()
    if tier not in ("fast", "heavy"):
        return False, "Тир должен быть fast или heavy."
    if not model:
        return False, "Модель не указана."
    provs = providers(cfg)
    keys = ["llm", "providers", active(cfg), f"{tier}_model"] if provs \
        else ["llm", f"{tier}_model"]
    try:
        write_setting(config_path, keys, model)
    except (ValueError, OSError) as exc:
        log.exception("llm_providers: не удалось сменить модель")
        return False, f"Не удалось сменить модель: {exc}"
    return True, f"Модель {tier} → {model}."


def set_effort(cfg: dict, config_path: Path, effort: str,
               tier: str = "fast") -> tuple[bool, str]:
    """Меняет уровень усилия тира (fast/heavy) активного провайдера."""
    effort = (effort or "").strip().lower()
    if effort not in ("low", "high", "max"):
        return False, "Уровень усилия: low, high или max."
    if tier not in ("fast", "heavy"):
        return False, "Тир должен быть fast или heavy."
    provs = providers(cfg)
    keys = ["llm", "providers", active(cfg), f"{tier}_reasoning_effort"] if provs \
        else ["llm", f"{tier}_reasoning_effort"]
    try:
        write_setting(config_path, keys, effort)
    except (ValueError, OSError) as exc:
        log.exception("llm_providers: не удалось сменить усилие")
        return False, f"Не удалось сменить усилие: {exc}"
    return True, f"Усилие {tier} → {effort}."


def _env_line(name: str, value: str) -> str:
    """Строка .env с квотированием при спецсимволах."""
    if any(ch in value for ch in (" ", "#", "=", '"', "'")):
        return f'{name}="{value.replace(chr(34), chr(92) + chr(34))}"'
    return f"{name}={value}"


def _write_env_key(env_path: Path, name: str, value: str) -> bool:
    """Пишет/обновляет NAME=value в .env (секрет не попадает в config.yaml).

    Одновременно выставляет os.environ[name], чтобы ключ подхватился СРАЗУ
    (без перезапуска Рафаила): api_key() читает os.environ.
    """
    try:
        lines = (env_path.read_text(encoding="utf-8").splitlines()
                 if env_path.exists() else [])
        prefix = name + "="
        new_line = _env_line(name, value)
        replaced = False
        out = []
        for ln in lines:
            if ln.startswith(prefix) or ln.startswith(name + " ="):
                out.append(new_line)
                replaced = True
            else:
                out.append(ln)
        if not replaced:
            out.append(new_line)
        env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
        os.environ[name] = value   # сразу в окружение, без перезапуска
        return True
    except OSError:
        log.exception("llm_providers: не удалось записать .env")
        return False


def _upsert_provider_block(lines: list[str], name: str,
                           fields: list[tuple[str, str]]) -> list[str]:
    """Вставляет/заменяет блок провайдера под `llm.providers`, не трогая соседей.

    В отличие от _find_nested, понимает границы YAML-блока: корректно вставляет
    новый провайдер даже после существующих (не перезаписывает чужие ключи).
    """
    prov_idx = prov_indent = None
    for i, ln in enumerate(lines):
        m = re.match(r"^(\s*)providers:\s*$", ln)
        if m:
            prov_idx, prov_indent = i, len(m.group(1))
            break
    if prov_idx is None:
        llm_idx = llm_indent = None
        for i, ln in enumerate(lines):
            m = re.match(r"^(\s*)llm:\s*$", ln)
            if m:
                llm_idx, llm_indent = i, len(m.group(1))
                break
        if llm_idx is None:
            raise ValueError("llm: не найден в config.yaml")
        prov_indent = llm_indent + 2
        prov_idx = llm_idx + 1
        lines.insert(prov_idx, f"{' ' * prov_indent}providers:")

    block_indent = prov_indent + 2
    child_indent = block_indent + 2

    # диапазон блока providers (строки с отступом > prov_indent)
    start = prov_idx + 1
    end = start
    while end < len(lines):
        ln = lines[end]
        if ln.strip() == "":
            end += 1
            continue
        if len(ln) - len(ln.lstrip()) <= prov_indent:
            break
        end += 1
    block_lines = lines[start:end]

    # найти существующий блок name внутри
    name_rx = re.compile(rf"^(\s*){re.escape(name)}:\s*$")
    name_start = name_end = None
    i = 0
    while i < len(block_lines):
        m = name_rx.match(block_lines[i])
        if m:
            ni = len(m.group(1))
            name_start = i
            j = i + 1
            while j < len(block_lines):
                ln = block_lines[j]
                if ln.strip() == "":
                    j += 1
                    continue
                if len(ln) - len(ln.lstrip()) <= ni:
                    break
                j += 1
            name_end = j
            break
        i += 1

    new_block = [f"{' ' * block_indent}{name}:"]
    new_block += [f"{' ' * child_indent}{key}: {_dump_scalar(val)}"
                  for key, val in fields]

    if name_start is not None:
        block_lines[name_start:name_end] = new_block
    else:
        block_lines.extend(new_block)

    lines[start:end] = block_lines
    return lines


def add_provider(cfg: dict, config_path: Path, name: str, base_url: str,
                 api_key_env: str | None = None, fast_model: str | None = None,
                 heavy_model: str | None = None, api_key: str | None = None,
                 make_active: bool = True) -> tuple[bool, str]:
    """Подключает нового/обновляет существующего провайдера — как «/connect».

    Пишет блок провайдера в config.yaml (llm.providers.<name>), ключ — в .env
    (никогда в config.yaml), по умолчанию делает провайдера активным.
    Возвращает (ok, message).
    """
    import re as _re
    name = (name or "").strip()
    if not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        return False, "Имя провайдера: латиница/цифры/._- (без пробелов)."
    base_url = (base_url or "").strip()
    if not base_url.startswith(("http://", "https://")):
        return False, "base_url должен начинаться с http:// или https://."

    default_env = _re.sub(r"[^A-Z0-9]", "_", name.upper()) + "_API_KEY"
    # существующий api_key_env имеет приоритет: повторное подключение не должно
    # разъехаться между переменной в блоке и переменной, куда пишется ключ.
    env_name = (api_key_env or providers(cfg).get(name, {}).get("api_key_env")
                or default_env).strip()
    path = Path(config_path)
    fields = [("base_url", base_url)]
    if fast_model:
        fields.append(("fast_model", fast_model.strip()))
    if heavy_model:
        fields.append(("heavy_model", heavy_model.strip()))
    if env_name:
        fields.append(("api_key_env", env_name))

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        _upsert_provider_block(lines, name, fields)
        if make_active:
            _set_nested(lines, ["llm", "active_provider"], name)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        log.exception("llm_providers: не удалось добавить провайдера")
        return False, f"Не удалось добавить провайдера: {exc}"

    # ключ — только в .env, никогда в config.yaml
    if api_key:
        if not _write_env_key(path.parent / ".env", env_name, api_key):
            return False, "Провайдер записан, но не удалось записать ключ в .env."
        tail = f"Ключ — в .env ({env_name})."
    else:
        tail = f"Ключ не передан — добавь {env_name}=<ключ> в .env."

    # обновить in-memory cfg, чтобы смена подхватилась без перезапуска
    block = dict(fields)
    cfg.setdefault("llm", {}).setdefault("providers", {}).setdefault(name, {}).update(block)
    if make_active:
        cfg["llm"]["active_provider"] = name
    return True, f"Провайдер «{name}» подключён: {base_url}. {tail}"


def _provider_block_range(lines: list[str], name: str) -> tuple[int, int] | None:
    """Диапазон строк блока `name:` внутри секции llm.providers (start, end)."""
    prov_idx = prov_indent = None
    for i, ln in enumerate(lines):
        m = re.match(r"^(\s*)providers:\s*$", ln)
        if m:
            prov_idx, prov_indent = i, len(m.group(1))
            break
    if prov_idx is None:
        return None
    name_rx = re.compile(rf"^(\s*){re.escape(name)}:\s*$")
    i = prov_idx + 1
    while i < len(lines):
        m = name_rx.match(lines[i])
        if m:
            start = i
            j = i + 1
            while j < len(lines):
                ln = lines[j]
                if ln.strip() == "":
                    j += 1
                    continue
                if len(ln) - len(ln.lstrip()) <= len(m.group(1)):
                    break
                j += 1
            return start, j
        if lines[i].strip() and len(lines[i]) - len(lines[i].lstrip()) <= prov_indent:
            break
        i += 1
    return None


def update_provider(cfg: dict, config_path: Path, name: str, *,
                    base_url: str | None = None,
                    fast_model: str | None = None,
                    heavy_model: str | None = None,
                    api_key: str | None = None,
                    api_key_env: str | None = None) -> tuple[bool, str]:
    """Обновляет поля существующего провайдера с СЛИЯНИЕМ: неуказанные
    поля (api_key_env, усилия, max_tokens и т.п.) сохраняются.

    Ключ — только в .env, никогда в config.yaml. Активный провайдер не меняется.
    Возвращает (ok, message).
    """
    name = (name or "").strip()
    provs = providers(cfg)
    if name not in provs:
        return False, f"Провайдер «{name}» не найден. Доступно: {', '.join(sorted(provs))}."
    existing = dict(provs[name])
    merged = dict(existing)
    if base_url is not None:
        base_url = base_url.strip()
        if not base_url.startswith(("http://", "https://")):
            return False, "base_url должен начинаться с http:// или https://."
        merged["base_url"] = base_url
    if fast_model:
        merged["fast_model"] = fast_model.strip()
    if heavy_model:
        merged["heavy_model"] = heavy_model.strip()
    env_name = (api_key_env or existing.get("api_key_env") or "").strip()
    if not env_name:
        env_name = re.sub(r"[^A-Z0-9]", "_", name.upper()) + "_API_KEY"
        merged["api_key_env"] = env_name
    path = Path(config_path)
    order = ["base_url", "api_key_env", "fast_model", "heavy_model",
             "fast_reasoning_effort", "heavy_reasoning_effort",
             "max_tokens", "max_tokens_heavy"]
    # белый список задаёт ПОРЯДОК, а не состав: нестандартные ключи и пустые
    # значения сохраняем (иначе блок теряет обязательные поля и Рафаил не стартует).
    ordered = [k for k in order if k in merged]
    extra = [k for k in merged if k not in order]
    fields = [(k, merged[k]) for k in ordered + extra if merged[k] is not None]
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        _upsert_provider_block(lines, name, fields)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        log.exception("llm_providers: не удалось обновить провайдера")
        return False, f"Не удалось обновить провайдера: {exc}"
    if api_key:
        if not _write_env_key(path.parent / ".env", env_name, api_key):
            return False, "Конфиг обновлён, но не удалось записать ключ в .env."
        tail = f"Ключ — в .env ({env_name})."
    else:
        tail = ""
    provs[name].update({k: v for k, v in merged.items()})
    return True, f"Провайдер «{name}» обновлён. {tail}".strip()


def remove_provider(cfg: dict, config_path: Path,
                    name: str) -> tuple[bool, str]:
    """Удаляет провайдера из config.yaml. Если был активным — активным
    становится первый оставшийся (при наличии). Ключ в .env не трогаем
    (секрет остаётся у пользователя). Возвращает (ok, message)."""
    name = (name or "").strip()
    provs = providers(cfg)
    if name not in provs:
        return False, f"Провайдер «{name}» не найден."
    if len(provs) == 1:
        return False, "Нельзя удалить единственного провайдера."
    path = Path(config_path)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        rng = _provider_block_range(lines, name)
        if rng is None:
            return False, f"Блок провайдера «{name}» не найден в config.yaml."
        del lines[rng[0]:rng[1]]
        remaining = [n for n in provs if n != name]
        note = ""
        if active(cfg) == name and remaining:
            _set_nested(lines, ["llm", "active_provider"], remaining[0])
            note = f" Активный: {remaining[0]}."
        elif active(cfg) == name:
            try:
                _set_nested(lines, ["llm", "active_provider"], "")
            except ValueError:
                pass
            note = " Провайдеров не осталось — плоский формат."
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except (ValueError, OSError) as exc:
        log.exception("llm_providers: не удалось удалить провайдера")
        return False, f"Не удалось удалить провайдера: {exc}"
    provs.pop(name, None)
    return True, f"Провайдер «{name}» удалён.{note}"


if __name__ == "__main__":
    import tempfile
    import yaml

    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "config.yaml"
        p.write_text(
            "llm:\n  active_provider: kimi\n  providers:\n    kimi:\n"
            "      base_url: \"https://api.kimi.ai/coding/v1\"\n"
            "      api_key_env: KIMI_API_KEY\n"
            "      fast_model: \"k3-256k\"\n"
            "      heavy_model: \"k3.1-pro\"\n"
            "      fast_reasoning_effort: \"low\"\n"
            "      heavy_reasoning_effort: \"high\"\n"
            "      max_tokens: 768\n"
            "      max_tokens_heavy: 1536\n"
            "    opencode-go:\n"
            "      base_url: \"\"\n"
            "      api_key_env: OPENCODE_API_KEY\n"
            "      fast_model: \"deepseek-v4-pro\"\n"
            "      heavy_model: \"deepseek-v4-pro\"\n"
            "  system_prompt: |\n    s\n",
            encoding="utf-8",
        )
        cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
        assert active(cfg) == "kimi"
        assert resolve(cfg)["fast_model"] == "k3-256k"
        assert set_model(cfg, p, "k3-new", "fast")[0]
        cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
        assert resolve(cfg)["fast_model"] == "k3-new"
        assert switch_provider(cfg, p, "opencode-go")[0]
        cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
        assert resolve(cfg)["fast_model"] == "deepseek-v4-pro"
        assert set_effort(cfg, p, "max", "heavy")[0]
        cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
        assert resolve(cfg)["heavy_reasoning_effort"] == "max"
        # add_provider: подключение нового провайдера как «/connect»
        ok, _ = add_provider(cfg, p, "anthropic", "https://api.anthropic.com/v1",
                             fast_model="claude-sonnet", api_key="sk-test")
        assert ok
        cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
        assert "anthropic" in providers(cfg)
        assert active(cfg) == "anthropic"
        assert resolve(cfg)["fast_model"] == "claude-sonnet"
        env = (p.parent / ".env").read_text(encoding="utf-8")
        assert "ANTHROPIC_API_KEY=" in env
        # update_provider: слияние полей, ключ только в .env
        ok, _ = update_provider(cfg, p, "anthropic",
                                fast_model="claude-opus", api_key="sk-upd")
        assert ok
        cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
        assert providers(cfg)["anthropic"]["fast_model"] == "claude-opus"
        assert providers(cfg)["anthropic"]["api_key_env"] == "ANTHROPIC_API_KEY"
        assert "sk-upd" not in p.read_text(encoding="utf-8")
        assert "ANTHROPIC_API_KEY=sk-upd" in (p.parent / ".env").read_text(encoding="utf-8")
        assert active(cfg) == "anthropic"   # активный не менялся
        # remove_provider: блок удалён, активный переключен
        ok, _ = remove_provider(cfg, p, "anthropic")
        assert ok
        cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
        assert "anthropic" not in providers(cfg)
        assert active(cfg) == "kimi"
        assert "anthropic" not in p.read_text(encoding="utf-8")
    print("LLM_PROVIDERS OK")
