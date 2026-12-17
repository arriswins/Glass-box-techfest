@echo off
setlocal
cd /d "%~dp0"
title GlassBox V7 - Private testnet judge link
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch_judge_host.ps1"
pause
