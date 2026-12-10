@echo off
rem One-click corpus expansion: sweep every folder in data/scanner_config.json,
rem copy the extractable CAD files into the engram database, then rebuild the
rem engram lookup tables (dedup + canonical templates + ngram corpus).
rem Usage: scripts\scan_all.cmd  (server must be running on :8787)
cd /d "%~dp0.."
python scripts\cad_scanner.py --use-config --copy-files
curl -s -X POST http://127.0.0.1:8787/api/engram/optimize -H "Content-Type: application/json" -d "{}"
echo.
echo Scan + engram expand done.