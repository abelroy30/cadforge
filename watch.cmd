@echo off
setlocal
cd /d "%~dp0"

echo ==========================================================
echo   CadForge Live Watcher ^& Auto-Rebuilder
echo ==========================================================
echo Starting daemon to watch git updates and source files...
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\auto-sync-and-rebuild.ps1" %*
pause
