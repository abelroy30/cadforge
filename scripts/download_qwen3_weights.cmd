@echo off
setlocal
cd /d "%~dp0.."
title Downloading Qwen3-VL-4B-Instruct Weights

set PYTHON=%CADFORGE_PYTHON%
if "%PYTHON%"=="" if exist ".venv\Scripts\python.exe" set PYTHON=.venv\Scripts\python.exe
if "%PYTHON%"=="" set PYTHON=python

echo ==========================================================
echo   Downloading Qwen3-VL-4B-Instruct Weights (Hugging Face)
echo ==========================================================
echo Target directory: %CD%\models\qwen3-vl-4b
echo.

"%PYTHON%" scripts\download_model.py Qwen/Qwen3-VL-4B-Instruct models\qwen3-vl-4b
if errorlevel 1 (
    echo.
    echo Download failed or was interrupted. Re-run this script anytime to resume!
    pause
    exit /b 1
)

echo.
echo ==========================================================
echo   Download Complete!
echo ==========================================================
echo Model weights are ready in models\qwen3-vl-4b
pause
