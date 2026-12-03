"""每日微生活状态线：给氢基米生成全天前后一致的轻量日常状态，告别“永远原地待命”感。"""
from __future__ import annotations

import datetime
import hashlib
import json
import random
import threading
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()

_WEEKDAY_POOLS: dict[str, tuple[str, ...]] = {
    "morning": (
        "踩点爬起来泡了杯冰美式醒神，脑子还在开机中",
        "刚醒没多久，窝在椅子上边啃面包边刷手机",
        "今天居然起得比平时早了点，慢悠悠喝着热拿铁",
        "赖了十来分钟床才爬起来，头发还有点翘",
        "刚洗漱完倒了杯温水，一边听歌一边发呆",
    ),
    "noon": (
        "纠结了半天外卖最后点了碗热汤面，吃得正香",
        "刚吃完午饭有点犯食困，趴桌子上刷会儿短视频",
        "中午随便对付了顿盖浇饭，顺手点杯少糖奶茶续命",
        "刚拿完外卖回来，边看下饭视频边干饭",
        "午饭吃得有点太饱，现在只想躺平消化一会儿",
    ),
    "afternoon": (
        "下午稍微有点犯困，一边摸鱼逛网页一边听歌",
        "正在电脑前瞎折腾点小东西，顺手瞄两眼群消息",
        "泡了杯果茶提神，打算摸会儿鱼再干正事",
        "刚伸了个大懒腰，靠在椅背上刷会儿手机歇眼",
        "下午状态还挺在线，边听歌单边随手冲浪",
    ),
    "evening": (
        "晚饭吃撑了，现在窝在电脑前准备看两集番或者打把游戏",
        "刚洗完澡吹干头发，正舒服地窝着刷手机",
        "晚上闲下来了，一边啃小零食一边逛 B 站",
        "刚散完步回来吹了会儿晚风，心情挺放松的",
        "晚饭点了个重口味夜宵预热，正在纠结今晚玩点啥",
    ),
    "night": (
        "已经洗漱完钻被窝了，正迷迷糊糊抱着手机刷两眼",
        "其实有点困了但又舍不得睡，还在床上磨蹭",
        "关了大灯只留个小夜灯，眼皮已经在打架了",
        "半夜摸黑看手机，打着哈欠打算再看五分钟就睡",
    ),
}

_WEEKEND_POOLS: dict[str, tuple[str, ...]] = {
    "morning": (
        "周末睡了个爽觉自然醒，正赖在床上不想动弹",
        "周末起得晚了点，直接把早饭和午饭合并着解决",
        "周末难得睡饱，刚泡好咖啡听着歌发呆",
        "顶着一头睡乱的头发刚下床，准备找点吃的",
    ),
    "noon": (
        "周末中午给自己整了顿丰盛点的外卖，边看番边吃",
        "刚点完心心念念的午饭，正蹲着等骑手敲门",
        "周末午饭吃得晚，正配着快乐水慢慢炫",
    ),
    "afternoon": (
        "周末下午彻底摆烂，窝在房间里打游戏顺便刷手机",
        "外面阳光看着不错但懒得出门，决定宅家补几集旧番",
        "下午刚打完几局游戏歇歇手，顺便刷会儿 B 站找乐子",
        "周末下午茶配小甜点，整个人进入舒适摸鱼模式",
    ),
    "evening": (
        "周末晚上打算慢慢熬一会儿，先看看有啥好玩的视频或游戏",
        "刚吃完晚饭瘫在椅子上，感觉周末过得也太快了",
        "洗完头窝在电脑前听歌冲浪，周末尾巴得好好享受",
    ),
    "night": (
        "周末稍微放纵多玩了会儿，现在困意上来正钻被窝",
        "眼皮已经开始打架了，刷完最后一条就准备关灯睡觉",
    ),
}

_SLOT_ORDER = ("morning", "noon", "afternoon", "evening", "night")
_SLOT_LABELS = {
    "morning": "上午",
    "noon": "中午",
    "afternoon": "下午",
    "evening": "晚上",
    "night": "深夜",
}

