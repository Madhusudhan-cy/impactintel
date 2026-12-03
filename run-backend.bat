@echo off
cd /d "%~dp0"
set PYTHONPATH=backend
echo Starting ImpactIntel Backend on http://127.0.0.1:8000 ...
.venv\Scripts\python.exe -m uvicorn app.api.app:app --host 127.0.0.1 --port 8000 --reload
pause
