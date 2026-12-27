"""Скрытный оверлей-чат Рафаила (Windows, локально, без веб-сервера).

Референсы: чистый чат уровня Claude + скрытность cluely.
- Frameless overlay поверх всех окон, tool-окно (нет в панели задач и Alt-Tab).
- WDA_EXCLUDEFROMCAPTURE: окно не попадает на скриншоты, в OBS и демонстрацию экрана.
- Глобальный хоткей Ctrl+Alt+Space (или Ctrl+Alt+R) — показать/скрыть; Esc — мгновенное скрытие.
- Quick actions (в духе Cluely «Default Actions»): «Что ответить?», «Резюме»,
  «Продолжить», «Фактчек» — готовые контекстные запросы одним кликом.
- Ctrl+Enter в поле ввода — Assist (мгновенный ответ по контексту, префикс
  [assist]); Enter — обычный вопрос.
- «—» в шапке — скрыть окно (сессия продолжается); ✕ — закрыть процесс.
- Watchdog: если мост (Рафаил) недоступен дольше BRIDGE_DEAD_QUIT_SEC —
  оверлей закрывается сам, чтобы не остаться сиротой без кнопки закрытия.
- Единственный чат Рафаилы (2026-11-14): заменил встроенный стелс-чат.
  События (голосовые запросы, ответы, сообщения Кими) читает из общей
  истории /history?since=N; свои реплики пишет туда же (chat_history.jsonl).
- Диалог с мозгом через relay: POST /ask -> ответ придёт через /history.

Запуск: python -m ui.stealth_overlay   (или start_overlay.bat)
"""
from __future__ import annotations

import ctypes
import json
import logging
import sys
import time
import urllib.request
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFrame,
                             QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                             QListWidget, QListWidgetItem, QMessageBox,
                             QPushButton, QSlider, QStackedWidget, QTextBrowser,
                             QToolButton, QVBoxLayout, QWidget)

# импорт проектных модулей (llm_providers — общий код CLI/UI)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import llm_providers  # noqa: E402
import settings  # noqa: E402
from .icons import make as make_icon  # noqa: E402

LOG_PATH = Path(__file__).resolve().parent.parent / "logs" / "overlay.log"
log = logging.getLogger("rafail.overlay_ui")

BASE = "http://127.0.0.1:47352"
VK_SPACE = 0x20
WDA_EXCLUDEFROMCAPTURE = 0x11

# watchdog: столько секунд без моста — оверлей закрывается сам.
# Перезапуск Рафаилы занимает ~10 сек, запас взят с большим отступом.
BRIDGE_DEAD_WARN_POLLS = 20    # 20 × 0.5 с = 10 с — предупреждение в статусе
BRIDGE_DEAD_QUIT_POLLS = 120   # 60 с — авто-закрытие

# Дизайн «Владыка Мудрости» (Raphael, Tensura): глубокая космическая синева,
# спектральный циан (мана/данные), сдержанно и тихо — оверлей остаётся скрытным.
# Служебные маркеры (Анализ:/Отчёт:/…) подсвечиваются цианом в чате.
DARK = """
QWidget { background: #0e1117; color: #d6dbe8; font-size: 13px;
          font-family: "Segoe UI", Arial; }
QTextBrowser { background: #0a0d13; border: 1px solid #232a38;
               border-radius: 8px; padding: 6px; }
QLineEdit { background: #0a0d13; border: 1px solid #232a38; border-radius: 8px;
            padding: 6px 8px; color: #d6dbe8; }
QLineEdit:focus { border-color: #4f8df7; }
QComboBox { background: #0a0d13; border: 1px solid #232a38; border-radius: 6px;
            padding: 3px 6px; color: #d6dbe8; }
QComboBox QAbstractItemView { background: #12161f; color: #d6dbe8;
                              border: 1px solid #232a38;
                              selection-background-color: #1b2438; }
QSlider::groove:horizontal { height: 3px; background: #232a38; }
QSlider::handle:horizontal { width: 10px; margin: -5px 0; border-radius: 5px;
                             background: #4f8df7; }
QLabel#status { color: #7d8699; font-size: 11px; }
QLabel#title { color: #7dd3fc; font-size: 11px; letter-spacing: 2px; }
QLabel#grip { color: #3d4a63; font-size: 13px; }
QFrame#bar { border-bottom: 1px solid #232a38;
             background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                         stop:0 #0e1117, stop:1 #101b33); }
QToolButton#close { border: none; color: #7d8699; font-size: 13px; }
QToolButton#close:hover { color: #ff6b6b; }
QToolButton#hide { border: none; color: #7d8699; font-size: 13px; }
QToolButton#hide:hover { color: #d6dbe8; }
QPushButton#quick { background: #0a0d13; border: 1px solid #232a38;
                    border-radius: 6px; padding: 4px 7px; font-size: 11px;
                    color: #aeb6c6; }
QPushButton#quick:hover { border-color: #4f8df7; color: #e6eaf2; }
QPushButton#quick:checked { background: #16203a; border-color: #4f8df7;
                            color: #7dd3fc; }
QToolButton#tab { background: transparent; border: 1px solid transparent;
                  border-radius: 6px; padding: 3px 8px; font-size: 11px;
                  color: #aeb6c6; }
QToolButton#tab:hover { border-color: #232a38; color: #e6eaf2; }
QToolButton#tab:checked { background: #16203a; border-color: #4f8df7;
                          color: #7dd3fc; }
QCheckBox { color: #d6dbe8; spacing: 6px; }
QCheckBox::indicator { width: 15px; height: 15px; border: 1px solid #3d4a63;
                       border-radius: 4px; background: #0a0d13; }
QCheckBox::indicator:hover { border-color: #4f8df7; }
QCheckBox::indicator:checked { background: #16203a; border-color: #4f8df7; }
"""

