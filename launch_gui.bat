@echo off
cd /d "%~dp0"
start "" .venv\Scripts\python.exe web_bot\cruz_gui.py
exit /b 0
