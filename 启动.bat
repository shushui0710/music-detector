@echo off
cd /d "%~dp0"
set "ERRFILE=%~dp0launcher_error.txt"
del "%ERRFILE%" 2>nul

REM ---- STEP 1: check python exists ----
where python >nul 2>&1
if errorlevel 1 goto :no_python

REM ---- STEP 2: delegate everything to Python ----
python "%~dp0launcher.py" 2>"%ERRFILE%"
if errorlevel 1 goto :failed
goto :done

:no_python
echo.
echo  ========================================
echo    ERROR: Python not found.
echo.
echo    Please install Python 3.9 or newer:
echo      https://www.python.org/downloads/
echo    Make sure to check:
echo      [x] Add Python to PATH
echo  ========================================
echo.
pause
exit /b 1

:failed
echo.
echo  ========================================
echo    LAUNCHER FAILED
echo  ========================================
if exist "%ERRFILE%" type "%ERRFILE%"
echo  ========================================
echo.
pause
exit /b 1

:done
echo.
echo  ========================================
echo    Music Detector is now running.
echo.
echo    Find the music-note icon in the
echo    system tray (near the clock).
echo.
echo    Right-click it for menu options.
echo  ========================================
echo.
ping -n 6 127.0.0.1 >nul
exit /b 0
