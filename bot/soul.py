"""氢基米灵魂连续性引擎（v1.0 Phase 1）：双向持续情绪状态机 · 情景回忆注入 · 阶段关系契约 · 动态语流路由。"""
from __future__ import annotations

import datetime
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .config import BotConfig
from .daily_life import get_current_life_beat
from .llm.agy_cli import needs_detailed_reply
from .memory import MemoryStore, classify_user_sentiment

_LAUGH_JOKE_CUES = ("哈哈", "笑死", "xswl", "233", "草", "乐死", "绷不住", "搞笑", "离谱", "呵呵")
_CONCRETE_SETBACK_CUES = (
    "被领导", "被老板", "挨批", "挨骂", "挨训", "失恋", "分手",
    "被裁", "白干", "白忙", "全白费", "搞砸", "挂科", "考砸", "面试凉",
)
_SETBACK_PHRASE_RE = re.compile(
    r"(?:面试凉|offer\s*凉|工作凉|项目凉|考研凉|考试挂了|科目.{0,2}挂了|补考挂了|全凉了)",
    re.IGNORECASE,
)
_DISTRESSED_CUES = (
    "难受", "崩溃", "破防", "失眠", "委屈", "焦虑", "郁闷", "烦死了", "好累", "累死",
    "撑不住", "心态炸", "连跪", "连败", "掉分", "加班到", "被骂", "挂科", "考砸",
    "面试凉", "没过", "分手", "吵架", "孤单", "emo", "想哭", "头疼", "压力好大", "不想干了",
    "被领导", "被老板", "挨批", "挨训", "白干", "白忙", "全白费", "算了没啥", "算了没什么",
    "算了不说了", "真服了", "心累", "麻了", "搞砸", "失恋", "被裁",
)
_EXCITED_CUES = (
    "上岸", "出金", "十连双金", "赢麻", "五杀", "翻盘", "拿到offer", "发工资",
    "中奖", "太爽了", "好消息", "涨薪", "升职", "满星", "通关", "上神话",
    "终于成", "终于搞定", "终于过", "总算过", "折腾了好久终于", "稳了", "拿下",
)
_EXPLICIT_PASS_RE = re.compile(
    r"(?:考过了|面试过了|笔试过了|答辩过了|审核过了|四级过了|六级过了|驾照过了|过了[！!]|一把过)",
)
_EXCITED_NEG_PREFIXES = ("没", "没有", "未", "别", "不", "差点", "啥时候", "什么时候", "别人", "被", "被对面", "被人家")
_DISTRESSED_NEG_PREFIXES = ("没", "不", "未", "别", "已经好")
_NON_SELF_BLOCK_RE = re.compile(
    r"\[(?:引用|分享卡片|微信视频号|合并转发聊天记录)[^\]]*\]",
    re.DOTALL,
)
_THIRD_PARTY_TAIL_RE = re.compile(r"\[用户转发的第三方文章/视频详情.*", re.DOTALL)


def _strip_non_self_context(text: str) -> str:
    """剥离引用块、转发卡片、合并转发与第三方链接详情，仅保留当前发言人自己输入的正文。"""
    s = _THIRD_PARTY_TAIL_RE.sub("", text or "")
    s = _NON_SELF_BLOCK_RE.sub("", s)
    return s.strip()


def _has_valid_cue(low: str, cues: tuple[str, ...], neg_prefixes: tuple[str, ...], win: int) -> bool:
    for cue in cues:
        start = 0
        while True:
            idx = low.find(cue, start)
            if idx < 0:
                break
            pre = low[max(0, idx - win) : idx]
            if not any(n in pre for n in neg_prefixes):
                return True
            start = idx + len(cue)
    return False


def _has_valid_regex(low: str, pat: re.Pattern[str], neg_prefixes: tuple[str, ...], win: int) -> bool:
    for m in pat.finditer(low):
        pre = low[max(0, m.start() - win) : m.start()]
        if not any(n in pre for n in neg_prefixes):
            return True
    return False
_DEEP_TALK_CUES = (
    "你觉得", "你怎么看", "聊聊", "剧情", "结局", "意义", "人生", "音乐", "歌词",
    "还记得", "上次", "之前", "那次", "那天", "那回", "以前", "其实我", "最近在想",
)
_MINIMAL_EXACT = frozenset({
    "?", "？", "!", "！", "6", "666", "1", "+1", "嗯", "哦", "啊", "哈", "哈哈", "哈哈哈",
    "草", "牛", "行", "好", "ok", "okay", "收到", "[发送了一个表情包]",
})
_MOOD_ZH = {
    "happy": "开心轻快",
    "smug": "小得意",
    "shy": "微微不好意思",
    "angry": "有点小炸毛",
    "lazy": "慵懒犯困",
    "tender": "温柔心软",
    "cold": "淡淡嫌弃",
}


