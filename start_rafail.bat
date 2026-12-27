@echo off
setlocal
rem Надёжный лаунчер Рафаила: поднимает core (main.py) и overlay (ui.stealth_overlay),
rem перезапуская процессы, у которых код на диске свежее запущенного (устаревший код).
rem Логика — в rafail_launcher.ps1; диагностика — logs\launcher.log.

cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0rafail_launcher.ps1"
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo Подробности: logs\launcher.log
)
exit /b %RC%
