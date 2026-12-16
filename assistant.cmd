@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python 3.10+ not found in PATH.
    echo         Install Python and enable "Add Python to PATH", then run again.
    pause
    exit /b 1
)
python -X utf8 "%~dp0assistant.py" %*
echo.
pause