_STAGE_LABELS = {
    "stranger": "初识边界期",
    "acquaintance": "点头熟人期",
    "buddy": "互损损友期",
    "confidant": "偏爱死党期",
    "bonded": "灵魂羁绊期",
}
_STAGE_GUIDANCE = {
    "stranger": "保持礼貌与适度距离，不开过火玩笑，不主动追问隐私，用轻松克制的语气搭话。",
    "acquaintance": "自然寒暄、偶尔接梗，略带一点小傲娇但留有分寸，还在互相摸清脾气。",
    "buddy": "已经很熟的损友状态，自然接梗吐槽、轻松拌嘴、松弛随和，偶尔互相安利。",
    "confidant": "嘴硬心软、明显护短、话更密更放松，会顺口记挂对方的近况与小习惯。",
    "bonded": "彼此极度默契的灵魂挚友，懂对方没说出口的弦外之音，既能毫无包袱互损，也能在关键时刻稳稳托住对方。",
}


def compute_relationship_stage(
    affinity: int,
    total_turns: int,
    episode_count: int = 0,
    *,
    legacy_history_count: int = 0,
) -> tuple[str, str]:
    """5 阶段渐进关系弧线（防单日速通，同时兼容老库历史数据平滑过渡）。"""
    aff = int(affinity or 0)
    turns = max(0, int(total_turns or 0))
    eps = max(0, int(episode_count or 0))
    # 老库平滑升级：已有高好感但刚加 total_turns 字段时，用已有消息/记忆量补足过渡
    if aff >= 75 and turns < 10 and legacy_history_count > 0:
        turns = max(turns, int(legacy_history_count))
        eps = max(eps, 2 if legacy_history_count >= 35 else 1)

    if aff < 45 or turns < 6:
        code = "stranger"
    elif turns >= 90 and eps >= 4 and aff >= 86:
        code = "bonded"
    elif turns >= 45 and eps >= 2 and aff >= 74:
        code = "confidant"
    elif turns >= 22 and aff >= 60:
        code = "buddy"
    else:
        code = "acquaintance"
    return code, _STAGE_LABELS[code]


@dataclass
class SoulTurnPlan:
    pacing: str = "casual"
    user_emotion: str = "neutral"
    bot_mood: str = "neutral"
    bot_mood_intensity: float = 0.0
    affinity: int = 55
    relationship_stage: str = "acquaintance"
    prompt_block: str = ""
    exclude_meme_categories: set[str] = field(default_factory=set)
    recalled_episodes: list[dict[str, Any]] = field(default_factory=list)
    recalled_opinions: list[dict[str, Any]] = field(default_factory=list)


def detect_user_emotion(user_text: str) -> str:
    """识别当前发言人自身正文的低落/受挫（distressed）或喜讯（excited）；剥离引用/转发，拦截多义词与否定/被动语态。"""
    raw = _strip_non_self_context(user_text)
    if not raw or raw.startswith("/"):
        return "neutral"
    low = raw.lower()
    has_setback = _has_valid_cue(low, _CONCRETE_SETBACK_CUES, _DISTRESSED_NEG_PREFIXES, 3) or _has_valid_regex(
        low, _SETBACK_PHRASE_RE, _DISTRESSED_NEG_PREFIXES, 3
    )
    if has_setback:
        return "distressed"
    if _has_valid_cue(low, _EXCITED_CUES, _EXCITED_NEG_PREFIXES, 4) or _has_valid_regex(
        low, _EXPLICIT_PASS_RE, _EXCITED_NEG_PREFIXES, 4
    ):
        return "excited"
    has_laugh = any(c in low for c in _LAUGH_JOKE_CUES)
    if _has_valid_cue(low, _DISTRESSED_CUES, _DISTRESSED_NEG_PREFIXES, 3):
        if has_laugh and len(raw) < 28:
            return "neutral"
        return "distressed"
    return "neutral"


def classify_dialogue_pacing(
    user_text: str,
    *,
    user_emotion: str = "neutral",
    is_guide: bool = False,
) -> str:
    """将每轮对话路由为 5 档动态语流：minimal | empathy | deep_talk | guide | casual。"""
    raw = (user_text or "").strip()
    if is_guide or needs_detailed_reply(raw):
        return "guide"
    if user_emotion == "distressed":
        return "empathy"
    if not raw or raw.lower() in _MINIMAL_EXACT or (len(raw) <= 3 and not any(c in raw for c in ("吗", "呢", "啥", "谁", "哪"))):
        return "minimal"
    if (len(raw) >= 28 and not raw.startswith("/")) or any(c in raw for c in _DEEP_TALK_CUES):
        return "deep_talk"
    return "casual"


