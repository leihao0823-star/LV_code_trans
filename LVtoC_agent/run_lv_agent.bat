@echo off
cd /d "%~dp0"
py -3.10 -m lv_trans.desktop_app
if errorlevel 1 pause
