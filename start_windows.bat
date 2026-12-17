@echo off
setlocal
set "GLASSBOX_ALLOW_LIVE_TRADING=0"
set "GLASSBOX_JUDGE_MODE=1"
cd /d "%~dp0"
title GLASSBOX V7 - PRIVATE LOCAL WORKSPACE (PORT 8013)
where py >nul 2>nul
if errorlevel 1 (
  echo Python launcher not found. Install Python 3.11+ with the py launcher.
  pause
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
  echo Creating project environment...
  py -3 -m venv .venv
  if errorlevel 1 (echo Unable to create Python environment. & pause & exit /b 1)
)
echo Installing dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (echo Dependency installation failed. & pause & exit /b 1)
echo.
echo ============================================================
echo     GLASSBOX V7 - AUTOMATED DELTA DEMO
echo ============================================================
echo Open in Chrome: http://127.0.0.1:8013
echo Badge must read: V7 ML + NEMOTRON
echo Delta credentials: Sidebar - Delta Exchange Connection
echo No public API key is needed for live prices.
echo Paper price checks ~15s. Automated Demo checks ~10s plus network time.
echo Demo automation needs a separate in-app approval. No automated real funds.
echo Keep this window running. Stop the bot and check Delta before quitting.
echo ============================================================
echo.
start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 3; Start-Process 'http://127.0.0.1:8013/'"
".venv\Scripts\python.exe" -m uvicorn server:app --host 127.0.0.1 --port 8013
if errorlevel 1 echo If port 8013 is busy, close another GlassBox window.
pause
