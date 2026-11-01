@echo off
rem TSP stockdb daily data update
rem 1) trading-day gate: skip entirely on non-trading days (no download, no ready)
rem 2) orchestrator: download and settle
rem 3) generate manifest.txt
rem 4) write sync_ready.json (NAS pulls only after seeing it)
cd /d D:\stockdb
set PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python314\python.exe

"%PY%" D:\stockdb\sync_gate.py --mode gate
if errorlevel 3 (
    echo [%date% %time%] skipped: non-trading day
    exit /b 0
)
if errorlevel 1 goto :fail

"%PY%" D:\stockdb\stockdb_sync_v5.py
if errorlevel 1 goto :fail

"%PY%" C:\Users\administrator\genman2.py >> D:\stockdb\_genman.log 2>&1
if errorlevel 1 goto :fail

"%PY%" C:\Users\administrator\make_ready.py
if errorlevel 1 goto :fail

echo [%date% %time%] daily update OK
exit /b 0

:fail
echo [%date% %time%] daily update FAILED rc=%errorlevel%
exit /b 1
