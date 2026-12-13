@echo off
title AI Trading Bot - ML Backend Server
setlocal enabledelayedexpansion

echo ===================================================
echo   Starting AI Trading Bot ML Backend Server
echo ===================================================

set "PROJ_DIR="

if exist "%~dp0venv\Scripts\python.exe" (
    set "PROJ_DIR=%~dp0"
)
if not defined PROJ_DIR (
    if exist "%~dp0ml-backend\venv\Scripts\python.exe" (
        set "PROJ_DIR=%~dp0ml-backend"
    )
)
if not defined PROJ_DIR (
    if exist "C:\Users\ASUS\OneDrive\Documents\AI-Trading-Bot\ml-backend\venv\Scripts\python.exe" (
        set "PROJ_DIR=C:\Users\ASUS\OneDrive\Documents\AI-Trading-Bot\ml-backend"
    )
)
if not defined PROJ_DIR (
    if exist "%USERPROFILE%\OneDrive\Documents\AI-Trading-Bot\ml-backend\venv\Scripts\python.exe" (
        set "PROJ_DIR=%USERPROFILE%\OneDrive\Documents\AI-Trading-Bot\ml-backend"
    )
)
if not defined PROJ_DIR (
    if exist "%USERPROFILE%\Documents\AI-Trading-Bot\ml-backend\venv\Scripts\python.exe" (
        set "PROJ_DIR=%USERPROFILE%\Documents\AI-Trading-Bot\ml-backend"
    )
)

if not defined PROJ_DIR (
    echo [ERROR] Could not find the project folder or its venv.
    echo Put this file in the AI-Trading-Bot folder and run it again.
    echo.
    pause
    exit /b 1
)

cd /d "!PROJ_DIR!"

REM The extension and the dashboard always use port 8000.
REM A PORT value left in Windows can point the server somewhere else, so reset it.
set "PORT=8000"
set "PYTHONUNBUFFERED=1"
set "LOG=%~dp0start_backend.log"

echo [*] Working Directory: !PROJ_DIR!
echo [*] ML Server : http://localhost:8000
echo [*] Dashboard : http://localhost:8000/dashboard
echo [*] Log file  : !LOG!
echo ===================================================
echo [*] Keep this window open while you trade.
echo ===================================================

powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Continue'; & '.\venv\Scripts\python.exe' run.py 2>&1 | Tee-Object -FilePath '!LOG!'; exit $LASTEXITCODE"

if errorlevel 1 (
    echo.
    echo [ERROR] The server stopped with an error. Last lines:
    echo ---------------------------------------------------
    powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "if (Test-Path '!LOG!') { Get-Content -Tail 30 '!LOG!' }"
    echo ---------------------------------------------------
    pause
) else (
    echo.
    echo [i] Server closed. The bot already runs on port 8000, or you stopped it.
    pause
)
