@echo off
REM Run the CodeOn Cloud test suites (Control Plane + Worker Agent).
REM Extra arguments are passed to both pytest runs.
setlocal
cd /d "%~dp0..\backend"
echo === Control Plane tests ===
..\myenv\Scripts\python.exe -m pytest %*
set BACKEND_RC=%errorlevel%
cd /d "%~dp0..\worker-agent"
echo === Worker Agent tests ===
..\myenv\Scripts\python.exe -m pytest %*
set AGENT_RC=%errorlevel%
if not "%BACKEND_RC%"=="0" exit /b %BACKEND_RC%
exit /b %AGENT_RC%
