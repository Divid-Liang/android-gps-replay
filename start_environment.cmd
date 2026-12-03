@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
where python >nul 2>nul
if errorlevel 1 goto try_py
python -c "import sys; raise SystemExit(sys.version_info.major != 3)" >nul 2>nul
if errorlevel 1 goto try_py
python "%~dp0start_environment.py" %*
set "launch_result=%errorlevel%"
goto finished
:try_py
where py >nul 2>nul
if errorlevel 1 goto missing
py -3 -c "import sys" >nul 2>nul
if errorlevel 1 goto missing
py -3 "%~dp0start_environment.py" %*
set "launch_result=%errorlevel%"
goto finished
:missing
echo Python 3 was not found. Install Python 3 and try again.
set "launch_result=1"
:finished
if not "%launch_result%"=="0" pause
exit /b %launch_result%
