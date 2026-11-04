@echo off
setlocal
cd /d "%~dp0"
if not defined ELECTRON_BUILDER_CACHE set "ELECTRON_BUILDER_CACHE=%~dp0desktop\node_modules\.cache\electron-builder"
set "BUILD_PYTHON=%~dp0.venv-http-x64-20261031\Scripts\python.exe"
if not exist "%BUILD_PYTHON%" (
    echo Missing project build environment: %BUILD_PYTHON%
    echo Create the environment and install the desktop and PyInstaller dependencies first.
    exit /b 1
)
"%BUILD_PYTHON%" -B "%~dp0scripts\build_electron_desktop.py" %*
exit /b %errorlevel%
