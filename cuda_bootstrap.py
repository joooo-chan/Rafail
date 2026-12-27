"""CUDA-bootstrap: подключаем DLL torch (cuBLAS/cuDNN) для CTranslate2.

Порядок критичен — импортировать ДО faster_whisper/ctranslate2 и ДО torch.
CTRanslate2 (faster-whisper) и torch должны жить на ОДНОЙ версии cuBLAS/cuDNN,
иначе Windows выдаёт WinError 127 (конфликт одноимённых DLL в процессе).
Ручки add_dll_directory держим в _HANDLES — без них GC убирает директории
из поиска DLL (именно поэтому «просто add_dll_directory» не работал).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_HANDLES = []


def bootstrap() -> None:
    if _HANDLES:
        return
    sp = Path(sys.executable).parent.parent / "Lib" / "site-packages"
    for pkg in ("cublas", "cudnn"):
        d = sp / "nvidia" / pkg / "bin"
        if d.is_dir():
            _HANDLES.append(os.add_dll_directory(str(d)))


bootstrap()
