@echo off
REM cadforge - start the studio connected to the local PyTorch CUDA ML trainer.
setlocal
cd /d "%~dp0"
title cadforge (ML mode)

REM sft mode: plain supervised fine-tuning. For the reward-scored loop, drop
REM the CADFORGE_MODE line and set CADFORGE_MODE=grpo (the default).
set "CADFORGE_MODE=sft"

if exist ".venv\Scripts\python.exe" (
    set "CADFORGE_PYTHON=%~dp0.venv\Scripts\python.exe"
    set "CADFORGE_TRAINER=%~dp0.venv\Scripts\python.exe ml\train_grpo.py"
    set "CADFORGE_VISION=%~dp0.venv\Scripts\python.exe ml\predict.py"
) else (
    set "CADFORGE_PYTHON=python"
    set "CADFORGE_TRAINER=python ml\train_grpo.py"
    set "CADFORGE_VISION=python ml\predict.py"
)
set "CADFORGE_VISION_URL=http://127.0.0.1:8788/predict"
set "CADFORGE_VISION_PORT=8788"

call "%~dp0run.cmd" %*
