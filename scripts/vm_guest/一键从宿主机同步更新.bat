@echo off
chcp 65001 >nul
title 从宿主机一键增量更新氢基米代码
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
cd /d "%~dp0..\.."
echo ===== 正在从宿主机增量同步最新代码与表情包 =====
echo （自动跳过虚拟机的 .env 与 data/memory.db，绝不覆盖本地配置和记忆）
echo.
python -m bot.sync_client --include-bat
echo.
echo 同步完成！按任意键关闭。
pause >nul
