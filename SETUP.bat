@echo off
setlocal
cd /d "%~dp0"
title MAK Alpha - one-click setup
echo ==========================================================
echo   MAK ALPHA - one-click setup   (MAK Capital)
echo   Please keep this window open until it says ALL DONE.
echo ==========================================================
echo.

echo [1/5] Checking Python...
py --version >nul 2>&1
if errorlevel 1 (
  echo Python is not installed on this PC.
  where winget >nul 2>&1
  if errorlevel 1 (
    echo.
    echo Please install Python from https://www.python.org/downloads/
    echo IMPORTANT: tick "Add python.exe to PATH" on the first screen of the installer.
    echo Then double-click SETUP.bat again.
    pause
    exit /b 1
  )
  echo Installing Python automatically, this takes a few minutes...
  winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
  echo.
  echo Python is installed. Please CLOSE this window and double-click SETUP.bat once more.
  pause
  exit /b 0
)
py --version

echo.
echo [2/5] Installing the required libraries...
py -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo The library install failed. Check your internet connection and run SETUP.bat again.
  echo If it keeps failing, send me a photo of this window.
  pause
  exit /b 1
)

echo.
echo [3/5] Quick self-test with demo data...
py mak_alpha_dashboard.py --demo --days 20 --sizes 5 --freqs monthly > setup_log.txt 2>&1
if errorlevel 1 (
  echo The self-test failed. Please send me the file setup_log.txt from this folder.
  pause
  exit /b 1
)
echo Self-test passed.

echo.
echo [4/5] Scheduling the daily run (Mon-Fri, 7:30 PM)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0schedule_task.ps1"
if errorlevel 1 (
  echo Could not create the scheduled task. The dashboard will still work - you would have to run
  echo run_daily.bat yourself each evening. Send me a photo of this window and I will fix it.
) else (
  echo Daily schedule created: "MAK Alpha Dashboard".
)

echo.
echo [5/5] Starting the FIRST real run now.
echo This downloads data for every stock above Rs 500 cr and can take 1 to 3 hours.
echo The PC will be kept awake. If it stops for any reason, the daily schedule resumes it.
echo.
py mak_alpha_dashboard.py
echo.
if exist "output\MAK_Alpha_Dashboard.html" (
  echo Opening your dashboard...
  start "" "output\MAK_Alpha_Dashboard.html"
)
echo.
echo ==========================================================
echo   ALL DONE. From now on it updates by itself every weekday
echo   evening. Dashboard: output\MAK_Alpha_Dashboard.html
echo ==========================================================
pause
