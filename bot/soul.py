"""氢基米灵魂连续性引擎（v1.0 Phase 1）：双向持续情绪状态机 · 情景回忆注入 · 阶段关系契约 · 动态语流路由。"""
from __future__ import annotations

import datetime
import time
from dataclasses import dataclass, field
from typing import Any

from .config import BotConfig
from .daily_life import get_current_life_beat
from .llm.agy_cli import needs_detailed_reply
from .memory import MemoryStore

_LAUGH_JOKE_CUES = ("哈哈", "笑死", "xswl", "233", "草", "乐死", "绷不住", "搞笑", "离谱")
_DISTRESSED_CUES = (
    "难受", "崩溃", "破防", "失眠", "委屈", "焦虑", "郁闷", "烦死了", "好累", "累死",
    "撑不住", "心态炸", "连跪", "连败", "掉分", "加班到", "被骂", "挂科", "考砸",
    "面试凉", "没过", "分手", "吵架", "孤单", "emo", "想哭", "头疼", "压力好大", "不想干了",
)
_EXCITED_CUES = (
    "上岸", "过了", "出金", "十连双金", "赢麻", "五杀", "翻盘", "拿到offer", "发工资",
    "中奖", "太爽了", "好消息", "涨薪", "升职", "满星", "通关", "上神话", "赋能", "冲上",
)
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


@dataclass
class SoulTurnPlan:
    pacing: str = "casual"
    user_emotion: str = "neutral"
    bot_mood: str = "neutral"
    bot_mood_intensity: float = 0.0
    prompt_block: str = ""
    exclude_meme_categories: set[str] = field(default_factory=set)
    recalled_episodes: list[dict[str, Any]] = field(default_factory=list)


def detect_user_emotion(user_text: str) -> str:
    """识别对方真实低落/高压倾诉（distressed）或高涨喜讯（excited），排除带大笑词的纯玩梗调侃。"""
    raw = (user_text or "").strip()
    if not raw or raw.startswith("/"):
        return "neutral"
    low = raw.lower()
    if any(c in low for c in _EXCITED_CUES):
        return "excited"
    has_laugh = any(c in low for c in _LAUGH_JOKE_CUES)
    if any(c in low for c in _DISTRESSED_CUES):
        # 例如「气死我了哈哈哈」「笑死我了破防」这类带大笑词的玩梗不算真实低落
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
        prev_u_emo = str(rel.get("user_mood") or "neutral")
        prev_until = float(rel.get("user_mood_until") or 0.0)
        if cur_u_emo == "distressed":
            eff_u_emo = "distressed"
        elif cur_u_emo == "excited":
            eff_u_emo = "excited"
        elif prev_u_emo == "distressed" and now <= prev_until:
            eff_u_emo = "distressed"
        else:
            eff_u_emo = "neutral"

        pacing = classify_dialogue_pacing(user_text, user_emotion=eff_u_emo)
        exclude_memes: set[str] = set()
        if pacing == "empathy":
            exclude_memes = {"disdain", "smug", "angry"}

        # 2. 情景回忆召回（严格隔离私聊隐私）
        episodes = self.memory.recall_episodic_memories(
            session_id,
            user_text,
            sender_name=subj,
            is_group=is_group,
            limit=2,
            now_ts=now,
        )

        # 3. 组装紧凑灵魂上下文块（含跨进程 [PACING:<mode>] 标记）
        lines: list[str] = [f"[PACING:{pacing}]"]
        aff = int(rel.get("affinity") or 55)
        lore = str(rel.get("bond_lore") or "").strip()
        if aff < 45:
            lines.append("- 相处阶段（慢热边界期）：保持礼貌与适度距离，不开过火玩笑，不主动追问隐私。")
        elif aff < 70:
            lines.append("- 相处阶段（熟络损友期）：自然接梗吐槽、轻松拌嘴，松弛随和。")
        else:
            lore_note = f" 双方专属默契/共同梗：{lore}" if lore else ""
            lines.append(f"- 相处阶段（死党偏爱期）：嘴硬心软、明显护短、话更密更放松。{lore_note}")

        if eff_u_emo == "distressed":
            lines.append("- 对方此刻情绪偏低落/有压力：立刻进入共情陪伴态，收起毒舌抬杠与嘲讽，耐心温柔接住对方情绪。")
        elif eff_u_emo == "excited":
            lines.append("- 对方此刻兴致高涨/有喜讯：顺着对方的开心一起捧场庆祝，别泼冷水。")
        elif bot_mood != "neutral" and bot_int >= 1.2:
            lines.append(f"- 你此刻延续的心情余韵：{_MOOD_ZH.get(bot_mood, bot_mood)}（顺着这份情绪自然说话即可，不必刻意解释）。")

        if episodes:
            lines.append("- 脑海里浮现的共同回忆（如话题贴合可像老友般自然顺嘴提起，不贴合别硬扯）：")
            for ep in episodes:
                lines.append(f"  * [{ep['date_str']}] {ep['title']}：{ep['narrative']}")

        block = "## 氢基米灵魂状态与语流指引\n" + "\n".join(lines)
        return SoulTurnPlan(
            pacing=pacing,
            user_emotion=eff_u_emo,
            bot_mood=bot_mood,
            bot_mood_intensity=bot_int,
            prompt_block=block,
            exclude_meme_categories=exclude_memes,
            recalled_episodes=episodes,
        )

    def after_turn(
        self,
        *,
        session_id: str,
        subject: str,
        user_text: str,
        reply_mood: str | None,
        now_ts: float | None = None,
    ) -> None:
        now = now_ts if now_ts is not None else time.time()
        subj = (subject or session_id or "对方").strip()
        cur_u_emo = detect_user_emotion(user_text)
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
