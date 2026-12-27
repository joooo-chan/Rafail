@echo off
setlocal enableextensions
cd /d "%~dp0"

echo === Рафаил installer ===

rem --- 1. Python ---
where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python 3.12+ не найден в PATH. Поставь с python.org, галка Add to PATH.
    exit /b 1
)
python -c "import sys; sys.exit(0 if sys.version_info >= (3,12) else 1)" 2>nul
if errorlevel 1 (
    echo [ERROR] Нужен Python 3.12+, текущий:
    python --version
    exit /b 1
)
python --version

rem --- 2. venv ---
if not exist ".venv\Scripts\python.exe" (
    echo Создаю venv...
    python -m venv .venv
)
set "PY=%~dp0.venv\Scripts\python.exe"

rem --- 3. Зависимости ---
echo Ставлю зависимости (torch cu128 — большой, терпи)...
"%PY%" -m pip install --upgrade pip -q
"%PY%" -m pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu128 -q
if errorlevel 1 ( echo [ERROR] не удалось поставить torch & exit /b 1 )
"%PY%" -m pip install -r requirements.txt -q
if errorlevel 1 ( echo [ERROR] не удалось поставить зависимости & exit /b 1 )

rem --- 4. cuBLAS/cuDNN DLL для CTranslate2 ---
echo Проверяю CUDA-bootstrap (cuBLAS/cuDNN из torch)...
"%PY%" -c "import cuda_bootstrap, ctranslate2, torch; print('cuda libs ok, devices:', ctranslate2.get_cuda_device_count())" || (
    echo [ERROR] конфликт CUDA-либ — смотри cuda_bootstrap.py
    exit /b 1
)

rem --- 5. Ollama ---
where ollama >nul 2>nul
if errorlevel 1 (
    if exist "%LOCALAPPDATA%\Programs\Ollama\ollama.exe" (
        set "PATH=%LOCALAPPDATA%\Programs\Ollama;%PATH%"
    ) else (
        echo [ERROR] Ollama не найден. Скачай с ollama.com/download и поставь.
        exit /b 1
    )
)
ollama --version

rem --- 6. Модели ---
echo Проверяю модели Ollama...
ollama list | findstr /C:"qwen3-vl:8b" >nul
if errorlevel 1 (
    echo Тяну qwen3-vl:8b ^(~5 ГБ^)...
    ollama pull qwen3-vl:8b
) else (
    echo qwen3-vl:8b уже есть.
)

rem --- 7. Whisper модель (качается при первом запуске, лучше сразу) ---
echo Проверяю faster-whisper large-v3...
"%PY%" -c "from faster_whisper import WhisperModel; WhisperModel('large-v3', device='cuda', compute_type='float16'); print('whisper ok')" || (
    echo [WARN] whisper не завёлся — смотри ошибку выше.
)

rem --- 8. .env ---
if not exist ".env" (
    copy .env.example .env >nul
    echo.
    echo ВНИМАНИЕ: заполни .env ^(KIMI_API_KEY^) и config.yaml ^(base_url, модели^).
)

echo.
echo === Готово. Запуск: .venv\Scripts\python.exe main.py ===
endlocal
