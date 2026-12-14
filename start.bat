@echo off
setlocal enabledelayedexpansion

cd /d "%~dp0"

if not exist ".env" (
    if exist ".env.example" (
        copy ".env.example" ".env" >nul
        echo [Thought Translator] Created default .env from .env.example
    )
)

set "PYTHON_BIN=python"
if exist ".venv\Scripts\python.exe" (
    set "PYTHON_BIN=.venv\Scripts\python.exe"
) else (
    %PYTHON_BIN% -c "import fastapi, uvicorn" >nul 2>&1
    if errorlevel 1 (
        echo [Thought Translator] Creating virtual environment and installing dependencies...
        %PYTHON_BIN% -m venv .venv
        if errorlevel 1 (
            echo [Thought Translator] Failed to create venv. Please install Python 3.11+.
            pause
            exit /b 1
        )
        set "PYTHON_BIN=.venv\Scripts\python.exe"
        "!PYTHON_BIN!" -m pip install --upgrade pip
        "!PYTHON_BIN!" -m pip install -r requirements.txt
    )
)

"!PYTHON_BIN!" -m backend.main --open %*
endlocal
