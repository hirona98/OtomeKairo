@echo off
setlocal
chcp 65001 >nul

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_windows_exe.ps1" -SetupVenv %*
set "EXIT_CODE=%ERRORLEVEL%"

echo %cmdcmdline% | find /i "/c ""%~f0""" >nul
if not errorlevel 1 (
    echo.
    if "%EXIT_CODE%"=="0" (
        echo Build completed successfully.
    ) else (
        echo Build failed with exit code %EXIT_CODE%.
    )
    pause
)

exit /b %EXIT_CODE%
