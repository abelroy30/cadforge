@echo off
REM cadforge - start the studio connected to the local PyTorch CUDA ML trainer.
setlocal
cd /d "%~dp0"
title cadforge (ML mode)

if exist ".venv\Scripts\python.exe" (
    set "CADFORGE_PYTHON=%~dp0.venv\Scripts\python.exe"
    set "CADFORGE_TRAINER=%~dp0.venv\Scripts\python.exe ml\train_vision.py"
    set "CADFORGE_VISION=%~dp0.venv\Scripts\python.exe ml\predict.py"
) else (
    set "CADFORGE_TRAINER=python ml\train_vision.py"
    set "CADFORGE_VISION=python ml\predict.py"
)

call "%~dp0run.cmd" %*
