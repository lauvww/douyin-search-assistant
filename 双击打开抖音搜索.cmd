@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "DOUYIN_ENV_DIR=.venv"

if exist ".env" (
    for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env") do (
        if /i "%%A"=="DOUYIN_ENV_DIR" set "DOUYIN_ENV_DIR=%%~B"
    )
)

if exist "%DOUYIN_ENV_DIR%\Scripts\python.exe" (
    set "PYTHON_EXE=%DOUYIN_ENV_DIR%\Scripts\python.exe"
    goto :run
)

if exist "%~dp0%DOUYIN_ENV_DIR%\Scripts\python.exe" (
    set "PYTHON_EXE=%~dp0%DOUYIN_ENV_DIR%\Scripts\python.exe"
    goto :run
)

echo 未找到 .env 指定的项目环境：%DOUYIN_ENV_DIR%\Scripts\python.exe
echo 请先运行“安装项目环境.cmd”，创建项目本地 .venv 环境。
pause
exit /b 1

:run
"%PYTHON_EXE%" -B douyin_search_assistant.py
if errorlevel 1 pause

