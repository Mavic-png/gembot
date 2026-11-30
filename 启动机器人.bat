@echo off
chcp 65001 >nul
title Gemini 微信机器人 - 一键启动
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start.ps1"