def decay_bot_mood(mood: str, intensity: float, elapsed_hours: float) -> tuple[str, float]:
    """跨轮情绪平滑半衰期：angry 每小时 -2.0，其余情绪每小时 -3.2，衰减至 < 0.8 归于平静。"""
    m = (mood or "neutral").strip().lower()
    val = max(0.0, float(intensity or 0.0))
    if m == "neutral" or val <= 0.0:
        return "neutral", 0.0
    rate = 2.0 if m == "angry" else 3.2
    rem = max(0.0, round(val - max(0.0, float(elapsed_hours)) * rate, 2))
    if rem < 0.8:
        return "neutral", 0.0
    return m, rem


class SoulEngine:
    """氢基米持续灵魂引擎：在每轮对话前后协调持续情绪、共情模式、阶段关系契约、情景回忆与语流节奏。"""

    def __init__(self, config: BotConfig, memory: MemoryStore) -> None:
        self.config = config
        self.memory = memory

    def prepare_turn(
        self,
        *,
        session_id: str,
        subject: str,
        user_text: str,
        is_group: bool = False,
        allow_no_reply: bool = False,
        now_ts: float | None = None,
    ) -> SoulTurnPlan:
        now = now_ts if now_ts is not None else time.time()
        subj = (subject or session_id or "对方").strip()
        rel = self.memory.get_relationship_state(session_id, subj, now_ts=now)

        # 1. 双向情绪状态：先算自身跨轮衰减，再感知对方情绪与持续关怀窗口
        m_ts = float(rel.get("mood_updated_at") or 0.0)
        elapsed_h = max(0.0, (now - m_ts) / 3600.0) if m_ts > 0 else 99.0
        bot_mood, bot_int = decay_bot_mood(
            str(rel.get("mood") or "neutral"),
            float(rel.get("mood_intensity") or 0.0),
            elapsed_h,
        )
        # 自身余韵淡去时，轻度染上此刻生活轨迹底色
        if bot_int < 1.5:
            try:
                beat = get_current_life_beat(
                    self.config.root_dir, now_dt=datetime.datetime.fromtimestamp(now)
                )
                b_mood = str(beat.get("mood") or "").strip().lower()
                if b_mood in _MOOD_ZH:
                    bot_mood, bot_int = b_mood, 1.4
            except Exception:
                pass

        cur_u_emo = detect_user_emotion(user_text)
        cur_sent = classify_user_sentiment(user_text)
        prev_u_emo = str(rel.get("user_mood") or "neutral")
        prev_until = float(rel.get("user_mood_until") or 0.0)
        excited_carryover = False
        if cur_u_emo == "distressed":
            eff_u_emo = "distressed"
        elif cur_u_emo == "excited":
            eff_u_emo = "excited"
        elif prev_u_emo == "distressed" and now <= prev_until:
            eff_u_emo = "distressed"
        elif prev_u_emo == "excited" and now < prev_until and cur_sent != "insult":
            eff_u_emo = "excited"
            excited_carryover = True
            if bot_mood == "neutral" or bot_int < 1.5:
                bot_mood, bot_int = "happy", max(bot_int, 1.8)
        else:
            eff_u_emo = "neutral"

        pacing = classify_dialogue_pacing(user_text, user_emotion=eff_u_emo)
        exclude_memes: set[str] = set()
        if pacing == "empathy":
            exclude_memes = {"disdain", "smug", "angry"}

        # 2. 情景回忆与主观小看法召回（严格隔离私聊隐私）
        episodes = self.memory.recall_episodic_memories(
            session_id,
            user_text,
            sender_name=subj,
            is_group=is_group,
            limit=2,
            now_ts=now,
        )
        opinions = self.memory.recall_bot_opinions(user_text, limit=2)

        # 3. 5 阶段渐进关系弧线 + 紧凑灵魂上下文块（含跨进程 [PACING:<mode>] 标记）
        lines: list[str] = [f"[PACING:{pacing}]"]
        aff = int(rel.get("affinity") or 55)
        total_turns = int(rel.get("total_turns") or 0)
        ep_count = self.memory.count_episodic_memories(session_id, subj if is_group else "", is_group=is_group)
        legacy_cnt = self.memory.count_session_history(session_id) if (aff >= 75 and total_turns < 10) else 0
        stage_code, stage_label = compute_relationship_stage(
            aff, total_turns, ep_count, legacy_history_count=legacy_cnt
        )
        lore = str(rel.get("bond_lore") or "").strip()
        mirror = str(rel.get("style_mirror") or "").strip()
        stage_line = f"- 相处阶段（{stage_label} · 已聊约 {max(total_turns, legacy_cnt)} 轮）：{_STAGE_GUIDANCE[stage_code]}"
        if lore and stage_code in {"buddy", "confidant", "bonded"}:
            stage_line += f" 双方专属默契/共同梗：{lore}"
        lines.append(stage_line)
        if mirror:
            lines.append(f"- 潜移默化的对话风格共鸣：{mirror}（仅作自然语感微调，切勿生硬复读）。")

        if eff_u_emo == "distressed":
            lines.append("- 对方此刻情绪偏低落/有压力：立刻进入共情陪伴态，收起毒舌抬杠与嘲讽，耐心温柔接住对方情绪。")
        elif eff_u_emo == "excited":
            if excited_carryover:
                rem_ratio = max(0.0, min(1.0, (prev_until - now) / 1800.0))
                tone_hint = "保持轻快愉悦的接话氛围" if rem_ratio >= 0.4 else "延续一点轻松好心情"
                lines.append(f"- 对方刚才的好消息余韵仍在：{tone_hint}即可，自然延续愉悦氛围，不要每轮机械重复道喜。")
            else:
                lines.append("- 对方此刻兴致高涨/有喜讯：顺着对方的开心一起捧场庆祝，别泼冷水。")
        elif bot_mood != "neutral" and bot_int >= 1.2:
            lines.append(f"- 你此刻延续的心情余韵：{_MOOD_ZH.get(bot_mood, bot_mood)}（顺着这份情绪自然说话即可，不必刻意解释）。")

        if opinions:
            lines.append("- 你自己慢慢攒下的真实小看法（话题贴合时可自然带出你的偏好，保持观点一贯性）：")
            for op in opinions:
                lines.append(f"  * 关于「{op['topic']}」：{op['stance']}")

        if episodes:
            lines.append("- 脑海里浮现的共同回忆（如话题贴合可像老友般自然顺嘴提起，不贴合别硬扯）：")
            for ep in episodes:
                pfx = f"{ep['display_prefix']} " if ep.get("display_prefix") else ""
                lines.append(f"  * {pfx}[{ep['date_str']}] {ep['title']}：{ep['narrative']}")

        block = "## 氢基米灵魂状态与语流指引\n" + "\n".join(lines)
        return SoulTurnPlan(
            pacing=pacing,
            user_emotion=eff_u_emo,
            bot_mood=bot_mood,
            bot_mood_intensity=bot_int,
            affinity=aff,
            relationship_stage=stage_code,
            prompt_block=block,
            exclude_meme_categories=exclude_memes,
            recalled_episodes=episodes,
            recalled_opinions=opinions,
        )

    def after_turn(
        self,
        *,
        session_id: str,
        subject: str,
        user_text: str,
        reply_mood: str | None,
        llm_user_mood: str | None = None,
        now_ts: float | None = None,
    ) -> None:
        now = now_ts if now_ts is not None else time.time()
        subj = (subject or session_id or "对方").strip()
        cur_u_emo = detect_user_emotion(user_text)
        if cur_u_emo == "neutral":
            lm = (llm_user_mood or "").strip().lower()
            if lm in {"distressed", "excited"}:
                cur_u_emo = lm
        rel = self.memory.get_relationship_state(session_id, subj, now_ts=now)

        # 刷新氢基米自身情绪余韵（有效情绪设初值 4.5~5.5，可自然延续约 1.2~1.6 小时）
        new_mood: str | None = None
        new_int: float | None = None
        rm = (reply_mood or "").strip().lower()
        if rm in _MOOD_ZH:
            new_mood = rm
            new_int = 5.5 if rm in {"angry", "happy", "tender"} else 4.5

        new_um: str | None = None
        new_until: float | None = None
        if cur_u_emo == "distressed":
            new_um = "distressed"
            new_until = now + 7200.0
        elif cur_u_emo == "excited":
            new_um = "excited"
            new_until = now + 1800.0
        elif str(rel.get("user_mood") or "") == "distressed" and now > float(rel.get("user_mood_until") or 0.0):
            new_um = "neutral"
            new_until = 0.0

        if any(v is not None for v in (new_mood, new_int, new_um, new_until)):
            self.memory.update_soul_state(
                session_id,
                subj,
                mood=new_mood,
                mood_intensity=new_int,
                user_mood=new_um,
                user_mood_until=new_until,
                now_ts=now,
            )
