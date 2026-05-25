from __future__ import annotations

import base64
import ctypes
import os
import shutil
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path


SOURCE_ROOT = Path(__file__).resolve().parent
IS_FROZEN_RUNTIME = bool(getattr(sys, "frozen", False))
APP_ROOT = Path(sys.executable).resolve().parent if IS_FROZEN_RUNTIME else SOURCE_ROOT
BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", APP_ROOT))
ENV_FILE = APP_ROOT / ".env"
BUNDLED_ENV_FILE = BUNDLE_ROOT / ".env"
ENV_LOAD_ERROR: str | None = None
DEFAULT_INSTALL_ROOT = Path(r"D:\抖音视频下载助手")
DEFAULT_INSTALL_FOLDER_NAME = DEFAULT_INSTALL_ROOT.name
INSTALLED_EXE_NAME = "抖音视频下载助手.exe"
SELF_INSTALL_ENV_FLAG = "DOUYIN_SELF_INSTALL_RELAUNCHED"
INSTALL_STATE_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "DouyinVideoDownloadAssistant"
INSTALL_STATE_FILE = INSTALL_STATE_DIR / "install_root.txt"

DEFAULT_CONFIG = {
    "DOUYIN_ENV_DIR": ".venv",
    "DOUYIN_OUTPUT_DIR": "Videos",
    "DOUYIN_EDGE_PROFILE_DIR": ".edge_profile_auto",
    "DOUYIN_DEBUG_LOG_DIR": "logs",
    "DOUYIN_ARTIFACT_DIR": "artifacts",
    "DOUYIN_MAX_SINGLE_VIDEO_DURATION": "45",
    "DOUYIN_SCROLL_ROUNDS": "10",
    "DOUYIN_MAX_CANDIDATES_FOR_SIMILARITY": "20",
    "DOUYIN_MAX_DOWNLOAD_COUNT": "15",
    "DOUYIN_SIMILARITY_THRESHOLD": "0.72",
    "DOUYIN_MAX_DOWNLOADS_PER_AUTHOR": "2",
    "DOUYIN_MIN_CONTENT_SCORE": "0.15",
    "DOUYIN_NEGATIVE_CONTENT_FLOOR": "0.25",
}
INVALID_PATH_CHARS = '<>:"/\\|?*'


def is_frozen_runtime() -> bool:
    return IS_FROZEN_RUNTIME


def get_app_root() -> Path:
    return APP_ROOT


def get_source_root() -> Path:
    return SOURCE_ROOT


def get_runtime_mode_label() -> str:
    return "exe" if IS_FROZEN_RUNTIME else "source"


def get_app_icon_path() -> Path | None:
    candidates = [
        BUNDLE_ROOT / "assets" / "app_icon.ico",
        APP_ROOT / "assets" / "app_icon.ico",
        SOURCE_ROOT / "assets" / "app_icon.ico",
    ]
    for path in candidates:
        if path.exists():
            return path
    return None


def get_install_state_file() -> Path:
    return INSTALL_STATE_FILE


def read_saved_install_root() -> Path | None:
    if not INSTALL_STATE_FILE.exists():
        return None
    try:
        raw_value = INSTALL_STATE_FILE.read_text(encoding="utf-8-sig").strip()
    except Exception:
        return None
    if not raw_value:
        return None
    return Path(os.path.expandvars(os.path.expanduser(raw_value)))


def save_install_root(path: Path) -> None:
    try:
        INSTALL_STATE_DIR.mkdir(parents=True, exist_ok=True)
        INSTALL_STATE_FILE.write_text(str(path), encoding="utf-8")
    except Exception:
        return


def get_runtime_root() -> Path:
    if not IS_FROZEN_RUNTIME:
        return APP_ROOT
    configured_root = ENV_VALUES.get("DOUYIN_INSTALL_ROOT") or ENV_VALUES.get("DOUYIN_APP_DATA_ROOT")
    if configured_root:
        return Path(os.path.expandvars(os.path.expanduser(configured_root)))
    saved_root = read_saved_install_root()
    if saved_root is not None:
        return saved_root
    return DEFAULT_INSTALL_ROOT


def set_runtime_root(path: Path) -> Path:
    target = Path(os.path.expandvars(os.path.expanduser(str(path)))).resolve()
    save_install_root(target)
    ENV_VALUES["DOUYIN_INSTALL_ROOT"] = str(target)
    os.environ["DOUYIN_INSTALL_ROOT"] = str(target)
    return target


