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
    bili_extra = _pick_bili_flavor(root)
    if bili_extra:
        target_slot = "afternoon" if rng.random() < 0.6 else "evening"
        slots[target_slot] = f"{slots[target_slot]}，{bili_extra}"
    return {
        "date": day_str,
        "is_weekend": is_weekend,
        "slots": slots,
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
        if cur.get("date") == day_str and isinstance(cur.get("slots"), dict):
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
