from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path

from ..config import BotConfig
from ..models import ChatMessage, LLMResult
from .agy_stream import AgyStreamWorker, _IMG_PATH_RE, strip_leaked_image_paths
from .base import BaseLLM

logger = logging.getLogger(__name__)
_WEB_SEARCH_HINTS = (
    "天气", "赛程", "比分", "今天比赛", "明天比赛", "热搜", "新闻", "最新消息",
    "查一下", "搜一下", "帮我查", "多少钱", "股价", "汇率", "什么时候出",
    "几点开始", "大师赛", "冠军赛", "vct", "edg", "xlg", "zmjjkk", "康康",
    "转会", "官宣", "更新公告", "版本更新",
    "排轴", "配队", "手法", "攻略", "词条", "圣遗物", "技能机制", "伤害最大",
    "终末地", "鸣潮", "星铁", "原神",
)
_DETAILED_GUIDE_HINTS = (
    "排轴", "配队", "手法", "攻略", "教程", "词条", "圣遗物", "技能机制",
    "伤害最大", "怎么配", "代码", "报错", "循环轴", "输出轴", "技能循环",
)
_ROTATION_GUIDE_RE = re.compile(
    r"(?:排.{0,6}轴|调.{0,4}轴|优化.{0,4}轴|打轴|循环轴|输出轴|配.{0,3}队|技能循环|输出手法|怎么打快|凹.{0,4}(?:分|秒|轴))",
    re.IGNORECASE,
)
_SPEAKER_TAG_RE = re.compile(r"^\s*(?:\[隔了[^\]]+\]\s*)*\[群友\s+([^\]]+)\]\s*[:：]\s*(.*)$", re.DOTALL)


_IMAGE_GEN_HINTS = (
    "发张自拍", "发个自拍", "来张自拍", "拍张自拍", "拍张照", "自拍看看", "看看自拍",
    "画一张", "画张", "画个图", "画幅", "帮我画", "给我画", "生成一张", "生成个图", "生成图", "生图",
    "cos一张", "cos张", "cos个", "整一张", "整张图", "做一张图", "做张图",
)
_IMAGE_GEN_COLLOQUIAL_RE = re.compile(
    r"(?:来一张|来张|整一张|整张|出一张|出张)(?!嘴|口|发票|门票|车票|电影票|优惠券|代金券|卡片|房卡|饭卡|银行卡|公交卡|纸巾|餐巾纸|桌|床|椅子|凳子|账单)[\u4e00-\u9fffa-z0-9]{1,14}"
)


def needs_web_search(text: str) -> bool:
    low = (text or "").lower()
    return "[allow_web_search]" in low or any(h in low for h in _WEB_SEARCH_HINTS) or bool(_ROTATION_GUIDE_RE.search(low))


def needs_detailed_reply(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in _DETAILED_GUIDE_HINTS) or bool(_ROTATION_GUIDE_RE.search(low))


def _inherit_guide_from_history(clean_user_text: str, history: list[ChatMessage], has_images: bool) -> str:
    """若同位发言人紧接着上一条「排轴/配队/攻略」请求补发配图，则自动续接该攻略任务而非当成普通晒图。"""
    if not has_images or not history:
        return ""
    m_cur = _SPEAKER_TAG_RE.match(clean_user_text or "")
    cur_spk = (m_cur.group(1).strip() if m_cur else "")
    cur_body = (m_cur.group(2).strip() if m_cur else (clean_user_text or "").strip())
    stripped_body = cur_body.replace("[发送了一张图片]", "").replace("[图片]", "").strip()
    if len(stripped_body) > 26:
        return ""
    checked = 0
    for h in reversed(history[-6:]):
        if h.role != "user":
            continue
        checked += 1
        if checked > 2:
            break
        m_h = _SPEAKER_TAG_RE.match(h.content or "")
        h_spk = (m_h.group(1).strip() if m_h else "")
        h_body = (m_h.group(2).strip() if m_h else (h.content or "").strip())
        if cur_spk and h_spk and cur_spk != h_spk:
            continue
        if needs_detailed_reply(h_body):
            return h_body[:80]
    return ""


