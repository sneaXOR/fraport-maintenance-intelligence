@echo off
cd /d "%~dp0"
where py.exe >nul 2>nul
if not errorlevel 1 (
    py -3 -B ops_app.py
) else (
    python -B ops_app.py
)
if errorlevel 1 pause
