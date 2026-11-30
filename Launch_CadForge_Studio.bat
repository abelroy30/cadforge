@echo off
title CadForge Studio
cd /d "%~dp0"
echo ========================================================
echo               CADFORGE STUDIO - CAD AI
echo ========================================================
echo.
echo Starting CadForge Studio on http://localhost:8787 ...
echo FreeCAD Engine: Enabled (C:\Program Files\FreeCAD 1.1)
echo Hardware: NVIDIA RTX 3070 8GB
echo.

set CADFORGE_PYTHON=%~dp0.venv\Scripts\python.exe
set CADFORGE_TRAINER=%~dp0.venv\Scripts\python.exe ml\train_vision.py
set CADFORGE_VISION=%~dp0.venv\Scripts\python.exe ml\predict.py

:: Launch browser after 2 seconds in background
start "" cmd /c "timeout /t 2 /nobreak >nul & start http://localhost:8787"

:: Run release binary
target\release\cadforge.exe --port 8787
pause
