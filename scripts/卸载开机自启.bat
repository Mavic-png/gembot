@echo off
chcp 65001 >nul
title 卸载宿主机开机自启（Gemini 微信机器人）
echo ===== 正在卸载宿主机开机自启任务 (GeminiBotHost) =====
schtasks /Delete /F /TN "GeminiBotHost"
if errorlevel 1 (
    echo [提示] 未找到 GeminiBotHost 任务（可能尚未安装）。
) else (
    echo [完成] 已取消宿主机开机自启。
)
echo.
pause
