@echo off
setlocal
cd /d "%~dp0"
title Codex Pool Proxy (standalone)
set HTTP_PROXY=
set HTTPS_PROXY=
set ALL_PROXY=
set http_proxy=
set https_proxy=
set NO_PROXY=127.0.0.1,localhost,::1

set "NODE_DIR=C:/Program Files\nodejs"
if exist "%NODE_DIR%\node.exe" set "PATH=%NODE_DIR%;%PATH%"

set "PY="
for /d %%D in ("%USERPROFILE%\.workbuddy\binaries\python\versions\*") do if exist "%%~fD\python.exe" set "PY=%%~fD\python.exe"
if not defined PY for /f "usebackq delims=" %%P in (`py -3 -c "import sys;print(sys.executable)" 2^>nul`) do set "PY=%%P"
if not defined PY for /f "usebackq delims=" %%P in (`python -c "import sys;print(sys.executable)" 2^>nul`) do set "PY=%%P"
if not defined PY (
  echo [ERROR] Python 3 not found.
  pause
  exit /b 1
)
"%PY%" proxy.py
