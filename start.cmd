@echo off
setlocal
if exist "%~dp0local_setup.json" if exist "%~dp0start_environment.cmd" goto configured
where python >nul 2>nul
if errorlevel 1 goto try_py
python "%~dp0gps_panel.py"
goto finished
:try_py
where py >nul 2>nul
if errorlevel 1 goto missing
py -3 "%~dp0gps_panel.py"
goto finished
:missing
echo Python 3 is required. See README.md.
pause
exit /b 1
:configured
call "%~dp0start_environment.cmd" %*
exit /b %errorlevel%
:finished
if errorlevel 1 pause
endlocal
