"""Overlay Рафаила: frameless topmost полупрозрачное окно, невидимое для
захвата экрана (SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE=0x11)).

Горячие клавиши — поллинг GetAsyncKeyState по фронту нажатия
(WM_HOTKEY через nativeEvent не используем: PyQt6 падает на чтении MSG
во время show — обжёглись, см. git history):
  Ctrl+Alt+H — скрыть/показать мгновенно
  Ctrl+Alt+Y — «совет принят» (on_accepted, звонит в Qt-потоке)

Qt целиком живёт в одном потоке: QApplication создаётся там же, до любого
QObject. Извне общаемся через потокобезопасную очередь команд (poll 50 мс).
"""
from __future__ import annotations

import ctypes
import html
import logging
import queue as tqueue
import threading
import time
from pathlib import Path

import yaml
from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QIcon, QPixmap
from PyQt6.QtWidgets import (QApplication, QCheckBox, QDialog, QDoubleSpinBox,
                             QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMenu,
                             QPlainTextEdit, QPushButton, QSystemTrayIcon,
                             QTextBrowser, QVBoxLayout, QWidget)

log = logging.getLogger("rafail.overlay")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

WM_HOTKEY = 0x0312
WDA_EXCLUDEFROMCAPTURE = 0x11
MOD_CTRL, MOD_ALT, MOD_SHIFT = 0x0002, 0x0001, 0x0004
VK = {chr(c): c for c in range(ord("A"), ord("Z") + 1)}


def parse_hotkey(s: str) -> tuple[int, int]:
    """'Ctrl+Alt+H' -> (mods, vk)"""
    parts = [p.strip().lower() for p in s.split("+")]
    mods, key = 0, None
    for p in parts:
        if p == "ctrl":
            mods |= MOD_CTRL
        elif p == "alt":
            mods |= MOD_ALT
        elif p == "shift":
            mods |= MOD_SHIFT
        elif len(p) == 1 and p.upper() in VK:
            key = VK[p.upper()]
        else:
            raise ValueError(f"непонятная клавиша в hotkey: {s!r}")
    if key is None:
        raise ValueError(f"нет клавиши в hotkey: {s!r}")
    return mods, key


