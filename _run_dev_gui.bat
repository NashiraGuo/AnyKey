@echo off
rem Dev launcher for the AnyKey config GUI.
rem Double-click this file: it starts the GUI with the repo venv and the
rem correct PYTHONPATH. Started this way the process has a normal user token,
rem so the "repair devices" button can raise a real UAC prompt.
cd /d "%~dp0"
set "PYTHONPATH=%~dp0"
start "AnyKey Dev GUI" "%~dp0venv\Scripts\python.exe" "%~dp0gui\main.py"
