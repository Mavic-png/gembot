@echo off
chcp 65001 >nul
title Gemini 微信机器人 - 本地终端调试
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
set "PY=F:\zuoc\qq-bot\astrbot-venv\Scripts\python.exe"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" main.py --channel cli
pause
