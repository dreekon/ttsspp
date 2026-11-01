@echo off
cd /d D:\stockdb
set PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python314\python.exe
"%PY%" D:\stockdb\stockdb_sync_v5.py
if errorlevel 1 goto :fail
"%PY%" C:\Users\administrator\genman2.py >> D:\stockdb\_genman.log 2>&1
if errorlevel 1 goto :fail
"%PY%" C:\Users\administrator\make_ready.py
echo [%date% %time%] daily update OK
exit /b 0
:fail
echo [%date% %time%] daily update FAILED rc=%errorlevel%
exit /b 1
