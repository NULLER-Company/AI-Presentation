import os
import sys
from pathlib import Path

# 1. Перенаправляем stdout/stderr в режиме --windowed (без консоли)
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

# 2. Указываем Playwright системную папку браузеров до его импорта
if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    ms_pw_dir = Path(local_app) / "ms-playwright"
    if ms_pw_dir.exists():
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(ms_pw_dir)

import ast
import asyncio
import ctypes
import faulthandler
import hashlib
import multiprocessing
import re
import shutil
import socket
import subprocess
import threading
import time
import traceback
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
from playwright.async_api import async_playwright, Page

faulthandler.enable()

app = FastAPI(title="AI Presentation Desktop Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- КОНФИГУРАЦИЯ ---
BASE_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR))
PROFILE_DIR = BASE_DIR / "chrome_profile"
TEMP_WORK_DIR = BASE_DIR / "_presentation_sandbox"
LOG_FILE_PATH = BASE_DIR / "agent_debug.log"

MAX_INPUT_CHARS = 12000
MAX_OUTPUT_LINES = 2000
MAX_RETRIES = 4
REQUEST_COOLDOWN_SEC = 1


def get_desktop_dir() -> Path:
    """Определяет актуальный путь к Рабочему столу пользователя (включая OneDrive в Windows)."""
    if sys.platform == "win32":
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            )
            desktop_val, _ = winreg.QueryValueEx(key, "Desktop")
            winreg.CloseKey(key)
            expanded = Path(os.path.expandvars(desktop_val)).resolve()
            if expanded.exists():
                return expanded
        except Exception:
            pass
    home_desktop = Path.home() / "Desktop"
    home_desktop.mkdir(parents=True, exist_ok=True)
    return home_desktop.resolve()


DESKTOP_DIR = get_desktop_dir()


class StartRequest(BaseModel):
    prompt: str


class AgentState:
    def __init__(self):
        self.is_running: bool = False
        self.stop_requested: bool = False
        self.phase: str = "IDLE"
        self.cycle_count: int = 0
        self.max_cycles: int = MAX_RETRIES
        self.actions_executed: int = 0
        self.progress_percent: int = 0
        self.last_error: Optional[str] = None
        self.created_temp_files: set[str] = set()
        self.created_desktop_files: set[str] = set()
        self.logs: list[str] = []

    def log(self, msg: str, is_err: bool = False):
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        print(line, flush=True)
        try:
            with open(LOG_FILE_PATH, "a", encoding="utf-8") as lf:
                lf.write(line + "\n")
        except Exception:
            pass
        self.logs.append(line)
        if len(self.logs) > 250:
            self.logs = self.logs[-250:]
        if is_err:
            self.last_error = msg

    def reset(self):
        self.is_running = True
        self.stop_requested = False
        self.phase = "THINKING"
        self.cycle_count = 0
        self.actions_executed = 0
        self.progress_percent = 5
        self.last_error = None
        self.created_temp_files.clear()
        self.created_desktop_files.clear()
        self.logs.clear()
        try:
            LOG_FILE_PATH.write_text("", encoding="utf-8")
        except Exception:
            pass


state = AgentState()


def cleanup_stale_chrome_locks():
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile"):
        lp = PROFILE_DIR / lock_name
        if lp.exists() or lp.is_symlink():
            try:
                lp.unlink()
            except Exception:
                pass


# --- НАТИВНЫЙ БУФЕР ОБМЕНА ОС И АВТОУДАЛЕНИЕ ДАННЫХ ---
def clear_os_clipboard():
    """Мгновенно очищает системный буфер обмена после отправки фраз или копирования кода."""
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            user32.OpenClipboard.argtypes = [ctypes.c_void_p]
            user32.OpenClipboard.restype = ctypes.c_bool
            user32.EmptyClipboard.restype = ctypes.c_bool
            user32.CloseClipboard.restype = ctypes.c_bool

            for _ in range(5):
                if user32.OpenClipboard(0):
                    user32.EmptyClipboard()
                    user32.CloseClipboard()
                    break
                time.sleep(0.05)
        except Exception:
            pass
    elif sys.platform == "darwin":
        try:
            subprocess.run(["pbcopy"], input=b"", check=False)
        except Exception:
            pass
    else:
        try:
            subprocess.run(["xclip", "-selection", "clipboard"], input=b"", check=False)
        except Exception:
            pass


def set_os_clipboard(text: str):
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            CF_UNICODETEXT = 13
            GMEM_MOVEABLE = 0x0002

            user32.OpenClipboard.argtypes = [ctypes.c_void_p]
            user32.OpenClipboard.restype = ctypes.c_bool
            user32.EmptyClipboard.restype = ctypes.c_bool
            user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
            user32.SetClipboardData.restype = ctypes.c_void_p
            user32.CloseClipboard.restype = ctypes.c_bool

            kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
            kernel32.GlobalAlloc.restype = ctypes.c_void_p
            kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
            kernel32.GlobalLock.restype = ctypes.c_void_p
            kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
            kernel32.GlobalUnlock.restype = ctypes.c_bool

            encoded = text.encode("utf-16-le") + b"\x00\x00"
            h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
            if h_mem:
                ptr = kernel32.GlobalLock(h_mem)
                if ptr:
                    ctypes.memmove(ptr, encoded, len(encoded))
                    kernel32.GlobalUnlock(h_mem)
                    for _ in range(5):
                        if user32.OpenClipboard(0):
                            user32.EmptyClipboard()
                            user32.SetClipboardData(CF_UNICODETEXT, h_mem)
                            user32.CloseClipboard()
                            break
                        time.sleep(0.05)
        except Exception:
            pass
    elif sys.platform == "darwin":
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=False)
    else:
        subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode("utf-8"), check=False)