try:
    user32 = ctypes.windll.user32
except AttributeError:  # не Windows — макет запускается, но без скрытности
    user32 = None


def _post(path: str, payload: dict) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=3) as r:
        return json.loads(r.read().decode("utf-8"))


def _get(path: str) -> dict:
    with urllib.request.urlopen(BASE + path, timeout=3) as r:
        return json.loads(r.read().decode("utf-8"))


# Префикс Assist-режима: мозг понимает его как «мгновенный контекстный ответ»
# (по последнему разговору + экрану), а не обычный вопрос. Аналог Cluely
# «Assist» по Cmd/Ctrl+Enter.
ASSIST_PREFIX = "[assist] "

# Quick actions (Default Actions в терминах Cluely): кнопка -> готовый промпт.
# Лейбл короткий (показывается в истории), payload — полный текст для мозга.
QUICK_ACTIONS = [
    ("Что ответить?",
     "Что мне сейчас ответить? Дай один конкретный вариант по последнему "
     "разговору и экрану."),
    ("Резюме",
     "Сделай краткое резюме текущего разговора: 2–3 пункта по сути."),
    ("Продолжить",
     "Какие уточняющие вопросы задать дальше, чтобы продолжить разговор?"),
    ("Фактчек",
     "Проверь факты из последнего разговора: что подтверждено, а что под "
     "вопросом?"),
]

# Служебные маркеры Рафаила (SPECKA §4) — подсвечиваются цианом в чате.
MARKERS = ("Недостаточно данных", "Анализ", "Отчёт", "Принято", "Рекомендация")