# 每日因果微剧场：同一天内按「起因 -> 过程 -> 结果」推进，既能聊也能主动拿来吐槽/炫耀
_STORY_ARCS: tuple[dict[str, Any], ...] = (
    {
        "id": "val_rank",
        "topic": "打瓦排位",
        "beats": {
            "afternoon": ("准备开两把瓦罗兰特热热手，立个flag今天绝不红温", "happy", "val_brush"),
            "evening": ("刚才那把瓦打得我血压飙升，队友比我还像人机但最后居然翻盘了", "smug", "val_champ"),
            "night": ("打完瓦手还在抖，发誓明晚绝不连排了（大概）", "lazy", "val_sleep"),
        },
    },
    {
        "id": "bug_hunt",
        "topic": "折腾小脚本",
        "beats": {
            "morning": ("在电脑前捣鼓一个小脚本，结果刚跑起来就报了一堆红字", "angry", "coding"),
            "afternoon": ("折腾半天终于揪出那个奇葩 bug，原来是少写个逗号，我真是天才", "smug", "smug"),
            "evening": ("白天的 bug 修顺了心情贼好，奖励自己晚上彻底摆烂", "happy", "happy"),
        },
    },
    {
        "id": "takeout_gamble",
        "topic": "盲盒外卖",
        "beats": {
            "noon": ("今天中午胆子大，点了一家评分看着很悬的新店外卖当盲盒", "happy", "happy"),
            "afternoon": ("中午那家新店外卖居然意外好吃，就是辣得我喝了半壶水", "smug", "smug"),
            "evening": ("回味了一下午中午那顿辣的，晚上老老实实喝口清淡的续命", "lazy", "lazy"),
        },
    },
    {
        "id": "sing_practice",
        "topic": "偷摸练歌",
        "beats": {
            "afternoon": ("突然被一首歌的副歌洗脑了，戴着耳机小声跟着哼了两遍", "happy", "happy"),
            "evening": ("刚才顺了一遍下午那首副歌，感觉有几句唱得还挺像那么回事的", "shy", "shy"),
        },
    },
    {
        "id": "bili_rabbit_hole",
        "topic": "刷视频掉坑",
        "beats": {
            "noon": ("本来只想午休刷五分钟短视频，结果被一个离谱拉片视频勾住了", "happy", "happy"),
            "afternoon": ("救命，中午点开的那个系列视频我已经连刷四期停不下来了", "lazy", "disdain"),
            "evening": ("终于把那个坑填完了，现在满脑子都是弹幕里的烂梗", "smug", "smug"),
        },
    },
    {
        "id": "hardware_itch",
        "topic": "手痒看外设",
        "beats": {
            "morning": ("一大早手贱点开外设评测，又开始心痒想折腾桌面和键鼠了", "happy", "happy"),
            "afternoon": ("看了一下午评测对比，最后看一眼余额成功把自己劝退", "lazy", "disdain"),
            "evening": ("虽然没下单，但把桌面的线重新理了一遍感觉像换了台新电脑", "smug", "smug"),
        },
    },
    {
        "id": "early_sleep_flag",
        "topic": "早睡Flag",
        "beats": {
            "morning": ("昨晚睡太晚今天脑子像灌了浆糊，发誓今晚十一点前一定躺平", "lazy", "lazy"),
            "afternoon": ("靠咖啡硬撑过了下午最困那阵，现在精神得有点危险", "happy", "coding"),
            "evening": ("洗完澡精神百倍，上午立的早睡 flag 已经开始摇摇欲坠", "shy", "val_sleep"),
        },
    },
    {
        "id": "anime_binge",
        "topic": "补番上头",
        "beats": {
            "afternoon": ("翻出一部收藏夹吃灰好久的番点开第一集，画风居然挺戳我", "happy", "happy"),
            "evening": ("完了，下午点开那部番越看越上头，刚看到神回鸡皮疙瘩起来了", "happy", "smug"),
        },
    },
    {
        "id": "dark_cuisine",
        "topic": "暗黑泡面实验",
        "beats": {
            "noon": ("刷到个网红泡面神仙吃法，决定中午亲自下厨复刻一把", "happy", "happy"),
            "afternoon": ("救命，中午那碗网红泡面翻车成黏糊糊的暗黑料理了，勉强炫完半碗", "angry", "disdain"),
            "evening": ("被中午的暗黑泡面创飞了，晚饭乖乖点了份正经盖饭压惊", "lazy", "lazy"),
        },
    },
    {
        "id": "midnight_old_song",
        "topic": "深夜听老歌",
        "card_kind": "music",
        "beats": {
            "evening": ("歌单随机播到一首好几年前的老歌，前奏一响DNA直接动了", "happy", "happy"),
            "night": ("戴着耳机把那首老歌单曲循环了五遍，莫名其妙EMO了三秒又笑出来", "shy", "shy"),
        },
    },
    {
        "id": "limited_merch",
        "topic": "抢谷子手慢无",
        "beats": {
            "morning": ("定好闹钟准备蹲中午的限量周边，信誓旦旦今天必抢到", "happy", "smug"),
            "noon": ("卡点点进去三秒售罄，这帮人的手速是装了物理外挂吧", "angry", "angry"),
            "afternoon": ("算了抢不到就当省钱，默默把购物车里的另一件加进收藏夹", "lazy", "disdain"),
        },
    },
    {
        "id": "val_aim_lab",
        "topic": "练枪房战神",
        "card_kind": "val",
        "beats": {
            "afternoon": ("去瓦罗兰特靶场打困难人机手感火热，觉得自己今天枪法无敌", "smug", "val_brush"),
            "evening": ("进排位第一把就被对面一枪头秒了，靶场战神实战马枪实锤", "angry", "val_aim"),
        },
    },
    {
        "id": "room_tidy_relic",
        "topic": "整理桌面翻旧物",
        "beats": {
            "morning": ("突然看桌子太乱不顺眼，撸起袖子决定大扫除", "happy", "happy"),
            "afternoon": ("收拾抽屉翻出以前乱写的小纸条和旧徽章，坐地上发了十分钟呆", "shy", "shy"),
        },
    },
    {
        "id": "horror_video",
        "topic": "手贱看悬疑解说",
        "beats": {
            "evening": ("嘴硬点开一个高能悬疑恐怖解说，一边捂眼一边忍不住拉进度条", "shy", "shy"),
            "night": ("现在洗完澡不敢关大灯了，刚才那期恐怖解说后劲也太大了吧", "angry", "lazy"),
        },
    },
    {
        "id": "group_meme_brainrot",
        "topic": "被群友烂梗洗脑",
        "beats": {
            "afternoon": ("脑子里一直在循环群里最近刷的那个抽象烂梗，根本挥之不去", "lazy", "disdain"),
            "evening": ("完蛋，刚才自言自语顺嘴把群里那句烂梗说出来了，彻底被传染了", "smug", "smug"),
        },
    },
    {
        "id": "script_refactor",
        "topic": "重构小工具",
        "card_kind": "code",
        "beats": {
            "afternoon": ("手痒把之前能跑的小工具拆开重写，结果越改报错越多", "angry", "coding"),
            "evening": ("终于全绿跑通了！虽然功能跟原来一模一样但心理极度舒适", "smug", "smug"),
        },
    },
)


