"""Тесты каталога PRESETS и connect_preset/test_connection (llm_providers).

Покрывают: подключение провайдера из шаблона «одним кликом», слияние при
повторном подключении (без потери усилий/max_tokens), локальные провайдеры
без ключа и лёгкую проверку соединения.
"""
from __future__ import annotations

import yaml


def _base_config() -> str:
    return (
        "llm:\n  active_provider: kimi\n  providers:\n    kimi:\n"
        "      base_url: \"https://api.kimi.ai/coding/v1\"\n"
        "      api_key_env: KIMI_API_KEY\n"
        "      fast_model: \"k3-256k\"\n      heavy_model: \"k3.1-pro\"\n"
        "      fast_reasoning_effort: \"low\"\n"
        "      heavy_reasoning_effort: \"high\"\n"
        "      max_tokens: 768\n      max_tokens_heavy: 1536\n"
        "  system_prompt: |\n    s\n"
    )


# --- каталог PRESETS ---

def test_presets_have_required_fields():
    import llm_providers
    for name in llm_providers.list_presets():
        p = llm_providers.preset(name)
        assert p is not None
        assert p["base_url"].startswith(("http://", "https://"))
        assert isinstance(p["needs_key"], bool)
        assert "label" in p and "hint" in p
    assert llm_providers.preset("DEEPSEEK")["base_url"] == "https://api.deepseek.com"
    assert llm_providers.preset("no-such") is None


# --- connect_preset ---

def test_connect_preset_new_provider(tmp_path):
    import llm_providers
    p = tmp_path / "config.yaml"
    p.write_text(_base_config(), encoding="utf-8")
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    ok, msg = llm_providers.connect_preset(cfg, p, "deepseek", api_key="sk-ds")
    assert ok, msg
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert "deepseek" in llm_providers.providers(cfg)
    assert llm_providers.active(cfg) == "deepseek"
    r = llm_providers.resolve(cfg)
    assert r["fast_model"] == "deepseek-chat"
    assert r["heavy_model"] == "deepseek-reasoner"
    # reasoning_effort не прописан — провайдер его не объявил
    assert r["supports_reasoning_effort"] is False
    # ключ в .env, не в config.yaml
    assert "DEEPSEEK_API_KEY=sk-ds" in (tmp_path / ".env").read_text(encoding="utf-8")
    assert "sk-ds" not in p.read_text(encoding="utf-8")


def test_connect_preset_local_without_key(tmp_path):
    import llm_providers
    p = tmp_path / "config.yaml"
    p.write_text(_base_config(), encoding="utf-8")
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    ok, msg = llm_providers.connect_preset(cfg, p, "ollama")
    assert ok, msg
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    r = llm_providers.resolve(cfg)
    assert r["base_url"] == "http://localhost:11434/v1"
    # локальному ключ не нужен — пустой ключ не ломает resolve/api_key
    assert llm_providers.api_key(cfg) == ""


def test_connect_preset_existing_merges(tmp_path):
    """Повторное подключение существующего провайдера не теряет усилия/max_tokens."""
    import llm_providers
    p = tmp_path / "config.yaml"
    p.write_text(_base_config(), encoding="utf-8")
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    ok, msg = llm_providers.connect_preset(cfg, p, "kimi", api_key="sk-new")
    assert ok, msg
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    kimi = llm_providers.providers(cfg)["kimi"]
    assert kimi["fast_reasoning_effort"] == "low"
    assert kimi["heavy_reasoning_effort"] == "high"
    assert kimi["max_tokens"] == 768
    assert kimi["max_tokens_heavy"] == 1536
    assert "KIMI_API_KEY=sk-new" in (tmp_path / ".env").read_text(encoding="utf-8")


def test_connect_preset_unknown(tmp_path):
    import llm_providers
    p = tmp_path / "config.yaml"
    p.write_text(_base_config(), encoding="utf-8")
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    ok, msg = llm_providers.connect_preset(cfg, p, "nope")
    assert not ok and "не найден" in msg


# --- test_connection ---

class _Resp:
    def __init__(self, status, body=None, ctype="application/json"):
        self.status_code = status
        self._body = body or {}
        self.headers = {"content-type": ctype}

    def json(self):
        return self._body


def test_test_connection_ok(monkeypatch):
    import requests
    import llm_providers
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp(200))
    ok, msg = llm_providers.test_connection("http://x/v1", "k", "m")
    assert ok and "OK" in msg


