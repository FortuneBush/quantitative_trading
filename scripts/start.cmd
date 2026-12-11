@echo off
rem One-click launcher. Creates .venv and installs requirements on first run.
rem Usage: scripts\start.cmd [--provider mock] [--port 8001] [--no-browser]
setlocal
chcp 65001 >nul
cd /d "%~dp0.."

if not exist ".venv\Scripts\python.exe" (
    echo [1/2] 正在创建虚拟环境 .venv ...
    where py >nul 2>nul
    if errorlevel 1 (
        python -m venv .venv
    ) else (
        py -3 -m venv .venv
    )
    if errorlevel 1 (
        echo 创建虚拟环境失败：请先安装 Python 3.9 或更高版本。
        pause
        exit /b 1
    )
)

".venv\Scripts\python.exe" -c "import fastapi, uvicorn, akshare" >nul 2>nul
if errorlevel 1 (
    echo [2/2] 正在安装依赖（首次需要几分钟）...
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
    if errorlevel 1 (
        echo 安装依赖失败，请检查网络后重试。
        pause
        exit /b 1
    )
)

".venv\Scripts\python.exe" -m quant_monitor %*
if errorlevel 1 pause
endlocal