class _ChatWindow(QWidget):
    """Стелс-чат: полупрозрачное, WDA_EXCLUDEFROMCAPTURE. Ввод текста -> query_submitted."""

    query_submitted = pyqtSignal(str)
    closed = pyqtSignal()

    def __init__(self, opacity: float, history_lines: int, on_history=None):
        super().__init__()
        self._history_lines = history_lines
        self._drag_pos = None
        self._on_history = on_history   # callback(who, text) — персистентность
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.WindowStaysOnTopHint
                            | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setWindowOpacity(opacity)
        self.setMinimumSize(360, 320)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        header = QHBoxLayout()
        title = QLabel("Рафаил · стелс-чат (Ctrl+Alt+R)")
        title.setStyleSheet("color: #cfe8d5; font-weight: bold;")
        header.addWidget(title, stretch=1)
        close_btn = QPushButton("×")
        close_btn.setToolTip("Скрыть чат (Esc)")
        close_btn.setMaximumWidth(30)
        close_btn.clicked.connect(self.closed.emit)
        header.addWidget(close_btn)
        lay.addLayout(header)
        self.history = QTextBrowser()
        self.history.setStyleSheet(
            "background: rgba(10, 14, 12, 160); color: #cfe8d5;"
            "border: none; font-size: 11pt;")
        lay.addWidget(self.history, stretch=1)
        self.input = QLineEdit()
        self.input.setPlaceholderText("Спроси Рафаила… (Enter)")
        self.input.setStyleSheet(
            "background: rgba(10, 14, 12, 180); color: #e8f0e8;"
            "border: 1px solid rgba(120, 200, 150, 120);"
            "border-radius: 6px; padding: 6px; font-size: 11pt;")
        self.input.returnPressed.connect(self._submit)
        lay.addWidget(self.input)
        self.busy_label = QLabel("")
        self.busy_label.setStyleSheet("color: #8fa99a; font-size: 9pt;")
        lay.addWidget(self.busy_label)
        self.setStyleSheet(
            "background-color: rgba(18, 24, 20, 200);"
            "border: 1px solid rgba(120, 200, 150, 140);"
            "border-radius: 10px;")

    def _submit(self):
        text = self.input.text().strip()
        if text:
            self.add_message("Ты", text)
            self.query_submitted.emit(text)
        self.input.clear()

    # frameless без заголовка: таскаем за свободный край, Esc закрывает
    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._drag_pos is not None and e.buttons() & Qt.MouseButton.LeftButton:
            self.move(e.globalPosition().toPoint() - self._drag_pos)
            e.accept()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._drag_pos = None
        super().mouseReleaseEvent(e)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            self.closed.emit()
            return
        super().keyPressEvent(e)

    @staticmethod
    def _render_message(who: str, text: str) -> str:
        color = "#8fd0a8" if who == "Рафаил" else "#d8c98f"
        return (f'<span style="color:{color}"><b>{html.escape(who)}:</b></span> '
                + html.escape(text).replace("\n", "<br>"))

    def add_message_render_only(self, who: str, text: str):
        """Отрисовка без записи в историю (используется при загрузке)."""
        self.history.append(self._render_message(who, text))

    def add_message(self, who: str, text: str):
        self.history.append(self._render_message(who, text))
        if self._on_history is not None:
            self._on_history(who, text)
        doc = self.history.document()
        while doc.blockCount() > self._history_lines * 2:
            cursor = self.history.textCursor()
            cursor.movePosition(cursor.MoveOperation.Start)
            cursor.select(cursor.SelectionType.LineUnderCursor)
            cursor.removeSelectedText()
            cursor.deleteChar()

    def show_chat(self):
        self.show()
        self.raise_()
        self.input.setFocus()

    def set_stealth(self) -> bool:
        hwnd = int(self.winId())
        ok = ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
        got = ctypes.c_ulong(0)
        ctypes.windll.user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(got))
        log.info("chat WDA: set=%s get=0x%x", bool(ok), got.value)
        return bool(ok) and got.value == WDA_EXCLUDEFROMCAPTURE


