@echo off
set TERMBROWSER_DEBUG_INPUT=1
"%~dp0venv\Scripts\python.exe" "%~dp0termbrowser.py" %*
