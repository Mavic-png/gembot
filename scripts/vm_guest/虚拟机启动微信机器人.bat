@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title 氢基米微信群聊机器人（虚拟机内 wx4 + 自动同步 + 看门狗）
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
cd /d "%~dp0..\.."
if not exist "logs" mkdir "logs"

echo ===== 启动氢基米（wx4 微信群聊模式 · 自动增量同步 + 看门狗） =====
echo 每次启动自动从宿主机增量拉取最新代码（绝不覆盖 .env 与记忆库），微信发 /update 可远程更新重启。
echo 请保持 PC 微信小号已登录且未最小化到托盘；按 Ctrl+C 并确认终止即可停止。
echo.

:watchdog_loop
echo [%date% %time%] 正在检查宿主机代码更新...
python -m bot.sync_client
echo [%date% %time%] 正在启动微信机器人主进程...
echo [%date% %time%] [vm-watchdog] 启动 main.py --channel wx4 >> "logs\vm_watchdog.log"
python main.py --channel wx4
set "RC=!errorlevel!"
if "!RC!"=="0" goto :normal_exit
if "!RC!"=="42" goto :hot_update

echo.
echo [%date% %time%] [看门狗] 检测到进程异常退出 exit=!RC!，5 秒后自动重启...
echo [%date% %time%] [vm-watchdog] 异常退出 exit=!RC!，5秒后自动重启 >> "logs\vm_watchdog.log"
timeout /t 5 /nobreak >nul
goto :watchdog_loop

:hot_update
echo.
echo [%date% %time%] [热更新] 收到 /update 重启指令，1 秒后自动拉起最新版本...
echo [%date% %time%] [vm-watchdog] 收到 /update exit=42，立即重启 >> "logs\vm_watchdog.log"
timeout /t 1 /nobreak >nul
goto :watchdog_loop

:normal_exit
echo [%date% %time%] 机器人已正常退出。
:end
pause