def needs_image_gen(text: str) -> bool:
    low = (text or "").lower()
    return (
        "[allow_image_gen]" in low
        or any(h in low for h in _IMAGE_GEN_HINTS)
        or bool(_IMAGE_GEN_COLLOQUIAL_RE.search(low))
    )


_PACING_RE = re.compile(r"\[\s*PACING\s*[:：]\s*([a-z_]+)\s*\]", re.IGNORECASE)


def _extract_pacing_mode(text: str, *, want_guide: bool = False) -> str:
    if want_guide:
        return "guide"
    m = _PACING_RE.search(text or "")
    if m:
        mode = m.group(1).strip().lower()
        if mode in {"minimal", "empathy", "deep_talk", "guide", "casual"}:
            return mode
    return "casual"


def _pacing_tail_instruction(mode: str, *, has_no_reply_rule: bool, is_followup: bool = False) -> str:
    prefix = "若判断群友并非在跟你说话、无需你插嘴，请只回复 `[NO_REPLY]`；否则" if has_no_reply_rule else (
        "本条直接发给你，请" if is_followup else "请"
    )
    suffix = "（不要输出 [NO_REPLY]）：" if (is_followup and not has_no_reply_rule) else "："
    if mode == "guide":
        return "请保留人设语气但认真作答，给出清晰精炼的分步排轴/配队要点（起手→连携循环→爆发收尾，约 120~320 字，不要贴网址，不敷衍催睡，不编造没看到的画面）："
    if mode == "minimal":
        return f"{prefix}随手接半句极短微信口语（2~14 字，可带合适表情包标签）直接回复正文{suffix}"
    if mode == "empathy":
        return f"{prefix}收起毒舌抬杠与嘲讽，用温柔真诚、有陪伴感的口语（约 30~100 字）耐心接住对方情绪并回应正文{suffix}"
    if mode == "deep_talk":
        return f"{prefix}自然展开你自己的主观想法、细节或回忆（约 35~130 字，保持口语感不写论文）直接回复正文{suffix}"
    return f"{prefix}用 1~2 句轻快微信口语（约 10~38 字，最多 2 行）直接回复正文{suffix}"


def _split_persona_and_dynamic(system_prompt: str) -> tuple[str, str]:
    idx = (system_prompt or "").find("\n## ")
    if idx < 0:
        return (system_prompt or "").strip(), ""
    return system_prompt[:idx].strip(), system_prompt[idx:].strip()


