@echo off
setlocal
REM Double-click to start Doc-2-Markdown locally on Windows 11.
REM Local-only: keep ONNX Runtime, Hugging Face, Transformers, and OpenTelemetry off.
set "ORT_DISABLE_TELEMETRY=1"
set "HF_HUB_OFFLINE=1"
set "HF_HUB_DISABLE_TELEMETRY=1"
set "HF_HUB_DISABLE_UPDATE_CHECK=1"
set "TRANSFORMERS_OFFLINE=1"
set "DO_NOT_TRACK=1"
set "OTEL_SDK_DISABLED=true"
set "PYTHONUTF8=1"

set "SCRIPT_DIR=%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT_DIR%start_windows.ps1" %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    if not defined CI (
        if not defined DOC2MD_NO_PAUSE (
            echo.
            echo Doc-2-Markdown exited with code %EXIT_CODE%.
            pause
        )
    )
)
exit /b %EXIT_CODE%
