@echo off
cd /d "%~dp0"
echo receipt-classifier を起動しています...
start "" "http://localhost:5050"
".venv\Scripts\python.exe" app.py
pause