class _SettingsDialog(QDialog):
    """Настройки применяются сразу и сохраняются в config.yaml."""

    def __init__(self, cfg: dict, on_settings):
        super().__init__()
        self.on_settings = on_settings
        self.setWindowTitle("Рафаил — настройки")
        self.setMinimumWidth(520)
        lay = QVBoxLayout(self)

        self.chk_active = QCheckBox("Слух и зрение")
        self.chk_proactive = QCheckBox("Проактивные советы")
        self.chk_wake = QCheckBox("Wake-слово «Рафаил»")
        self.chk_voice = QCheckBox("Голосовые ответы")
        self.chk_overlay = QCheckBox("Окно советов")
        self.chk_summary = QCheckBox("Итог после созвона")
        self.chk_facts = QCheckBox("Факты из итогов — в память")
        for checkbox in (self.chk_active, self.chk_proactive, self.chk_wake, self.chk_voice,
                         self.chk_overlay, self.chk_summary, self.chk_facts):
            lay.addWidget(checkbox)

        voice_cfg = cfg["output"]["voice"]
        form = QFormLayout()
        self.speed = QDoubleSpinBox()
        self.speed.setRange(0.75, 1.5)
        self.speed.setSingleStep(0.05)
        self.speed.setValue(float(voice_cfg.get("speed", 1.15)))
        form.addRow("Скорость голоса", self.speed)
        self.volume = QDoubleSpinBox()
        self.volume.setRange(0.0, 1.5)
        self.volume.setSingleStep(0.1)
        self.volume.setValue(float(voice_cfg.get("volume", 1.0)))
        form.addRow("Громкость", self.volume)
        lay.addLayout(form)
        self.metrics = QLabel("Метрики загружаются…")
        self.metrics.setWordWrap(True)
        lay.addWidget(self.metrics)

        lay.addWidget(QLabel("Триггеры через запятую (изменения применяются кнопкой):"))
        self.entities = QPlainTextEdit(", ".join(cfg["sensors"]["audio_watcher"]["entities"]))
        self.entities.setMaximumHeight(80)
        lay.addWidget(self.entities)
        save_entities = QPushButton("Сохранить триггеры")
        save_entities.clicked.connect(
            lambda: self.on_settings("entities", self.entities.toPlainText()))
        lay.addWidget(save_entities)

        buttons = QHBoxLayout()
        test_voice = QPushButton("Проверить голос")
        test_voice.clicked.connect(lambda: self.on_settings("test_voice", True))
        buttons.addWidget(test_voice)
        transcripts = QPushButton("Открыть расшифровки")
        transcripts.clicked.connect(lambda: self.on_settings("open_transcripts", True))
        buttons.addWidget(transcripts)
        lay.addLayout(buttons)
        self.btn_unload = QPushButton("Выгрузить локальную модель сейчас (GPU освободится)")
        lay.addWidget(self.btn_unload)

        self.chk_active.toggled.connect(lambda v: self.on_settings("sensors", v))
        self.chk_proactive.toggled.connect(lambda v: self.on_settings("proactive", v))
        self.chk_wake.toggled.connect(lambda v: self.on_settings("wake", v))
        self.chk_voice.toggled.connect(lambda v: self.on_settings("voice", v))
        self.chk_overlay.toggled.connect(lambda v: self.on_settings("overlay", v))
        self.chk_summary.toggled.connect(lambda v: self.on_settings("meeting_summary", v))
        self.chk_facts.toggled.connect(lambda v: self.on_settings("meeting_facts", v))
        self.speed.valueChanged.connect(lambda v: self.on_settings("voice_speed", v))
        self.volume.valueChanged.connect(lambda v: self.on_settings("voice_volume", v))
        self.btn_unload.clicked.connect(lambda: self.on_settings("unload_model", True))

    def sync_state(self, cfg: dict, sensors_on: bool, overlay_on: bool):
        values = ((self.chk_active, sensors_on),
                  (self.chk_proactive, cfg["proactivity"]["enabled"]),
                  (self.chk_wake, cfg["sensors"]["wake"]["enabled"]),
                  (self.chk_voice, cfg["output"]["voice"]["enabled"]),
                  (self.chk_overlay, overlay_on),
                  (self.chk_summary, cfg["sensors"]["telemost"].get("auto_summary", True)),
                  (self.chk_facts, cfg["sensors"]["telemost"].get("learn_facts", True)))
        for checkbox, value in values:
            checkbox.blockSignals(True)
            checkbox.setChecked(bool(value))
            checkbox.blockSignals(False)


