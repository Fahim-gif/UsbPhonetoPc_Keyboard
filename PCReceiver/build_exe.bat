@echo off
REM ===================================================================
REM  Builds a double-click Windows program:  dist\USBKeyboardReceiver.exe
REM  (adb is bundled in dist\platform-tools, nothing else to install)
REM  Requires Python 3.9+ installed (tick "Add Python to PATH").
REM ===================================================================
setlocal
cd /d "%~dp0"

python -m pip install --upgrade pip || goto :err
python -m pip install -r requirements.txt pyinstaller || goto :err

if not exist platform-tools\adb.exe (
    echo Downloading Android platform-tools ^(adb^)...
    powershell -NoProfile -Command "Invoke-WebRequest https://dl.google.com/android/repository/platform-tools-latest-windows.zip -OutFile platform-tools.zip" || goto :err
    powershell -NoProfile -Command "Expand-Archive -Force platform-tools.zip ." || goto :err
    del platform-tools.zip
)

python -m PyInstaller --noconfirm --clean --onefile --windowed --name USBKeyboardReceiver pc_keyboard_receiver.py || goto :err

xcopy /E /I /Y platform-tools dist\platform-tools >nul

echo.
echo DONE.  Share / run the folder:  %~dp0dist
echo   USBKeyboardReceiver.exe   (double-click)
echo   platform-tools\           (must stay next to the exe)
pause
exit /b 0

:err
echo.
echo BUILD FAILED. See messages above.
pause
exit /b 1
