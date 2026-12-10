@echo off
rem Double-click to install fbwatcher. Runs install.ps1 next to it without changing PowerShell's settings.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1"
if errorlevel 1 pause
