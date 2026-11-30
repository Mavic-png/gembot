from __future__ import annotations

from typing import Any

from .config import BotConfig
from .memory import MemoryStore
from .voice import VoicePipeline


_ADMIN_ONLY_CMDS = {"/clear", "/forget", "/model", "/meme", "/proactive", "/memory", "/ping", "/update", "/host"}


def is_admin_user(
    config: BotConfig, *, sender_name: str = "", sender_id: str = "", is_group: bool = False
) -> bool:
    """管理员权限校验：私聊默认允许（若设了 ADMIN_USERS 仍核验），群聊管理指令严防损友乱点。"""
    admins = {u.strip().lower() for u in (config.admin_users or []) if u and u.strip()}
    if not admins:
        return not is_group
    candidates = {x.strip().lower() for x in (sender_name, sender_id) if x and x.strip()}
    return bool(candidates & admins)


def handle_command(
    *,
    session_id: str,
    text: str,
    config: BotConfig,
    memory: MemoryStore,
    voice: VoicePipeline,
    provider_name: str,
    channel_name: str,
    llm: Any = None,
    memes: Any = None,
    proactive: Any = None,
    memory_extractor: Any = None,
    sender_name: str = "",
    sender_id: str = "",
    is_group: bool = False,
) -> str | None:
    """处理内置斜杠指令；非指令返回 None。"""
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped.split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in _ADMIN_ONLY_CMDS and not is_admin_user(
        config, sender_name=sender_name, sender_id=sender_id, is_group=is_group
    ):
        return "哼，你谁啊也敢动本小姐的后台开关？一边玩去！💢"

    if cmd in {"/help", "/菜单"}:
        return (
            "可用指令：\n"
            "/status - 查看当前通道与模型状态\n"
            "/clear - 清空当前对话上下文\n"
            "/remember <内容> - 写入一条长期记忆\n"
            "/memories - 查看已记住的长期记忆池\n"
            "/forget [序号|关键词] - 删除单条或清空长期记忆\n"
            "/memory on|off - 开关后台自动提炼记忆\n"
            "/model <模型名|low|medium|high> - 临时切换首选模型或思考等级\n"
            "/memes - 查看已入库表情包分类与数量\n"
            "/meme on|off - 开启或关闭本会话表情包\n"
            "/proactive on|off - 开启或关闭暗戳戳主动搭话\n"
            "/ping - 立刻让基米找借口主动搭话一次（调试用）\n"
            "/voice on|off|<音色名|列表> - 开关语音或热切换 RVC 音色\n"
            "/mood - 查看氢大小姐当前对你的好感度与情绪\n"
            "/remind [list|del 序号|时间 事项] - 定时提醒（或直接说「20分钟后叫我...」）\n"
            "/summary [条数] - 总结最近群聊吃瓜要点\n"
            "/host [restart|audio on|audio off|audio auto] - 宿主机体检与远程遥控（管理员）\n"
            "/update [force] - 虚拟机一键同步最新代码并自动重启（管理员）"
        )
    if cmd == "/mood":
        subj = sender_name or session_id
        st = memory.get_relationship_state(session_id, subj)
        anger_txt = f"余怒未消 ({st['anger']:.1f}/10)" if st["anger"] >= 2.0 else "心情平稳"
        return f"当前对「{st['subject']}」的态度：{st['label']}\n好感度：{st['affinity']}/100 | 情绪：{anger_txt}"
    if cmd == "/clear":
        n = memory.clear_history(session_id)
        return f"已清空当前会话上下文（共清理 {n} 条消息）。"
    if cmd == "/remember":
        if not arg:
            return "用法：/remember 我喜欢喝冰美式"
        added = memory.add_memory(session_id, arg)
        return f"记住啦：{arg}" if added else "这条记忆我已经记着啦。"
    if cmd == "/memories":
        entries = memory.list_memory_entries(session_id, limit=25)
        if not entries:
            return "目前记忆池还是空的，聊天时我会自动提炼记住，也可以用 `/remember 内容` 手动写入。"
        cat_zh = {"preference": "偏好", "trait": "特点", "event": "事件", "relationship": "关系", "fact": "记忆"}
        lines = []
        for i, e in enumerate(entries, 1):
            subj = str(e.get("subject") or "").strip()
            cat = cat_zh.get(str(e.get("category") or "fact"), "记忆")
            imp = int(e.get("importance") or 3)
            tag = f"[{subj} · {cat} ★{imp}] " if subj else f"[{cat} ★{imp}] "
            lines.append(f"{i}. {tag}{e['fact']}")
        return f"当前记忆池（共 {memory.count_memories(session_id)} 条，展示最近 {len(entries)} 条）：\n" + "\n".join(lines)
    if cmd == "/forget":
        if arg:
            n = memory.delete_memory(session_id, arg)
            return f"已删除匹配「{arg}」的 {n} 条记忆。" if n else f"没找到与「{arg}」匹配的记忆（可先发 /memories 查看序号）。"
        n = memory.clear_memories(session_id)
        return f"已清空 {n} 条长期记忆。"
    if cmd == "/memory":
        if memory_extractor is None:
            return "未启用自动记忆提炼模块。"
        if arg.lower() in {"on", "1", "true", "开"}:
            memory_extractor.set_enabled(session_id, True)
            return "已为当前会话开启后台自动记忆提炼。"
        if arg.lower() in {"off", "0", "false", "关"}:
            memory_extractor.set_enabled(session_id, False)
            return "已为当前会话关闭自动记忆提炼（手动 /remember 仍可用）。"
        state = "开启" if memory_extractor.is_enabled(session_id) else "关闭"
        return f"当前自动记忆提炼：{state}（共 {memory.count_memories(session_id)} 条）\n用法：/memory on 或 /memory off"
    if cmd == "/voice":
        vconf = config.load_voice_config()
        profiles = vconf.get("timbre_profiles") or {}
        if arg.lower() in {"on", "1", "true", "开"}:
            voice.set_session_enabled(session_id, True)
            return "已为当前会话开启语音回复（需本机音频模型服务运行中）。"
        if arg.lower() in {"off", "0", "false", "关"}:
            voice.set_session_enabled(session_id, False)
            return "已为当前会话关闭语音回复。"
        if not arg or arg.lower() in {"list", "列表"}:
            cur = voice.get_session_timbre(session_id, vconf) if hasattr(voice, "get_session_timbre") else "默认"
            names = "、".join(profiles.keys()) if profiles else "甜美"
            return f"当前音色：{cur or '默认'}\n可用音色：{names}\n用法：/voice 温柔（或直接聊天说「温柔一点」）"
        for name, spec in profiles.items():
            kws = (spec.get("keywords") or []) if isinstance(spec, dict) else []
            if arg == name or arg.lower() == str((spec or {}).get("rvc_model", "")).lower() or any(arg in str(k) for k in kws):
                voice.set_session_timbre(session_id, name)
                return f"已切换当前音色为「{name}」（模型：{spec.get('rvc_model', '')}），下一条语音立即生效。"
        return f"未找到音色「{arg}」，可选：{'、'.join(profiles.keys())}"
    if cmd == "/model":
        target = getattr(llm, "primary", llm)
        if not arg:
            cur = getattr(target, "models", None) or [getattr(target, "model", "unknown")]
            return f"当前首选模型：{cur[0]}\n回退链：{', '.join(cur)}"
        if hasattr(target, "set_primary_model"):
            new_m = target.set_primary_model(arg)
            return f"已将首选模型临时切换为：{new_m}"
        if hasattr(target, "model"):
            target.model = arg
            return f"已将当前模型临时切换为：{arg}"
        return "当前模型后端不支持动态切换。"
    if cmd == "/memes":
        if memes is None:
            return "未启用表情包模块。"
        cat = memes.scan_catalog()
        if not cat:
            return "当前还没有表情包图片，把香蕉 2.1 生成的图片放到 config/memes/<分类>/ 下即可自动生效。"
        lines = [f"- {k}: {len(v)} 张" for k, v in cat.items()]
        return f"当前已入库表情包（共 {sum(len(v) for v in cat.values())} 张）：\n" + "\n".join(lines)
    if cmd == "/meme":
        if memes is None:
            return "未启用表情包模块。"
        if arg.lower() in {"on", "1", "true", "开"}:
            memes.set_session_enabled(session_id, True)
            return "已为当前会话开启语境表情包。"
        if arg.lower() in {"off", "0", "false", "关"}:
            memes.set_session_enabled(session_id, False)
            return "已为当前会话关闭语境表情包。"
        return "用法：/meme on 或 /meme off"
    if cmd == "/proactive":
        if proactive is None:
            return "未启用主动搭话模块。"
        if arg.lower() in {"on", "1", "true", "开"}:
            proactive.set_session_enabled(session_id, True)
            return "已为当前会话开启暗戳戳主动搭话。"
        if arg.lower() in {"off", "0", "false", "关"}:
            proactive.set_session_enabled(session_id, False)
            return "已为当前会话关闭主动搭话。"
        return "用法：/proactive on 或 /proactive off"
    if cmd == "/status":
        vconf = config.load_voice_config()
        target = getattr(llm, "primary", llm)
        models = getattr(target, "models", None)
        if models:
            model_info = f"{models[0]}（最近命中: {getattr(target, 'last_used_model', models[0])}）"
        elif hasattr(target, "describe_model"):
            model_info = str(target.describe_model())
        else:
            model_info = str(getattr(target, "model", config.gemini_model))
        meme_count = sum(len(v) for v in memes.scan_catalog().values()) if memes else 0
        pro_on = proactive.is_enabled(session_id) if proactive else False
        mem_cnt = memory.count_memories(session_id)
        auto_mem = memory_extractor.is_enabled(session_id) if memory_extractor else False
        cur_timbre = voice.get_session_timbre(session_id, vconf) if hasattr(voice, "get_session_timbre") else ""
        timbre_txt = f" | 音色: {cur_timbre}" if cur_timbre else ""
        return (
            f"通道：{channel_name}\n"
            f"模型后端：{provider_name}\n"
            f"当前模型：{model_info}\n"
            f"记忆池：{mem_cnt} 条（自动提炼: {'开启' if auto_mem else '关闭'}）\n"
            f"表情包库：{meme_count} 张\n"
            f"主动搭话：{'开启' if pro_on else '关闭'}\n"
            f"语音配置：{'开启' if vconf.get('enabled') else '关闭'}{timbre_txt}（TTS: {vconf.get('tts_url', '')}）\n"
            f"人设文件：{config.persona_file}"
        )
    return None
