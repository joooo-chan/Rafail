# Traceability — карта хуков, зависимости спек, трассировка

Справочник связей: какой хук за что отвечает, какие спеки от чего зависят,
какая команда/механизм где реализованы. Читается по команде «хуки» / «карта
спек» / «трассировка» и подключается к работе со спеками. Держать в актуальном
состоянии при любом изменении поведения (источник истины — код).

## 1. Карта хуков и гардов (детерминированные, без LLM)

| Хук / гард | Триггер | Действие | Файл |
|---|---|---|---|
| `enforce_declaration_honesty` | «сделал/добавил/исправил» без вызова инструмента | переписывает на честный статус; обещание помечает; пишет `logs/broken_promises.jsonl` | `brain.py` |
| `guard_unsourced_numbers` | точное число/%/сумма без маркера источника | мягкая пометка «число без источника» | `brain.py` |
| `is_noop_ack` | пустое подтверждение («действий не требуется») | не отправляет в мост | `brain.py` |
| `_classify_noise` | шумовой триггер (entity/screen_alert) | отбрасывает, не формирует совет | `brain.py` |
| `issues.py` (regex-детектор) | осознанная жалоба пользователя | строка в `issues.log` + очередь моста; дедуп 10 мин | `issues.py` |
| `is_hallucination` | мусорные/галлюцинаторные фразы транскрипта | отбрасывает фрагмент до ответа | `sensors/audio_watcher.py` |
| `dossier.remember` near-dup | дубли/противоречия в автодосье | не пишет near-дубликат (нормализация + общие токены) | `memory/dossier.py` |
| `artifact_maintenance` | near-дубли/противоречия/устаревшая квота | схлопывает автодосье, обновляет квоту снимком | `artifact_maintenance.py` |

Правило: хуки срабатывают **автоматически** в потоке (не вызываются моделью
вручную); модель должна знать о них, чтобы не пытаться их обойти и не дублировать.

## 2. Зависимости спек

`спека → зависит от (читай/согласуй с этими спеками)`

| Спека | Зависит от |
|---|---|
| `core-autonomy` | — (базовая) |
| `configuration-startup` | — (базовая) |
| `project-knowledge` | — (базовая) |
| `system-integration` | `core-autonomy`, `configuration-startup` |
| `tool-usage` | `system-integration`, `self-improvement` |
| `self-improvement` | `safety-diagnostics`, `tool-usage`, `project-knowledge` |
| `safety-diagnostics` | `configuration-startup`, `system-integration` |
| `sensors-proactivity` | `core-autonomy`, `memory-dossier` |
| `memory-dossier` | `core-autonomy` |
| `voice-audio-overlay` | `configuration-startup`, `relay-bridge` |
| `relay-bridge` | `configuration-startup` |
| `local-models-lifecycle` | `configuration-startup` |
| `commands-interface` | все остальные (свод команд) |

Правило: меняешь спеку → проверь зависимые (колонка «зависит от» указывает
обратную стрелку: если `self-improvement` зависит от `safety-diagnostics`, то
правка хуков в `safety-diagnostics` требует проверки `self-improvement`).

## 3. Трассировка команд/механизмов → реализация

| Команда / механизм | Спека | Реализация |
|---|---|---|
| «смени модель/провайдера/усилие», «подключи провайдера» | `configuration-startup` | `llm_providers.py` + `brain._llm_command` |
| «статус моста», «отправь в Kimi Code» | `relay-bridge` | `relay.py` + `brain._bridge_*` |
| «поищи», «webfetch» | `tool-usage` | `toolbox.py` (duckduckgo-search) + `brain` |
| «установи <имя>», self-acquire | `tool-usage` | `toolbox.py` + `tool_discovery.py` |
| «примени патч», «проверь синтаксис» | `self-improvement` | `code_editor.py` |
| «обнови артефакты» | `self-improvement` | `artifact_maintenance.py` |
| «запомни/забудь», досье | `memory-dossier` | `memory/dossier.py` |
| «итог созвона» | `sensors-proactivity` | `brain._summarize_transcript` |
| «перезапустись» | `configuration-startup` | `self_restart.py` + `restart_helper.ps1` |
| stealth-overlay, quick actions, Assist | `voice-audio-overlay` | `ui/stealth_overlay.py` |

## 4. Правило поддержания (anti-drift)

1. Меняешь поведение/хук/команду → обнови строку в этой таблице и релевантную спеку.
2. Новая команда без строки здесь = «невидимая» для модели при ориентировании.
3. Истина — в коде; таблица не должна противоречить факту (если расходится — править таблицу, не выдавать желаемое за реализованное).
