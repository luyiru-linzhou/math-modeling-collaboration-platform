@echo off
setlocal
title AI Collaboration Platform
cd /d "%~dp0"

echo Checking Python dependencies...
python -c "import flask,pandas,openpyxl,xlrd,y_py" >nul 2>&1
if errorlevel 1 (
  echo Installing missing dependencies...
  python -m pip install -r requirements.txt
  if errorlevel 1 (
    echo Dependency installation failed. Run: python -m pip install -r requirements.txt
    pause
    exit /b 1
  )
)

echo Starting server at http://localhost:8501
start "" http://localhost:8501
python server.py
pause
