@echo off
setlocal
set "ERRORLEVEL="
cd /d "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
  echo No NodeMaster environment found. Stop the server with Ctrl+C in its window.
  exit /b 1
)
".venv\Scripts\python.exe" -m nodemaster --stop
exit /b %errorlevel%
