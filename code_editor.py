"""Модуль «руки» Рафаила: безопасное применение патчей к коду проекта.

Позволяет Рафаиле самостоятельно править свой код:
  - чтение файла проекта
  - запись патча (замена фрагмента или полный перезапись файла)
  - проверка синтаксиса Python (compile)
  - прогон тестов pytest
  - автоматический откат при красных тестах

Все операции строго внутри директории проекта. Защита от мусора голосовой
транскрибации и опечаток — пути валидируются на belonging к проекту.
"""
from __future__ import annotations

import difflib
import logging
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

log = logging.getLogger("rafail.code_editor")

PROJECT_ROOT = Path(__file__).resolve().parent
PY_EXT = {".py"}

# --- Резервные копии для отката ---
_BACKUP_DIR = PROJECT_ROOT / "memory" / "_code_editor_backups"
_MAX_BACKUPS = 20


def _resolve_inside(rel: str) -> Path | None:
    """Путь внутри проекта или None, если снаружи/несуществует."""
    p = Path(rel.strip().strip("'\""))
    if not p.is_absolute():
        p = PROJECT_ROOT / p
    try:
        p = p.resolve()
        p.relative_to(PROJECT_ROOT.resolve())
    except (OSError, ValueError):
        return None
    return p if p.exists() else None


def _is_python(path: Path) -> bool:
    return path.suffix.lower() in PY_EXT


def _backup(path: Path) -> str | None:
    """Создаёт резервную копию файла перед правкой. Возвращает путь к бэкапу."""
    try:
        _BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        name = path.relative_to(PROJECT_ROOT).as_posix().replace("/", "__")
        backup_path = _BACKUP_DIR / f"{name}.bak"
        shutil.copy2(path, backup_path)
        # чистим старые бэкапы
        backups = sorted(_BACKUP_DIR.glob("*.bak"), key=lambda p: p.stat().st_mtime)
        while len(backups) > _MAX_BACKUPS:
            backups.pop(0).unlink()
        return str(backup_path)
    except OSError:
        log.exception("code_editor: не удалось создать бэкап %s", path)
        return None


def _rollback(backup_path: str, target: Path) -> bool:
    """Восстанавливает файл из бэкапа. Возвращает True при успехе."""
    try:
        shutil.copy2(backup_path, target)
        log.info("code_editor: откат %s из %s", target, backup_path)
        return True
    except OSError:
        log.exception("code_editor: не удалось откатить %s", target)
        return False


def check_syntax(path: Path) -> tuple[bool, str | None]:
    """Проверяет синтаксис Python-файла. (ok, ошибка или None)."""
    if not _is_python(path):
        return True, None
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        compile(source, str(path), "exec")
        return True, None
    except SyntaxError as exc:
        return False, f"{path}:{exc.lineno}:{exc.offset}: {exc.msg}"
    except OSError as exc:
        return False, f"{path}: не читается: {exc}"


def run_tests() -> tuple[bool, str]:
    """Прогоняет pytest в корне проекта. (ok, вывод/ошибка)."""
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "tests/", "-q"],
            cwd=str(PROJECT_ROOT),
            capture_output=True, text=True, timeout=300,
        )
        if proc.returncode == 0:
            return True, proc.stdout or "тесты пройдены"
        return False, (proc.stdout or "") + "\n" + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return False, "тесты не уложились в 300 секунд"
    except FileNotFoundError:
        return False, "pytest не найден в окружении"


