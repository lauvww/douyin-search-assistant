# -*- mode: python ; coding: utf-8 -*-
from __future__ import annotations

from pathlib import Path

from PyInstaller.utils.hooks import collect_all


project_root = Path(globals().get("SPECPATH", Path.cwd())).resolve()
entry_script = project_root / "douyin_search_assistant.py"

datas = []
binaries = []
hiddenimports = []

for package_name in [
    "playwright",
    "rapidocr_onnxruntime",
    "cv2",
    "numpy",
    "PIL",
    "yt_dlp",
    "onnxruntime",
    "pyee",
    "greenlet",
]:
    try:
        package_datas, package_binaries, package_hiddenimports = collect_all(package_name)
    except Exception:
        continue
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hiddenimports

env_file = project_root / ".env"
if env_file.exists():
    datas.append((str(env_file), "."))

icon_file = project_root / "assets" / "app_icon.ico"
if icon_file.exists():
    datas.append((str(icon_file), "assets"))

hiddenimports += [
    "douyin_search_gui",
    "douyin_video_pipeline",
    "project_config",
]


a = Analysis(
    [str(entry_script)],
    pathex=[str(project_root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    exclude_binaries=False,
    name="douyin_search_assistant",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(icon_file) if icon_file.exists() else None,
    disable_windowed_traceback=False,
)