def path_anchor_exists(path: Path) -> bool:
    try:
        anchor = Path(path).anchor
        if not anchor:
            return True
        return Path(anchor).exists()
    except Exception:
        return False


def get_install_picker_initial_dir() -> Path:
    candidates = [
        Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Documents",
        Path(os.environ.get("USERPROFILE", str(Path.home()))),
        Path.home(),
    ]
    for candidate in candidates:
        try:
            if candidate.exists():
                return candidate
        except Exception:
            continue
    return Path.cwd()


def normalize_install_root_selection(selected: Path) -> Path:
    target = Path(os.path.expandvars(os.path.expanduser(str(selected)))).resolve()
    if target.name != DEFAULT_INSTALL_FOLDER_NAME:
        target = target / DEFAULT_INSTALL_FOLDER_NAME
    return target


def ensure_path_writable(path: Path) -> tuple[bool, str | None]:
    if not path_anchor_exists(path):
        return False, f"磁盘不存在：{Path(path).anchor or path}"
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".write_test_{uuid.uuid4().hex}.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True, None
    except Exception as exc:
        return False, str(exc)


def show_startup_message(kind: str, title: str, message: str) -> None:
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            if kind == "error":
                messagebox.showerror(title, message, parent=root)
            elif kind == "warning":
                messagebox.showwarning(title, message, parent=root)
            else:
                messagebox.showinfo(title, message, parent=root)
        finally:
            root.destroy()
    except Exception:
        return


def choose_install_root_interactively(reason: str) -> Path | None:
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        try:
            messagebox.showinfo(
                "选择保存位置",
                (
                    f"{reason}\n\n"
                    "请先选择一个可用的磁盘或文件夹。程序会在你选择的位置中创建"
                    f"“{DEFAULT_INSTALL_FOLDER_NAME}”文件夹，并把软件、视频、运行记录和问题记录放在里面。"
                ),
                parent=root,
            )
            while True:
                selected = filedialog.askdirectory(
                    title="选择安装和保存位置",
                    initialdir=str(get_install_picker_initial_dir()),
                    parent=root,
                )
                if not selected:
                    messagebox.showwarning(
                        "未选择保存位置",
                        "没有选择保存位置，程序已退出。下次启动时可以重新选择。",
                        parent=root,
                    )
                    return None
                target = normalize_install_root_selection(Path(selected))
                ok, error = ensure_path_writable(target)
                if ok:
                    return set_runtime_root(target)
                retry = messagebox.askretrycancel(
                    "保存位置不可用",
                    f"这个位置无法使用：\n{target}\n\n原因：{error}\n\n请重新选择其他位置。",
                    parent=root,
                )
                if not retry:
                    return None
        finally:
            root.destroy()
    except Exception as exc:
        fallback = normalize_install_root_selection(get_install_picker_initial_dir())
        ok, error = ensure_path_writable(fallback)
        if ok:
            return set_runtime_root(fallback)
        show_startup_message(
            "error",
            "保存位置不可用",
            f"无法打开保存位置选择窗口，也无法使用默认备用位置。\n\n错误：{exc}\n备用位置错误：{error}",
        )
        return None


def ensure_frozen_runtime_root_ready(prompt_user: bool = False) -> Path | None:
    runtime_root = get_runtime_root()
    ok, error = ensure_path_writable(runtime_root)
    if ok:
        return set_runtime_root(runtime_root)
    if not prompt_user:
        return None
    if not path_anchor_exists(runtime_root):
        reason = f"没有检测到默认保存位置所在的磁盘：{Path(runtime_root).anchor or runtime_root}"
    else:
        reason = f"默认保存位置暂时不可用：{runtime_root}\n原因：{error}"
    return choose_install_root_interactively(reason)


def get_env_file_path() -> Path:
    if IS_FROZEN_RUNTIME and not ENV_FILE.exists() and BUNDLED_ENV_FILE.exists():
        return BUNDLED_ENV_FILE
    return ENV_FILE


def get_writable_env_file_path() -> Path:
    if IS_FROZEN_RUNTIME:
        return get_runtime_root() / ".env"
    return ENV_FILE


def get_env_load_error() -> str | None:
    return ENV_LOAD_ERROR


