@echo off
REM Keep this file ASCII-only. Chinese path folders caused "flash and close".
cd /d "%~dp0"
set LOG=%~dp0build_log.txt
echo ==== %DATE% %TIME% ==== > "%LOG%"
echo Starting...>> "%LOG%"
echo.
echo Log file: %LOG%
echo.

if not exist "%~dp0_source\build_windows.bat" (
  echo ERROR: missing _source\build_windows.bat
  echo ERROR: missing _source\build_windows.bat>> "%LOG%"
  goto :END
)

where python >nul 2>&1
if errorlevel 1 (
  where py >nul 2>&1
  if errorlevel 1 (
    echo Python not found. Install Python 3.12 from python.org
    echo and CHECK "Add python.exe to PATH", then run START.bat again.
    echo Python not found>> "%LOG%"
    start https://www.python.org/downloads/windows/
    goto :END
  )
)

call "%~dp0_source\build_windows.bat" >> "%LOG%" 2>&1
echo build_windows exit=%ERRORLEVEL%>> "%LOG%"

if exist "%~dp0_source\dist\SRT-QA-Tool-1.0-Windows.zip" (
  copy /Y "%~dp0_source\dist\SRT-QA-Tool-1.0-Windows.zip" "%~dp0SRT-QA-Tool-1.0-Windows.zip" >nul
  echo SUCCESS: SRT-QA-Tool-1.0-Windows.zip
  echo SUCCESS>> "%LOG%"
) else (
  echo FAILED. Open build_log.txt and send screenshot to developer.
  echo FAILED>> "%LOG%"
)

:END
echo.
echo Press any key to close...
pause >nul
