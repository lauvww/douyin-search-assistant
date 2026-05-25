@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "DOUYIN_ENV_DIR=.venv"

if exist ".env" (
    for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env") do (
        if /i "%%A"=="DOUYIN_ENV_DIR" set "DOUYIN_ENV_DIR=%%~B"
    )
)

set "PROJECT_ENV_PYTHON=%DOUYIN_ENV_DIR%\Scripts\python.exe"
if not exist "%PROJECT_ENV_PYTHON%" set "PROJECT_ENV_PYTHON=%~dp0%DOUYIN_ENV_DIR%\Scripts\python.exe"

if exist "%PROJECT_ENV_PYTHON%" goto :install_deps

:create_env
echo 正在创建项目环境：%DOUYIN_ENV_DIR%
python -m venv "%DOUYIN_ENV_DIR%"
if errorlevel 1 (
    echo 创建项目环境失败。请先安装 Python 3.10 以上版本，并确认 python 命令可用。
    pause
    exit /b 1
)

set "PROJECT_ENV_PYTHON=%DOUYIN_ENV_DIR%\Scripts\python.exe"
if not exist "%PROJECT_ENV_PYTHON%" set "PROJECT_ENV_PYTHON=%~dp0%DOUYIN_ENV_DIR%\Scripts\python.exe"

:install_deps
echo 正在安装项目依赖，请保持网络可用。
"%PROJECT_ENV_PYTHON%" -m pip install --upgrade pip
if errorlevel 1 goto :failed

"%PROJECT_ENV_PYTHON%" -m pip install -r requirements.txt
if errorlevel 1 goto :failed

"%PROJECT_ENV_PYTHON%" -B -c "import cv2, numpy, PIL, playwright, yt_dlp, rapidocr_onnxruntime; print('环境检查通过')"
if errorlevel 1 goto :failed

echo.
echo 项目环境已准备好。以后可直接双击“双击打开抖音搜索.cmd”启动。
pause
exit /b 0

:failed
echo.
echo 环境安装或检查失败，请确认网络正常，并检查上面的错误提示。
pause
exit /b 1
