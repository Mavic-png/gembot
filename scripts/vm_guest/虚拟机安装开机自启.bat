@echo off
chcp 65001 >nul
title 安装虚拟机开机自启（氢基米微信机器人）
set "SCRIPT=%~dp0虚拟机启动微信机器人.bat"
for %%I in ("%SCRIPT%") do set "SCRIPT=%%~fI"

echo ===== 正在虚拟机内注册开机自启任务 (GeminiBotVM) =====
echo 提示：请在 PC 微信设置中开启「开机时自动启动微信 + 自动登录」，本任务会等待 20 秒后自动启动机器人。
schtasks /Create /F /SC ONLOGON /DELAY 0000:20 /RL LIMITED /TN "GeminiBotVM" /TR "cmd.exe /c \"\"%SCRIPT%\"\""
if errorlevel 1 (
    echo [失败] 注册失败，请右键以管理员身份运行本脚本。
) else (
    echo [成功] 虚拟机开机自启已开启！如需取消可在终端执行：schtasks /Delete /F /TN GeminiBotVM
)
echo.
pause