class AssistLineEdit(QLineEdit):
    """Enter — обычный вопрос; Ctrl+Enter — Assist (мгновенный ответ по контексту)."""

    assist_submitted = pyqtSignal(str)

    def keyPressEvent(self, event):
        if (event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                and event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            text = self.text().strip()
            if text:
                self.assist_submitted.emit(text)
            event.accept()
            return
        super().keyPressEvent(event)


class ProvidersWidget(QWidget):
    """Вкладка «Провайдеры»: список из config.yaml + форма добавить/изменить/
    удалить (имя, base_url, fast/heavy модель, ключ). Тот же код, что и
    команда «подключи провайдера …» (llm_providers) — CLI и UI не расходятся.
    Ключ пишется только в .env как <ИМЯ>_API_KEY, в config.yaml не попадает."""

    def __init__(self):
        super().__init__()
        self._config_path = Path(__file__).resolve().parent.parent / "config.yaml"
        self._editing: str | None = None   # имя редактируемого провайдера
        self._preset_name: str | None = None  # выбранный шаблон (None = вручную)
        self._build()
        self.reload()

    # --- данные ---
    def _cfg(self) -> dict:
        try:
            import yaml
            return yaml.safe_load(
                self._config_path.read_text(encoding="utf-8")) or {}
        except Exception:
            return {}

    def _provs(self, cfg: dict) -> dict:
        return (cfg.get("llm", {}) or {}).get("providers", {}) or {}

    def _env_name_for(self, name: str) -> str:
        import re
        return re.sub(r"[^A-Z0-9]", "_", name.upper()) + "_API_KEY"

    def _ask_brain_switch(self, name: str):
        """Заставить мозг перечитать LLM: штатная команда смены провайдера."""
        try:
            _post("/ask", {"text": f"смени провайдера на {name}"})
        except Exception as exc:
            self.msg.setText(f"сохранено, но мозг не уведомлён: {type(exc).__name__}")

    # --- интерфейс ---
    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 0)
        lay.setSpacing(6)

        # Шаблоны «одним кликом»: DeepSeek/OpenAI/Ollama/LM Studio — без ручного
        # ввода base_url/моделей. «— вручную —» = обычная форма.
        pr = QHBoxLayout()
        pr.setSpacing(4)
        pr.addWidget(QLabel("шаблон"))
        self.preset_combo = QComboBox()
        self.preset_combo.addItem("— вручную —", None)
        for n in llm_providers.list_presets():
            self.preset_combo.addItem(llm_providers.preset(n)["label"], n)
        pr.addWidget(self.preset_combo, 1)
        lay.addLayout(pr)

        self.list = QListWidget()
        self.list.setMaximumHeight(150)
        self.list.itemSelectionChanged.connect(self._on_select)
        lay.addWidget(self.list)

        btns = QHBoxLayout()
        btns.setSpacing(4)
        for label, handler, tip in (
                ("Добавить", self._new, "Новый провайдер"),
                ("Изменить", self._edit, "Изменить провайдера"),
                ("Активировать", self._activate, "Сделать активным"),
                ("Удалить", self._delete, "Удалить провайдера")):
            b = QPushButton(label)
            b.setObjectName("quick")
            b.setToolTip(tip)
            b.clicked.connect(handler)
            btns.addWidget(b)
        lay.addLayout(btns)

        def field(prompt: str, password: bool = False) -> QLineEdit:
            row = QHBoxLayout()
            row.setSpacing(4)
            row.addWidget(QLabel(prompt))
            e = QLineEdit()
            if password:
                e.setEchoMode(QLineEdit.EchoMode.Password)
            row.addWidget(e, 1)
            lay.addLayout(row)
            return e

        self.f_name = field("Имя")
        self.f_url = field("Адрес API")
        # модель — редактируемый комбо: список доступных моделей endpoint'а
        # (кнопка «список»), но можно вписать и вручную, если список не достался.
        mrow = QHBoxLayout()
        mrow.setSpacing(4)
        mrow.addWidget(QLabel("Модель"))
        self.f_fast = QComboBox()
        self.f_fast.setEditable(True)
        self.f_fast.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.f_fast.setPlaceholderText("выбери или впиши")
        mrow.addWidget(self.f_fast, 1)
        self.models_btn = QPushButton("список")
        self.models_btn.setObjectName("quick")
        self.models_btn.setToolTip("Загрузить список доступных моделей")
        self.models_btn.clicked.connect(self._load_models)
        mrow.addWidget(self.models_btn)
        lay.addLayout(mrow)
        self.f_heavy = field("Модель для сложных задач")
        self.f_key = field("API-ключ", password=True)
        self.f_key.setPlaceholderText("ключ сохранён — пусто не менять")
        self.env_hint = QLabel("")
        self.env_hint.setObjectName("status")
        lay.addWidget(self.env_hint)
        self.f_name.textChanged.connect(
            lambda t: self.env_hint.setText(
                f"ключ → .env: {self._env_name_for(t)}"))

        row = QHBoxLayout()
        row.setSpacing(4)
        save = QPushButton("Сохранить")
        save.setObjectName("quick")
        save.clicked.connect(self._save)
        cancel = QPushButton("Очистить")
        cancel.setObjectName("quick")
        cancel.clicked.connect(self._new)
        test = QPushButton("Проверить")
        test.setObjectName("quick")
        test.setToolTip("Проверить соединение с endpoint (запрос max_tokens=1)")
        test.clicked.connect(self._test)
        row.addWidget(save)
        row.addWidget(cancel)
        row.addWidget(test)
        row.addStretch(1)
        lay.addLayout(row)

        self.msg = QLabel("изменения пишутся сразу в config.yaml и .env")
        self.msg.setObjectName("status")
        self.msg.setWordWrap(True)
        lay.addWidget(self.msg)
        lay.addStretch(1)

        # подключаем сигнал шаблона последним: все поля формы уже созданы
        self.preset_combo.currentIndexChanged.connect(self._on_preset)

    def reload(self):
        cfg = self._cfg()
        provs = self._provs(cfg)
        act = llm_providers.active(cfg)
        self.list.clear()
        for n in sorted(provs):
            p = provs[n]
            mark = "★ " if n == act else ""
            item = QListWidgetItem(
                f"{mark}{n} — {p.get('fast_model') or '—'} / {p.get('heavy_model') or '—'}")
            item.setData(Qt.ItemDataRole.UserRole, n)
            self.list.addItem(item)
        if not provs:
            self.list.addItem("(провайдеры не заданы — добавь первый)")

    def _selected_name(self) -> str | None:
        items = self.list.selectedItems()
        return items[0].data(Qt.ItemDataRole.UserRole) if items else None

    def _on_select(self):
        pass   # выбор ничего не меняет — форму заполняет «Изменить»

    def _on_preset(self, index):
        name = self.preset_combo.itemData(index)
        self._preset_name = name
        if not name:
            self._new()
            return
        p = llm_providers.preset(name)
        self._editing = None
        self.f_name.setText(name)
        self.f_name.setEnabled(False)   # имя шаблона не меняем
        self.f_url.setText(p["base_url"])
        self.f_fast.setCurrentText(p.get("fast_model") or "")
        self.f_heavy.setText(p.get("heavy_model") or "")
        needs_key = p.get("needs_key", True)
        self.f_key.setEnabled(needs_key)
        self.f_key.clear()
        self.f_key.setPlaceholderText(
            "вставь ключ" if needs_key else "ключ не нужен (локально)")
        self.env_hint.setText(f"шаблон «{p['label']}»: {p.get('hint', '')}")

    def _key_for(self, env_name: str) -> str:
        """Ключ из окружения/.env по имени переменной (для теста соединения)."""
        if not env_name:
            return ""
        import os
        v = os.environ.get(env_name)
        if v:
            return v
        try:
            from dotenv import dotenv_values
            return (dotenv_values(self._config_path.parent / ".env")
                    .get(env_name, "") or "")
        except Exception:
            return ""

    def _load_models(self):
        """Загрузить список доступных моделей endpoint'а в комбо «модель»."""
        url = self.f_url.text().strip()
        key = self.f_key.text().strip()
        if not key:
            name = self.f_name.text().strip()
            p = self._provs(self._cfg()).get(name, {}) if name else {}
            env = p.get("api_key_env") or (self._env_name_for(name) if name else "")
            key = self._key_for(env)
        if not url:
            self.msg.setText("сначала укажи адрес API")
            return
        self.models_btn.setEnabled(False)
        self.msg.setText("загружаю список моделей…")
        QApplication.processEvents()
        ok, ids = llm_providers.list_models(url, key)
        self.models_btn.setEnabled(True)
        if not ok or not ids:
            self.msg.setText("✗ не удалось получить список моделей")
            return
        cur = self.f_fast.currentText()
        self.f_fast.clear()
        self.f_fast.addItems(ids)
        if cur and cur in ids:
            self.f_fast.setCurrentText(cur)
        self.msg.setText(f"✓ моделей: {len(ids)}")

    def _test(self):
        """Проверка соединения с текущей формой (endpoint + модель)."""
        url = self.f_url.text().strip()
        fast = self.f_fast.currentText().strip()
        key = self.f_key.text().strip()
        if not key:
            name = self.f_name.text().strip()
            p = self._provs(self._cfg()).get(name, {}) if name else {}
            env = p.get("api_key_env") or (self._env_name_for(name) if name else "")
            key = self._key_for(env)
        if not url:
            self.msg.setText("base_url не указан")
            return
        if not fast:
            self.msg.setText("модель не указана")
            return
        self.msg.setText("проверка соединения…")
        QApplication.processEvents()
        ok, text = llm_providers.test_connection(url, key, fast)
        self.msg.setText(("✓ " if ok else "✗ ") + text)

    # --- действия ---
    def _new(self):
        self._editing = None
        self._preset_name = None
        for e in (self.f_name, self.f_url, self.f_heavy, self.f_key):
            e.clear()
        self.f_fast.clear()
        self.f_fast.clearEditText()
        self.f_name.setEnabled(True)
        self.f_key.setEnabled(True)
        self.f_key.setPlaceholderText("оставь пустым — не менять")
        self.preset_combo.blockSignals(True)
        self.preset_combo.setCurrentIndex(0)
        self.preset_combo.blockSignals(False)
        self.msg.setText("новый провайдер — заполни поля и «Сохранить»")

    def _edit(self):
        name = self._selected_name()
        if not name:
            self.msg.setText("выбери провайдера в списке")
            return
        p = self._provs(self._cfg()).get(name, {})
        self._editing = name
        self._preset_name = None
        self.preset_combo.blockSignals(True)
        self.preset_combo.setCurrentIndex(0)
        self.preset_combo.blockSignals(False)
        self.f_name.setText(name)
        self.f_name.setEnabled(False)   # имя провайдера не переименовываем
        self.f_url.setText(p.get("base_url") or "")
        self.f_fast.setCurrentText(p.get("fast_model") or "")
        self.f_heavy.setText(p.get("heavy_model") or "")
        self.f_key.setEnabled(True)
        self.f_key.setPlaceholderText("оставь пустым — не менять")
        self.f_key.clear()
        env = p.get("api_key_env") or self._env_name_for(name)
        self.env_hint.setText(f"ключ → .env: {env}")

    def _save(self):
        name = self.f_name.text().strip()
        url = self.f_url.text().strip()
        fast = self.f_fast.currentText().strip()
        heavy = self.f_heavy.text().strip()
        key = self.f_key.text().strip()
        if not name:
            self.msg.setText("имя не указано")
            return
        cfg = self._cfg()
        if self._preset_name and self._editing is None:
            # шаблон: connect_preset — слияние при повторе, как «/connect»
            ok, text = llm_providers.connect_preset(
                cfg, self._config_path, self._preset_name, api_key=key or None)
            if ok:
                self._ask_brain_switch(self._preset_name)
        elif self._editing is None:
            if not url:
                self.msg.setText("base_url не указан")
                return
            # тот же путь, что CLI «подключи провайдера …» (/connect)
            ok, text = llm_providers.add_provider(
                cfg, self._config_path, name, url,
                fast_model=fast or None, heavy_model=heavy or None,
                api_key=key or None)
            if ok:
                self._ask_brain_switch(name)
        else:
            ok, text = llm_providers.update_provider(
                cfg, self._config_path, name,
                base_url=url or None, fast_model=fast or None,
                heavy_model=heavy or None, api_key=key or None)
            if ok:
                self._ask_brain_switch(name)
        self.msg.setText(text)
        if ok:
            self._new()
            self.reload()

    def _activate(self):
        name = self._selected_name()
        if not name:
            self.msg.setText("выбери провайдера в списке")
            return
        cfg = self._cfg()
        ok, text = llm_providers.switch_provider(cfg, self._config_path, name)
        self.msg.setText(text)
        if ok:
            self._ask_brain_switch(name)
            self.reload()

    def _delete(self):
        name = self._selected_name()
        if not name:
            self.msg.setText("выбери провайдера в списке")
            return
        answer = QMessageBox.question(
            self, "Удалить провайдера",
            f"Удалить «{name}» из config.yaml?\nКлюч в .env останется (не трогаем секреты).")
        if answer != QMessageBox.StandardButton.Yes:
            return
        cfg = self._cfg()
        was_active = llm_providers.active(cfg) == name
        ok, text = llm_providers.remove_provider(cfg, self._config_path, name)
        self.msg.setText(text)
        if ok:
            self._new()
            self.reload()
            if was_active:
                rest = self._provs(self._cfg())
                if rest:
                    self._ask_brain_switch(sorted(rest)[0])


