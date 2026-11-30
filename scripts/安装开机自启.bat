@echo off
chcp 65001 >nul
title 安装宿主机开机自启（Gemini 微信机器人）
set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"
set "START_PS=%ROOT%\scripts\start.ps1"

echo ===== 正在注册宿主机登录自启任务 (GeminiBotHost) =====
schtasks /Create /F /SC ONLOGON /RL LIMITED /TN "GeminiBotHost" /TR "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"%START_PS%\" -NoPause"
if errorlevel 1 (
    echo [失败] 注册计划任务失败，请右键以管理员身份重试。
) else (
    echo [成功] 已开启宿主机开机自启！下次登录 Windows 将自动隐藏拉起网关、看门狗与虚拟机。
    echo 如需取消，双击同目录的「卸载开机自启.bat」即可。
)
echo.
pause
