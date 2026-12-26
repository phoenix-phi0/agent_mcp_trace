@echo off
rem Run the viewer from source (no packaging). Installs pywebview into .venv on first run.
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set "PY=py -3"
where py >nul 2>nul || set "PY=python"

if not exist ".venv\Scripts\python.exe" (
  %PY% -m venv .venv || goto :fail
)
".venv\Scripts\python.exe" -c "import webview" 2>nul || ".venv\Scripts\python.exe" -m pip install "pywebview>=5,<6" || goto :fail
".venv\Scripts\python.exe" viewer_app.py %*
endlocal
exit /b %errorlevel%

:fail
echo Failed to prepare the Python environment. See the messages above.
pause
endlocal
exit /b 1
