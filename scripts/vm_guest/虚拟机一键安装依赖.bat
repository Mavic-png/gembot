@echo off
chcp 65001 >nul
title 虚拟机内一键安装依赖（Gemini 微信 4.x 群聊机器人）
set PYTHONUTF8=1
cd /d "%~dp0..\.."
echo ===== 正在安装 Python 依赖（使用清华镜像加速） =====
python --version
if errorlevel 1 (
    echo [错误] 未检测到 Python，请先在虚拟机里安装 Python 3.12（安装时勾选 Add python.exe to PATH）
    pause
    exit /b 1
)
python -m pip install -U pip -i https://pypi.tuna.tsinghua.edu.cn/simple
python -m pip install google-genai httpx qrcode Pillow wechatauto-replica -i https://pypi.tuna.tsinghua.edu.cn/simple
echo.
echo ===== 安装完成！ =====
echo 下一步：
echo 1. 确认虚拟机内 PC 微信（4.1.12+）已登录微信小号
echo 2. 把 scripts\vm_guest\.env.vm.example 复制为根目录 .env 并填写群名白名单和小号昵称（默认免 Key 直连宿主机 agy）
echo 3. 双击 scripts\vm_guest\虚拟机启动微信机器人.bat 开始挂群
pause
