# Gemini WeChat Bot（轻量纯 Python 带人格智能助手）

基于纯 Python 打造的个人微信 Gemini 智能助手，参考上级目录 [qq-bot](file:///f:/zuoc/qq-bot/项目简介_大肥鱼.md)（「大肥鱼」）的拟人化经验，具备：

- **不干扰日常 PC 微信**：默认采用个人微信官方 `ilink` 后台静默通道，扫码登录即可后台常驻，不占键鼠与窗口焦点；也内置 `wx4`（PC 微信 4.x 桌面通道）与 `cli`（本地终端调试通道）一键切换。
- **双引擎可插拔模型**：
  - `agy_cli`（默认）：调用本机官方 Antigravity CLI (`agy.exe`)，**直接使用你的反重力额度**，内置多模型自动回退与限流冷却。
  - `gemini_api`：官方 `google-genai` SDK（支持本机代理、图文理解、Google 联网搜索），在 `.env` 填入 `GEMINI_API_KEY` 即可一键切换。
  - `openai_compat`：兼容第三方中转站 / DeepSeek / 本地 Ollama。
- **独立人设 + 轻量记忆 + 拟人细节**：热加载 `config/persona.md`、SQLite 多轮会话与跨天长期记忆、连发合并防抖、输出清洗、自然分段与打字延迟。
- **无缝接入本地音频模型**：原生兼容本机 Breeze TTS（`:8137`）+ RVC 换声（`:8141`），也支持 GPT-SoVITS 或任意 OpenAI 兼容 TTS 服务，支持情绪标签驱动语气与夜间静音。
- **一键启停**：双击 `启动机器人.bat` / `停止机器人.bat`，自动互斥防双开，精准只停本目录进程。

## 快速开始

1. **先本地终端试聊（推荐，不碰微信）**：双击 `终端调试.bat`，测试人格、记忆和反重力模型是否通畅。
2. **启动微信后台常驻**：双击 `启动机器人.bat`。首次运行会自动生成并打开 `data/weixin_login_qr.png`，用手机微信扫码确认即可开始 1v1 聊天。
3. **关闭机器人**：双击 `停止机器人.bat`（不影响你的 PC 微信和 QQ 机器人）。

## 常用配置（编辑 `.env`）

- 切换模型后端：`LLM_PROVIDER=agy_cli` / `gemini_api` / `openai_compat`
- 填入官方 API Key：`GEMINI_API_KEY=...`，并将 `LLM_PROVIDER=gemini_api`（或填到 `LLM_FALLBACK_PROVIDER=gemini_api` 做兜底）
- 启用音频模型：`VOICE_ENABLED=true`（若想开机时自动拉起本机 Breeze+RVC，同时设 `VOICE_AUTO_START=true`），音色与语气在 `config/voice_style.json` 中调整。
- 改人设：直接编辑 `config/persona.md`，保存即生效，无需重启。
- 切换 PC 微信 4.x 桌面通道（适合挂机/多开小号或群聊）：安装 `wechatauto-replica` 或 `wx4py`，在 `.env` 设 `BOT_CHANNEL=wx4` 并配置 `WX4_LISTEN_CHATS` 白名单。

## 聊天内置指令

- `/help`：查看指令菜单
- `/status`：查看当前通道、模型与语音状态
- `/clear`：清空当前会话上下文
- `/remember <事实>` / `/memories` / `/forget`：管理长期记忆
- `/voice on` / `/voice off`：临时开关当前会话语音回复
