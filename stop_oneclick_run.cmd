@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if errorlevel 1 goto missing_folder
if not exist "%~dp0setup-cache" mkdir "%~dp0setup-cache" >nul 2>nul
set "launcher_log=%~dp0setup-cache\stop-launcher.log"
set "launch_result=0"
if not exist "%~dp0oneclick-run.lock" goto idle
>"%~dp0stop-oneclick-run.flag" echo Stop requested by user.
if errorlevel 1 goto failed
>"%launcher_log%" echo [%date% %time%] Stop requested for the emulator assigned to this launcher.
echo Pause requested for this emulator. Wait for the manager to show Paused.
echo Use Continue task in the manager to resume the same record. The app timer may keep running.
echo Before native recording starts, this request cancels preparation instead.
echo For another emulator, use Pause in its row in the multi-emulator manager.
goto finished
:idle
>"%launcher_log%" echo [%date% %time%] There is no active one-click task for this emulator.
echo There is no active one-click task for this emulator.
echo For another emulator, use Stop in its row in the multi-emulator manager.
echo Stop manual replay from its original panel.
goto finished
:failed
echo Cannot write the stop request. Check that the tool folder is writable.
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