def test_test_connection_http_error_with_detail(monkeypatch):
    import requests
    import llm_providers
    monkeypatch.setattr(
        requests, "post",
        lambda *a, **k: _Resp(401, {"error": {"message": "bad key"}}))
    ok, msg = llm_providers.test_connection("http://x/v1", "k", "m")
    assert not ok and "401" in msg and "bad key" in msg


def test_test_connection_connection_error(monkeypatch):
    import requests
    import llm_providers
    def boom(*a, **k):
        raise requests.ConnectionError("refused")
    monkeypatch.setattr(requests, "post", boom)
    ok, msg = llm_providers.test_connection("http://x/v1", "k", "m")
    assert not ok and "соединения" in msg


def test_test_connection_invalid_input():
    import llm_providers
    ok, msg = llm_providers.test_connection("not-a-url", "k", "m")
    assert not ok and "http" in msg
    ok, msg = llm_providers.test_connection("http://x/v1", "k", "")
    assert not ok and "Модель" in msg


# --- list_models ---

def test_list_models_ok(monkeypatch):
    import requests
    import llm_providers
    monkeypatch.setattr(
        requests, "get",
        lambda *a, **k: _Resp(200, {"data": [{"id": "b"}, {"id": "a"}, {"id": "a"}]}))
    ok, ids = llm_providers.list_models("http://x/v1", "k")
    assert ok and ids == ["a", "b"]


def test_list_models_http_error(monkeypatch):
    import requests
    import llm_providers
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(401))
    ok, ids = llm_providers.list_models("http://x/v1", "k")
    assert not ok and ids == []


def test_list_models_connection_error(monkeypatch):
    import requests
    import llm_providers
    def boom(*a, **k):
        raise requests.ConnectionError("refused")
    monkeypatch.setattr(requests, "get", boom)
    ok, ids = llm_providers.list_models("http://x/v1", "k")
    assert not ok and ids == []


# --- защита от порчи config.yaml (ревью: 4 сценария) ---

def test_add_provider_existing_keeps_env(tmp_path):
    """Повторное подключение существующего провайдера пишет ключ в ЕГО api_key_env."""
    import llm_providers
    p = tmp_path / "config.yaml"
    p.write_text(
        "llm:\n  active_provider: kimi\n  providers:\n    kimi:\n"
        "      base_url: \"https://api.kimi.ai/coding/v1\"\n"
        "      api_key_env: KIMI_API_KEY\n"
        "      fast_model: \"k3-256k\"\n",
        encoding="utf-8")
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    ok, msg = llm_providers.add_provider(
        cfg, p, "kimi", "https://api.kimi.ai/coding/v1",
        fast_model="k3-new", api_key="sk-new")
    assert ok, msg
    env = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "KIMI_API_KEY=sk-new" in env
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    assert llm_providers.providers(cfg)["kimi"]["api_key_env"] == "KIMI_API_KEY"


def test_update_provider_preserves_custom_and_empty(tmp_path):
    """update_provider не теряет нестандартные ключи и пустые значения."""
    import llm_providers
    p = tmp_path / "config.yaml"
    p.write_text(
        "llm:\n  active_provider: kimi\n  providers:\n    kimi:\n"
        "      base_url: \"https://api.kimi.ai/coding/v1\"\n"
        "      api_key_env: KIMI_API_KEY\n"
        "      fast_model: \"k3\"\n"
        "      heavy_model: \"\"\n"
        "      timeout_sec: 30\n"
        "      extra_headers:\n        X-Org: acme\n",
        encoding="utf-8")
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    ok, msg = llm_providers.update_provider(cfg, p, "kimi", fast_model="k3-new")
    assert ok, msg
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    kimi = llm_providers.providers(cfg)["kimi"]
    assert kimi["fast_model"] == "k3-new"
    assert kimi.get("heavy_model") == ""           # пустое значение сохранено
    assert kimi.get("timeout_sec") == 30           # нестандартный ключ сохранён
    assert kimi.get("extra_headers") == {"X-Org": "acme"}


def test_remove_last_provider_refused(tmp_path):
    """Удаление единственного провайдера запрещено (иначе Рафаил не стартует)."""
    import llm_providers
    p = tmp_path / "config.yaml"
    p.write_text(
        "llm:\n  active_provider: kimi\n  providers:\n    kimi:\n"
        "      base_url: \"https://api.kimi.ai/coding/v1\"\n"
        "      api_key_env: KIMI_API_KEY\n"
        "      fast_model: \"k3\"\n",
        encoding="utf-8")
    cfg = yaml.safe_load(p.read_text(encoding="utf-8"))
    ok, msg = llm_providers.remove_provider(cfg, p, "kimi")
    assert not ok and "единственного" in msg