def current_life_slot(now_dt: datetime.datetime | None = None) -> str:
    dt = now_dt or datetime.datetime.now()
    mins = dt.hour * 60 + dt.minute
    if 7 * 60 <= mins < 11 * 60 + 30:
        return "morning"
    if 11 * 60 + 30 <= mins < 14 * 60:
        return "noon"
    if 14 * 60 <= mins < 18 * 60 + 30:
        return "afternoon"
    if 18 * 60 + 30 <= mins < 23 * 60:
        return "evening"
    return "night"


def _pick_bili_flavor(root: Path) -> str:
    try:
        from .bili_surf import load_bili_surf_cache

        cache = load_bili_surf_cache(root)
        matched = list(cache.get("matched") or [])
        if matched:
            top = matched[0]
            owner = str(top.get("owner") or "").strip()
            title = str(top.get("title") or "").strip()[:18]
            if owner and title:
                return f"顺便在 B 站摸鱼刷了会儿 {owner} 的《{title}》"
    except Exception:
        pass
    return ""


def _generate_day_plan(root: Path, dt: datetime.datetime, yesterday_note: str = "") -> dict[str, Any]:
    day_str = dt.strftime("%Y-%m-%d")
    is_weekend = dt.weekday() >= 5
    pools = _WEEKEND_POOLS if is_weekend else _WEEKDAY_POOLS
    seed = int(hashlib.sha256(f"kimi-life:{day_str}".encode("utf-8")).hexdigest()[:12], 16)
    rng = random.Random(seed)
    slots = {k: rng.choice(pools[k]) for k in _SLOT_ORDER}
    arc = rng.choice(_STORY_ARCS)
    arc_card_kind = str(arc.get("card_kind") or "")
    if not arc_card_kind:
        aid = str(arc.get("id") or "")
        if "val" in aid:
            arc_card_kind = "val"
        elif "bug" in aid or "script" in aid:
            arc_card_kind = "code"
        elif "sing" in aid or "song" in aid:
            arc_card_kind = "music"
    arc_beats: dict[str, dict[str, str]] = {}
    for sk, (beat_text, mood, meme_cat) in (arc.get("beats") or {}).items():
        if sk in slots:
            slots[sk] = beat_text
            arc_beats[sk] = {"text": beat_text, "mood": mood, "meme_cat": meme_cat, "card_kind": arc_card_kind}
    bili_extra = _pick_bili_flavor(root)
    if bili_extra:
        target_slot = "afternoon" if rng.random() < 0.6 else "evening"
        if target_slot not in arc_beats:
            slots[target_slot] = f"{slots[target_slot]}，{bili_extra}"
    return {
        "date": day_str,
        "is_weekend": is_weekend,
        "slots": slots,
        "arc": {
            "id": str(arc.get("id") or ""),
            "topic": str(arc.get("topic") or ""),
            "beats": arc_beats,
        },
        "yesterday_note": yesterday_note.strip()[:90],
    }


