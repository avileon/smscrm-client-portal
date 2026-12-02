@echo off
chcp 65001 >nul
cd /d "%~dp0"
call .venv\Scripts\activate.bat
rem Production worker. Set credentials once:  setx SMSCRM_USER "..."  &  setx SMSCRM_PASS "..."
:loop
python agent.py worker
echo worker exited - restarting in 10s
timeout /t 10 >nul
goto loop
