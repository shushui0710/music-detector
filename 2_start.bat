@echo off
cd /d "%~dp0"
pythonw "%~dp0music_detector.py" >nul 2>&1
exit /b 0
