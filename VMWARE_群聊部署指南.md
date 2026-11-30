# VMware 虚拟机微信群聊部署指南（5 步上手）

用本机免费版 **VMware Workstation Pro** 隔离运行微信小号（`wx4` 通道），实现：
- 氢基米进**任意个人微信群**，被 `@氢基米` 即回复、发你的 **103 张表情包**；
- 宿主机照常打游戏、用主号 PC 微信，**100% 不抢鼠标键盘焦点**；
- 宿主机双击 `启动机器人.bat` **无窗口 3 秒秒醒**，双击 `停止机器人.bat` **挂起释放内存**（不掉微信登录态）。

---

## 第 1 步：建一台轻量虚拟机（约 10 分钟，只做一次）
1. 安装 **VMware Workstation Pro 17**（Broadcom 官网已对个人免费）。
2. 新建 Windows 10 虚拟机放在 F 盘（推荐路径 `F:\vm\kimi-wx\kimi-wx.vmx`），配置给 **2 核 CPU + 4 GB 内存 + 30 GB 磁盘**、网络选默认 **NAT** 即可。
3. 装好系统后安装 **VMware Tools**（便于共享文件夹和剪贴板），关掉系统自动休眠/锁屏。

## 第 2 步：配置网络代理与共享目录
1. **宿主机 Clash/Mihomo**：在设置里打开 **「允许局域网连接（Allow LAN）」**；在宿主机终端运行 `ipconfig` 记下 `VMnet8` 网卡的 IPv4 地址（通常是 `192.168.xxx.1`）。
2. **拷贝项目到虚拟机**：把整个 `F:\zuoc\gemini-bot` 复制到虚拟机 `C:\gemini-bot`（或开启 VMware 共享文件夹映射过来；复制一份到本地盘最稳，SQLite 不会走网络盘锁）。

## 第 3 步：虚拟机内装软件与依赖
1. 在虚拟机里安装 **Python 3.12**（勾选 `Add python.exe to PATH`）和 **PC 微信 4.1.12+**，并扫码登录你的**微信小号**（把小号拉进目标群，群昵称改成 `氢基米`）。
2. 双击虚拟机内的 `scripts\vm_guest\虚拟机一键安装依赖.bat` 自动装齐 `google-genai`、`wechatauto-replica` 等依赖。

## 第 4 步：填好虚拟机内的 `.env` 并测试
1. 把 `scripts\vm_guest\.env.vm.example` 复制并重命名为虚拟机里的 `C:\gemini-bot\.env`。
2. 修改 4 项即可：
   - `GEMINI_API_KEY=` 填入你在 [Google AI Studio](https://aistudio.google.com) 用 Pro 会员 \$10/月额度创建的 Key；
   - `HTTP_PROXY=` / `HTTPS_PROXY=` 改为 `http://<你的VMnet8宿主机IP>:7897`；
   - `WX4_LISTEN_CHATS=` 填入允许回复的**微信群名**（逗号分隔）；
   - `WX4_SELF_NAME=氢基米`（与小号群昵称一致）；
   - （可选开语音）宿主机 [.env](file:///f:/zuoc/gemini-bot/.env) 已默认开启 `VOICE_ENABLED=true` 与 `VOICE_GATEWAY_PORT=8142`，在虚拟机内把 `config\voice_style.json` 的 `provider` 改为 `"voice_gateway"`、`tts_url` 改为 `"http://<你的VMnet8宿主机IP>:8142/synthesize"` 即可 0 显存占用直连宿主机 RTX 4070 SUPER 上的 Breeze + RVC 换声！
3. 双击 `scripts\vm_guest\虚拟机启动微信机器人.bat`，在微信群里 `@氢基米 小基基在干嘛` 验证回复与表情包！（建议把该 `.bat` 快捷方式放进 `Win+R -> shell:startup`，重启虚拟机自动拉起。）

## 第 5 步：宿主机接入一键启停（以后再也不用手动管虚拟机！）
1. 编辑宿主机 `F:\zuoc\gemini-bot\.env` 底部：
   ```env
   VMWARE_ENABLED=true
   VMWARE_VMX=F:\vm\kimi-wx\kimi-wx.vmx
   VMWARE_START_MODE=nogui
   VMWARE_ONLY=true
   ```
2. 之后日常只需使用宿主机这三个按钮：
   - **双击 `启动机器人.bat`**：无窗口后台 3 秒唤醒虚拟机，小号秒在线；
   - **双击 `停止机器人.bat`**：挂起虚拟机并彻底释放 4 GB 内存（下次唤醒免重新扫码）；
   - **双击 `打开虚拟机画面.bat`**：需要重扫码或看小号窗口时一键弹出画面。