def get_os_clipboard() -> str:
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            CF_UNICODETEXT = 13

            user32.OpenClipboard.argtypes = [ctypes.c_void_p]
            user32.OpenClipboard.restype = ctypes.c_bool
            user32.GetClipboardData.argtypes = [ctypes.c_uint]
            user32.GetClipboardData.restype = ctypes.c_void_p
            user32.CloseClipboard.restype = ctypes.c_bool

            kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
            kernel32.GlobalLock.restype = ctypes.c_void_p
            kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
            kernel32.GlobalUnlock.restype = ctypes.c_bool

            for _ in range(5):
                if user32.OpenClipboard(0):
                    try:
                        handle = user32.GetClipboardData(CF_UNICODETEXT)
                        if not handle:
                            return ""
                        ptr = kernel32.GlobalLock(handle)
                        if not ptr:
                            return ""
                        try:
                            return ctypes.wstring_at(ptr)
                        finally:
                            kernel32.GlobalUnlock(handle)
                    finally:
                        user32.CloseClipboard()
                time.sleep(0.05)
        except Exception:
            return ""
    elif sys.platform == "darwin":
        res = subprocess.run(["pbpaste"], capture_output=True, text=True, check=False)
        return res.stdout or ""
    else:
        res = subprocess.run(["xclip", "-selection", "clipboard", "-o"], capture_output=True, text=True, check=False)
        return res.stdout or ""
    return ""