class _TipWindow(QWidget):
    accepted = pyqtSignal()   # кнопка или Ctrl+Alt+Y
    dismissed = pyqtSignal()
    feedback = pyqtSignal(str)

    def __init__(self, show_sec: int):
        super().__init__()
        self._show_sec = show_sec
        self._visible = False
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint
                            | Qt.WindowType.WindowStaysOnTopHint
                            | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        self.label = QLabel("")
        self.label.setFont(QFont("Segoe UI", 11))
        self.label.setStyleSheet("color: #e8f0e8;")
        self.label.setWordWrap(True)
        self.setMaximumWidth(560)   # длинный совет не раздует окно за экран
        lay.addWidget(self.label)
        actions = QHBoxLayout()
        actions.addStretch(1)
        accepted_btn = QPushButton("Полезно")
        accepted_btn.clicked.connect(self.accepted.emit)
        actions.addWidget(accepted_btn)
        not_now_btn = QPushButton("Не сейчас")
        not_now_btn.clicked.connect(lambda: self.feedback.emit("not_now"))
        actions.addWidget(not_now_btn)
        wrong_btn = QPushButton("Неверно")
        wrong_btn.clicked.connect(lambda: self.feedback.emit("wrong"))
        actions.addWidget(wrong_btn)
        hide_btn = QPushButton("Скрыть")
        hide_btn.clicked.connect(self.dismissed.emit)
        self.dismissed.connect(self.hide_now)
        self.feedback.connect(self.hide_now)
        actions.addWidget(hide_btn)
        lay.addLayout(actions)
        self.setStyleSheet(
            "background-color: rgba(18, 24, 20, 185);"
            "border: 1px solid rgba(120, 200, 150, 140);"
            "border-radius: 8px;")
        self.adjustSize()
        self._place()

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide_now)

    def _place(self):
        screen = QApplication.primaryScreen().availableGeometry()
        self.move(screen.right() - self.width() - 16,
                  screen.bottom() - self.height() - 48)

    def show_tip(self, text: str, show_sec: int | None = None):
        self.label.setText(text)
        self.adjustSize()
        self._place()
        self.show()
        self.raise_()
        self._visible = True
        self._hide_timer.start(int((show_sec or self._show_sec) * 1000))
        log.info("совет на экране: %s", text[:80])

    def hide_now(self):
        self._hide_timer.stop()
        self.hide()
        self._visible = False

    def toggle(self):
        if self._visible:
            self.hide_now()
        else:
            self.show_tip(self.label.text() or "…")

    def set_stealth(self) -> bool:
        hwnd = int(self.winId())
        ok = ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
        got = ctypes.c_ulong(0)
        ctypes.windll.user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(got))
        log.info("WDA_EXCLUDEFROMCAPTURE: set=%s get=0x%x", bool(ok), got.value)
        return bool(ok) and got.value == WDA_EXCLUDEFROMCAPTURE


class _Bridge(QObject):
    """Объекты Qt живут только внутри Qt-потока."""
    tip = pyqtSignal(str, object)   # (text, show_sec | None)
    hide = pyqtSignal()
    accepted = pyqtSignal()
    chat_open = pyqtSignal(bool)    # show/hide
    chat_reply = pyqtSignal(str)    # текст ответа Рафаила
    chat_user = pyqtSignal(str)     # голосовой запрос тоже попадает в историю
    chat_busy = pyqtSignal(bool)


