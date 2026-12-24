@echo off
setlocal
cd /d "%~dp0"
title MySQL Dump Loader

rem Find a Python that really works (the Microsoft Store shortcut does not count).
set "PY="
py -3 --version >nul 2>nul && set "PY=py -3"
if not defined PY (
  python --version >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo.
  echo  Python is not installed on this computer.
  echo.
  echo  1. Download Python 3.12 or newer from https://www.python.org/downloads/
  echo  2. In the installer, TICK "Add python.exe to PATH", then click Install.
  echo  3. Optional: Settings ^> Apps ^> Advanced app settings ^> App execution aliases,
  echo     turn OFF the "python.exe" entries.
  echo  4. Close this window and double-click Start.bat again.
  echo.
  pause
  exit /b 1
)

if not exist "venv\Scripts\python.exe" (
  echo First run: setting up. This takes a minute ...
  %PY% -m venv venv
  if errorlevel 1 ( echo Could not create the virtual environment. & pause & exit /b 1 )
  "venv\Scripts\python.exe" -m pip install --quiet -r requirements.txt
  if errorlevel 1 ( echo Could not install the packages. Check the internet connection. & pause & exit /b 1 )
)

if not exist ".env" (
  echo The .env file is missing. Copy .env.example to .env and fill it in.
  pause
  exit /b 1
)

"venv\Scripts\python.exe" backend\server.py
pause
