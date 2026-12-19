@echo off
cd /d "%~dp0"

git pull
if errorlevel 1 goto :error

git add .
if errorlevel 1 goto :error

git commit -m "Add weekday"
if errorlevel 1 (
    echo.
    echo Nothing new to commit or commit failed.
    pause
    exit /b 1
)

git push
if errorlevel 1 goto :error

exit /b 0

:error
echo.
echo Git command failed. Check the message above.
pause
exit /b 1
