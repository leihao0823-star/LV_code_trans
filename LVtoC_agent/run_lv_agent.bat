@echo off
setlocal
cd /d "%~dp0"

rem Prefer a project virtual environment when it has the LabVIEW COM runtime.
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import pythoncom, win32com.client, tkinterdnd2" >nul 2>&1
  if not errorlevel 1 (
    ".venv\Scripts\python.exe" -B scripts\run_desktop_agent.py
    goto :finish
  )
)

rem Do not hard-code one Python version: select an interpreter with pywin32.
where python >nul 2>&1
if not errorlevel 1 (
  python -c "import pythoncom, win32com.client, tkinterdnd2" >nul 2>&1
  if not errorlevel 1 (
    python -B scripts\run_desktop_agent.py
    goto :finish
  )
)

for %%V in (3.13 3.12 3.11 3.10 3.9 3.8) do (
  py -%%V -c "import pythoncom, win32com.client, tkinterdnd2" >nul 2>&1
  if not errorlevel 1 (
    py -%%V -B scripts\run_desktop_agent.py
    goto :finish
  )
)

echo.
echo LV Agent could not find a Python environment containing all desktop dependencies.
echo Install dependencies into the Python used to start the desktop app:
echo.
echo     python -m pip install -r requirements.txt
echo.
echo Current Python candidates:
where python 2>nul
py -0p 2>nul
pause
exit /b 1

:finish
if errorlevel 1 pause
endlocal
