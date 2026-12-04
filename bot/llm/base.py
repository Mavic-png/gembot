from __future__ import annotations

from abc import ABC, abstractmethod
import datetime

from ..models import ChatMessage, LLMResult

_WEEKDAYS_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def is_deep_night(now_dt: datetime.datetime | None = None) -> bool:
    """凌晨 01:00–06:30 视为深夜犯困作息时段。"""
    dt = now_dt or datetime.datetime.now()
    return (1 <= dt.hour < 6) or (dt.hour == 6 and dt.minute < 30)


def format_now_context(now_dt: datetime.datetime | None = None) -> str:
    dt = now_dt or datetime.datetime.now()
    wd = _WEEKDAYS_ZH[dt.weekday()]
    h = dt.hour
    if 0 <= h < 5:
        period = "凌晨深夜"
    elif 5 <= h < 9:
        period = "早晨"
    elif 9 <= h < 12:
        period = "上午"
    elif 12 <= h < 14:
        period = "中午饭点"
    elif 14 <= h < 18:
        period = "下午"
    elif 18 <= h < 23:
        period = "晚上"
    else:
        period = "深夜"
    return f"{dt.strftime('%Y-%m-%d')} {wd} {period} {dt.strftime('%H:%M')}"


def build_system_instruction(
    persona: str,
    memories: list[str],
    *,
    sender_name: str = "",
    is_group: bool = False,
    extra_hint: str = "",
    ambient_context: list[str] | None = None,
    last_gap_hint: str = "",
    relationship_hint: str = "",
    slang_hint: str = "",
    allow_no_reply: bool = False,
    user_city: str = "",
    now_dt: datetime.datetime | None = None,
) -> str:
    """将人设、长期记忆、旁听上下文、情绪关系与实时时间感组装为统一系统提示词。"""
    sections = [persona.strip()]
    if memories:
        mem_lines = "\n".join(f"- {m}" for m in memories)
        title = (
            "## 已知记忆池（自然参考，绝不把私聊隐私泄露给群友）"
            if is_group
            else "## 关于这位用户的已知长期记忆（自然参考即可，不要生硬复述）"
        )
        sections.append(f"{title}\n{mem_lines}")
    if relationship_hint:
        sections.append(f"## 当前情绪与关系状态（自然体现在语气里，绝不要报出具体数字）\n{relationship_hint}")
    if slang_hint:
        sections.append(f"## 群内黑话与专属梗词典（懂梗自然接话，不用生硬科普）\n{slang_hint}")
    if ambient_context:
        amb_lines = "\n".join(ambient_context[-8:])
        sections.append(
            "## 刚才群里旁听到的前情（未@你时的群友铺垫，仅供参考理解语境与指代，只针对当前最新消息回复）\n"
            f"{amb_lines}"
        )
    if extra_hint:
        sections.append(extra_hint.strip())
    scene = "微信群聊" if is_group else "微信私聊"
    who = f"，当前对你说话的是：{sender_name}" if sender_name else ""
    now_txt = format_now_context(now_dt)
    gap_txt = f"距离上一轮对话已隔了 {last_gap_hint}。" if last_gap_hint else ""
    sleepy_txt = (
        "现在已经深更半夜，你有点困、迷迷糊糊打着哈欠，回复更简短懒洋洋（5~18 字），可顺带调侃对方大半夜还不睡、提醒早点休息。"
        if is_deep_night(now_dt)
        else ""
    )
    group_note = (
        "群聊消息里会用 `[群友 昵称]: 内容` 标注发言人，你据此分辨是谁在说话即可，回复正文不要带任何 `[群友 ...]:` 前缀。"
        if is_group
        else ""
    )
    no_reply_note = (
        "【读空气静默规则】这条群消息没有直接 @ 你。请结合近期对话判断："
        "如果对方是在接着你刚才的话题聊、回应你刚说的话、或向大家抛问题/分享日常，请直接自然回复，不要轻易冷场；"
        "只有当你明确看出群友是在彼此私下对话、交代与你完全无关的事、或你插嘴会很突兀时，才只回复唯一标记 `[NO_REPLY]`（不要附任何其他字词）。"
        if (is_group and allow_no_reply)
        else ""
    )
    city_txt = f"已知对方常驻地区：{user_city}。" if user_city else ""
    sense_note = (
        "【常识边界】1) 对方发来的 `[分享卡片]`、`[微信视频号]` 或第三方文章/视频链接均属于顺手转发的别人/公众号内容，"
        "评价作品本身即可，绝不要误以为是发送者本人拍的、写的或本人出镜（除非对方明确说明是自己的）；"
        "2) 不要仅凭当前月份（如 12 月/7 月）想当然脑补对方那儿“大冬天很冷/大热天”，各地气候差异很大，除非对方主动提到天气冷暖或已知当地实况；"
        "3) 看图片/表情包时分清自己与别的角色：你自己是蓝紫粉渐变长发+猫耳+粉红金黄异瞳+四角星发饰，如果图里明显是别的二次元角色/手办/小动物，别误认成你自己，可以自然调侃对方拿别人图来互动。"
    )
    action_note = (
        "【可调用真实技能标签（发给用户前会自动隐藏，切勿解释或念出标签）】"
        "1) 真实唱歌 `[SING:歌手 歌名]`（可附升降调如 `[SING:GAI 兰花草]`、`[SING:晴天 +2]`，随机挑歌用 `[SING:random]`）："
        "你真的会用自己的声线唱高潮发微信语音条！当对方点歌、说刚才版本不对想换某版本、确认了要听的版本（例如追问后回答“是的/对/就这首”）、让你换一首或再来一首时，"
        "直接自然回一句简短开嗓过渡话并在末尾附 `[SING:明确歌手与版本 歌名]`（若对方用的是外号/简称如“盖/康神”，尽量写成 B 站最容易搜到的常用名如 `[SING:GAI 兰花草]`、`[SING:康康 兰花草]`），系统会立刻自动开唱发语音条——绝不要自己打歌词朗读，也绝不要教对方重新按固定句式发点歌命令！"
        "若还不确定对方想听哪个版本可以先追问一句（追问时不附标签），等对方确认后立刻附标签开唱；普通聊音乐但没让你唱时不要附；"
        "2) B站搜视频发卡片 `[BILI:关键词]`：仅当对方明确让你去 B 站找并推送某主题视频卡片时在末尾附该标签，日常闲聊不要附；"
        "3) 隐性情绪感知 `[UMOOD:distressed]` 或 `[UMOOD:excited]`：若从语境听出对方明显的隐性低落委屈（如“算了没什么”或强颜欢笑苦笑）或发自内心的喜讯激动，可在回复最末尾附该隐藏标签，普通闲聊不附。"
        if not allow_no_reply
        else (
            "【读空气与隐藏技能标签】若判断群友是在彼此聊天无需插嘴，必须只输出唯一标记 `[NO_REPLY]`（绝不附带任何其他文字或标签）；"
            "仅当明确判断对方是在跟氢基米点歌/换歌时，才回复简短开嗓过渡话并在末尾附 `[SING:歌手 歌名]`（发给用户前会自动隐藏）；"
            "若听出对方隐性情绪明显（委屈低落或真切喜讯），可在正常回复末尾附 `[UMOOD:distressed]` 或 `[UMOOD:excited]`。"
        )
    )
    sections.append(
        f"## 当前场景\n当前时间：{now_txt}。{city_txt}{gap_txt}{sleepy_txt}你正在{scene}中回复消息{who}。{group_note}{sense_note}{action_note}{no_reply_note}直接给出回复正文，不要解释你的思考过程。"
    )
    return "\n\n".join(s for s in sections if s)


class BaseLLM(ABC):
    """模型后端抽象基类。"""

    provider_name: str = "base"

    @abstractmethod
    async def generate(
        self,
        *,
        system_prompt: str,
        history: list[ChatMessage],
        user_message: ChatMessage,
    ) -> LLMResult:
        """根据系统提示词、历史记录与当前消息生成回复。"""

    async def close(self) -> None:
        """可选释放底层连接资源。"""
        return None