def read_env_values(path: Path) -> tuple[dict[str, str], str | None]:
    values: dict[str, str] = {}
    if not path.exists():
        return values, None

    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except Exception as exc:
        return values, str(exc)

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values, None


def load_env_file(path: Path | None = None) -> dict[str, str]:
    global ENV_LOAD_ERROR
    target = path or get_env_file_path()
    values, error = read_env_values(target)
    errors = [error] if error else []

    if path is None and IS_FROZEN_RUNTIME:
        configured_root = values.get("DOUYIN_INSTALL_ROOT") or values.get("DOUYIN_APP_DATA_ROOT")
        if configured_root:
            runtime_root = Path(os.path.expandvars(os.path.expanduser(configured_root)))
        else:
            runtime_root = read_saved_install_root() or DEFAULT_INSTALL_ROOT
        runtime_env = runtime_root / ".env"
        if runtime_env != target:
            runtime_values, runtime_error = read_env_values(runtime_env)
            values.update(runtime_values)
            if runtime_error:
                errors.append(runtime_error)

    ENV_LOAD_ERROR = "; ".join(errors) if errors else None
    return values


ENV_VALUES = load_env_file()


def get_config_value(name: str, default: str | None = None) -> str:
    if ENV_VALUES.get(name):
        return ENV_VALUES[name]
    if default is not None:
        return default
    return DEFAULT_CONFIG.get(name, "")


def get_config_int(name: str, default: int | None = None) -> int:
    fallback = str(default) if default is not None else DEFAULT_CONFIG.get(name, "0")
    raw_value = get_config_value(name, fallback)
    try:
        return int(raw_value)
    except ValueError:
        try:
            return int(fallback)
        except ValueError:
            return 0


def get_config_float(name: str, default: float | None = None) -> float:
    fallback = str(default) if default is not None else DEFAULT_CONFIG.get(name, "0")
    raw_value = get_config_value(name, fallback)
    try:
        return float(raw_value)
    except ValueError:
        try:
            return float(fallback)
        except ValueError:
            return 0.0


def save_env_overrides(updates: dict[str, str | int | float]) -> Path:
    target = get_writable_env_file_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    normalized_updates = {str(key): str(value) for key, value in updates.items()}

    if target.exists():
        try:
            lines = target.read_text(encoding="utf-8-sig").splitlines()
        except Exception:
            lines = []
    else:
        lines = []

    seen: set[str] = set()
    output_lines: list[str] = []
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or "=" not in raw_line:
            output_lines.append(raw_line)
            continue

        key, _value = raw_line.split("=", 1)
        clean_key = key.strip()
        if clean_key in normalized_updates:
            output_lines.append(f"{clean_key}={normalized_updates[clean_key]}")
            seen.add(clean_key)
        else:
            output_lines.append(raw_line)

    missing = [key for key in normalized_updates if key not in seen]
    if missing and output_lines and output_lines[-1].strip():
        output_lines.append("")
    for key in missing:
        output_lines.append(f"{key}={normalized_updates[key]}")

    target.write_text("\n".join(output_lines).rstrip() + "\n", encoding="utf-8")
    ENV_VALUES.update(normalized_updates)
    return target


def resolve_project_path(raw_value: str) -> Path:
    expanded = os.path.expandvars(os.path.expanduser(raw_value))
    path = Path(expanded)
    if path.is_absolute():
        return path
    return get_runtime_root() / path


def get_project_path(name: str, default: str) -> Path:
    return resolve_project_path(get_config_value(name, default))


def sanitize_runtime_segment(value: str, fallback: str) -> str:
    normalized = " ".join(str(value or "").split())
    cleaned = "".join(ch if ch not in INVALID_PATH_CHARS and ord(ch) >= 32 else "_" for ch in normalized)
    return cleaned[:80].strip(" .") or fallback


def make_session_timestamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def ensure_runtime_directories() -> dict[str, Path]:
    root = get_runtime_root()
    root.mkdir(parents=True, exist_ok=True)
    directories = {
        "runtime_root": root,
        "output_dir": get_project_path("DOUYIN_OUTPUT_DIR", DEFAULT_CONFIG["DOUYIN_OUTPUT_DIR"]),
        "profile_dir": get_project_path("DOUYIN_EDGE_PROFILE_DIR", DEFAULT_CONFIG["DOUYIN_EDGE_PROFILE_DIR"]),
        "debug_log_dir": get_project_path("DOUYIN_DEBUG_LOG_DIR", DEFAULT_CONFIG["DOUYIN_DEBUG_LOG_DIR"]),
        "artifact_dir": get_project_path("DOUYIN_ARTIFACT_DIR", DEFAULT_CONFIG["DOUYIN_ARTIFACT_DIR"]),
    }
    for path in directories.values():
        path.mkdir(parents=True, exist_ok=True)
    return directories