class SettingsWidget(QWidget):
    """Вкладка «Настройки»: переключатели/ползунки поверх config.yaml.

    Пишет через settings.apply_setting (валидация + сохранение) и шлёт мозгу
    «примени настройку <key> <value>» — живой эффект без перезапуска (main.py
    связывает brain.on_apply_setting с apply_setting).
    """

    # (key из settings.SETTING_PATHS, подпись)
    TOGGLES = [
        ("voice", "Голос (озвучка)"),
        ("proactive", "Проактивные советы"),
        ("wake", "Wake-слово «Рафаил»"),
        ("overlay", "Советы-оверлей"),
        ("sensors", "Рафаил активен (слух и зрение)"),
    ]

    def __init__(self):
        super().__init__()
        self._config_path = Path(__file__).resolve().parent.parent / "config.yaml"
        self._build()
        self.reload()

    def _cfg(self) -> dict:
        import yaml
        try:
            return yaml.safe_load(
                self._config_path.read_text(encoding="utf-8")) or {}
        except Exception:
            return {}

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 0)
        lay.setSpacing(6)

        self.checks: dict[str, QCheckBox] = {}
        for key, label in self.TOGGLES:
            c = QCheckBox(label)
            c.stateChanged.connect(lambda _s, k=key: self._toggle(k))
            self.checks[key] = c
            lay.addWidget(c)

        lay.addSpacing(2)
        sep = QFrame()
        sep.setObjectName("bar")
        sep.setFrameShape(QFrame.Shape.HLine)
        lay.addWidget(sep)
        lay.addSpacing(2)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        grid.setColumnStretch(1, 1)
        self.speed = self._slider_row(
            grid, 0, "Скорость голоса", 75, 150, 105, 5, lambda x: f"×{x / 100:.2f}")
        self.volume = self._slider_row(
            grid, 1, "Громкость", 0, 150, 40, 5, lambda x: f"{x}%")
        lay.addLayout(grid)

        self.speed.sliderReleased.connect(
            lambda: self._num("voice_speed", self.speed.value() / 100.0))
        self.volume.sliderReleased.connect(
            lambda: self._num("voice_volume", self.volume.value() / 100.0))

        self.msg = QLabel("настройки пишутся в config.yaml и применяются живьём")
        self.msg.setObjectName("status")
        self.msg.setWordWrap(True)
        lay.addWidget(self.msg)
        lay.addStretch(1)

    def _slider_row(self, grid, row, label, lo, hi, val, step, fmt):
        grid.addWidget(QLabel(label), row, 0)
        s = QSlider(Qt.Orientation.Horizontal)
        s.setRange(lo, hi)
        s.setValue(val)
        s.setSingleStep(step)
        grid.addWidget(s, row, 1)
        v = QLabel(fmt(val))
        v.setObjectName("status")
        v.setMinimumWidth(40)
        grid.addWidget(v, row, 2)
        s.valueChanged.connect(lambda x, f=fmt, vl=v: vl.setText(f(x)))
        return s

    def reload(self):
        cfg = self._cfg()
        vals = {
            "voice": cfg.get("output", {}).get("voice", {}).get("enabled", True),
            "proactive": cfg.get("proactivity", {}).get("enabled", True),
            "wake": cfg.get("sensors", {}).get("wake", {}).get("enabled", True),
            "overlay": cfg.get("output", {}).get("overlay", {}).get("tips_enabled", True),
            "sensors": cfg.get("assistant_enabled", True),
        }
        for key, c in self.checks.items():
            c.blockSignals(True)
            c.setChecked(bool(vals.get(key, True)))
            c.blockSignals(False)
        v = cfg.get("output", {}).get("voice", {})
        self.speed.setValue(int(round(float(v.get("speed", 1.05)) * 100)))
        self.volume.setValue(int(round(float(v.get("volume", 0.4)) * 100)))

    # --- действия ---
    def _toggle(self, key):
        self._apply(key, "true" if self.checks[key].isChecked() else "false")

    def _num(self, key, value):
        self._apply(key, f"{value:.2f}")

    def _apply(self, key, value_str):
        cfg = self._cfg()
        try:
            if key in ("voice_speed", "voice_volume"):
                settings.apply_setting(cfg, self._config_path, key, float(value_str))
            else:
                settings.apply_setting(cfg, self._config_path, key, value_str == "true")
        except Exception as exc:
            self.msg.setText(f"не сохранилось: {exc}")
            return
        try:
            _post("/ask", {"text": f"примени настройку {key} {value_str}"})
            self.msg.setText("применено")
        except Exception:
            self.msg.setText("сохранено (мозг недоступен — применится при запуске)")


