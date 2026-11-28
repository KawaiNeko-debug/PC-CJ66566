@echo off
cd /d "%~dp0"
py -3 -m venv .venv
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed
where gh >nul 2>&1
if errorlevel 1 echo Install GitHub CLI from https://cli.github.com/ before starting.
echo Installation complete. Run gh auth login, then start_manager.cmd.
pause
exit /b 0
:failed
echo Installation failed. Install Python 3.11 or newer and retry.
pause
exit /b 1
