@echo off
chcp 65001 >nul 2>&1
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
if errorlevel 1 (
    echo.
    echo [CourseHub] 启动遇到异常，请查看上方提示后按任意键关闭。
    pause
    exit /b 1
)
exit /b 0
