# Spec: UI Design System (Владыка Мудрости)

## Purpose
Единый визуальный язык и структура оверлея Рафаила (`ui/stealth_overlay.py`,
`ui/icons.py`) — «Владыка Мудрости» (Raphael, Tensura): спокойно, сдержанно,
без икон-«слопа». Вкладки чат / провайдеры / настройки + каталог провайдеров
«одним кликом».

## Design tokens (палитра, зашита в DARK)
- Фон окна `#0e1117`; поле ввода/текста `#0a0d13`; рамка `#232a38`.
- Текст основной `#d6dbe8`; вторичный `#aeb6c6`; приглушённый `#7d8699`.
- Акцент (мана/данные) циан `#7dd3fc`; вторичный акцент синий `#4f8df7`.
- Голоса: Рафаил `#7dd3fc`, Кими (внешний) `#a78bfa`, пользователь `#d6dbe8`.
- Шапка — градиент `#0e1117 → #101b33`; радиусы 6–8 px; штрих иконок 1.6 px.

## Identity
- Сигил — ромб-кристалл с гранью (`ui/icons.crystal`), циан; рядом слово
  «РАФАИЛ» с letter-spacing 2px.

## Icon set (`ui/icons.py`, QPainter, без шрифтов/эмодзи)
- `crystal` — сигил; `chat` — диалог; `swap` — смена провайдера;
  `sliders` — настройки. Цвет задаётся при отрисовке; активная вкладка —
  циан, остальные приглушённые.

## Tabs (сегментированный таб-бар, QToolButton#tab)
- 0 «чат» (chat), 1 «провайдеры» (swap), 2 «настройки» (sliders).
- Активная — циановая рамка/текст/иконка на подложке `#16203a`.

## Требования
- **REQ-UI-1 (провайдеры «одним кликом»):** каталог `llm_providers.PRESETS`
  (kimi/deepseek/openai/ollama/lmstudio) подключает эндпоинт без ручного
  ввода base_url/моделей; локальные — без ключа.
  - SCN: GIVEN вкладка «провайдеры» WHEN выбран шаблон DeepSeek и нажат
    «Сохранить» THEN провайдер добавлен и активирован, ключ в .env.
- **REQ-UI-2 (проверка соединения):** `llm_providers.test_connection` —
  запрос `/chat/completions` (max_tokens=1) возвращает (ok, message).
- **REQ-UI-3 (настройки живьём):** вкладка «настройки» пишет config.yaml и
  шлёт мозгу «примени настройку <key> <value>` (`brain._setting_command` →
  `on_apply_setting` → `main.apply_setting`).
  - SCN: GIVEN чекбокс «Голос» WHEN снят THEN `output.voice.enabled=false`
    в config.yaml и `voice.enabled` выключен в живом процессе.
- **REQ-UI-4 (безопасный рендер):** ответы экранируются (HTML из модели не
  рендерится); маркеры `Анализ:/Отчёт:/Принято:/Рекомендация:/Недостаточно
  данных:` подсвечиваются цианом.
- **REQ-UI-5 (тихо по умолчанию):** никаких авто-popup/анимаций; оверлей
  остаётся скрытным (WDA_EXCLUDEFROMCAPTURE).

## Components
- `ui/icons.py` — отрисовка иконок QPainter.
- `ui/stealth_overlay.py` — `StealthOverlay` (шапка+таб-бар), `ProvidersWidget`
  (шаблоны/проверка/активация), `SettingsWidget` (тогглы/ползунки).
- `llm_providers.py` — `PRESETS`, `connect_preset`, `test_connection`.
- `brain.py` — `_setting_command`, `on_apply_setting`; `main.py` — проводка.

## Constraints
- Настройки ограничены `settings.SETTING_PATHS` (voice/proactive/wake/overlay/
  sensors/voice_speed/voice_volume) — `screen_watcher.enabled` там нет.
- Живой эффект настроек требует перезапущенного мозга с новым `_setting_command`.