class AgyCLILLM(BaseLLM):
    """通过官方 Antigravity CLI (`agy`) 常驻 stream-json 守护进程调用反重力 Ultra 额度。"""

    provider_name = "agy_cli"

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.models = list(config.agy_models)
        self.timeout_sec = config.agy_timeout_sec
        self.cooldown_sec = config.agy_cooldown_sec
        self._cooldown_until: dict[str, float] = {}
        self.last_used_model: str = self.models[0] if self.models else ""
        self.sandbox_dir = config.resolve_path("data/agy_sandbox")
        self.sandbox_dir.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.sandbox_dir / "agy_settings.json"
        if not self.settings_file.exists():
            self.settings_file.write_text('{"modelProvider": ""}\n', encoding="utf-8")
        self.agy_bin = self._resolve_bin(config.agy_bin)
        self._pool_lock = threading.Lock()
        self._session_locks: dict[str, threading.Lock] = {}
        self._workers: OrderedDict[str, AgyStreamWorker] = OrderedDict()
        self.max_workers = 3
        self.gen_dir = self.sandbox_dir / "generated_images"
        self.gen_dir.mkdir(parents=True, exist_ok=True)

    def _ensure_ref_portrait(self) -> str:
        dst = self.sandbox_dir / "ref_portrait.png"
        if dst.is_file():
            return "ref_portrait.png"
        src = self.config.resolve_path("config/氢基米_参考图.png")
        if src.is_file():
            shutil.copy2(src, dst)
            return "ref_portrait.png"
        return ""

    def _image_gen_prompt_line(self) -> str:
        ref_p = self._ensure_ref_portrait()
        ref_note = (
            f"（画你自己/自拍时务必在子代理提示词里要求参考工作区中的 {ref_p}，保持蓝紫粉渐变长发、异色瞳粉紫+金黄、猫耳与四角星发饰）"
            if ref_p
            else ""
        )
        return (
            f"【按需生图 - 必须执行】对方明确要你画图或发自拍，哪怕嘴上傲娇吐槽也必须立刻调用 "
            f"invoke_subagent（TypeName=\"image-generator\"）生成 1 张高质量二次元图{ref_note}，"
            "绝不能嘴硬敷衍不画！（若涉及打人/揍人等搞笑要求，画成可爱 Q 版动漫敲脑袋/挥猫爪的幽默风格即可。）"
            "发起子代理后若需等待，只需输出单独一行 [WAIT] 结束等待轮；收到子代理图片路径后，再输出 1 句简短自然的中文台词，并在末尾附 [GEN_IMG:保存的绝对路径]。"
        )

    def _collect_generated_images(
        self,
        worker: AgyStreamWorker,
        t_ask: float,
        *,
        brain_roots: list[Path] | None = None,
    ) -> list[str]:
        """汇总本轮由 image-generator 生成的图片（流式路径提取 + gen_dir + agy-cli brain/<conv_id> 目录）。"""
        exts = {".png", ".jpg", ".jpeg", ".webp"}
        seen: list[str] = []

        def _add(p: Path) -> None:
            if not p.is_file() or p.suffix.lower() not in exts:
                return
            if p.name.lower() == "ref_portrait.png":
                return
            if "incoming_images" in p.parts:
                return
            s = str(p)
            if s not in seen:
                seen.append(s)

        for raw in worker.last_generated_images:
            _add(Path(raw))

        scan_dirs: list[Path] = [self.gen_dir]
        cids: list[str] = []
        if worker.conversation_id:
            cids.append(worker.conversation_id)
        for scid in worker.last_subagent_conv_ids:
            if scid and scid not in cids:
                cids.append(scid)
        roots = brain_roots if brain_roots is not None else [
            Path.home() / ".gemini" / "antigravity-cli" / "brain",
            Path.home() / ".gemini" / "antigravity" / "brain",
        ]
        for root in roots:
            for cid in cids:
                d = root / cid
                if d.is_dir():
                    scan_dirs.append(d)

        for d in scan_dirs:
            try:
                candidates = sorted(
                    (p for p in d.iterdir() if p.is_file() and p.suffix.lower() in exts),
                    key=lambda x: x.stat().st_mtime,
                    reverse=True,
                )
                for p in candidates:
                    if p.stat().st_mtime >= t_ask - 2.0:
                        _add(p)
            except Exception:
                pass
        return seen[:2]

    def _lock_for_session(self, session_key: str) -> threading.Lock:
        with self._pool_lock:
            lock = self._session_locks.get(session_key)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_key] = lock
            return lock

    @staticmethod
    def _resolve_bin(configured: str) -> str:
        if configured and Path(configured).exists():
            return configured
        found = shutil.which("agy") or shutil.which("agy.exe")
        if found:
            return found
        fallback = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
        if fallback.exists():
            return str(fallback)
        return configured or "agy"

    def _stage_images(self, image_paths: list[Path]) -> list[str]:
        """将待识别图片归集到 sandbox 目录内，返回相对路径供 agy 无弹窗调用 view_file 查看。"""
        staged: list[str] = []
        img_dir = self.sandbox_dir / "incoming_images"
        img_dir.mkdir(parents=True, exist_ok=True)
        sandbox_resolved = self.sandbox_dir.resolve()
        for idx, raw_p in enumerate((image_paths or [])[:3]):
            p = Path(raw_p)
            if not p.exists() or not p.is_file():
                continue
            try:
                rel = p.resolve().relative_to(sandbox_resolved)
                staged.append(rel.as_posix())
                continue
            except ValueError:
                pass
            ext = p.suffix.lower() if p.suffix else ".png"
            dst = img_dir / f"stage_{int(time.time() * 1000)}_{idx}{ext}"
            shutil.copy2(p, dst)
            staged.append(dst.relative_to(self.sandbox_dir).as_posix())
        return staged

    def _build_prompt(
        self,
        system_prompt: str,
        history: list[ChatMessage],
        user_message: ChatMessage,
    ) -> str:
        staged_imgs = self._stage_images(user_message.image_paths)
        staged_auds = self._stage_images(user_message.audio_paths)
        has_media = bool(staged_imgs or staged_auds)
        want_img_gen = "[ALLOW_IMAGE_GEN]" in (user_message.content or "")
        clean_user_text = (
            (user_message.content or "")
            .replace("[ALLOW_IMAGE_GEN]", "")
            .replace("[ALLOW_WEB_SEARCH]", "")
            .strip()
        )
        inherited_guide = _inherit_guide_from_history(clean_user_text, history, bool(staged_imgs))
        want_guide = needs_detailed_reply(clean_user_text) or bool(inherited_guide)
        want_web = needs_web_search(user_message.content or "") or want_guide
        allowed: list[str] = []
        if has_media:
            allowed.append("view_file（仅用于查看/收听下方指定图片或音频）")
        if want_web:
            allowed.append("search_web（仅用于查询实时信息或游戏攻略机制）")
        if want_img_gen:
            allowed.append("invoke_subagent（仅限 TypeName='image-generator' 生成 1 张图片）")
        tool_rule = (
            f"除按需调用 {' 和 '.join(allowed)} 外，不要调用任何其他工具"
            if allowed
            else "不要调用任何文件、终端或浏览器工具"
        )
        lines = [
            f"请严格按照以下角色设定进行纯聊天回复。{tool_rule}，只输出要发给对方的自然对话正文。",
            "",
            "【角色与背景】",
            system_prompt,
        ]
        if history:
            lines.append("")
            lines.append("【历史背景（仅供参考，均已处理完毕，严禁回头重复回复里面的旧问题）】")
            for msg in history[-10:]:
                label = "用户" if msg.role == "user" else "你"
                lines.append(f"{label}：{msg.content}")
        lines.append("")
        lines.append("【用户最新消息（只回复这一条，绝不要回头回复历史里别人之前问过的旧消息）】")
        lines.append(clean_user_text)
        if want_web:
            if want_guide:
                if inherited_guide:
                    lines.append(f"【续发配图】对方刚才请求「{inherited_guide}」，下方新图就是紧接着补发的阵容/面板截图，务必结合刚看到的配队角色与刚才的需求直接排轴！")
                lines.append("【按需联网 - 排轴/攻略硬性要求】对方正在认真让你帮着排轴/配队/分析手法！必须：1) 先仔细看图认出游戏与角色（若因缩略图看不清个别角色名，可先联网核对或说明让对方补发原图/文字报一下队名，绝不要瞎认错名）；2) 必须调用 search_web 核对对应角色的技能/连携/终结技机制与主流排轴手法；3) 给出清晰分步的起手→循环→爆发要点，绝不要用“肝帝/赶紧去睡”敷衍打发，也不要贴长网址。")
            else:
                lines.append("【按需联网】对方问了实时信息/赛程/天气，允许调用 search_web 查一次最新结果后用简短微信口语自然转述，不要贴长网址或列表。")
        if want_img_gen:
            lines.append(self._image_gen_prompt_line())
        if staged_imgs:
            lines.append("【用户刚刚发了新图片】务必重新调用 view_file 查看下方最新图片文件（严禁复用之前轮次看过的旧图，也严禁提及工具名或路径）：")
            for rel in staged_imgs:
                lines.append(f"- {rel}")
            if any("anim_" in r for r in staged_imgs):
                lines.append("（说明：带 1-4 序号的 2x2 宫格图是对方发来的 GIF 动图/动态表情包按时间抽出的 4 帧，请按 1→2→3→4 看懂动作变化再接梗！）")
            if any("vid_" in r for r in staged_imgs):
                lines.append("（说明：带 1-6 序号的 3x2 宫格图是对方发来的短视频按时间抽出的 6 帧故事板，请按 1→6 看懂视频内容再吐槽！）")
        elif any(t in user_message.content for t in ("[发送了一张图片]", "[发送了一个表情包]", "[图片]", "[图片/卡片消息]")):
            lines.append("（注意：对方发来或引用的图片/表情包暂未加载成功，请直接按人设轻吐槽没加载出来或让对方重发一下，绝不要瞎编画面内容或拿之前聊过的旧图片来充数！）")
        if staged_auds:
            lines.append("【用户刚刚发了新语音】务必调用 view_file 收听下方最新语音文件，听清内容和语气后再按人设自然回复（严禁提及工具名或路径）：")
            for rel in staged_auds:
                lines.append(f"- {rel}")
        lines.append("")
        has_no_reply_rule = "[NO_REPLY]" in (system_prompt or "")
        pacing_mode = _extract_pacing_mode(system_prompt, want_guide=want_guide)
        lines.append(_pacing_tail_instruction(pacing_mode, has_no_reply_rule=has_no_reply_rule, is_followup=False))
        return "\n".join(lines)

    def _ordered_candidates(self) -> list[str]:
        now = time.time()
        ready = [m for m in self.models if self._cooldown_until.get(m, 0) <= now]
        cooling = [m for m in self.models if self._cooldown_until.get(m, 0) > now]
        return ready + cooling

    def set_primary_model(self, model_name: str) -> str:
        name = model_name.strip()
        if name in {"low", "medium", "high", "xhigh"} and self.models:
            base = self.models[0].rsplit("-", 1)[0]
            name = f"{base}-{name}"
        self.models = [name] + [m for m in self.models if m != name]
        self._cooldown_until.pop(name, None)
        return name

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        # 避免继承宿主嵌套会话变量与外部 GEMINI_API_KEY，确保走官方 Antigravity 账号额度
        for key in list(env):
            if key.startswith("ANTIGRAVITY_") or key in {"GEMINI_API_KEY", "GOOGLE_API_KEY"}:
                env.pop(key, None)
        if self.config.http_proxy:
            env["HTTP_PROXY"] = self.config.http_proxy
        if self.config.https_proxy:
            env["HTTPS_PROXY"] = self.config.https_proxy
        return env

    @staticmethod
    def _parse_json_output(raw: str) -> dict:
        for line in reversed((raw or "").splitlines()):
            text = line.strip()
            if not text.startswith("{"):
                continue
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and ("response" in data or "status" in data):
                return data
        return {}

    async def _run_once_meta(
        self,
        model: str,
        prompt: str,
        *,
        timeout_sec: int | None = None,
        auto_approve: bool = False,
    ) -> tuple[bool, str, str, str]:
        t_lim = int(timeout_sec or self.timeout_sec)
        args = [
            self.agy_bin,
            "-p",
            prompt,
            "--model",
            model,
            "--settings",
            str(self.settings_file),
            "--output-format",
            "json",
            "--disable-slash-commands",
            "--print-timeout",
            f"{t_lim}s",
        ]
        if auto_approve:
            args.append("--dangerously-skip-permissions")
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=str(self.sandbox_dir),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._build_env(),
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=t_lim + 15,
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return False, "", f"timeout({t_lim}s)", ""

        stdout = stdout_b.decode("utf-8", errors="replace")
        stderr = stderr_b.decode("utf-8", errors="replace")
        payload = self._parse_json_output(stdout)
        reply = str(payload.get("response", "") or "").strip()
        conv_id = str(payload.get("conversation_id", "") or "").strip()
        status = str(payload.get("status", "") or "").upper()
        err = str(payload.get("error", "") or stderr.strip())
        if proc.returncode == 0 and reply and status != "ERROR":
            return True, reply, "", conv_id
        return False, reply, err[:300], conv_id

    async def _run_once(self, model: str, prompt: str) -> tuple[bool, str, str]:
        ok, reply, err, _cid = await self._run_once_meta(model, prompt)
        return ok, reply, err

    def _build_followup_prompt(
        self,
        dynamic_ctx: str,
        history: list[ChatMessage],
        user_message: ChatMessage,
    ) -> str:
        staged_imgs = self._stage_images(user_message.image_paths)
        staged_auds = self._stage_images(user_message.audio_paths)
        has_media = bool(staged_imgs or staged_auds)
        want_img_gen = "[ALLOW_IMAGE_GEN]" in (user_message.content or "")
        clean_user_text = (
            (user_message.content or "")
            .replace("[ALLOW_IMAGE_GEN]", "")
            .replace("[ALLOW_WEB_SEARCH]", "")
            .strip()
        )
        inherited_guide = _inherit_guide_from_history(clean_user_text, history, bool(staged_imgs))
        want_guide = needs_detailed_reply(clean_user_text) or bool(inherited_guide)
        want_web = needs_web_search(user_message.content or "") or want_guide
        allowed: list[str] = []
        if has_media:
            allowed.append("view_file（查看/收听下方指定文件）")
        if want_web:
            allowed.append("search_web（查询实时信息或游戏攻略机制）")
        if want_img_gen:
            allowed.append("invoke_subagent（仅限 TypeName='image-generator' 生成 1 张图片）")
        tool_rule = (
            f"除按需调用 {' 和 '.join(allowed)} 外，不要调用任何其他工具"
            if allowed
            else "不要调用任何工具"
        )
        lines = [
            f"（继续严格按已加载的角色人设与微信短句规范回复，{tool_rule}，仅针对下方本次对话上下文与最新消息输出自然回复正文。）",
        ]
        if dynamic_ctx:
            lines.extend(["", dynamic_ctx])
        if history:
            lines.extend(["", "【历史背景（仅供参考，均已处理完毕，严禁回头重复回复里面的旧问题）】"])
            for msg in history[-8:]:
                label = "用户" if msg.role == "user" else "你"
                lines.append(f"{label}：{msg.content}")
        lines.extend(["", "【用户最新消息（只针对这一条回复，绝不回头搭理历史里别人之前的旧话）】", clean_user_text])
        if want_web:
            if want_guide:
                if inherited_guide:
                    lines.append(f"【续发配图】对方刚才请求「{inherited_guide}」，下方新图就是紧接着补发的阵容/面板截图，务必结合刚看到的配队角色与刚才的需求直接排轴！")
                lines.append("【按需联网 - 排轴/攻略硬性要求】对方正在认真让你帮着排轴/配队/分析手法！必须：1) 先仔细看图认出游戏与角色（若因缩略图看不清个别角色名，可先联网核对或说明让对方补发原图/文字报一下队名，绝不要瞎认错名）；2) 必须调用 search_web 核对对应角色的技能/连携/终结技机制与主流排轴手法；3) 给出清晰分步的起手→循环→爆发要点，绝不要用“肝帝/赶紧去睡”敷衍打发，也不要贴长网址。")
            else:
                lines.append("【按需联网】对方问了实时信息/赛程/天气，允许调用 search_web 查一次最新结果后用简短微信口语自然转述，不要贴长网址或列表。")
        if want_img_gen:
            lines.append(self._image_gen_prompt_line())
        if staged_imgs:
            lines.append("【用户刚刚发了新图片】务必重新调用 view_file 查看下方最新图片文件（严禁复用之前轮次看过的旧图，也严禁提及工具名或路径）：")
            for rel in staged_imgs:
                lines.append(f"- {rel}")
            if any("anim_" in r for r in staged_imgs):
                lines.append("（说明：带 1-4 序号的 2x2 宫格图是对方发来的 GIF 动图/动态表情包按时间抽出的 4 帧，请按 1→2→3→4 看懂动作变化再接梗！）")
            if any("vid_" in r for r in staged_imgs):
                lines.append("（说明：带 1-6 序号的 3x2 宫格图是对方发来的短视频按时间抽出的 6 帧故事板，请按 1→6 看懂视频内容再吐槽！）")
        elif any(t in user_message.content for t in ("[发送了一张图片]", "[发送了一个表情包]", "[图片]", "[图片/卡片消息]")):
            lines.append("（注意：对方发来或引用的图片/表情包暂未加载成功，请直接按人设轻吐槽没加载出来或让对方重发一下，绝不要瞎编画面内容或拿之前聊过的旧图片来充数！）")
        if staged_auds:
            lines.append("【用户刚刚发了新语音】务必调用 view_file 收听下方最新语音文件，听清内容和语气后再按人设自然回复（严禁提及工具名或路径）：")
            for rel in staged_auds:
                lines.append(f"- {rel}")
        has_no_reply_rule = "[NO_REPLY]" in (dynamic_ctx or "")
        pacing_mode = _extract_pacing_mode(dynamic_ctx, want_guide=want_guide)
        lines.extend(["", _pacing_tail_instruction(pacing_mode, has_no_reply_rule=has_no_reply_rule, is_followup=True)])
        return "\n".join(lines)

    def _ask_stream_sync(
        self,
        model: str,
        system_prompt: str,
        history: list[ChatMessage],
        user_message: ChatMessage,
    ) -> tuple[bool, str, str]:
        base_persona, dynamic_ctx = _split_persona_and_dynamic(system_prompt)
        sig = hashlib.sha1(base_persona.encode("utf-8")).hexdigest()[:12]
        skey = (user_message.session_id or "default").strip() or "default"

        with self._lock_for_session(skey):
            with self._pool_lock:
                worker = self._workers.get(skey)
                if worker is None and skey != "__warmup__" and "__warmup__" in self._workers:
                    cand = self._workers["__warmup__"]
                    if cand.alive and cand.model == model and cand.persona_sig == sig:
                        worker = self._workers.pop("__warmup__")
                        self._workers[skey] = worker
                warm = (
                    worker is not None
                    and worker.alive
                    and worker.model == model
                    and worker.persona_sig == sig
                )
                if warm:
                    self._workers.move_to_end(skey)
                else:
                    if worker is not None:
                        worker.close()
                        self._workers.pop(skey, None)
                    while len(self._workers) >= self.max_workers:
                        evict_k = next(
                            (k for k in self._workers if k != skey and not (self._session_locks.get(k) and self._session_locks[k].locked())),
                            None,
                        )
                        if evict_k is None:
                            break
                        self._workers.pop(evict_k).close()
                    worker = AgyStreamWorker(
                        agy_bin=self.agy_bin,
                        model=model,
                        settings_file=self.settings_file,
                        cwd=self.sandbox_dir,
                        env=self._build_env(),
                        persona_sig=sig,
                    )
                    self._workers[skey] = worker

            prompt = (
                self._build_followup_prompt(dynamic_ctx, history, user_message)
                if warm
                else self._build_prompt(system_prompt, history, user_message)
            )
            want_img_gen = "[ALLOW_IMAGE_GEN]" in (user_message.content or "")
            ask_timeout = max(float(self.timeout_sec), 115.0) if want_img_gen else float(self.timeout_sec)
            t_ask = time.time()
            ok, reply, err = worker.ask(prompt, timeout=ask_timeout)
            gen_imgs: list[str] = (
                self._collect_generated_images(worker, t_ask)
                if (ok and want_img_gen)
                else []
            )
            if not ok:
                with self._pool_lock:
                    if self._workers.get(skey) is worker:
                        self._workers.pop(skey, None)
                worker.close()
            return ok, reply, err, gen_imgs

    async def generate(
        self,
        *,
        system_prompt: str,
        history: list[ChatMessage],
        user_message: ChatMessage,
    ) -> LLMResult:
        is_utility = (system_prompt or "").lstrip().startswith("[UTILITY_TASK]")
        want_img_gen = (not is_utility) and ("[ALLOW_IMAGE_GEN]" in (user_message.content or ""))
        errors: list[str] = []
        for model in self._ordered_candidates():
            gen_imgs: list[str] = []
            if is_utility:
                prompt = f"{system_prompt}\n\n{user_message.content}"
                ok, reply, err = await self._run_once(model, prompt)
            elif want_img_gen:
                # stream-json 常驻模式会挂起异步子代理，生图轮次改走单次 -p + always-proceed 模式确保稳定出图
                prompt = self._build_prompt(system_prompt, history, user_message)
                t_ask = time.time()
                ok, raw_reply, err, conv_id = await self._run_once_meta(
                    model, prompt, timeout_sec=max(self.timeout_sec, 120), auto_approve=True
                )
                reply = raw_reply
                if ok:
                    class _RunRef:
                        conversation_id = conv_id
                        last_subagent_conv_ids: list[str] = []
                        last_generated_images = _IMG_PATH_RE.findall(raw_reply)

                    gen_imgs = self._collect_generated_images(_RunRef(), t_ask)  # type: ignore[arg-type]
                    print(
                        f"[agy-imggen] model={model} conv={conv_id} ok={ok} imgs={len(gen_imgs)}",
                        flush=True,
                    )
                    reply = strip_leaked_image_paths(raw_reply, drop_interim=True)
                    if not reply and gen_imgs:
                        reply = "喏，拍好了看看怎么样"
            else:
                ok, reply, err, gen_imgs = await asyncio.to_thread(
                    self._ask_stream_sync, model, system_prompt, history, user_message
                )
            if ok:
                if not is_utility:
                    self.last_used_model = model
                meta = {"generated_images": gen_imgs} if gen_imgs else {}
                return LLMResult(text=reply, provider=self.provider_name, model=model, raw_meta=meta)
            errors.append(f"{model}: {err}")
            lower = err.lower()
            if any(k in lower for k in ("429", "quota", "resource_exhausted", "503", "unavailable")):
                self._cooldown_until[model] = time.time() + self.cooldown_sec
            logger.warning("[agy_cli] 模型 %s 调用失败，尝试回退下一个: %s", model, err)
        raise RuntimeError("反重力 agy CLI 所有候选模型均失败: " + " | ".join(errors[:3]))

    def warmup(self, persona_text: str | None = None) -> tuple[bool, str, float]:
        """后台预热常驻 agy 进程并缓存基础人设，消除重启后首条消息 14s 冷启动。"""
        if not self.models:
            return False, "no_models", 0.0
        base = (persona_text if persona_text is not None else self.config.load_persona()).strip()
        model = self._ordered_candidates()[0]
        t0 = time.time()
        ok, _reply, err, _imgs = self._ask_stream_sync(
            model,
            base,
            [],
            ChatMessage(
                role="user",
                content="（系统启动预热：请记住以上角色设定，不要调用任何工具，仅回复 OK 二字即可。）",
                session_id="__warmup__",
            ),
        )
        return ok, (model if ok else err), time.time() - t0

    def reset_session(self, session_id: str) -> None:
        """关闭并移除指定会话的常驻 AgyStreamWorker，供 /clear 彻底清空模型端上下文。"""
        sid = (session_id or "").strip()
        if not sid:
            return
        with self._pool_lock:
            worker = self._workers.pop(sid, None)
        if worker is not None:
            worker.close()

    def close_sync(self) -> None:
        with self._pool_lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for w in workers:
            w.close()

    async def close(self) -> None:
        self.close_sync()
