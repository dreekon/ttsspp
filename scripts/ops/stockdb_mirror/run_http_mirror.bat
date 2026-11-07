@echo off
rem TSP stockdb HTTP mirror supervisor.
rem Deployed to C:\Users\administrator\run_http_mirror.bat on 10.10.10.15.
rem Two layers of self-healing:
rem   1) this file restarts python if it exits (loop)
rem   2) scheduled task stockdb-http-watchdog re-runs this file every 5 minutes,
rem      so a killed cmd/python still comes back
rem Idempotent: exits immediately when port 8000 is already listening.
setlocal
set PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python314\python.exe
set ROOT=D:\stockdb
set SCRIPT=C:\Users\administrator\stockdb_http.py
set PORT=8000

powershell -NoProfile -Command "try { $r = Invoke-WebRequest -Uri http://127.0.0.1:%PORT%/health -TimeoutSec 4 -UseBasicParsing; exit ([int]($r.StatusCode -ne 200)) } catch { exit 1 }"
if not errorlevel 1 (
  echo [%date% %time%] health ok on %PORT%, nothing to do>>"%ROOT%\_http_watchdog.log"
  exit /b 0
)

:loop
if exist "%ROOT%\_http_watchdog.log" for %%A in ("%ROOT%\_http_watchdog.log") do if %%~zA GTR 52428800 del /q "%ROOT%\_http_watchdog.log"
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*stockdb_http.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
if exist "%ROOT%\_http.err" for %%A in ("%ROOT%\_http.err") do if %%~zA GTR 52428800 del /q "%ROOT%\_http.err"
if exist "%ROOT%\_http.out" for %%A in ("%ROOT%\_http.out") do if %%~zA GTR 52428800 del /q "%ROOT%\_http.out"
echo [%date% %time%] starting mirror on %PORT%>>"%ROOT%\_http_watchdog.log"
"%PY%" "%SCRIPT%" "%ROOT%" %PORT% >>"%ROOT%\_http.out" 2>>"%ROOT%\_http.err"
echo [%date% %time%] mirror exited rc=%errorlevel%, restart in 10s>>"%ROOT%\_http_watchdog.log"
ping -n 11 127.0.0.1 >nul
goto loop
