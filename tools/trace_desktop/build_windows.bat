@echo off
rem Build dist\<viewer>.exe on Windows 10/11 (Python 3.9+ on PATH, or the "py" launcher).
rem Steps: create .venv -> pip install pywebview + pyinstaller -> draw icon.ico -> PyInstaller --onefile --windowed.
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set "PY=py -3"
where py >nul 2>nul || set "PY=python"

if not exist ".venv\Scripts\python.exe" (
  echo [1/4] creating virtualenv .venv
  %PY% -m venv .venv || goto :fail
)
echo [2/4] installing pywebview + pyinstaller
".venv\Scripts\python.exe" -m pip install --upgrade pip || goto :fail
".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto :fail

echo [3/4] drawing icon.ico
".venv\Scripts\python.exe" make_icon.py icon.ico || goto :fail

echo [4/4] PyInstaller --onefile --windowed
".venv\Scripts\python.exe" build_windows.py || goto :fail

echo.
echo Done. The exe is in the dist folder.
endlocal
exit /b 0

:fail
echo.
echo Build failed. See the messages above.
endlocal
exit /b 1
