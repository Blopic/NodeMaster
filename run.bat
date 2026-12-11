@echo off
setlocal
cd /d "%~dp0"
if not "%NO_PROXY%"=="*" set "NO_PROXY=127.0.0.1,localhost,127.0.0.0/8,::1,%NO_PROXY%"
set "NEED_INSTALL=0"
if exist .venv\Scripts\python.exe goto :check_deps
set "NEED_INSTALL=1"
for %%P in ("py -3.11" "py -3" "python") do (
  call %%~P -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1
  if not errorlevel 1 (
    set "NODEMASTER_PYTHON=%%~P"
    goto :create_venv
  )
)
echo Install Python 3.11 or newer from https://www.python.org/downloads/windows/.
echo Enable the option to add Python to PATH, then open a new terminal and run run.bat again.
exit /b 1

:create_venv
call %NODEMASTER_PYTHON% -m venv .venv
if errorlevel 1 exit /b %errorlevel%

:check_deps
if "%NEED_INSTALL%"=="0" (
  .venv\Scripts\python.exe -c "import hashlib, pathlib, sys; h = hashlib.sha256(pathlib.Path('requirements.txt').read_bytes()).hexdigest(); s = pathlib.Path('.venv/.requirements.stamp'); sys.exit(0 if s.is_file() and s.read_text(encoding='ascii').strip() == h else 1)" >nul 2>&1
  if errorlevel 1 set "NEED_INSTALL=1"
)
if "%NEED_INSTALL%"=="1" (
  .venv\Scripts\python.exe -c "import pip" >nul 2>nul
  if errorlevel 1 .venv\Scripts\python.exe -m ensurepip --upgrade
  .venv\Scripts\python.exe -m pip install --disable-pip-version-check -r requirements.txt
  if errorlevel 1 exit /b 1
  .venv\Scripts\python.exe -c "import hashlib, pathlib; pathlib.Path('.venv/.requirements.stamp').write_text(hashlib.sha256(pathlib.Path('requirements.txt').read_bytes()).hexdigest(), encoding='ascii')"
)
if not exist nodemaster\static\index.html (
  where npm.cmd >nul 2>nul
  if errorlevel 1 (
    echo Install Node.js 22 or newer to build the NodeMaster interface.
    exit /b 1
  )
  call npm.cmd --prefix frontend ci --no-audit --no-fund
  if errorlevel 1 exit /b 1
  call npm.cmd --prefix frontend run build
  if errorlevel 1 exit /b 1
)
.venv\Scripts\python.exe -m nodemaster
