@echo off
rem Windows 11 installer.  install_windows.bat            -> static mode
rem                        install_windows.bat --browser  -> + Playwright & Chromium
rem Needs Python 3.10+  (winget install Python.Python.3.12)
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 ( py -3 -m venv .venv ) else ( python -m venv .venv )
if errorlevel 1 goto :err
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt
if errorlevel 1 goto :err
if /i "%~1"=="--browser" (
  pip install -r requirements-browser.txt
  if errorlevel 1 goto :err
  python -m playwright install chromium
  if errorlevel 1 goto :err
)
echo.
echo Done. Double-click start_ui.bat to open the web UI.
goto :eof
:err
echo.
echo Install failed - see messages above. Is Python 3.10+ installed and on PATH?
exit /b 1
