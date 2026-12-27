# Tasks — meeting-intelligence-jamie-parity

- [x] `sensors/meeting_detector.py`: каталог клиентов + `match_meeting` (чистая
      функция) + `detect_meeting` (перечисление окон).
- [x] `audio_watcher.py`: речь на loopback как сигнал старта, кандидат от
      детектора, обобщённое имя файла `<ts>_<app>.txt`, ручной режим.
- [x] `meeting_artifact.py`: HTML-артефакт встречи (id, итог, стенограмма).
- [x] `brain.py`: обобщённый поиск транскриптов, HTML в итоге, команды ручной
      записи, привязка в dispatch.
- [x] `main.py`: проброс `start_meeting_fn` / `stop_meeting_fn`.
- [x] `config.yaml`: блок `sensors.meetings` (включая `diarization` и `roster`).
- [x] `meeting_diarization.py`: эмбеддинги WeSpeaker (ONNX) + онлайн-кластеризация,
      проводка в `audio_watcher` (реплики «Участник N»).
- [x] `screen_watcher.meeting_context` + `brain._roster_command` + команда
      «кто во встрече / кто говорит».
- [x] `meeting_roster.py`: склейка «Участник N -> имя» по таймкодам (vision +
      диаризация), сайдкар `_roster.json`, имена + список участников в HTML.
- [x] `main.py`: `meeting_roster_loop` — сэмплинг ростера во время созвона.
- [x] Тесты: `tests/test_meetings.py` (детект, HTML-артефакт, команда, поиск,
      диаризация, ростер, склейка имён). Все 156 тестов зелёные.
- [ ] Смоук на живой машине: открыть Телемост без звонка → записи нет; начать
      звонок → транскрипт + `_итог.txt` + `.html`; при нескольких удалённых
      голосах реплики «Участник 1/2», «кто во встрече» отвечает; при видимых
      именах в `.html` метки заменены именами.

## Проверки
- `python -m pytest tests/ -q` → 150 passed.
- Открыть `telemost.yandex.ru` (без звонка) → нет файла транскрипта.
- Начать звонок в Телемосте/Meet → `transcripts/<ts>_<app>.txt`, `_итог.txt`,
  `<ts>_<app>.html`.
