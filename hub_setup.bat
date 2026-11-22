@echo off
rem Save a Discord bot token for one hub agent (DPAPI-encrypted).
rem   hub_setup.bat claude
rem   hub_setup.bat codex -ImportFrom "D:\Documents\Codex\2026-10-14\ze\outputs\cc-connect\token.dpapi"
chcp 65001 >nul
if "%~1"=="" (
  echo Usage: hub_setup.bat ^<codex^|claude^|gemini^|deepseek^> [-ImportFrom path]
  exit /b 1
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\hub-setup.ps1" -Agent %*