def get_daily_life_state(root: Path, *, now_dt: datetime.datetime | None = None) -> dict[str, Any]:
    """读取或按自然日自动生成当天的轻量生活轨迹，并把前一天亮点滚存为昨日印象。"""
    dt = now_dt or datetime.datetime.now()
    day_str = dt.strftime("%Y-%m-%d")
    p = root / "data" / "daily_life.json"
    with _LOCK:
        cur: dict[str, Any] = {}
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cur = raw
            except Exception:
                cur = {}
        if cur.get("date") == day_str and isinstance(cur.get("slots"), dict) and isinstance(cur.get("arc"), dict):
            return cur
        y_note = ""
        if cur.get("date") and isinstance(cur.get("slots"), dict):
            old_slots = cur["slots"]
            y_note = str(old_slots.get("evening") or old_slots.get("afternoon") or "").strip()
        plan = _generate_day_plan(root, dt, yesterday_note=y_note)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(p)
        return plan


def get_current_life_beat(root: Path, *, now_dt: datetime.datetime | None = None) -> dict[str, Any]:
    """返回此刻正在发生的微剧场/日常切片，供主动分享冲动引擎直接驱动冒泡。"""
    dt = now_dt or datetime.datetime.now()
    plan = get_daily_life_state(root, now_dt=dt)
    slot = current_life_slot(dt)
    slots: dict[str, str] = plan.get("slots") or {}
    arc = plan.get("arc") if isinstance(plan.get("arc"), dict) else {}
    arc_beats = arc.get("beats") if isinstance(arc.get("beats"), dict) else {}
    beat = arc_beats.get(slot) if isinstance(arc_beats.get(slot), dict) else None
    idx = _SLOT_ORDER.index(slot)
    prev_text = ""
    if idx > 0:
        prev_text = str(slots.get(_SLOT_ORDER[idx - 1]) or "").strip()
    return {
        "date": str(plan.get("date") or dt.strftime("%Y-%m-%d")),
        "slot": slot,
        "label": _SLOT_LABELS.get(slot, slot),
        "text": str((beat or {}).get("text") or slots.get(slot) or "").strip(),
        "prev_text": prev_text,
        "is_arc": bool(beat),
        "arc_id": str(arc.get("id") or ""),
        "arc_topic": str(arc.get("topic") or ""),
        "mood": str((beat or {}).get("mood") or "happy"),
        "meme_cat": str((beat or {}).get("meme_cat") or ""),
        "card_kind": str((beat or {}).get("card_kind") or ""),
    }


