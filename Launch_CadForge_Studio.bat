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
echo Training: the real GPU trainer, sft mode
echo           (set CADFORGE_MODE=grpo in run-with-ml.cmd for the reward loop)
echo.
REM The trainer wiring lives in run-with-ml.cmd so there is exactly one place
REM it can be wrong: it points CADFORGE_TRAINER and CADFORGE_VISION at the real
REM scripts (ml\train_grpo.py, not the old ml\train_vision.py), falls back to the
REM system Python when there is no .venv, and hands over to run.cmd, which
REM builds the server on first use and opens the browser.
call "%~dp0run-with-ml.cmd"