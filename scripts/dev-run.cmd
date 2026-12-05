@echo off
REM Start the CodeOn Cloud development server (HTTP + WebSockets via Daphne).
REM Usage: scripts\dev-run.cmd [port]
setlocal
cd /d "%~dp0..\backend"
set PORT=%1
if "%PORT%"=="" set PORT=8000
..\myenv\Scripts\python.exe manage.py runserver 127.0.0.1:%PORT%
