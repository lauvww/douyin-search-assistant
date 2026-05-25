from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from project_config import ensure_frozen_self_installed, get_project_python_path, is_frozen_runtime


def should_relaunch() -> bool:
    if is_frozen_runtime():
        return False
    project_python = get_project_python_path()
    if not project_python.exists():
        raise RuntimeError(f"未找到 .env 指定的项目环境：{project_python}。请先运行“安装项目环境.cmd”。")
    try:
        return Path(sys.executable).resolve() != project_python.resolve()
    except Exception:
        return True


def relaunch_with_project_python() -> None:
    project_python = get_project_python_path()
    target = Path(__file__).with_name("douyin_search_gui.py")
    subprocess.Popen([str(project_python), "-B", str(target)])


if __name__ == "__main__":
    if ensure_frozen_self_installed():
        raise SystemExit(0)

    if should_relaunch():
        relaunch_with_project_python()
        raise SystemExit(0)

    from douyin_search_gui import main

    main()
