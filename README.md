[code_artifact.md](https://github.com/user-attachments/files/35882884/code_artifact.md)
# 氢基米 · Gemini WeChat Bot (`v1.0.1`)

轻量级纯 Python 个人微信拟人陪伴与多模态智能助手。支持 **VMware 隔离挂群 (`wx4`)** 与 **官方后台静默通道 (`ilink`)**，内置持续灵魂状态机 (`SoulEngine`)、群私聊硬隔离分级记忆、PyQt5 星空可视化控制台，以及本地 **Breeze TTS-2 + HiFi RVC + Roformer** 真人级语音与高潮翻唱管线。

---

## 核心特性

### 1. 三通道无缝切换（零抢占宿主机焦点）
* **`wx4`（PC 微信 4.x 桌面通道 · 推荐挂群）**：配合 VMware Workstation 隔离运行微信小号，100% 不抢占宿主机键鼠焦点。原生支持群聊真 `@` 提及、引用消息溯源抓图、WXGF 纯白透明图自愈、GIF 动图 2x2 / 短视频 3x2 关键帧故事板、合并转发记录解包、文档读取与 VB-CABLE 虚拟声卡真·绿色语音条发送。
* **`ilink`（官方扫码静默通道）**：纯 HTTP 长轮询后台常驻，扫码即用，适合轻量 1v1 私聊。
* **`cli`（本地终端调试）**：免登微信直接测试人设、记忆、模型与语音合成。

### 2. 多模型引擎与跨网网关热切换
* **`agy_cli`（默认主力）**：常驻 `stream-json` 守护进程池，吃满 Prompt Cache 免冷启动；支持多模型限流自动冷却回退、按需联网 (`search_web`) 与二次元自拍/画图子代理 (`image-generator`)。
* **`openai_compat`（跨网网关 / DeepSeek）**：支持虚拟机零配置直连宿主机 `:8142` 统一桥接网关，或一键热切 DeepSeek（V3 / R1），遇到多模态看图/生图请求自动借用 Gemini 兜底。
* **`gemini_api`**：官方 `google-genai` SDK，支持代理、多模态图文理解与 Google Search Grounding。

### 3. `SoulEngine` 灵魂连续性与分级隐私记忆
* **双向持续情绪与五阶关系弧线**：维护自身跨轮情绪半衰期与对方隐性情绪关怀窗口（`[UMOOD:distressed|excited]`），随互动轮次与共同回忆从「初识边界期」自然演进至「灵魂羁绊期」。
* **五档动态语流 (`[PACING]`)**：自动识别极简接梗 (`minimal`)、温柔共情 (`empathy`，自动屏蔽嘲讽类表情包)、深度夜谈 (`deep_talk`)、分步攻略 (`guide`) 与日常闲聊 (`casual`)。
* **双路召回与群/私聊硬隔离**：SQLite 存储客观事实 (`memories`)、共同情景回忆 (`episodic_memories`)、主观小看法 (`bot_opinions`) 与群友专属 AI 印象档案；**私聊记忆与个人隐私绝不向群聊泄露**。

### 4. 三层分享欲引擎与 B 站冲浪
* **因果微剧场 + 生活视觉切片卡**：每日生成前后一致的日常状态线与跨天兴趣支线，支持聊天种草反哺未来时段，并用纯 Pillow 零成本渲染 **瓦罗兰特战绩 / 深夜黑胶 / 暗色终端 / 吃瓜热评 / 日常便签** 5 类视觉卡。
* **三层主动冒泡**：热聊后的「余温回马枪」、先甩表情包探头的「两段式戳人」、顺着群友兴趣标签搜视频的「野生安利」，支持早间错峰与热聊避让。
* **B 站小圈子与图文梗库 (`bili_kb`)**：后台静默刷热门与热搜涨网感，支持看封面+热评多模态学习新梗，后续收到相关表情包或聊到别名时一眼认出。

### 5. 真人级情感语音与 KTV 翻唱管线
* **情感韵律 TTS + 多音色 HiFi RVC**：口语换气塑形 → Breeze TTS-2 (`:8137`) → 多音色热切换 HiFi RVC (`:8141`，显存 `>=6GB` 原生 FP32、GPU FP16 Top-8 索引检索、SineGen 相位锁相、RMVPE 置信度门控与 5.5–9.5kHz 自适应 DeEsser）。
* **全自动高潮翻唱 (`/sing` / 自然语言点歌)**：LRC 副歌重复度锚点定位 + 本地 **BS-Roformer / Mel-Band Roformer** 热驻留人声分离与无损去混响 (`:8143`) → 完整乐句气口精剪 → KTV 模 12 同调折返移调（及男女对唱按句分段变调）→ 支持 **微伴奏绿条 / 纯清唱绿条 / 44.1kHz 立体声黑胶歌词 MV** 三模式输出。

### 6. PyQt5 星空可视化控制台
运行 `python scripts/control_panel.py` 即可打开无边框毛玻璃中枢（支持最小化至系统托盘）：
* 一键启停全链路服务、快重启网关（保留显存）、一键推送增量代码到虚拟机（免覆盖 `.env` 与 `data/`）。
* 实时监控 GPU 显存/温度、Token 与模型调用趋势、DeepSeek 余额查询、语音/翻唱实时进度条与宿主机直接回听。
* 可视化调节群聊触发模式（仅 `@` / 智能读空气 / 自由聊）、主动插嘴四挡位、音色搜索试听、好感度微调与人物背景备注（本地隐私落盘至 `data/group_settings.json`）。

---

## 目录结构

```text
gemini-bot/
├── main.py                     # 机器人主入口（含防假死加固与环境自检 --check）
├── bot/
│   ├── app.py                  # 核心编排器（防抖合并、技能标签分发、分段投递、跨端热同步）
│   ├── soul.py                 # SoulEngine：情绪半衰期、五阶关系契约与五档语流路由
│   ├── memory.py               # SQLite 记忆存储（事实/情景回忆/主观看法/黑历史/黑话/提醒）
│   ├── memory_extractor.py     # 后台异步对话与群聊潜水窥屏自动提炼器
│   ├── daily_life.py           # 每日因果微剧场、跨天兴趣支线与聊天涟漪反哺
│   ├── life_cards.py           # 纯 Pillow 渲染 5 类第一视角生活切片卡
│   ├── bili_surf.py / bili_kb.py # B 站小圈子热门冲浪、高仿真分享卡与多模态图文梗库
│   ├── channels/               # 消息通道实现（wx4_channel / ilink_channel / cli_channel）
│   ├── llm/                    # 模型后端（agy_cli 常驻流式池 / gemini_api / openai_compat）
│   └── voice/                  # 语音与翻唱管线（gateway / pipeline / prosody / rvc_server / sing / roformer_sep）
├── config/                     # 人设 persona.md、表情包目录 memes/、音色与冲浪模板配置
├── scripts/
│   ├── control_panel.py        # PyQt5 + WebEngine 星空可视化控制台
│   ├── start.ps1 / stop.ps1 / watchdog.ps1 # 一键启停与 15s 崩溃自愈/夜间省显存看门狗
│   └── vm_guest/               # 虚拟机端一键安装依赖、自动同步与看门狗启动脚本
├── docs/语音与变声流程说明.md    # Breeze + HiFi RVC + 绿条发送技术细节说明
├── VMWARE_群聊部署指南.md        # 5 步配置 VMware 隔离挂群完整教程
└── tests/test_core.py          # 核心单元与端到端回归测试套件
```

---

## 快速开始

### 1. 环境准备
推荐使用 **Python 3.12**（Windows 10/11）：
```powershell
pip install -r requirements.txt
copy .env.example .env
```

### 2. 本地终端试聊（不碰微信，10 秒验证）
双击根目录 **`终端调试.bat`**（或运行 `python main.py --channel cli`），直接验证人设、长期记忆与模型连通性。

### 3. 单机后台扫码运行（`ilink` 模式）
1. 在 `.env` 中保持 `BOT_CHANNEL=ilink`，按需配置 `LLM_PROVIDER`（`agy_cli` / `gemini_api` / `openai_compat`）与代理端口。
2. 双击 **`启动机器人.bat`**，首次运行会自动弹出 `data/weixin_login_qr.png`，手机微信扫码确认即可后台静默聊天；双击 **`停止机器人.bat`** 安全退出。

### 4. VMware 隔离微信群聊 + 星空控制台（推荐完整形态）
将 PC 微信 4.1.12+ 与微信小号放进轻量虚拟机挂群，宿主机打开星空控制台统一托管模型与 GPU 语音：
1. 按 [VMWARE_群聊部署指南.md](VMWARE_群聊部署指南.md) 完成虚拟机配置，并在虚拟机内双击 `scripts\vm_guest\虚拟机启动微信机器人.bat`。
2. 在宿主机运行星空控制台（可建桌面快捷方式）：
   ```powershell
   python scripts/control_panel.py
   ```
3. **外部语音/翻唱路径配置（可选）**：若需启用本地 TTS、RVC 变声与 Roformer 翻唱，请参阅 [docs/语音与变声流程说明.md](docs/语音与变声流程说明.md)，并在宿主机 `.env` 或系统环境变量中按实际路径配置：
   * `VOICE_ENABLED=true`、`VOICE_RVC_MODEL=<默认 .pth 路径>`、`VOICE_RVC_ROOTS=<RVC 模型库目录，分号分隔>`
   * `ROFORMER_PYTHON=<含 torch 与 audio_separator 的 Python 路径>`、`FFMPEG_PATH=<ffmpeg.exe 路径>`

---

## 常用聊天互动与斜杠指令

除直接自然语言触发（如**「唱首晴天」「清唱一首」「20分钟后叫我拿外卖」「引用逆天发言说：入典」「发图说：配字 绷不住了」「去B站搜一下蓝色大肥鱼记住」「温柔一点说话」**）外，内置以下指令：

| 指令 | 权限 | 说明 |
| :--- | :--- | :--- |
| `/help` / `/菜单` | 全员 | 查看指令速查菜单 |
| `/status` | 全员 | 查看当前通道、主力模型、群聊模式、记忆数与音色状态 |
| `/mood` | 全员 | 查看氢基米当前对你的好感度、关系阶段与实时情绪 |
| `/sing [歌名] [+-半音]` | 全员 | 用当前声线翻唱歌曲高潮（尾缀可加 `清唱` / `微伴奏` / `歌词mv`） |
| `/voice [on\|off\|音色名\|默认]` | 全员 | 开关当前会话语音、查看可用音色或热切换/恢复默认 RVC 声线 |
| `/remember <内容>` / `/memories` | 全员 | 手动写入或查看长期记忆与共同回忆录（群聊自动过滤他人隐私） |
| `/remind [list\|del 序号\|时间 事项]` | 全员 | 查看、删除或新建定时提醒 |
| `/summary [条数]` | 全员 | 吃瓜总结最近群聊核心要点 |
| `/quote [昵称\|list\|del 序号]` | 全员 (删限管理) | 随机翻群友黑历史语录或查看入典榜 |
| `/slang [词 解释\|del 词]` | 全员 (删限管理) | 查询或添加本群黑话/圈内梗词典 |
| `/bili [关键词\|记住 词\|记忆]` | 全员 | 按小圈子刷 B 站热门安利，或多模态搜图记住新梗 |
| `/tldr [链接]` / `/caption <文案>` | 全员 | 公众号/B站长文三要点省流总结；给最近或引用图片压字做表情包 |
| `/weather` / `/sub` | 全员 | 查实时天气、设置每日早安天气播报或电竞/热点定时巡检订阅 |
| `/偷图 [分类]` | 管理员 | 将引用或刚收到的图片/GIF 动图去重收入表情包弹药库 |
| `/智能模式` / `/要炸就炸的暴力点` / `/回家睡觉` | 管理员 | 按群热切换「智能读空气 / 免 @ 自由聊 / 仅 @ 回复」模式 |
| `/clear` / `/forget [序号\|词]` | 管理员 | 清空当前上下文（重置常驻流式会话）或按序号/关键词删除记忆 |
| `/model <模型名\|low\|medium\|high>` | 管理员 | 临时热切换首选模型或思考强度 |
| `/host [restart\|audio on\|off\|auto]` | 管理员 | 远程查看宿主机 GPU 体检、重启网关或临时唤醒/休眠音频显存 |
| `/update [force]` | 管理员 | 通知虚拟机从宿主机增量拉取最新代码并秒级热重启 |

---

## 开发与测试

在项目根目录运行全量回归测试（与 GitHub Actions Windows Python 3.12 CI 一致）：

```powershell
python main.py --check
python -m pytest -q
```
