@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title 氢基米微信群聊机器人（虚拟机内 wx4 + 看门狗守护）
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
cd /d "%~dp0..\.."
if not exist "logs" mkdir "logs"

echo ===== 启动氢基米（wx4 微信群聊模式 · 已开启看门狗自动重启） =====
echo 请保持 PC 微信小号已登录且未最小化到托盘；按 Ctrl+C 并确认终止即可停止。
echo.

:watchdog_loop
echo [%date% %time%] 正在启动微信机器人主进程...
echo [%date% %time%] [vm-watchdog] 启动 main.py --channel wx4 >> "logs\vm_watchdog.log"
python main.py --channel wx4
set "RC=!errorlevel!"
if "!RC!"=="0" (
    echo [%date% %time%] 机器人已正常退出。
    goto :end
)
echo.
echo [%date% %time%] [看门狗] 检测到进程异常退出 (exit=!RC!)，5 秒后自动重启...
echo [%date% %time%] [vm-watchdog] 异常退出 exit=!RC!，5秒后自动重启 >> "logs\vm_watchdog.log"
timeout /t 5 /nobreak >nul
goto :watchdog_loop

:end
pause
