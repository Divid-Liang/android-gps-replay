@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
if errorlevel 1 goto missing_folder
if not exist "%~dp0setup-cache" mkdir "%~dp0setup-cache" >nul 2>nul
set "launcher_python=E:\miniconda\python.exe"
set "launcher_python_args="
if exist "%launcher_python%" goto validate_known
:try_python
where python >nul 2>nul
if errorlevel 1 goto try_py
set "launcher_python=python"
set "launcher_python_args="
"%launcher_python%" -c "import sys; raise SystemExit(sys.version_info.major != 3)" >nul 2>nul
if errorlevel 1 goto try_py
goto launch
:validate_known
"%launcher_python%" -c "import sys; raise SystemExit(sys.version_info.major != 3)" >nul 2>nul
if errorlevel 1 goto try_python
goto launch
:try_py
where py >nul 2>nul
if errorlevel 1 goto missing_python
set "launcher_python=py"
set "launcher_python_args=-3"
"%launcher_python%" %launcher_python_args% -c "import sys; raise SystemExit(sys.version_info.major != 3)" >nul 2>nul
if errorlevel 1 goto missing_python
:launch
set "launcher_error_log=%~dp0setup-cache\manager-launcher-error.log"
set "launcher_log=%~dp0setup-cache\manager-launcher.log"
>"%launcher_log%" echo [%date% %time%] Opening the multi-emulator manager.
>"%launcher_error_log%" type nul
echo Opening the multi-emulator manager.
echo You may minimize this window after the manager opens. It closes with the manager.
"%launcher_python%" %launcher_python_args% -u "%~dp0multi_emulator_manager.py" %* 2>"%launcher_error_log%"
set "launch_result=%errorlevel%"
>>"%launcher_log%" echo [%date% %time%] Manager exited. Code: %launch_result%
if not "%launch_result%"=="0" goto failed
exit /b 0
:failed
echo.
echo The manager did not open or close normally. Exit code: %launch_result%
type "%launcher_error_log%"
echo Error log: %launcher_error_log%
echo Please share the messages in this window for troubleshooting.
goto finished
:missing_python
echo Python 3 was not found. The manager was not opened.
set "launch_result=1"
goto finished
:missing_folder
echo Cannot open the tool folder. Check the shortcut target and folder location.
set "launch_result=1"
:finished
echo.
echo Press any key to close this window.
pause >nul
exit /b %launch_result%