async def maybe_generate_llm_daily_life(
    root: Path,
    llm: Any,
    *,
    weather_hint: str = "",
    bili_hots: list[str] | None = None,
    now_dt: datetime.datetime | None = None,
) -> bool:
    """每天首次后台轻量用 LLM 动态生成当日微剧本并落盘 data/daily_life.json，失败零感回退本地剧场。"""
    if llm is None:
        return False
    dt = now_dt or datetime.datetime.now()
    day_str = dt.strftime("%Y-%m-%d")
    cur = get_daily_life_state(root, now_dt=dt)
    if cur.get("date") == day_str and cur.get("llm_generated"):
        return False
    from .models import ChatMessage

    wk = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")[dt.weekday()]
    hots = " / ".join(str(x) for x in (bili_hots or [])[:4] if x)
    prompt = (
        f"日期：{day_str}（{wk}）\n"
        f"天气：{weather_hint or '未知'}\n"
        f"昨日印象：{cur.get('yesterday_note') or '无'}\n"
        f"近期冲浪热词：{hots or '无'}\n"
        "请为俏皮随和的二次元宅女「氢基米」生成今天的真实轻量生活剧本，严格输出 JSON：\n"
        '{"topic":"今日主线主题(4~8字)","card_kind":"val/code/music/空串四选一",'
        '"slots":{"morning":"...","noon":"...","afternoon":"...","evening":"...","night":"..."},'
        '"arc_slots":["afternoon","evening"],"mood":"happy/smug/angry/lazy/shy"}'
    )
    try:
        res = await llm.generate(
            system_prompt="[UTILITY_TASK]\n只输出一个合法 JSON 对象，不要 markdown 代码块，不要解释。",
            history=[],
            user_message=ChatMessage(role="user", content=prompt, session_id="__daily_life__"),
        )
        raw = str(getattr(res, "text", "") or "").strip()
        s_idx, e_idx = raw.find("{"), raw.rfind("}")
        if s_idx < 0 or e_idx <= s_idx:
            return False
        obj = json.loads(raw[s_idx : e_idx + 1])
        new_slots = obj.get("slots")
        if not isinstance(new_slots, dict) or not any(new_slots.get(k) for k in _SLOT_ORDER):
            return False
        merged_slots = dict(cur.get("slots") or {})
        for k in _SLOT_ORDER:
            val = str(new_slots.get(k) or "").strip()
            if val:
                merged_slots[k] = val[:90]
        ck = str(obj.get("card_kind") or "").strip().lower()
        if ck not in {"val", "code", "music"}:
            ck = ""
        mood = str(obj.get("mood") or "happy").strip().lower()
        if mood not in {"happy", "smug", "angry", "lazy", "shy"}:
            mood = "happy"
        arc_keys = [k for k in (obj.get("arc_slots") or ["afternoon", "evening"]) if k in _SLOT_ORDER][:3]
        arc_beats = {
            k: {"text": merged_slots[k], "mood": mood, "meme_cat": mood, "card_kind": ck}
            for k in arc_keys
            if merged_slots.get(k)
        }
        updated = {
            **cur,
            "date": day_str,
            "slots": merged_slots,
            "arc": {
                "id": f"llm_{day_str}",
                "topic": str(obj.get("topic") or "今日碎片").strip()[:16],
                "beats": arc_beats,
            },
            "llm_generated": True,
        }
        p = root / "data" / "daily_life.json"
        with _LOCK:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(updated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(p)
        return True
    except Exception:
        return False


def format_daily_life_prompt_hint(root: Path, *, now_dt: datetime.datetime | None = None) -> str:
    """将今日生活线浓缩为极简 2~3 行提示注入 system prompt，保证全天口径一致且低 token。"""
    dt = now_dt or datetime.datetime.now()
    plan = get_daily_life_state(root, now_dt=dt)
    slots: dict[str, str] = plan.get("slots") or {}
    slot = current_life_slot(dt)
    now_act = str(slots.get(slot) or "").strip()
    if not now_act:
        return ""
    lines: list[str] = []
    idx = _SLOT_ORDER.index(slot)
    if idx > 0:
        prev_k = _SLOT_ORDER[idx - 1]
        prev_act = str(slots.get(prev_k) or "").strip()
        if prev_act:
            lines.append(f"- 今天{_SLOT_LABELS[prev_k]}：{prev_act}")
    lines.append(f"- 此刻状态（{_SLOT_LABELS[slot]}）：{now_act}")
    y_note = str(plan.get("yesterday_note") or "").strip()
    if y_note:
        lines.append(f"- 昨天印象：{y_note}")
    return (
        "## 你今天的真实日常状态（全天保持前后一致；对方问「在干嘛/吃啥了」或主动搭话时可自然顺着聊，没问到不用生硬汇报）\n"
        + "\n".join(lines)
    )