# --- ЛИМИТЫ, ПРОМПТЫ И УПРАВЛЕНИЕ ФАЙЛАМИ ---
def enforce_char_limit(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    head = int(max_chars * 0.65)
    tail = int(max_chars * 0.30)
    omitted = len(text) - head - tail
    return f"{text[:head]}\n\n... [ОБРЕЗАНО {omitted} СИМВОЛОВ ДЛЯ СОБЛЮДЕНИЯ ЛИМИТА] ...\n\n{text[-tail:]}"


def snapshot_directory(folder: Path) -> set[Path]:
    if not folder.exists():
        return set()
    return {p.resolve() for p in folder.iterdir() if p.is_file()}


def cleanup_non_presentation_temp_files():
    """Удаляет временные файлы песочницы, не относящиеся к презентациям, не трогая Рабочий стол."""
    deleted_count = 0
    for f_str in list(state.created_temp_files):
        p = Path(f_str)
        try:
            if p.parent.resolve() == DESKTOP_DIR or DESKTOP_DIR in p.parents:
                continue
            if p.exists() and p.is_file() and p.suffix.lower() != ".pptx":
                p.unlink()
                deleted_count += 1
        except Exception as e:
            state.log(f"[WARN] Не удалось удалить временный файл {p.name}: {e}")

    pycache_dir = TEMP_WORK_DIR / "__pycache__"
    if pycache_dir.exists() and pycache_dir.is_dir():
        try:
            for item in pycache_dir.iterdir():
                item.unlink(missing_ok=True)
            pycache_dir.rmdir()
        except Exception:
            pass

    if deleted_count > 0:
        state.log(f"Очищено временных файлов (не относящихся к .pptx): {deleted_count}. Рабочий стол не затронут.")


def build_canvas_presentation_prompt(topic: str, desktop_path: Path, anchor_tag: str) -> str:
    return (
        f"Напиши в панели Холст (Canvas) или в одном блоке кода ```python ... ``` один полный, "
        f"самодостаточный рабочий Python-скрипт на библиотеке python-pptx для создания красивой презентации на тему «{topic}».\n\n"
        f"Требования к скрипту:\n"
        f"1. Создай 7–9 содержательных слайдов (титульный, обзор, ключевые факты/структура, визуальная диаграмма или таблица, выводы) "
        f"в широкоэкранном формате 16:9 (13.333 x 7.5 дюймов) с гармоничной цветовой палитрой, карточками и аккуратными отступами.\n"
        f"2. Сохрани готовую презентацию в файл '{desktop_path}\\Presentation.pptx'.\n"
        f"3. Выведи ТОЛЬКО полный исполняемый Python-код без сокращений. Лимит: не более {MAX_OUTPUT_LINES} строк.\n"
        f"Код: {anchor_tag}"
    )


def clean_extracted_python_code(raw_text: str) -> str:
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    text = re.sub(r"^```(?:python|py)?\s*\n", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\n```\s*$", "", text)
    lines = text.split("\n")
    if len(lines) > 8:
        numbered = sum(1 for ln in lines[:10] if re.match(r"^\d+\s+", ln))
        if numbered >= 7:
            lines = [re.sub(r"^\d+\s+", "", ln) for ln in lines]
            text = "\n".join(lines)
    return text.strip()


def validate_python_syntax_strict(code_text: str) -> tuple[bool, str]:
    """Строго проверяет, что извлечённый текст — это полный, синтаксически валидный Python-код."""
    if not code_text or len(code_text.strip()) < 80:
        return False, "Код слишком короткий"
    lowered = code_text.lower()
    if "не удается дать ответ" in lowered or "попробуйте спросить" in lowered:
        return False, "Ответ отклонён поисковым фильтром"
    if "pptx" not in lowered and "presentation" not in lowered:
        return False, "В коде отсутствует работа с python-pptx"
    try:
        compile(code_text, "<canvas_script>", "exec")
        return True, "OK"
    except SyntaxError as e:
        return False, f"SyntaxError на строке {e.lineno}: {e.msg} ({(e.text or '').strip()})"


# --- АВТОМАТИЧЕСКАЯ ФИЛЬТРАЦИЯ ЗАПРЕЩЁННЫХ СЛОВ И ПОСТОРОННЕГО КОДА ---
FORBIDDEN_CODE_KEYWORDS = (
    "subprocess",
    "os.system",
    "os.popen",
    "os.remove",
    "os.unlink",
    "os.rmdir",
    "os.replace",
    "os.rename",
    "shutil.rmtree",
    "shutil.move",
    "shutil.copy",
    "winreg",
    "ctypes",
    "socket",
    "urllib",
    "requests",
    "httpx",
    "aiohttp",
    "ftplib",
    "smtplib",
    "telnetlib",
    "paramiko",
    "webbrowser",
    "pyautogui",
    "pynput",
    "keyboard",
    "__import__",
    "importlib",
    "powershell",
    "cmd.exe",
    "schtasks",
    "reg add",
    "reg delete",
    "taskkill",
    "format ",
    "del /",
    "rd /",
    "rmdir /",
)

FORBIDDEN_MODULES = {
    "subprocess",
    "winreg",
    "ctypes",
    "socket",
    "urllib",
    "requests",
    "httpx",
    "aiohttp",
    "ftplib",
    "smtplib",
    "telnetlib",
    "paramiko",
    "webbrowser",
    "pyautogui",
    "pynput",
    "keyboard",
    "importlib",
    "pty",
    "fcntl",
    "resource",
}

FORBIDDEN_CALLS = {
    "eval",
    "exec",
    "compile",
    "__import__",
    "system",
    "popen",
    "remove",
    "unlink",
    "rmdir",
    "rmtree",
    "spawnl",
    "spawnle",
    "spawnlp",
    "spawnv",
    "execl",
    "execle",
    "execlp",
    "execv",
    "execve",
}


def check_presentation_code_safety(code_text: str) -> tuple[bool, str]:
    """
    Автоматическая проверка сгенерированного скрипта без второго чата ИИ:
    1) Проверяет наличие запрещённых слов и системных команд.
    2) Проверяет AST-дерево Python на запрещённые модули и опасные вызовы.
    3) Подтверждает, что скрипт действительно использует python-pptx и сохраняет .pptx.
    """
    lowered = code_text.lower()

    for bad_word in FORBIDDEN_CODE_KEYWORDS:
        if bad_word in lowered:
            return False, f"Обнаружено запрещённое слово/конструкция: '{bad_word}'"

    try:
        tree = ast.parse(code_text)
    except SyntaxError as e:
        return False, f"Синтаксическая ошибка в коде: {e}"

    has_pptx_import = False
    has_save_call = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                base = alias.name.split(".")[0]
                if base in FORBIDDEN_MODULES:
                    return False, f"Запрещённый модуль: '{base}'"
                if base == "pptx":
                    has_pptx_import = True
        elif isinstance(node, ast.ImportFrom) and node.module:
            base = node.module.split(".")[0]
            if base in FORBIDDEN_MODULES:
                return False, f"Запрещённый импорт из модуля: '{base}'"
            if base == "pptx":
                has_pptx_import = True
        elif isinstance(node, ast.Call):
            func_name = ""
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                func_name = node.func.attr

            if func_name in FORBIDDEN_CALLS:
                return False, f"Запрещённый системный вызов: '{func_name}()'"
            if func_name == "save":
                has_save_call = True

    if not has_pptx_import:
        return False, "Код отклонен: отсутствует импорт библиотеки python-pptx"
    if not has_save_call or ".pptx" not in lowered:
        return False, "Код отклонен: не найдено сохранение файла презентации .pptx"

    return True, "Автопроверка пройдена: запрещённых слов нет, разрешена только генерация .pptx"


def ensure_script_invokes_builder(py_code: str) -> str:
    """
    Если ИИ описал функцию def create_...(), но не вызвал её на верхнем уровне модуля
    (из-за чего скрипт отрабатывает с Exit code: 0 и не создает файл), добавляет вызов автоматически.
    """
    try:
        tree = ast.parse(py_code)
    except SyntaxError:
        return py_code

    top_level_funcs: list[ast.FunctionDef] = []
    has_top_level_call = False

    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            top_level_funcs.append(node)
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            has_top_level_call = True
        elif isinstance(node, ast.If):
            has_top_level_call = True

    if top_level_funcs and not has_top_level_call:
        candidate_fn = top_level_funcs[-1]
        for fn in top_level_funcs:
            if any(k in fn.name.lower() for k in ("create", "build", "generate", "make", "main", "ppt", "slide")):
                candidate_fn = fn
                break

        required_args = len(candidate_fn.args.args) - len(candidate_fn.args.defaults)
        target_out = str(DESKTOP_DIR / "Presentation.pptx")
        if required_args <= 0:
            call_snippet = f"\n\nif __name__ == '__main__':\n    {candidate_fn.name}()\n"
            state.log(f"Добавлен автовызов функции {candidate_fn.name}() в конец скрипта.")
            return py_code + call_snippet
        elif required_args == 1:
            call_snippet = f"\n\nif __name__ == '__main__':\n    {candidate_fn.name}({target_out!r})\n"
            state.log(f"Добавлен автовызов функции {candidate_fn.name}({target_out!r}) в конец скрипта.")
            return py_code + call_snippet

    return py_code


def find_system_python_executable() -> Optional[str]:
    """
    Находит реальный системный python.exe (не sys.executable при сборке в PyInstaller .exe!).
    В режиме frozen (AI Presentation.exe) sys.executable указывает на сам .exe, а не на Python!
    """
    if not getattr(sys, "frozen", False):
        return sys.executable

    for name in ("python", "python3"):
        found = shutil.which(name)
        if found and "WindowsApps" not in found and Path(found).exists():
            return found

    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        candidates: list[Path] = []
        for base in (local_app / "Python", local_app / "Programs" / "Python", Path(r"C:\Python314"), Path(r"C:\Python313"), Path(r"C:\Python312"), Path(r"C:\Python311")):
            if base.exists():
                candidates.extend(base.rglob("python.exe"))
        for cand in sorted(candidates, reverse=True):
            if cand.exists() and "venv" not in str(cand).lower():
                return str(cand)

    return None


def auto_install_missing_module(stderr_text: str, py_exe: str) -> Optional[str]:
    match = re.search(r"No module named ['\"]([a-zA-Z0-9_\-]+)['\"]", stderr_text)
    if not match:
        return None
    mod_name = match.group(1)
    pkg_map = {
        "pptx": "python-pptx",
        "PIL": "Pillow",
        "cv2": "opencv-python",
        "bs4": "beautifulsoup4",
        "yaml": "PyYAML",
    }
    pkg_to_install = pkg_map.get(mod_name, mod_name)
    state.log(f"Автоустановка недостающей библиотеки: {pkg_to_install}...")
    try:
        creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        res = subprocess.run(
            [py_exe, "-m", "pip", "install", pkg_to_install],
            capture_output=True,
            text=True,
            timeout=120,
            creationflags=creation_flags,
        )
        if res.returncode == 0:
            state.log(f"Библиотека {pkg_to_install} установлена.")
            return pkg_to_install
        state.log(f"Ошибка установки {pkg_to_install}: {res.stderr[:250]}", is_err=True)
    except Exception as e:
        state.log(f"Сбой pip install {pkg_to_install}: {e}", is_err=True)
    return None


def find_recently_created_pptx(since_ts: float) -> list[Path]:
    """Ищет недавно созданные или обновленные .pptx в песочнице, папке приложения, Desktop и Документах."""
    found: list[Path] = []
    search_dirs = [
        DESKTOP_DIR,
        TEMP_WORK_DIR,
        BASE_DIR,
        Path.home() / "Desktop",
        Path.home() / "Documents",
    ]
    seen_paths: set[Path] = set()
    for folder in search_dirs:
        if not folder.exists() or not folder.is_dir():
            continue
        try:
            for item in folder.iterdir():
                if not item.is_file() or item.suffix.lower() != ".pptx":
                    continue
                resolved = item.resolve()
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                try:
                    mtime = item.stat().st_mtime
                    if mtime >= since_ts - 2.0:
                        found.append(resolved)
                except Exception:
                    continue
        except Exception:
            continue
    return found


def execute_python_script_directly(py_code: str) -> tuple[bool, str, list[Path]]:
    TEMP_WORK_DIR.mkdir(parents=True, exist_ok=True)
    DESKTOP_DIR.mkdir(parents=True, exist_ok=True)

    run_start_ts = time.time()
    before_temp = snapshot_directory(TEMP_WORK_DIR)
    before_desktop = snapshot_directory(DESKTOP_DIR)

    ready_code = ensure_script_invokes_builder(py_code)
    script_file = TEMP_WORK_DIR / "build_pptx.py"
    script_file.write_text(ready_code, encoding="utf-8")
    state.created_temp_files.add(str(script_file.resolve()))

    creation_flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    sys_py = find_system_python_executable()

    try:
        stdout_text = ""
        stderr_text = ""
        return_code = 0

        if sys_py:
            proc = subprocess.run(
                [sys_py, str(script_file)],
                cwd=str(TEMP_WORK_DIR),
                capture_output=True,
                text=True,
                timeout=150,
                creationflags=creation_flags,
            )
            stdout_text = proc.stdout or ""
            stderr_text = proc.stderr or ""
            return_code = proc.returncode

            combined_err = stderr_text + "\n" + stdout_text
            if return_code != 0 and "No module named" in combined_err:
                installed = auto_install_missing_module(combined_err, sys_py)
                if installed:
                    proc = subprocess.run(
                        [sys_py, str(script_file)],
                        cwd=str(TEMP_WORK_DIR),
                        capture_output=True,
                        text=True,
                        timeout=150,
                        creationflags=creation_flags,
                    )
                    stdout_text = proc.stdout or ""
                    stderr_text = proc.stderr or ""
                    return_code = proc.returncode
        else:
            # Встроенное выполнение внутри процесса приложения (работает даже на ПК без отдельного Python!)
            state.log("Выполнение сборки презентации через встроенный движок python-pptx...")
            old_cwd = os.getcwd()
            os.chdir(str(TEMP_WORK_DIR))
            try:
                exec_globals = {"__name__": "__main__", "__file__": str(script_file)}
                exec(compile(ready_code, str(script_file), "exec"), exec_globals)
                return_code = 0
            except Exception as inproc_err:
                return_code = 1
                stderr_text = traceback.format_exc()
            finally:
                os.chdir(old_cwd)

        after_temp = snapshot_directory(TEMP_WORK_DIR)
        after_desktop = snapshot_directory(DESKTOP_DIR)

        new_temp = after_temp - before_temp
        for p in new_temp:
            state.created_temp_files.add(str(p))

        new_desktop = after_desktop - before_desktop
        new_pptx_on_desktop: list[Path] = []
        for p in new_desktop:
            state.created_desktop_files.add(str(p))
            if p.suffix.lower() == ".pptx":
                new_pptx_on_desktop.append(p)

        recent_pptx = find_recently_created_pptx(run_start_ts)
        for p in recent_pptx:
            if p.parent.resolve() == DESKTOP_DIR:
                if p not in new_pptx_on_desktop:
                    state.created_desktop_files.add(str(p))
                    new_pptx_on_desktop.append(p)
            else:
                target_desktop = DESKTOP_DIR / p.name
                try:
                    if target_desktop.exists():
                        target_desktop.unlink()
                    p.replace(target_desktop)
                    resolved_target = target_desktop.resolve()
                    state.created_desktop_files.add(str(resolved_target))
                    if resolved_target not in new_pptx_on_desktop:
                        new_pptx_on_desktop.append(resolved_target)
                    state.log(f"Файл {target_desktop.name} перенесен на Рабочий стол.")
                except Exception as move_err:
                    state.log(f"[WARN] Не удалось перенести {p.name} на Рабочий стол: {move_err}")

        out = stdout_text.strip()
        err = stderr_text.strip()
        success = return_code == 0 and len(new_pptx_on_desktop) > 0

        report_parts = [f"Exit code: {return_code}"]
        if new_pptx_on_desktop:
            names = ", ".join(p.name for p in new_pptx_on_desktop)
            report_parts.append(f"Созданы презентации на Рабочем столе: {names}")
        elif return_code == 0:
            report_parts.append(
                f"Скрипт завершился с Exit code: 0, но файл .pptx не был создан. "
                f"Убедись, что функция сборки вызывается в конце файла и вызывает prs.save(r'{DESKTOP_DIR}\\Presentation.pptx')."
            )
        if out:
            report_parts.append(f"STDOUT:\n{out}")
        if err:
            report_parts.append(f"STDERR:\n{err}")

        return success, enforce_char_limit("\n".join(report_parts), 4500), new_pptx_on_desktop

    except subprocess.TimeoutExpired:
        return False, "STDERR: Превышено время выполнения скрипта (150 сек).", []
    except Exception as e:
        return False, f"STDERR: Ошибка запуска Python: {e}", []


# --- PLAYWRIGHT: РЕЖИМ ИИ, ХОЛСТ И НАДЁЖНОЕ ИЗВЛЕЧЕНИЕ ПОЛНОГО КОДА ---
async def find_visible_chat_input(page: Page):
    selectors = [
        "textarea:not([name='csi']):not(.csi)",
        "div[contenteditable='true'][role='textbox']",
        "div[contenteditable='true']",
        "[role='textbox']",
    ]
    for sel in selectors:
        loc = page.locator(sel)
        count = await loc.count()
        for i in range(count - 1, -1, -1):
            cand = loc.nth(i)
            try:
                if await cand.is_visible():
                    box = await cand.bounding_box()
                    if box and box["width"] > 60 and box["height"] > 14:
                        return cand
            except Exception:
                continue
    return None


async def activate_canvas_mode(page: Page):
    state.log("Активация режима Холст (Canvas)...")
    try:
        direct_canvas = page.locator(
            "button:has-text('Холст'):visible, button:has-text('Canvas'):visible, "
            "[role='button']:has-text('Холст'):visible, [role='button']:has-text('Canvas'):visible"
        ).first
        if await direct_canvas.count() > 0:
            await direct_canvas.click()
            state.log("Режим Холст (Canvas) активирован напрямую.")
            await asyncio.sleep(0.6)
            return

        plus_selectors = [
            "button[aria-label*='Добавить']:visible",
            "button[aria-label*='Инструмент']:visible",
            "button[aria-label*='Меню']:visible",
            "button[aria-label*='Add']:visible",
            "button[aria-label*='Tools']:visible",
            "button[aria-label*='Plus']:visible",
            "button:has-text('+'):visible",
            "[role='button']:has-text('+'):visible",
        ]
        plus_clicked = False
        for _ in range(10):
            for sel in plus_selectors:
                btn = page.locator(sel).first
                if await btn.count() > 0:
                    await btn.click()
                    plus_clicked = True
                    break
            if plus_clicked:
                break

            input_box = await find_visible_chat_input(page)
            if input_box:
                box = await input_box.bounding_box()
                if box:
                    near_btn = page.locator("button:has(svg):visible, [role='button']:has(svg):visible")
                    cnt = await near_btn.count()
                    for idx in range(cnt):
                        cand = near_btn.nth(idx)
                        cb = await cand.bounding_box()
                        if cb and abs(cb["y"] - box["y"]) < 130 and cb["x"] <= box["x"] + 90 and cb["width"] <= 56:
                            await cand.click()
                            plus_clicked = True
                            break
            if plus_clicked:
                break
            await asyncio.sleep(0.5)

        if plus_clicked:
            await asyncio.sleep(0.6)
            menu_canvas = page.locator(
                "[role='menuitem']:has-text('Холст'):visible, [role='menuitem']:has-text('Canvas'):visible, "
                "[role='option']:has-text('Холст'):visible, [role='option']:has-text('Canvas'):visible, "
                "button:has-text('Холст'):visible, button:has-text('Canvas'):visible, "
                "div:has-text('Холст'):visible, div:has-text('Canvas'):visible"
            ).last
            if await menu_canvas.count() > 0:
                await menu_canvas.click()
                state.log("Режим Холст (Canvas) включен через меню.")
                await asyncio.sleep(0.6)
                return

        state.log("[WARN] Кнопка Холста не найдена явно — продолжаем в Режиме ИИ.")
    except Exception as e:
        state.log(f"[WARN] Ошибка при активации Холста: {e}")


async def open_ai_mode(page: Page, enable_canvas: bool = True):
    mode_label = "с Холстом (Canvas)" if enable_canvas else "без Холста (чистый чат)"
    state.log(f"Открытие Google Режима ИИ {mode_label}...")
    await page.goto("https://www.google.com/search?udm=50&hl=ru", wait_until="domcontentloaded", timeout=35000)
    await asyncio.sleep(1.8)

    input_box = await find_visible_chat_input(page)
    if not input_box:
        await page.goto("https://www.google.com/?hl=ru", wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(1.2)
        ai_btn = page.locator(
            "button:has-text('Режим ИИ'), a:has-text('Режим ИИ'), "
            "button:has-text('AI Mode'), a:has-text('AI Mode'), [aria-label*='Режим ИИ']"
        ).first
        if await ai_btn.count() > 0:
            await ai_btn.click()
            await asyncio.sleep(1.8)

    if enable_canvas:
        await activate_canvas_mode(page)
    else:
        try:
            close_chip = page.locator(
                "button[aria-label*='Холст'], button[aria-label*='Canvas'], [role='button']:has-text('Холст') button"
            ).first
            if await close_chip.count() > 0 and await close_chip.is_visible():
                await close_chip.click()
                await asyncio.sleep(0.4)
        except Exception:
            pass


async def send_message_to_ai(page: Page, text: str):
    bounded_text = enforce_char_limit(text, MAX_INPUT_CHARS)
    input_box = await find_visible_chat_input(page)
    if not input_box:
        raise RuntimeError("Не найдено поле ввода в Режиме ИИ. Проверьте авторизацию Google в профиле chrome_profile.")

    await input_box.click()
    await asyncio.sleep(0.2)

    try:
        set_os_clipboard(bounded_text)
        await page.keyboard.press("Control+V")
        await asyncio.sleep(0.4)
    finally:
        clear_os_clipboard()

    current_val = await page.evaluate(
        """() => {
            const el = document.activeElement;
            if (!el) return '';
            return el.value !== undefined ? el.value : (el.innerText || '');
        }"""
    )
    if len(current_val.strip()) < min(10, len(bounded_text.strip())):
        await page.keyboard.insert_text(bounded_text)
        await asyncio.sleep(0.35)

    await page.keyboard.press("Enter")
    await asyncio.sleep(0.5)

    send_btn = page.locator(
        "button[aria-label*='Отправить']:visible, button[aria-label*='Send']:visible, button[type='submit']:visible"
    ).last
    if await send_btn.count() > 0:
        try:
            still_has_text = await page.evaluate(
                """() => {
                    const el = document.activeElement;
                    if (!el) return false;
                    const t = el.value !== undefined ? el.value : (el.innerText || '');
                    return t.trim().length > 0;
                }"""
            )
            if still_has_text:
                await send_btn.click()
        except Exception:
            pass


async def count_ai_response_footers(page: Page) -> int:
    return await page.evaluate(
        """() => {
            const txt = document.body.innerText || '';
            const m = txt.match(/В ответах искусственного интеллекта могут быть ошибки/g);
            return m ? m.length : 0;
        }"""
    )


async def get_all_pre_hashes(page: Page) -> set[str]:
    hashes: set[str] = set()
    for frame in page.frames:
        try:
            blocks = await frame.evaluate(
                """() => {
                    const out = [];
                    for (const el of document.querySelectorAll('pre, code, .cm-content, .monaco-editor, textarea')) {
                        const t = (el.value !== undefined ? el.value : (el.textContent || '')).trim();
                        if (t.length >= 60) out.push(t);
                    }
                    return out;
                }"""
            )
            for b in blocks:
                hashes.add(hashlib.sha256(b.encode("utf-8")).hexdigest())
        except Exception:
            continue
    return hashes


async def wait_until_canvas_generation_complete(
    page: Page,
    anchor_marker: str,
    footers_before: int,
    known_hashes: set[str],
    timeout_sec: int = 120,
) -> tuple[str, bool]:
    start_ts = time.time()
    prev_sig = ""
    stable_ticks = 0

    await asyncio.sleep(3.5)

    while time.time() - start_ts < timeout_sec:
        if state.stop_requested:
            return "", False

        await asyncio.sleep(1.5)

        status = await page.evaluate(
            """(args) => {
                const { anchor, fBefore } = args;
                const fullText = document.body.innerText || '';
                const fMatches = fullText.match(/В ответах искусственного интеллекта могут быть ошибки/g);
                const fNow = fMatches ? fMatches.length : 0;

                let replyAfter = '';
                if (anchor) {
                    const idx = fullText.lastIndexOf(anchor);
                    if (idx !== -1) {
                        replyAfter = fullText.slice(idx + anchor.length);
                    }
                }
                if (!replyAfter && fNow > fBefore) {
                    const lines = fullText.split('\\n');
                    replyAfter = lines.slice(Math.max(0, lines.length - 50)).join('\\n');
                }

                const hasFilterError =
                    replyAfter.includes('Не удается дать ответ на этот поисковый запрос') ||
                    (fNow > fBefore && fullText.slice(-500).includes('Не удается дать ответ на этот поисковый запрос'));

                const btns = Array.from(document.querySelectorAll('button, [role="button"]'));
                const hasStopBtn = btns.some(b => {
                    const r = b.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const lbl = ((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')).toLowerCase();
                    return lbl.includes('остановить') || lbl.includes('stop generating') || lbl.includes('stop response');
                });

                return {
                    fNow,
                    replyAfter,
                    hasFilterError,
                    hasStopBtn,
                };
            }""",
            {"anchor": anchor_marker, "fBefore": footers_before},
        )

        new_editor_texts: list[str] = []
        for frame in page.frames:
            try:
                blocks = await frame.evaluate(
                    """() => {
                        const out = [];
                        for (const el of document.querySelectorAll('.monaco-editor, .cm-content, pre, code, textarea')) {
                            const t = (el.value !== undefined ? el.value : (el.textContent || '')).trim();
                            if (t.length >= 100) out.push(t);
                        }
                        return out;
                    }"""
                )
                for b in blocks:
                    h = hashlib.sha256(b.encode("utf-8")).hexdigest()
                    if h not in known_hashes:
                        new_editor_texts.append(b)
            except Exception:
                continue

        reply_after = status.get("replyAfter", "")
        f_now = status.get("fNow", 0)
        has_filter_error = status.get("hasFilterError", False)
        has_stop_btn = status.get("hasStopBtn", False)

        max_new_editor_len = max((len(t) for t in new_editor_texts), default=0)
        new_editor_tail = max(new_editor_texts, key=len)[-200:] if new_editor_texts else ""

        if has_filter_error:
            return reply_after, True

        has_new_footer = f_now > footers_before
        has_new_editor_code = max_new_editor_len > 120

        if not has_new_footer and not has_new_editor_code:
            continue

        if has_stop_btn:
            stable_ticks = 0
            continue

        sig = f"{f_now}:{max_new_editor_len}:{new_editor_tail}:{reply_after[-140:]}"
        if sig == prev_sig:
            stable_ticks += 1
            if stable_ticks >= 3:
                return reply_after, False
        else:
            stable_ticks = 0
            prev_sig = sig

    state.log("[WARN] Истек таймаут ожидания ответа ИИ (120 сек).")
    return "", False


async def extract_python_code_from_canvas_or_chat(
    page: Page, reply_after: str, known_hashes: set[str]
) -> str:
    valid_candidates: list[str] = []
    syntax_errors_seen: list[str] = []

    def try_accept_candidate(raw_text: str, source_name: str):
        cleaned = clean_extracted_python_code(raw_text)
        if not cleaned or len(cleaned) < 80:
            return
        h = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        if h in known_hashes:
            return
        is_ok, reason = validate_python_syntax_strict(cleaned)
        if is_ok:
            state.log(f"Извлечен валидный код из [{source_name}] ({len(cleaned)} симв., {len(cleaned.splitlines())} строк).")
            valid_candidates.append(cleaned)
        else:
            syntax_errors_seen.append(f"[{source_name}] {reason}")

    viewport = page.viewport_size or {"width": 1280, "height": 860}
    clear_os_clipboard()
    try:
        editor_loc = page.locator(".cm-content:visible, .monaco-editor:visible").last
        if await editor_loc.count() > 0:
            await editor_loc.click()
        else:
            await page.mouse.click(viewport["width"] * 0.72, viewport["height"] * 0.45)
        await asyncio.sleep(0.35)
        await page.keyboard.press("Control+A")
        await asyncio.sleep(0.35)
        await page.keyboard.press("Control+C")
        await asyncio.sleep(0.8)
        clip = get_os_clipboard()
        try_accept_candidate(clip, "Canvas_CtrlA_CtrlC")
    except Exception:
        pass
    finally:
        clear_os_clipboard()

    if valid_candidates:
        return max(valid_candidates, key=len)

    try:
        copy_btns = page.locator(
            "button[aria-label*='Скопировать']:visible, button[aria-label*='Copy']:visible, "
            "[role='button'][aria-label*='Скопировать']:visible, [role='button'][aria-label*='Copy']:visible"
        )
        cnt = await copy_btns.count()
        for idx in range(cnt - 1, -1, -1):
            btn = copy_btns.nth(idx)
            try:
                await btn.click()
                await asyncio.sleep(0.7)
                clip = get_os_clipboard()
                clear_os_clipboard()
                try_accept_candidate(clip, f"CopyBtn_{idx}")
                if valid_candidates:
                    return max(valid_candidates, key=len)
            except Exception:
                continue
    except Exception:
        pass
    finally:
        clear_os_clipboard()

    for f_idx, frame in enumerate(page.frames):
        try:
            frame_blocks = await frame.evaluate(
                """() => {
                    const out = [];
                    for (const el of document.querySelectorAll('pre, code, textarea')) {
                        const t = (el.value !== undefined ? el.value : (el.textContent || '')).trim();
                        if (t.length >= 120) out.push(t);
                    }
                    return out;
                }"""
            )
            for raw in frame_blocks:
                try_accept_candidate(raw, f"Frame{f_idx}_PRE")
        except Exception:
            continue

    for m in re.finditer(r"```(?:python|py)?\s*\n([\s\S]*?)```", reply_after, re.IGNORECASE):
        try_accept_candidate(m.group(1), "Markdown_Block")

    if valid_candidates:
        return max(valid_candidates, key=len)

    if syntax_errors_seen:
        state.log(f"[WARN] Найденный код оказался неполным или с ошибкой: {syntax_errors_seen[0]}")
    return ""


async def wait_cooldown():
    state.log(f"Пауза {REQUEST_COOLDOWN_SEC} сек. после получения ответа ИИ...")
    for _ in range(max(1, int(REQUEST_COOLDOWN_SEC * 2))):
        if state.stop_requested:
            return
        await asyncio.sleep(0.5)


# --- ОСНОВНОЙ ЦИКЛ ГЕНЕРАТОРА ПРЕЗЕНТАЦИЙ ---
async def presentation_agent_loop(topic: str):
    state.reset()
    cleanup_stale_chrome_locks()
    clear_os_clipboard()
    TEMP_WORK_DIR.mkdir(parents=True, exist_ok=True)
    DESKTOP_DIR.mkdir(parents=True, exist_ok=True)

    state.log(f"Запуск AI Presentation в фоновом режиме (headless=True). Папка: {DESKTOP_DIR}")

    anchor_tag = f"CANVAS_{int(time.time() * 1000)}"
    current_prompt = build_canvas_presentation_prompt(topic, DESKTOP_DIR, anchor_tag)
    current_anchor = f"Код: {anchor_tag}"
    executed_code_hashes: set[str] = set()
    last_failure_reason = "Не удалось создать файл презентации .pptx."
    filter_rejections = 0
    in_canvas_mode = True

    try:
        async with async_playwright() as p:
            context = await p.chromium.launch_persistent_context(
                user_data_dir=str(PROFILE_DIR),
                headless=True,
                viewport={"width": 1280, "height": 860},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/134.0.0.0 Safari/537.36"
                ),
                locale="ru-RU",
                args=[
                    "--window-size=1280,860",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            page = context.pages[0] if context.pages else await context.new_page()

            await open_ai_mode(page, enable_canvas=True)

            for attempt in range(1, MAX_RETRIES + 1):
                if state.stop_requested:
                    break

                state.cycle_count = attempt
                state.phase = "THINKING"
                state.progress_percent = 15 if attempt == 1 else 25
                state.log(f"Запрос к ИИ в режиме Холст (попытка {attempt} / {MAX_RETRIES})...")

                footers_before = await count_ai_response_footers(page)
                known_hashes_before = await get_all_pre_hashes(page)

                await send_message_to_ai(page, current_prompt)
                reply_after, was_filtered = await wait_until_canvas_generation_complete(
                    page, current_anchor, footers_before, known_hashes_before, timeout_sec=120
                )

                if state.stop_requested:
                    break

                await wait_cooldown()

                if state.stop_requested:
                    break

                if was_filtered:
                    filter_rejections += 1
                    last_failure_reason = "Поисковый фильтр отклонил запрос — повторяем."
                    state.log(f"[WARN] {last_failure_reason} (попытка {attempt}/{MAX_RETRIES})")
                    if filter_rejections >= 2 and in_canvas_mode:
                        in_canvas_mode = False
                        await open_ai_mode(page, enable_canvas=False)
                    anchor_tag = f"RETRY_{attempt}_{int(time.time() * 1000)}"
                    current_anchor = f"Код: {anchor_tag}"
                    current_prompt = (
                        f"Напиши в одном блоке кода ```python ... ``` компактный Python-скрипт на библиотеке python-pptx "
                        f"для создания презентации на тему «{topic}» (6 слайдов) с сохранением в '{DESKTOP_DIR}\\Presentation.pptx'.\n"
                        f"Код: {anchor_tag}"
                    )
                    continue

                py_code = await extract_python_code_from_canvas_or_chat(page, reply_after, known_hashes_before)

                if not py_code:
                    snippet = re.sub(r"\s+", " ", reply_after).strip()[:160]
                    last_failure_reason = (
                        f"Не удалось получить полный синтаксически корректный Python-скрипт от ИИ (ответ: {snippet or 'пусто'})."
                    )
                    state.log(f"[WARN] {last_failure_reason} (попытка {attempt}/{MAX_RETRIES})")
                    if in_canvas_mode:
                        in_canvas_mode = False
                        await open_ai_mode(page, enable_canvas=False)
                    anchor_tag = f"NOCODE_{attempt}_{int(time.time() * 1000)}"
                    current_anchor = f"Код: {anchor_tag}"
                    current_prompt = (
                        f"Выведи полный, законченный без обрывов Python-скрипт (python-pptx) в одном блоке ```python ... ``` "
                        f"для презентации «{topic}» с сохранением в '{DESKTOP_DIR}\\Presentation.pptx'.\n"
                        f"Код: {anchor_tag}"
                    )
                    continue

                code_hash = hashlib.sha256(py_code.encode("utf-8")).hexdigest()
                if code_hash in executed_code_hashes:
                    last_failure_reason = "ИИ вернул дубликат уже проверенного кода."
                    state.log(f"[WARN] {last_failure_reason}")
                    anchor_tag = f"DUP_{attempt}_{int(time.time() * 1000)}"
                    current_anchor = f"Код: {anchor_tag}"
                    current_prompt = (
                        f"Напиши обновленный и исправленный Python-скрипт для презентации «{topic}» "
                        f"с сохранением в '{DESKTOP_DIR}\\Presentation.pptx'.\n"
                        f"Код: {anchor_tag}"
                    )
                    continue

                executed_code_hashes.add(code_hash)
                state.phase = "SECURITY_CHECK"
                state.progress_percent = 55

                is_safe, safety_verdict = check_presentation_code_safety(py_code)
                state.log(f"Результат автопроверки кода: {safety_verdict}")

                if not is_safe:
                    last_failure_reason = safety_verdict
                    state.log(f"[SECURITY BLOCK] Выполнение заблокировано: {safety_verdict}", is_err=True)
                    anchor_tag = f"SAFE_{attempt}_{int(time.time() * 1000)}"
                    current_anchor = f"Код: {anchor_tag}"
                    current_prompt = (
                        f"Предыдущий скрипт отклонен автофильтром ({safety_verdict}). "
                        f"Напиши чистый скрипт исключительно на библиотеке python-pptx без системных, сетевых или файловых вызовов "
                        f"(только сохранение .pptx в '{DESKTOP_DIR}') на тему «{topic}».\n"
                        f"Код: {anchor_tag}"
                    )
                    continue

                state.phase = "EXECUTING"
                state.progress_percent = 75
                state.log("Автопроверка пройдена. Запускаем сборку презентации...")

                ok, exec_report, created_pptx = execute_python_script_directly(py_code)
                state.actions_executed += 1

                if ok and len(created_pptx) > 0:
                    state.progress_percent = 100
                    state.phase = "DONE"
                    names = ", ".join(p.name for p in created_pptx)
                    state.log(f"Готово! Презентация создана на Рабочем столе: {names}")
                    break

                last_failure_reason = exec_report[:320]
                state.log(
                    f"[WARN] Ошибка при запуске скрипта (попытка {attempt}/{MAX_RETRIES}): {exec_report[:220]}",
                    is_err=False,
                )
                if in_canvas_mode:
                    in_canvas_mode = False
                    await open_ai_mode(page, enable_canvas=False)
                anchor_tag = f"FIX_{attempt}_{int(time.time() * 1000)}"
                current_anchor = f"Код: {anchor_tag}"
                current_prompt = (
                    f"При запуске скрипта возникла ошибка:\n{exec_report}\n\n"
                    f"Исправь ошибку и выведи полный исправленный Python-скрипт "
                    f"для презентации «{topic}» с сохранением в '{DESKTOP_DIR}\\Presentation.pptx'.\n"
                    f"Код: {anchor_tag}"
                )
            else:
                if state.phase != "DONE" and not state.stop_requested:
                    raise RuntimeError(last_failure_reason)

            await context.close()

    except BaseException as exc:
        err_details = f"{type(exc).__name__}: {exc}"
        state.phase = "ERROR"
        state.log(f"Сбой генератора: {err_details}", is_err=True)
        traceback.print_exc()
    finally:
        clear_os_clipboard()
        cleanup_non_presentation_temp_files()
        state.is_running = False
        if state.phase not in ("DONE", "ERROR"):
            state.phase = "IDLE"


def start_background_agent(topic: str):
    def runner():
        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(presentation_agent_loop(topic))
        finally:
            loop.close()

    t = threading.Thread(target=runner, daemon=True)
    t.start()


# --- API ЭНДПОИНТЫ ---
@app.get("/", response_class=HTMLResponse)
async def serve_index():
    index_file = BUNDLE_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return HTMLResponse("<h3>Файл index.html не найден</h3>", status_code=404)


@app.post("/api/agent/start")
async def api_start(req: StartRequest):
    if state.is_running:
        raise HTTPException(status_code=400, detail="Генерация уже запущена.")
    topic = req.prompt.strip()
    if not topic:
        raise HTTPException(status_code=400, detail="Укажите тему презентации.")
    start_background_agent(topic)
    return {"status": "started", "desktop": str(DESKTOP_DIR)}


@app.post("/api/agent/stop")
async def api_stop():
    if state.is_running:
        state.stop_requested = True
        state.log("Запрошена остановка генерации пользователем...")
    return {"status": "stopping"}


@app.get("/api/agent/state")
async def api_state():
    return {
        "is_running": state.is_running,
        "phase": state.phase,
        "cycle_count": state.cycle_count,
        "max_cycles": state.max_cycles,
        "actions_executed": state.actions_executed,
        "progress_percent": state.progress_percent,
        "last_error": state.last_error,
        "desktop_files": [Path(p).name for p in state.created_desktop_files if Path(p).exists()],
        "logs": state.logs[-40:],
    }


def wait_for_server_ready(host: str, port: int, timeout: float = 8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.3):
                return True
        except OSError:
            time.sleep(0.1)
    return False


if __name__ == "__main__":
    multiprocessing.freeze_support()

    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        _single_instance_mutex = kernel32.CreateMutexW(
            None, False, "Local\\AI_Presentation_SingleInstance_Mutex"
        )
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            existing_hwnd = user32.FindWindowW(None, "AI Presentation")
            if existing_hwnd:
                user32.ShowWindow(existing_hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(existing_hwnd)
            os._exit(0)

    import uvicorn
    import webview

    def run_server():
        uvicorn.run(app, host="127.0.0.1", port=8000, log_config=None)

    server_thread = threading.Thread(target=run_server, daemon=True)
    server_thread.start()
    wait_for_server_ready("127.0.0.1", 8000, timeout=8.0)

    webview.create_window(
        title="AI Presentation",
        url="http://127.0.0.1:8000",
        width=1180,
        height=780,
        min_size=(860, 620),
        background_color="#03050a",
    )
    webview.start()
    os._exit(0)
