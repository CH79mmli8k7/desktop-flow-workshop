@echo off
setlocal
cd /d "%~dp0"

set "APP_PYTHON=.venv\Scripts\python.exe"

if not exist "%APP_PYTHON%" goto missing_runtime

if /i "%~1"=="--check" goto check_runtime

"%APP_PYTHON%" -c "import PySide6, pyautogui, cv2, openpyxl, pyperclip, pynput, rapidocr_onnxruntime, psycopg, cryptography" >nul 2>nul
if errorlevel 1 goto install_dependencies

:run_app

"%APP_PYTHON%" app.py
if errorlevel 1 goto launch_failed
exit /b 0

:check_runtime
"%APP_PYTHON%" -c "import PySide6, pyautogui, cv2, openpyxl, pyperclip, pynput, rapidocr_onnxruntime, psycopg, cryptography; import app; print('STARTUP_CHECK_OK')"
exit /b %errorlevel%

:install_dependencies
echo Installing required components...
"%APP_PYTHON%" -m pip install -r requirements.txt
if errorlevel 1 goto install_official
goto run_app

:install_official
"%APP_PYTHON%" -m pip install -i https://pypi.org/simple -r requirements.txt
if errorlevel 1 goto install_failed
goto run_app

:install_failed
echo [ERROR] Failed to install required components.
pause
exit /b 1

:missing_runtime
echo [ERROR] The local Python runtime is missing.
echo Expected: %CD%\.venv\Scripts\python.exe
echo Please reinstall dependencies from requirements.txt.
pause
exit /b 1

:launch_failed
echo.
echo [ERROR] The application failed to start. See the error above.
pause
exit /b 1
