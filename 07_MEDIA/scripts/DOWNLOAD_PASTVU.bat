@echo off
chcp 65001 >nul
cd /d "%~dp0\..\.."
where py >nul 2>nul
if errorlevel 1 (
  echo Python 3 is required. Install it from https://www.python.org/downloads/ and enable "Add Python to PATH".
  pause
  exit /b 1
)
py -3 07_MEDIA\scripts\download_pastvu.py --original
if errorlevel 1 (
  echo Some downloads failed. You can run this file again; completed files will be skipped.
  pause
  exit /b 1
)
echo.
echo Download complete. Images are stored under 07_MEDIA\images\pastvu.
echo To upload them to the private GitHub repository, use GitHub Desktop to commit and push.
pause
