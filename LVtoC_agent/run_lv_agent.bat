@echo off
setlocal
cd /d "%~dp0"

rem LabVIEW 32/64-bit COM registrations share a ProgID. Every candidate
rem must match the configured target bitness (64 by default).
if not defined LV_TRANS_LABVIEW_BITNESS set "LV_TRANS_LABVIEW_BITNESS=64"
if "%LV_TRANS_LABVIEW_BITNESS%" == "32" goto :target_ready
if "%LV_TRANS_LABVIEW_BITNESS%" == "64" goto :target_ready
echo LV_TRANS_LABVIEW_BITNESS must be 32 or 64.
exit /b 1

:target_ready
rem An explicit interpreter is authoritative: never fall back after its failure.
if defined LV_AGENT_PYTHON goto :explicit_python
if "%~1" == "--check-runtime" (
  echo Set LV_AGENT_PYTHON to an explicit python.exe before --check-runtime.
  exit /b 2
)
rem Prefer a project virtual environment only when bitness and imports match.
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -B -c "import struct; assert struct.calcsize('P') * 8 == %LV_TRANS_LABVIEW_BITNESS%; import pythoncom, win32com.client, fastapi, uvicorn" >nul 2>&1
  if not errorlevel 1 (
    ".venv\Scripts\python.exe" -B scripts\run_desktop_agent.py
    goto :finish
  )
)

rem Prefer an explicitly registered target-bitness interpreter with all dependencies.
for %%V in (3.13 3.12 3.11 3.10 3.9 3.8) do (
  py -%%V-%LV_TRANS_LABVIEW_BITNESS% -B -c "import struct; assert struct.calcsize('P') * 8 == %LV_TRANS_LABVIEW_BITNESS%; import pythoncom, win32com.client, fastapi, uvicorn" >nul 2>&1
  if not errorlevel 1 (
    py -%%V-%LV_TRANS_LABVIEW_BITNESS% -B scripts\run_desktop_agent.py
    goto :finish
  )
)

rem Fall back to PATH python only when it is bitness- and dependency-complete.
where python >nul 2>&1
if not errorlevel 1 (
  python -B -c "import struct; assert struct.calcsize('P') * 8 == %LV_TRANS_LABVIEW_BITNESS%; import pythoncom, win32com.client, fastapi, uvicorn" >nul 2>&1
  if not errorlevel 1 (
    python -B scripts\run_desktop_agent.py
    goto :finish
  )
)

echo.
echo LV Agent could not find a %LV_TRANS_LABVIEW_BITNESS%-bit Python containing all desktop dependencies.
echo Install dependencies into an installed matching Python, for example:
echo.
echo     py -3.10-%LV_TRANS_LABVIEW_BITNESS% -B -m pip install -r requirements.txt
echo.
echo Current Python candidates:
where python 2>nul
py -0p 2>nul
pause
exit /b 1

:explicit_python
if not exist "%LV_AGENT_PYTHON%" (
  echo LV_AGENT_PYTHON does not name an existing python.exe. No fallback was attempted.
  exit /b 1
)
"%LV_AGENT_PYTHON%" -B -c "import sys, struct; actual = struct.calcsize('P') * 8; expected = int('%LV_TRANS_LABVIEW_BITNESS%'); assert actual == expected, 'Selected Python bitness does not match LV_TRANS_LABVIEW_BITNESS'; import pythoncom, win32com.client, fastapi, uvicorn, openpyxl; import json; print(json.dumps(dict(python=sys.executable, bitness=actual, imports='ready')))"
if errorlevel 1 (
  echo Selected Python failed the bitness or runtime import check. Fix LV_AGENT_PYTHON or its dependencies; no fallback was attempted.
  exit /b 1
)
if "%~1" == "--check-runtime" exit /b 0
"%LV_AGENT_PYTHON%" -B scripts\run_desktop_agent.py
exit /b %errorlevel%

:finish
if errorlevel 1 pause
endlocal
