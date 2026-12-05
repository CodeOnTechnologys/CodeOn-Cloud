@echo off
REM ---------------------------------------------------------------------------
REM CodeOn Cloud - one-time local development setup (Windows CMD).
REM Run from the repository root:  scripts\dev-setup.cmd
REM ---------------------------------------------------------------------------
setlocal
cd /d "%~dp0.."

if not exist myenv\Scripts\python.exe (
    echo Creating virtual environment "myenv" ...
    py -3.12 -m venv myenv || python -m venv myenv || goto :error
)

echo Installing Python dependencies ...
myenv\Scripts\python.exe -m pip install --upgrade pip || goto :error
myenv\Scripts\python.exe -m pip install -r backend\requirements\dev.txt || goto :error
myenv\Scripts\python.exe -m pip install -e worker-agent || goto :error

if not exist .env (
    echo Generating .env with fresh secrets ...
    myenv\Scripts\python.exe scripts\generate_dev_env.py || goto :error
) else (
    echo .env already exists - leaving it untouched.
)

echo Applying database migrations ...
pushd backend
..\myenv\Scripts\python.exe manage.py migrate || (popd & goto :error)
popd

where npm >nul 2>nul
if %errorlevel%==0 (
    echo Building front-end assets ...
    call npm install --no-audit --no-fund || goto :error
    call npm run build || goto :error
) else (
    echo npm not found - using the prebuilt assets committed in backend\static.
)

echo.
echo Setup complete. Next steps:
echo   1. Create your administrator:  myenv\Scripts\python.exe backend\manage.py createsuperuser
echo   2. Start the server:           scripts\dev-run.cmd
exit /b 0

:error
echo.
echo Setup failed with error %errorlevel%.
exit /b 1
