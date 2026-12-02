@echo off
title smscrm worker
cd /d "%~dp0"
:loop
smscrm-agent.exe worker
echo worker stopped - restarting in 15s
timeout /t 15 >nul
goto loop
