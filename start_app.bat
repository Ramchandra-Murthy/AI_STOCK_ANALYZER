@echo off
title AI Stock Analyzer Pro - Streamlit
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python was not found in PATH.
    pause
    exit /b 1
)

python -c "import streamlit" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] streamlit is not installed. Run: pip install streamlit
    pause
    exit /b 1
)

echo Starting AI Stock Analyzer Pro at http://localhost:8501 ...
echo Keep this window open while using the app. Press Ctrl+C to stop.
echo.

python -m streamlit run app.py

if errorlevel 1 (
    echo.
    echo [ERROR] Streamlit exited with an error.
    pause
)