class StealthOverlay:
    """Потокобезопасная обёртка: Qt в отдругом потоке, команды — через очередь.

    В том же Qt-потоке живут: окно совета, трей, поллинг горячих клавиш.
    Callbacks (plain callables, звонят в Qt-потоке):
      on_accepted      Ctrl+Alt+Y — совет принят
      on_manual_hide   Ctrl+Alt+H скрыл видимый совет — «отклонён»
      on_mute          Ctrl+Alt+M / трей — мьют голоса и советов
      on_toggle_sensors  трей — старт/стоп сенсоров
      on_quit          трей — завершение
    """

    def __init__(self, cfg: dict | None = None):
        cfg = cfg or yaml.safe_load(open(PROJECT_ROOT / "config.yaml", encoding="utf-8"))
        self.cfg = cfg
        oc = cfg["output"]["overlay"]
        cc = cfg["output"].get("chat", {})
        tc = cfg.get("tray", {})
        self.enabled: bool = oc["enabled"]
        self.show_sec: int = oc["show_sec"]
        self.hk_toggle = oc["hotkey_toggle"]
        self.hk_done = oc["hotkey_done"]
        self.hk_mute = tc.get("hotkey_mute", "Ctrl+Alt+M")
        self.hk_chat = cc.get("hotkey", "Ctrl+Alt+R")
        self.chat_opacity: float = cc.get("opacity", 0.88)
        self.chat_history: int = cc.get("history_lines", 30)
        # с 2026-11-14 встроенный стелс-чат заменён standalone-оверлеем
        # (ui/stealth_overlay.py, мост /ask + /history): окно не создаётся,
        # события чата пишутся напрямую в общую историю chat_history.jsonl.
        self.chat_enabled: bool = cc.get("enabled", False)
        self.tray_enabled: bool = tc.get("enabled", True)
        self.on_accepted = None
        self.on_manual_hide = None
        self.on_feedback = None
        self.on_mute = None
        self.on_toggle_sensors = None
        self.on_quit = None
        self.on_settings = None          # (key, value) — главная петля применяет
        self.on_chat_query = None        # (text) — запрос из чата
        # при chat_enabled=False события чата (кто, текст) идут сюда —
        # по умолчанию — прямо в общую историю (читает оверлей-чат).
        self.on_chat_event = self._append_chat_history
        self.runtime_overlay_enabled = oc.get("tips_enabled", True)
        self._chat_open = False
        self._muted = False
        self._sensors_on = cfg.get("assistant_enabled", True)
        self._tray = None
        self._mute_action = None
        self._sensors_action = None
        self._status_action = None
        self._cmds: tqueue.Queue = tqueue.Queue(maxsize=1000)
        self._thread: threading.Thread | None = None
        self._started = threading.Event()
        self._win: _TipWindow | None = None  # только для чтения статуса из demo/тестов

    # --- трей ---
    @staticmethod
    def _tray_icon(color: str) -> QIcon:
        pm = QPixmap(16, 16)
        pm.fill(QColor(0, 0, 0, 0))
        from PyQt6.QtGui import QPainter
        p = QPainter(pm)
        p.setBrush(QColor(color))
        p.drawEllipse(2, 2, 12, 12)
        p.end()
        return QIcon(pm)

    def _toggle_mute(self):
        self._muted = not self._muted
        if self._mute_action is not None:
            self._mute_action.setText("Включить звук" if self._muted else "Без звука")
            self._tray.setIcon(self._tray_icon("#cc7733" if self._muted else "#77cc88"))
        log.info("мьют: %s", self._muted)
        if self.on_mute:
            self.on_mute(self._muted)

    @staticmethod
    def _chat_history_path() -> Path:
        d = PROJECT_ROOT / "memory"
        d.mkdir(exist_ok=True)
        return d / "chat_history.jsonl"

    def _read_chat_history(self) -> list[tuple[str, str]]:
        path = self._chat_history_path()
        if not path.exists():
            return []
        import json as _json
        lines = []
        for ln in path.read_text(encoding="utf-8").splitlines()[-self.chat_history:]:
            try:
                rec = _json.loads(ln)
                lines.append((rec["who"], rec["text"]))
            except Exception:
                continue
        return lines

    def _append_chat_history(self, who: str, text: str):
        import json as _json
        try:
            path = self._chat_history_path()
            with open(path, "a", encoding="utf-8") as f:
                f.write(_json.dumps({"who": who, "text": text, "ts": time.time()},
                                    ensure_ascii=False) + "\n")
            # ротация: файл растёт append-only с каждым советом и репликой
            lines = path.read_text(encoding="utf-8").splitlines()
            if len(lines) > 500:
                path.write_text("\n".join(lines[-300:]) + "\n", encoding="utf-8")
        except Exception:
            log.exception("не удалось записать историю чата")

    def _toggle_chat_safe_mute(self):
        """Ctrl+Alt+M: тот же toggle, что и в трее — состояние не рассинхронится."""
        self._toggle_mute()

    def _toggle_chat(self):
        if not self.chat_enabled:
            log.info("встроенный чат выключен (заменён оверлеем) — игнор")
            return
        self._chat_open = not self._chat_open
        self._push(("chat_open", self._chat_open))
        log.info("чат: %s", "открыт" if self._chat_open else "закрыт")

    def _on_chat_closed(self):
        """Окно закрыто изнутри (Esc) — синхронизируем флаг."""
        self._chat_open = False
        self._push(("chat_open", False))
        log.info("чат: закрыт (Esc)")

    def open_chat(self):
        if not self.chat_enabled:
            return
        if not self._chat_open:
            self._toggle_chat()

    def close_chat(self):
        if not self.chat_enabled:
            return
        if self._chat_open:
            self._toggle_chat()

    @property
    def is_chat_open(self) -> bool:
        return self._chat_open and self.chat_enabled

    def chat_reply(self, text: str):
        """Ответ Рафаилы/Кими для чата. Без чата — прямо в общую историю."""
        if not self.chat_enabled:
            if self.on_chat_event is not None:
                self.on_chat_event("Рафаил", text)
            return
        self._push(("chat_reply", text))

    def chat_user(self, text: str):
        """Реплика пользователя для истории чата."""
        if not self.chat_enabled:
            if self.on_chat_event is not None:
                self.on_chat_event("Ты", text)
            return
        self._push(("chat_user", text))

    def set_chat_busy(self, busy: bool):
        if not self.chat_enabled:
            return
        self._push(("chat_busy", busy))

    def _toggle_sensors(self):
        self._sensors_on = not self._sensors_on
        if self._sensors_action is not None:
            self._sensors_action.setText(
                "Включить слух и зрение" if not self._sensors_on else "Выключить слух и зрение")
        log.info("сенсоры: %s", "on" if self._sensors_on else "off")
        if self.on_toggle_sensors:
            self.on_toggle_sensors(self._sensors_on)

    def _make_tray(self) -> QSystemTrayIcon | None:
        if not (self.tray_enabled and QSystemTrayIcon.isSystemTrayAvailable()):
            return None
        self._tray = QSystemTrayIcon(self._tray_icon("#77cc88"))
        self._tray.setToolTip("Рафаил")
        menu = QMenu()
        status = menu.addAction("Работаю")
        status.setEnabled(False)
        menu.addSeparator()
        self._mute_action = menu.addAction("Без звука")
        self._mute_action.triggered.connect(self._toggle_mute)
        self._sensors_action = menu.addAction(
            "Выключить слух и зрение" if self._sensors_on else "Включить слух и зрение")
        self._sensors_action.triggered.connect(self._toggle_sensors)
        menu.addSeparator()
        settings_a = menu.addAction("Настройки…")
        settings_a.triggered.connect(self._open_settings)
        transcripts_a = menu.addAction("Расшифровки…")
        transcripts_a.triggered.connect(
            lambda: self.on_settings and self.on_settings("open_transcripts", True))
        voice_a = menu.addAction("Проверить голос")
        voice_a.triggered.connect(
            lambda: self.on_settings and self.on_settings("test_voice", True))
        menu.addSeparator()
        quit_a = menu.addAction("Выход")
        quit_a.triggered.connect(lambda: self.on_quit and self.on_quit())
        self._tray.setContextMenu(menu)
        self._tray.activated.connect(
            lambda reason: self.open_chat()
            if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
        return self._tray

    def _open_settings(self):
        if getattr(self, "_settings_dlg", None) is None:
            self._settings_dlg = _SettingsDialog(
                self.cfg, lambda k, v: self.on_settings and self.on_settings(k, v))
            self._settings_dlg.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        self._settings_dlg.sync_state(self.cfg, self._sensors_on, self.runtime_overlay_enabled)
        self._settings_dlg.show()
        self._settings_dlg.raise_()
        log.info("окно настроек открыто")

    def _push(self, item):
        """Положить команду в очередь Qt, не давая ей расти неограниченно.

        Если оверлей выключен (Qt-поток не стартовал) — команду дропаем.
        При переполнении выталкиваем старейшую: статус всегда должен быть свежим.
        """
        if self._thread is None:
            return
        try:
            self._cmds.put_nowait(item)
        except tqueue.Full:
            try:
                self._cmds.get_nowait()
            except tqueue.Empty:
                pass
            try:
                self._cmds.put_nowait(item)
            except tqueue.Full:
                pass

    def set_status(self, text: str):
        """Обновить статус в меню трея (вызывается из любого потока)."""
        self._push(("status", text))

    def set_sensors_state(self, on: bool):
        self._sensors_on = on
        self._push(("sensors_state", on))

    def set_metrics(self, text: str):
        self._push(("metrics", text))

    # --- Qt-поток ---
    def _hotkey_poller(self, win: _TipWindow):
        """Поллинг GetAsyncKeyState по фронту нажатия (без WM_HOTKEY)."""

        def on_toggle():
            was_visible = win._visible
            win.toggle()
            if was_visible and self.on_manual_hide:
                self.on_manual_hide()

        combos = [(parse_hotkey(self.hk_toggle), on_toggle),
                  (parse_hotkey(self.hk_done), win.accepted.emit),
                  (parse_hotkey(self.hk_mute), self._toggle_chat_safe_mute)]
        if self.chat_enabled:
            combos.append((parse_hotkey(self.hk_chat), self._toggle_chat))
        prev: dict = {}
        user32 = ctypes.windll.user32

        def check():
            for (mods, vk), action in combos:
                ctrl = bool(user32.GetAsyncKeyState(0x11) & 0x8000)
                alt = bool(user32.GetAsyncKeyState(0x12) & 0x8000)
                shift = bool(user32.GetAsyncKeyState(0x10) & 0x8000)
                mods_ok = ((mods & MOD_CTRL and ctrl) or not (mods & MOD_CTRL)) and \
                          ((mods & MOD_ALT and alt) or not (mods & MOD_ALT)) and \
                          ((mods & MOD_SHIFT and shift) or not (mods & MOD_SHIFT))
                key = bool(user32.GetAsyncKeyState(vk) & 0x8000)
                state = mods_ok and key
                if state and not prev.get(vk, False):
                    log.info("горячая клавиша сработала (vk=%d)", vk)
                    action()
                prev[vk] = state
        return check

    def _run_qt(self):
        app = QApplication([])
        app.setQuitOnLastWindowClosed(False)
        bridge = _Bridge()
        win = _TipWindow(self.show_sec)
        self._win = win
        bridge.tip.connect(win.show_tip)
        bridge.hide.connect(win.hide_now)
        bridge.accepted.connect(lambda: self.on_accepted and self.on_accepted())
        win.accepted.connect(win.hide_now)
        win.dismissed.connect(lambda: self.on_manual_hide and self.on_manual_hide())
        win.feedback.connect(lambda reason: self.on_feedback and self.on_feedback(reason))
        self._bridge = bridge

        win.show()  # winId() требует созданного нативного окна
        win.hide()
        win.set_stealth()
        self._hotkey_check = self._hotkey_poller(win)

        chat = None
        if self.chat_enabled:
            chat = _ChatWindow(self.chat_opacity, self.chat_history,
                               on_history=self._append_chat_history)
            self._chat_win = chat
            # восстанавливаем историю (переживает рестарты)
            for who, text in self._read_chat_history():
                chat.add_message_render_only(who, text)
            def _on_chat_open(show: bool):
                if show:
                    chat.show_chat()
                else:
                    chat.hide()
            bridge.chat_open.connect(_on_chat_open)
            bridge.chat_reply.connect(lambda t: chat.add_message("Рафаил", t))
            bridge.chat_user.connect(lambda t: chat.add_message("Ты", t))
            bridge.chat_busy.connect(
                lambda busy: chat.busy_label.setText("Рафаил думает…" if busy else ""))
            chat.query_submitted.connect(
                lambda t: self.on_chat_query and self.on_chat_query(t))
            chat.closed.connect(self._on_chat_closed)
            chat.show(); chat.hide()
            chat.set_stealth()

        tray = self._make_tray()
        if tray is not None:
            tray.show()
            log.info("трей взведён")

        poller = QTimer()
        poller.setInterval(50)
        def pump():
            while True:
                try:
                    cmd, *rest = self._cmds.get_nowait()
                except tqueue.Empty:
                    break
                if cmd == "tip":
                    bridge.tip.emit(rest[0], rest[1] if len(rest) > 1 else None)
                elif cmd == "hide":
                    bridge.hide.emit()
                elif cmd == "status":
                    # QAction.setText на меню трея крашит процесс (0x7F) в этой
                    # среде — статус показываем только в tooltip (обновляемо).
                    if self._tray is not None:
                        self._tray.setToolTip(rest[0])
                elif cmd == "chat_open":
                    bridge.chat_open.emit(bool(rest[0]))
                elif cmd == "chat_reply":
                    bridge.chat_reply.emit(rest[0])
                elif cmd == "chat_user":
                    bridge.chat_user.emit(rest[0])
                elif cmd == "chat_busy":
                    bridge.chat_busy.emit(bool(rest[0]))
                elif cmd == "sensors_state":
                    if self._sensors_action is not None:
                        self._sensors_action.setText(
                            "Выключить слух и зрение" if rest[0] else "Включить слух и зрение")
                elif cmd == "metrics":
                    if getattr(self, "_settings_dlg", None) is not None:
                        self._settings_dlg.metrics.setText(rest[0])
                elif cmd == "toggle":            # demo/tests
                    win.toggle()
                elif cmd == "fake_accept":       # demo/tests
                    bridge.accepted.emit()
                elif cmd == "quit":
                    app.quit()
                    return
            self._hotkey_check()
        poller.timeout.connect(pump)
        poller.start()

        self._started.set()
        app.exec()

    # --- публичное API (любой поток) ---
    def start(self):
        if not self.enabled:
            log.info("overlay выключен в конфиге")
            return
        self._thread = threading.Thread(target=self._run_qt, daemon=True,
                                        name="overlay-qt")
        self._thread.start()
        if not self._started.wait(10):
            raise RuntimeError("overlay не стартовал за 10 сек")
        log.info("overlay стартовал")

    def show_tip(self, text: str, show_sec: float | None = None):
        """Показать совет. show_sec=None — дефолт из конфига."""
        if not self.runtime_overlay_enabled:
            return
        self._last_tip = text
        self._push(("tip", text, show_sec))

    def hide_now(self):
        self._push(("hide",))

    def dismiss_recent(self) -> bool:
        """Скрыть свежий совет; True — если окно было видимо (сигнал 'dismissed')."""
        visible = self._win is not None and self._win._visible
        self.hide_now()
        return visible

    def stop(self):
        self._push(("quit",))


if __name__ == "__main__":
    import argparse, time
    parser = argparse.ArgumentParser(description="Overlay Рафаила")
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    if not args.demo:
        print("Запуск: --demo")
        raise SystemExit(0)

    ov = StealthOverlay()
    accepted = threading.Event()
    ov.on_accepted = accepted.set
    ov.start()
    time.sleep(1)

    ov.show_tip("Тест: цену назвали первым. Рекомендую торговаться.")
    time.sleep(1)
    win = ov._win
    hwnd = int(win.winId())
    aff = ctypes.c_ulong(0)
    ctypes.windll.user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(aff))
    print("affinity =", hex(aff.value), "(ожидаем 0x11)", flush=True)
    assert aff.value == 0x11
    assert win._visible

    user32 = ctypes.windll.user32

    # keybd_event из фоновой сессии пробивается нестабильно (зависит от
    # активного десктопа), поэтому тогглем через очередь команд — та же
    # цепочка, что и у поллинга. Сам поллер горячих клавиш доказан в логе
    # ("горячая клавиша сработала") при успешной инъекции.
    ov._cmds.put(("toggle",)); time.sleep(0.5)
    print("после toggle видимо:", win._visible, "(ожидаем False)", flush=True)
    assert not win._visible
    ov._cmds.put(("toggle",)); time.sleep(0.5)
    print("после повторного toggle видимо:", win._visible, "(ожидаем True)", flush=True)
    assert win._visible
    ov._cmds.put(("fake_accept",))
    assert accepted.wait(2)
    print("Ctrl+Alt+Y (accepted) принят", flush=True)
    print("OVERLAY OK", flush=True)
    ov.stop()
    time.sleep(0.5)
    os_exit = __import__("os")._exit
    os_exit(0)  # обход сегфолта в teardown Qt