def get_desktop_dir() -> Path:
    return Path(os.environ.get("USERPROFILE", str(Path.home()))) / "Desktop"


def quote_powershell_single(value: Path | str) -> str:
    return str(value).replace("'", "''")


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


def _guid(value: str) -> _GUID:
    item = uuid.UUID(value)
    return _GUID(
        item.time_low,
        item.time_mid,
        item.time_hi_version,
        (ctypes.c_ubyte * 8).from_buffer_copy(item.bytes[8:]),
    )


def create_windows_shortcut(shortcut_path: Path, target: Path, working_dir: Path) -> bool:
    if os.name != "nt":
        return False
    ole32 = ctypes.OleDLL("ole32")
    clsid_shell_link = _guid("00021401-0000-0000-C000-000000000046")
    iid_shell_link = _guid("000214F9-0000-0000-C000-000000000046")
    iid_persist_file = _guid("0000010B-0000-0000-C000-000000000046")
    clsctx_inproc_server = 1
    shell_link = ctypes.c_void_p()
    initialized = False
    try:
        hr = ole32.CoInitialize(None)
        initialized = hr >= 0
        hr = ole32.CoCreateInstance(
            ctypes.byref(clsid_shell_link),
            None,
            clsctx_inproc_server,
            ctypes.byref(iid_shell_link),
            ctypes.byref(shell_link),
        )
        if hr < 0 or not shell_link.value:
            return False

        shell_vtbl = ctypes.cast(shell_link, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        set_description = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_wchar_p)(shell_vtbl[7])
        set_working_dir = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_wchar_p)(shell_vtbl[9])
        set_icon_location = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int)(shell_vtbl[17])
        set_path = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_wchar_p)(shell_vtbl[20])
        release_shell = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(shell_vtbl[2])
        query_interface = ctypes.WINFUNCTYPE(
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )(shell_vtbl[0])

        if set_path(shell_link, str(target)) < 0:
            return False
        set_working_dir(shell_link, str(working_dir))
        set_icon_location(shell_link, str(target), 0)
        set_description(shell_link, "抖音视频下载助手")

        persist_file = ctypes.c_void_p()
        if query_interface(shell_link, ctypes.byref(iid_persist_file), ctypes.byref(persist_file)) < 0 or not persist_file.value:
            return False
        persist_vtbl = ctypes.cast(persist_file, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        save = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_bool)(persist_vtbl[6])
        release_persist = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(persist_vtbl[2])
        try:
            shortcut_path.parent.mkdir(parents=True, exist_ok=True)
            return save(persist_file, str(shortcut_path), True) >= 0 and shortcut_path.exists()
        finally:
            release_persist(persist_file)
    except Exception:
        return False
    finally:
        if shell_link.value:
            try:
                shell_vtbl = ctypes.cast(shell_link, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                release_shell = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(shell_vtbl[2])
                release_shell(shell_link)
            except Exception:
                pass
        if initialized:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


def ensure_desktop_shortcut(shortcut_name: str = "抖音视频下载助手", target_path: Path | None = None) -> Path | None:
    if not IS_FROZEN_RUNTIME:
        return None
    desktop = get_desktop_dir()
    if not desktop.exists():
        return None
    shortcut_path = desktop / f"{shortcut_name}.lnk"
    target = Path(target_path or sys.executable).resolve()
    working_dir = target.parent
    if create_windows_shortcut(shortcut_path, target, working_dir):
        return shortcut_path

    shortcut_text = quote_powershell_single(shortcut_path)
    target_text = quote_powershell_single(target)
    working_dir_text = quote_powershell_single(working_dir)
    command = (
        "$shell = New-Object -ComObject WScript.Shell; "
        f"$shortcut = $shell.CreateShortcut('{shortcut_text}'); "
        f"$shortcut.TargetPath = '{target_text}'; "
        f"$shortcut.WorkingDirectory = '{working_dir_text}'; "
        "$shortcut.Save()"
    )
    encoded_command = base64.b64encode(command.encode("utf-16le")).decode("ascii")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                encoded_command,
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            timeout=10,
        )
    except Exception:
        return None
    if result.returncode != 0 or not shortcut_path.exists():
        return None
    return shortcut_path


