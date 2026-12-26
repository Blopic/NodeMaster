@echo off
setlocal
set "ERRORLEVEL="
set "EXIT_CODE=0"
cd /d "%~dp0" || (set "EXIT_CODE=1" & goto :fail)
if not "%NO_PROXY%"=="*" set "NO_PROXY=127.0.0.1,localhost,127.0.0.0/8,::1,%NO_PROXY%"
set "NEED_INSTALL=0"
if not exist ".venv\Scripts\python.exe" goto :find_python
".venv\Scripts\python.exe" -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1 && goto :check_deps
echo Existing .venv cannot run Python 3.11 or newer. Looking for a replacement...

:find_python
set "NEED_INSTALL=1"
for %%P in ("py -3.11" "py -3" "python") do (
  call %%~P -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1 && (
    set "NODEMASTER_PYTHON=%%~P"
    goto :create_venv
  )
)
echo Install Python 3.11 or newer from https://www.python.org/downloads/windows/.
echo Enable the option to add Python to PATH, then open a new terminal and run run.bat again.
set "EXIT_CODE=1"
goto :fail

:create_venv
if exist ".venv" (
  if exist ".venv.backup" (
    echo Both .venv and .venv.backup exist. Move the backup to a safe location, then run again.
    set "EXIT_CODE=1"
    goto :fail
  )
  ren ".venv" ".venv.backup" || (
    echo Could not preserve .venv. Close applications using it, then run again.
    set "EXIT_CODE=1"
    goto :fail
  )
  echo Previous environment preserved in .venv.backup.
)
call %NODEMASTER_PYTHON% -m venv .venv
if %errorlevel% neq 0 (set "EXIT_CODE=%errorlevel%" & goto :fail)
if not exist ".venv\Scripts\python.exe" (
  echo Failed to create Python virtual environment: .venv\Scripts\python.exe was not created.
  set "EXIT_CODE=1"
  goto :fail
)

:check_deps
if "%NEED_INSTALL%"=="0" (
  ".venv\Scripts\python.exe" -c "import hashlib, pathlib, sys; h = hashlib.sha256(pathlib.Path('requirements.txt').read_bytes()).hexdigest(); s = pathlib.Path('.venv/.requirements.stamp'); sys.exit(0 if s.is_file() and s.read_text(encoding='ascii').strip() == h else 1)" >nul 2>&1 || set "NEED_INSTALL=1"
)
if "%NEED_INSTALL%"=="1" (
  ".venv\Scripts\python.exe" -c "import pip" >nul 2>&1 || (
    ".venv\Scripts\python.exe" -m ensurepip --upgrade || (set "EXIT_CODE=1" & goto :fail)
  )
  ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt || (set "EXIT_CODE=1" & goto :fail)
  ".venv\Scripts\python.exe" -c "import hashlib, pathlib; pathlib.Path('.venv/.requirements.stamp').write_text(hashlib.sha256(pathlib.Path('requirements.txt').read_bytes()).hexdigest(), encoding='ascii')" || (set "EXIT_CODE=1" & goto :fail)
)
if not exist "nodemaster\static\index.html" (
  where npm.cmd >nul 2>&1 || (
    echo Install Node.js 22 or newer to build the NodeMaster interface.
    set "EXIT_CODE=1"
    goto :fail
  )
  call npm.cmd --prefix frontend ci --no-audit --no-fund || (set "EXIT_CODE=1" & goto :fail)
  call npm.cmd --prefix frontend run build || (set "EXIT_CODE=1" & goto :fail)
)
".venv\Scripts\python.exe" -m nodemaster
if %errorlevel% neq 0 (set "EXIT_CODE=%errorlevel%" & goto :fail)
exit /b 0

:fail
echo.
echo NodeMaster exited with error code %EXIT_CODE%.
if "%NODEMASTER_NO_PAUSE%"=="1" exit /b %EXIT_CODE%
if defined CI exit /b %EXIT_CODE%
set "NM_CMD=%cmdcmdline:"=%"
if /i not "%NM_CMD: /c =%"=="%NM_CMD%" pause
exit /b %EXIT_CODE%