class StealthOverlay(QWidget):
    def __init__(self):
        super().__init__()
        self._seen = 0
        self._drag = None
        self._dead_polls = 0   # подряд идущие неудачные опросы моста
        self._history_shown = False  # история уже показана пользователю
        self.setWindowTitle("Рафаил")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.WindowStaysOnTopHint
                            | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.resize(380, 520)
        screen = QApplication.primaryScreen().availableGeometry()
        self.move(screen.right() - self.width() - 24, screen.top() + 48)
        self.setStyleSheet(DARK)
        self._build()
        self._restore_history()   # общая история с чат-панелью (memory/chat_history.jsonl)

        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._poll)
        self._timer.start()

        QShortcut(QKeySequence("Esc"), self, activated=self.hide)
        self._hotkey_down = False
        if user32 is not None:
            self._hotkey_timer = QTimer(self)
            self._hotkey_timer.setInterval(120)
            self._hotkey_timer.timeout.connect(self._poll_hotkey)
            self._hotkey_timer.start()

    # --- интерфейс ---
    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 6, 8, 8)
        root.setSpacing(6)

        bar = QFrame()
        bar.setObjectName("bar")
        bar_l = QHBoxLayout(bar)
        bar_l.setContentsMargins(2, 0, 2, 4)
        grip = QLabel("⠿")
        grip.setObjectName("grip")
        grip.setToolTip("Перетащить окно")
        bar_l.addWidget(grip)
        sigil = QLabel()
        sigil.setPixmap(make_icon("crystal", "#7dd3fc", 16).pixmap(16, 16))
        sigil.setToolTip("Рафаил · Владыка Мудрости")
        bar_l.addWidget(sigil)
        title = QLabel("РАФАИЛ")
        title.setObjectName("title")
        bar_l.addWidget(title)
        bar_l.addStretch(1)
        hide_btn = QToolButton()
        hide_btn.setObjectName("hide")
        hide_btn.setText("—")
        hide_btn.setFixedSize(20, 20)
        hide_btn.setAutoRaise(True)
        hide_btn.setToolTip("Скрыть окно (сессия продолжается)")
        hide_btn.clicked.connect(self.hide)
        bar_l.addWidget(hide_btn)
        close_btn = QToolButton()
        close_btn.setObjectName("close")
        close_btn.setText("✕")
        close_btn.setFixedSize(20, 20)
        close_btn.setAutoRaise(True)
        close_btn.setToolTip("Закрыть чат (процесс завершится)")
        close_btn.clicked.connect(self._quit)
        bar_l.addWidget(close_btn)
        root.addWidget(bar)

        # таб-бар: чат / провайдеры / настройки (сегментированный, с иконками)
        tabs_row = QHBoxLayout()
        tabs_row.setSpacing(4)

        def tab_button(name, label, index):
            b = QToolButton()
            b.setText(label)
            b.setIcon(make_icon(name, "#aeb6c6", 15))
            b.setObjectName("tab")
            b.setCheckable(True)
            b.setAutoRaise(True)
            b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            b.clicked.connect(lambda _=False, i=index: self._switch_tab(i))
            return b

        self.tab_chat = tab_button("chat", "чат", 0)
        self.tab_chat.setChecked(True)
        self.tab_prov = tab_button("swap", "провайдеры", 1)
        self.tab_settings = tab_button("sliders", "настройки", 2)
        tabs_row.addWidget(self.tab_chat)
        tabs_row.addWidget(self.tab_prov)
        tabs_row.addWidget(self.tab_settings)
        tabs_row.addStretch(1)
        root.addLayout(tabs_row)

        # страницы: 0 — чат, 1 — провайдеры, 2 — настройки
        self.tabs = QStackedWidget()
        root.addWidget(self.tabs, 1)
        chat_page = QWidget()
        chat_lay = QVBoxLayout(chat_page)
        chat_lay.setContentsMargins(0, 0, 0, 0)
        chat_lay.setSpacing(6)
        self.tabs.addWidget(chat_page)

        self.history = QTextBrowser()
        chat_lay.addWidget(self.history, 1)

        # Quick actions (Default Actions в духе Cluely): готовые контекстные
        # запросы одним кликом, без набора текста.
        quick = QHBoxLayout()
        quick.setSpacing(4)
        for label, payload in QUICK_ACTIONS:
            btn = QPushButton(label)
            btn.setObjectName("quick")
            btn.setToolTip(payload)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(
                lambda _=False, l=label, p=payload: self._quick(p, l))
            quick.addWidget(btn)
        quick.addStretch(1)
        chat_lay.addLayout(quick)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.input = AssistLineEdit()
        self.input.setPlaceholderText("Спроси Рафаила")
        self.input.setToolTip("Enter — отправить · Ctrl+Enter — Assist")
        self.input.returnPressed.connect(self._send)
        self.input.assist_submitted.connect(self._assist)
        row.addWidget(self.input, 1)
        chat_lay.addLayout(row)

        self.providers_page = ProvidersWidget()
        self.tabs.addWidget(self.providers_page)
        self.settings_page = SettingsWidget()
        self.tabs.addWidget(self.settings_page)

    def _switch_tab(self, index: int):
        self.tabs.setCurrentIndex(index)
        self.tab_chat.setChecked(index == 0)
        self.tab_prov.setChecked(index == 1)
        self.tab_settings.setChecked(index == 2)
        # активная вкладка — циановая иконка, остальные приглушённые
        self.tab_chat.setIcon(make_icon("chat", "#7dd3fc" if index == 0 else "#aeb6c6", 15))
        self.tab_prov.setIcon(make_icon("swap", "#7dd3fc" if index == 1 else "#aeb6c6", 15))
        self.tab_settings.setIcon(
            make_icon("sliders", "#7dd3fc" if index == 2 else "#aeb6c6", 15))
        if index == 1:
            self.providers_page.reload()
        elif index == 2:
            self.settings_page.reload()

    def _send(self):
        text = self.input.text().strip()
        if not text:
            return
        self._submit(text)

    def _assist(self, text):
        """Ctrl+Enter: мгновенный контекстный ответ (префикс [assist])."""
        self._submit(text, assist=True)

    def _quick(self, payload: str, label: str):
        """Quick action: показать короткую метку, отправить полный промпт."""
        self._submit(payload, display="⚡ " + label, assist=True)

    def _submit(self, text: str, display: str | None = None, assist: bool = False):
        payload = (ASSIST_PREFIX + text) if assist else text
        self.input.clear()
        self._append("Я", display if display is not None else text)
        self._seen += 1   # свою реплику уже записали сами — не показывать повторно
        try:
            _post("/ask", {"text": payload})
        except Exception as exc:
            log.info("отправить не удалось: %s", type(exc).__name__)

    def _poll(self):
        """Новые строки общей истории чата (голос, ответы, Кими, свои реплики)."""
        try:
            box = _get(f"/history?since={self._seen}")
            self._dead_polls = 0
        except Exception as exc:
            self._dead_polls += 1
            if self._dead_polls >= BRIDGE_DEAD_QUIT_POLLS:
                log.info("мост недоступен %d сек подряд — оверлей закрывается сам",
                         self._dead_polls // 2)
                self._quit()
                return
            if self._dead_polls >= BRIDGE_DEAD_WARN_POLLS:
                log.info("мост: нет связи %d с", self._dead_polls // 2)
            return
        if box["total"] < self._seen:   # ротация файла (500 -> 300 строк)
            self._seen = 0
        # при первом успешном опросе показываем историю, если ещё не показана
        if not self._history_shown and box["total"] > 0:
            # показать последние 60 строк из текущей истории
            for item in box["items"][-60:]:
                self._append_render(item.get("who", "?"), item.get("text", ""))
            self._history_shown = True
        elif self._history_shown:
            for item in box["items"]:
                self._append_render(item.get("who", "?"), item.get("text", ""))
        self._seen = box["total"]

    def _history_path(self) -> Path:
        d = Path(__file__).resolve().parent.parent / "memory"
        d.mkdir(exist_ok=True)
        return d / "chat_history.jsonl"

    def _restore_history(self):
        """Единая история чата: сбрасываем позицию, чтобы первый опрос
        /history?since=0 показал последние строки (раньше _seen ставился в
        длину файла — и история при старте не рендерилась вовсе)."""
        self._seen = 0

    def _append_render(self, who: str, text: str):
        """Только отрисовка (пришло из общей истории — файл уже записан)."""
        self._render(who, text)

    def _render(self, who: str, text: str):
        import re
        # Рафаил — циан «Владыки Мудрости», Кими — фиолет (внешний голос),
        # пользователь — светлый. Текст экранируется (HTML-инъекция из ответа
        # модели не должна рендериться в QTextBrowser).
        color = {"Рафаил": "#7dd3fc", "Кими": "#a78bfa"}.get(who, "#d6dbe8")
        body = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        body = body.replace(chr(10), "<br>")
        for m in MARKERS:
            body = re.sub(
                rf"(^|<br>|\s)({re.escape(m)}):",
                lambda mm: mm.group(1)
                + f'<span style="color:#7dd3fc"><b>{m}:</b></span>',
                body)
        self.history.append(
            f'<span style="color:{color}"><b>{who}:</b></span> {body}')
        self.history.verticalScrollBar().setValue(
            self.history.verticalScrollBar().maximum())

    def _append(self, who: str, text: str):
        self._render(who, text)
        try:
            path = self._history_path()
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"who": who, "text": text, "ts": time.time()},
                                   ensure_ascii=False) + "\n")
        except Exception:
            pass   # история — удобство, не миссия

    # --- скрытность ---
    def _apply_stealth(self):
        if user32 is None or not self.winId():
            return
        hwnd = int(self.winId())
        ok = user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
        got = user32.GetWindowDisplayAffinity(hwnd)
        log.info("WDA_EXCLUDEFROMCAPTURE: set=%s get=0x%x", bool(ok), got)

    def showEvent(self, event):
        super().showEvent(event)
        self._apply_stealth()

    def toggle(self):
        if self.isVisible():
            self.hide()
        else:
            self.show()
            self.raise_()
            self.activateWindow()
            self.input.setFocus()

    def _poll_hotkey(self):
        # PyQt6 6.12: любой обработчик windows_generic_MSG (nativeEvent/
        # nativeEventFilter) падает с access violation при show — поэтому
        # хоткей опрашиваем через GetAsyncKeyState.
        # Ctrl+Alt+Space или Ctrl+Alt+R (наследие стелс-чата) — показать/скрыть.
        if user32 is None:
            return
        ctrl = user32.GetAsyncKeyState(0x11) & 0x8000
        alt = user32.GetAsyncKeyState(0x12) & 0x8000
        down = bool(ctrl and alt and (
            user32.GetAsyncKeyState(VK_SPACE) & 0x8000
            or user32.GetAsyncKeyState(0x52) & 0x8000))   # R
        if down and not self._hotkey_down:
            self.toggle()
        self._hotkey_down = down

    # перетаскивание за шапку
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if self._drag is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag)
            event.accept()

    def mouseReleaseEvent(self, event):
        self._drag = None

    def _quit(self):
        log.info("оверлей закрывается по команде пользователя")
        QApplication.instance().quit()

    def closeEvent(self, event):
        # QuitOnLastWindowClosed(False): без явного quit процесс остался бы
        # жить невидимкой после закрытия окна.
        QApplication.instance().quit()
        super().closeEvent(event)


def main() -> int:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=LOG_PATH, level=logging.INFO,
                        format="%(asctime)s %(name)s %(message)s")
    log.info("overlay стартует, pid=%s", __import__("os").getpid())
    try:
        log.info("QApplication создаётся")
        app = QApplication(sys.argv)
        app.setQuitOnLastWindowClosed(False)
        log.info("StealthOverlay создаётся")
        win = StealthOverlay()
        log.info("StealthOverlay создан, показываю")
        win.show()
        log.info("окно показано, hwnd=%s", int(win.winId()))
        win._poll()
        code = app.exec()
        log.info("exec завершён с кодом %s", code)
        return code
    except Exception:
        log.exception("overlay упал")
        raise


if __name__ == "__main__":
    raise SystemExit(main())
