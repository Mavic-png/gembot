@echo off
chcp 65001 >nul
title Gemini 微信机器人 - 一键停止
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\stop.ps1"
