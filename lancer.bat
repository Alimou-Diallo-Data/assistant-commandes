@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv-mcp\Scripts\python.exe" python -m venv .venv-mcp
if not exist ".venv-mcp\Scripts\python.exe" (
  echo Python est introuvable. Installe-le depuis python.org.
  pause
  exit /b 1
)
.venv-mcp\Scripts\python.exe -c "import mcp, keyring" 2>nul || .venv-mcp\Scripts\python.exe -m pip install -q -r requirements-mcp.txt
.venv-mcp\Scripts\python.exe -B main.py --mode agent-mcp
pause
