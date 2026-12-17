@echo off
REM ---------------------------------------------------------------------------
REM Bring the stress testing platform up: backend (Flask) + frontend (Vite).
REM
REM The interpreter is pinned on purpose. This machine has three Pythons and
REM they are not interchangeable:
REM
REM   C:\Users\witty\anaconda3\python.exe                        <- pinned below
REM   C:\Users\witty\anaconda3\envs\stress-testing\python.exe    <- also works
REM   python  (on PATH)  =  pythoncore-3.14                       <- no sqlalchemy
REM
REM Two failures this file exists to prevent: running app.py under an
REM interpreter without the platform's dependencies, and starting a second
REM backend on a port that already has one. Edit PY if the platform moves.
REM ---------------------------------------------------------------------------
setlocal
cd /d "%~dp0"

set "PY=C:\Users\witty\anaconda3\python.exe"
set "PORT=5000"
set "WEB=5173"

if not exist "%PY%" (
    echo [serve] Interpreter not found:
    echo [serve]   %PY%
    echo [serve] Edit PY at the top of this file.
    exit /b 1
)

REM Fail here with a clear message instead of a traceback out of database.py.
"%PY%" -c "import flask, sqlalchemy, pg8000, pandas, openpyxl" 2>nul
if errorlevel 1 (
    echo [serve] %PY%
    echo [serve] is missing one of: flask sqlalchemy pg8000 pandas openpyxl
    echo [serve] pg8000 is pure Python, so App Control will not block it:
    echo [serve]   "%PY%" -m pip install pg8000
    exit /b 1
)

REM --- backend ---------------------------------------------------------------
netstat -ano | findstr /c:":%PORT% " | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [serve] Backend already listening on :%PORT% - leaving it alone.
) else (
    echo [serve] Starting backend on :%PORT%
    echo [serve]   %PY% app.py
    start "stress-testing backend" cmd /k ""%PY%" app.py"
)

REM --- frontend --------------------------------------------------------------
set "STARTED_WEB="
if not exist "frontend\node_modules" (
    echo [serve] frontend\node_modules is missing - run:
    echo [serve]   cd frontend ^&^& npm install
    goto :open
)

netstat -ano | findstr /c:":%WEB% " | findstr "LISTENING" >nul 2>&1
if not errorlevel 1 (
    echo [serve] Frontend already listening on :%WEB% - leaving it alone.
) else (
    echo [serve] Starting frontend on :%WEB%
    start "stress-testing frontend" cmd /k "cd frontend && npm run dev"
    set "STARTED_WEB=1"
)

:open
if defined STARTED_WEB (
    echo [serve] Waiting for Vite to come up...
    timeout /t 4 /nobreak >nul
)
echo [serve] Platform: http://localhost:%WEB%/
start "" "http://localhost:%WEB%/"
endlocal
