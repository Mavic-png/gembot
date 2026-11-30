@echo off
chcp 65001 >nul
title Gemini 微信机器人 - 打开 VMware 虚拟机画面
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\open_vm_gui.ps1"
