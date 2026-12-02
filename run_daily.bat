@echo off
REM MAK ALPHA - daily run (called by the scheduled task). Tries up to 3 times; every retry resumes where it stopped.
cd /d "%~dp0"
for %%i in (1 2 3) do (
  echo ==== %date% %time%  attempt %%i ==== >> run_log.txt
  py mak_alpha_dashboard.py >> run_log.txt 2>&1
  if not errorlevel 1 goto :done
  timeout /t 120 /nobreak >nul
)
:done