def get_installed_executable_path(runtime_root: Path | None = None) -> Path:
    return (runtime_root or get_runtime_root()) / INSTALLED_EXE_NAME


def is_same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except Exception:
        return str(left.absolute()).lower() == str(right.absolute()).lower()


def launch_detached_executable(target: Path) -> None:
    creationflags = 0
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        creationflags |= subprocess.CREATE_NO_WINDOW
    if hasattr(subprocess, "DETACHED_PROCESS"):
        creationflags |= subprocess.DETACHED_PROCESS
    env = os.environ.copy()
    env[SELF_INSTALL_ENV_FLAG] = "1"
    env["DOUYIN_INSTALL_ROOT"] = str(target.parent)
    subprocess.Popen(
        [str(target), *sys.argv[1:]],
        cwd=str(target.parent),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )


def ensure_frozen_self_installed() -> bool:
    if not IS_FROZEN_RUNTIME:
        return False
    if os.environ.get(SELF_INSTALL_ENV_FLAG) == "1":
        return False

    current = Path(sys.executable).resolve()
    runtime_root = ensure_frozen_runtime_root_ready(prompt_user=True)
    if runtime_root is None:
        return True
    target = get_installed_executable_path(runtime_root).resolve()
    if is_same_path(current, target):
        set_runtime_root(runtime_root)
        if ensure_frozen_runtime_root_ready(prompt_user=True) is None:
            return True
        ensure_desktop_shortcut(target_path=target)
        return False

    set_runtime_root(runtime_root)
    try:
        temp_target = target.with_suffix(".tmp")
        if temp_target.exists():
            temp_target.unlink()
        shutil.copy2(current, temp_target)
        if target.exists():
            target.unlink()
        temp_target.replace(target)
    except Exception:
        if not target.exists():
            show_startup_message(
                "error",
                "安装失败",
                f"无法把程序复制到选择的保存位置：\n{target}\n\n请重新启动程序并选择其他位置。",
            )
            return True

    ensure_runtime_directories()
    ensure_desktop_shortcut(target_path=target)
    launch_detached_executable(target)
    return True


def build_keyword_session_paths(keyword: str, session_timestamp: str | None = None) -> dict[str, Path | str]:
    roots = ensure_runtime_directories()
    timestamp = session_timestamp or make_session_timestamp()
    safe_keyword = sanitize_runtime_segment(keyword, "未命名关键词")
    output_dir = roots["output_dir"] / safe_keyword / timestamp
    log_dir = roots["debug_log_dir"] / safe_keyword / timestamp
    artifact_dir = roots["artifact_dir"] / safe_keyword / timestamp
    return {
        "timestamp": timestamp,
        "safe_keyword": safe_keyword,
        "output_dir": output_dir,
        "log_dir": log_dir,
        "artifact_dir": artifact_dir,
        "profile_dir": roots["profile_dir"],
    }


def build_gui_log_path(runtime_label: str, session_timestamp: str | None = None) -> Path:
    roots = ensure_runtime_directories()
    timestamp = session_timestamp or make_session_timestamp()
    gui_dir = roots["debug_log_dir"] / "_ui" / timestamp
    gui_dir.mkdir(parents=True, exist_ok=True)
    suffix = sanitize_runtime_segment(runtime_label, "gui")
    return gui_dir / f"{suffix}.log"


def get_project_python_path() -> Path:
    env_dir = get_project_path("DOUYIN_ENV_DIR", DEFAULT_CONFIG["DOUYIN_ENV_DIR"])
    return env_dir / "Scripts" / "python.exe"


def get_edge_paths() -> list[Path]:
    configured_edge = get_config_value("DOUYIN_EDGE_PATH", "")
    paths: list[Path] = []
    if configured_edge:
        paths.append(resolve_project_path(configured_edge))

    paths.extend(
        [
            Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
            Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
            Path.home() / r"AppData\Local\Microsoft\Edge\Application\msedge.exe",
        ]
    )
    return paths
