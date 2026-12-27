@echo off
rem Скрытный оверлей-чат Рафаила. Требует запущенного Рафаила (мост на 47352).
cd /d "%~dp0"
powershell -NoProfile -Command "Start-Process -FilePath '%~dp0.venv\Scripts\python.exe' -ArgumentList '-u','-m','ui.stealth_overlay' -WorkingDirectory '%~dp0' -WindowStyle Hidden"
echo Оверлей запущен — это теперь единственный чат Рафаилы. Хоткей: Ctrl+Alt+R или Ctrl+Alt+Space — показать/скрыть, Esc — скрыть, кнопка ✕ в шапке — закрыть.
