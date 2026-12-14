@echo off
setlocal
chcp 65001 >nul
if exist "%~dp0CourseHub.exe" goto portable
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\start.ps1"
exit /b %errorlevel%

:portable
"%~dp0CourseHub.exe" %*
exit /b %errorlevel%
