@echo off
setlocal
cd /d "%~dp0"

rem LabVIEW 32/64-bit COM registrations share a ProgID. A 32-bit Python
rem process is therefore required to select the 32-bit LabVIEW registration.
rem Prefer a project virtual environment only when it is also 32-bit.
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import struct; assert struct.calcsize('P') == 4; import pythoncom, win32com.client, fastapi, uvicorn" >nul 2>&1
  if not errorlevel 1 (
    ".venv\Scripts\python.exe" -B scripts\run_desktop_agent.py
    goto :finish
  )
)

rem Prefer an explicitly registered 32-bit interpreter with all dependencies.
for %%V in (3.13 3.12 3.11 3.10 3.9 3.8) do (
  py -%%V-32 -c "import struct; assert struct.calcsize('P') == 4; import pythoncom, win32com.client, fastapi, uvicorn" >nul 2>&1
  if not errorlevel 1 (
    py -%%V-32 -B scripts\run_desktop_agent.py
    goto :finish
  )
)

rem Fall back to "python" only when it is 32-bit and dependency-complete.
where python >nul 2>&1
if not errorlevel 1 (
  python -c "import struct; assert struct.calcsize('P') == 4; import pythoncom, win32com.client, fastapi, uvicorn" >nul 2>&1
  if not errorlevel 1 (
    python -B scripts\run_desktop_agent.py
    goto :finish
  )
)

echo.
echo LV Agent could not find a 32-bit Python containing all desktop dependencies.
echo Install dependencies into an installed 32-bit Python, for example:
echo.
echo     py -3.10-32 -m pip install -r requirements.txt
echo.
echo Current Python candidates:
where python 2>nul
py -0p 2>nul
pause
exit /b 1

:finish
if errorlevel 1 pause
endlocal