def apply_patch(rel: str, old: str, new: str, run_tests_after: bool = True) -> dict:
    """Заменяет фрагмент `old` на `new` внутри файла `rel`.

    Возвращает dict с ключами:
      ok, file, syntax_ok, tests_ok, message, backup
    """
    result: dict = {"ok": False, "file": rel}

    path = _resolve_inside(rel)
    if path is None:
        result["message"] = f"Нет доступа: «{rel}» вне проекта или не существует."
        return result

    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        result["message"] = f"Не читается «{rel}»: {exc}"
        return result

    if old not in content:
        result["message"] = f"Фрагмент не найден в «{rel}»."
        return result

    # бэкап перед правкой
    backup = _backup(path)
    result["backup"] = backup

    try:
        new_content = content.replace(old, new, 1)
        path.write_text(new_content, encoding="utf-8")
    except OSError as exc:
        result["message"] = f"Не записать «{rel}»: {exc}"
        return result

    # проверка синтаксиса
    syntax_ok, syntax_err = check_syntax(path)
    result["syntax_ok"] = syntax_ok
    if not syntax_ok:
        # откат
        if backup:
            _rollback(backup, path)
        result["message"] = f"Синтаксическая ошибка после правки: {syntax_err}. Откат выполнен."
        return result

    # прогон тестов
    if run_tests_after:
        tests_ok, tests_out = run_tests()
        result["tests_ok"] = tests_ok
        if not tests_ok:
            if backup:
                _rollback(backup, path)
            result["message"] = f"Тесты красные после правки. Откат выполнен.\n{tests_out[-2000:]}"
            return result
        result["message"] = f"Патч применён в «{rel}». Синтаксис OK, тесты зелёные."
    else:
        result["tests_ok"] = None
        result["message"] = f"Патч применён в «{rel}». Тесты не прогонялись."

    result["ok"] = True
    return result


def rewrite_file(rel: str, content: str, run_tests_after: bool = True) -> dict:
    """Полная перезапись файла `rel` содержимым `content`."""
    result: dict = {"ok": False, "file": rel}

    path = _resolve_inside(rel)
    if path is None:
        result["message"] = f"Нет доступа: «{rel}» вне проекта или не существует."
        return result

    backup = _backup(path)
    result["backup"] = backup

    try:
        path.write_text(content, encoding="utf-8")
    except OSError as exc:
        result["message"] = f"Не записать «{rel}»: {exc}"
        return result

    syntax_ok, syntax_err = check_syntax(path)
    result["syntax_ok"] = syntax_ok
    if not syntax_ok:
        if backup:
            _rollback(backup, path)
        result["message"] = f"Синтаксическая ошибка после перезаписи: {syntax_err}. Откат выполнен."
        return result

    if run_tests_after:
        tests_ok, tests_out = run_tests()
        result["tests_ok"] = tests_ok
        if not tests_ok:
            if backup:
                _rollback(backup, path)
            result["message"] = f"Тесты красные после перезаписи. Откат выполнен.\n{tests_out[-2000:]}"
            return result
        result["message"] = f"Файл «{rel}» перезаписан. Синтаксис OK, тесты зелёные."
    else:
        result["tests_ok"] = None
        result["message"] = f"Файл «{rel}» перезаписан. Тесты не прогонялись."

    result["ok"] = True
    return result


def diff(rel: str, old: str, new: str) -> str:
    """Возвращает unified diff между old и new для превью перед применением."""
    path = _resolve_inside(rel)
    if path is None:
        return f"Нет доступа: «{rel}» вне проекта или не существует."
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"Не читается «{rel}»: {exc}"
    if old not in content:
        return f"Фрагмент не найден в «{rel}»."
    before = content.splitlines(keepends=True)
    after = content.replace(old, new, 1).splitlines(keepends=True)
    diff_lines = list(difflib.unified_diff(before, after, fromfile=rel, tofile=rel))
    if not diff_lines:
        return "Изменений нет."
    return "".join(diff_lines[:200])


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Редактор кода Рафаила")
    parser.add_argument("--selftest", action="store_true", help="самопроверка на временном файле")
    args = parser.parse_args()
    if args.selftest:
        import tempfile, os
        os.environ["RAFAIL_CODE_EDITOR_TEST"] = "1"
        tmp = PROJECT_ROOT / "memory" / "_selftest_tmp.py"
        tmp.write_text("x = 1\n", encoding="utf-8")
        r = apply_patch("memory/_selftest_tmp.py", "x = 1", "x = 2", run_tests_after=False)
        print("apply_patch:", r)
        assert r["ok"] is True
        assert tmp.read_text(encoding="utf-8") == "x = 2\n"
        # откат через несуществующий фрагмент
        r2 = apply_patch("memory/_selftest_tmp.py", "неexists", "x = 3", run_tests_after=False)
        assert r2["ok"] is False
        tmp.unlink(missing_ok=True)
        print("CODE_EDITOR SELFTEST OK")
    else:
        print("Проверка: python code_editor.py --selftest")
