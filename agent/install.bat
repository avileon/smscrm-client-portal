@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul || (echo Python 3.10+ required: https://www.python.org/downloads/ & pause & exit /b 1)
python -m venv .venv
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt
python -m playwright install chromium
if not exist config.json copy config.example.json config.json
echo.
echo Done. Next: edit config.json, then run demo.bat
pause
