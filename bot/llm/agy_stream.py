from __future__ import annotations

import json
import queue
import re
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

_IMG_PATH_RE = re.compile(r"([A-Za-z]:[\\/][^\"'\r\n<>|\[\]]+?\.(?:png|jpg|jpeg|webp))", re.IGNORECASE)
_GEN_IMG_TAG_RE = re.compile(r"\[\s*GEN_IMG\s*:[^\]]+\]", re.IGNORECASE)
_WAIT_TAG_RE = re.compile(r"^\[\s*WAIT\s*\]$", re.IGNORECASE)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_INTERIM_GEN_CUES = (
    "started generating", "generating the image", "as soon as it's ready",
    "send it over", "正在生成", "正在让画师", "请稍等", "请稍候", "正在画",
)


def strip_leaked_image_paths(text: str, *, drop_interim: bool = False) -> str:
    """剥离模型回复中偶发附带的 [GEN_IMG:...] 标记、本地图片绝对路径，及生图等待过渡行。"""
    s = _GEN_IMG_TAG_RE.sub("", text or "")
    s = _IMG_PATH_RE.sub("", s)
    if drop_interim:
        lines = [ln.strip() for ln in s.splitlines() if ln.strip() and not _WAIT_TAG_RE.match(ln.strip())]
        has_cjk = any(_CJK_RE.search(ln) for ln in lines)
        while len(lines) >= 2 and (
            any(c in lines[0].lower() for c in _INTERIM_GEN_CUES)
            or (has_cjk and not _CJK_RE.search(lines[0]))
        ):
            lines.pop(0)
        s = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


class AgyStreamWorker:
    """常驻 agy --input-format stream-json 守护进程：免重复冷启动并吃满 Prompt Cache。"""

    def __init__(
        self,
        *,
        agy_bin: str,
        model: str,
        settings_file: Path,
        cwd: Path,
        env: dict[str, str],
        persona_sig: str,
        max_turns: int = 16,
    ) -> None:
        self.model = model
        self.persona_sig = persona_sig
        self.max_turns = max_turns
        self.turns = 0
        self._out_q: queue.Queue[str | None] = queue.Queue()
        self._stderr_tail: deque[str] = deque(maxlen=15)
        self._closed = False
        self.conversation_id: str = ""
        self.last_subagent_conv_ids: list[str] = []
        self.last_generated_images: list[str] = []

        args = [
            agy_bin,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            model,
            "--settings",
            str(settings_file),
            "--disable-slash-commands",
        ]
        self._proc = subprocess.Popen(
            args,
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()

    def _pump_stdout(self) -> None:
        assert self._proc.stdout is not None
        try:
            for raw in self._proc.stdout:
                self._out_q.put(raw.decode("utf-8", errors="replace").strip())
        finally:
            self._out_q.put(None)

    def _pump_stderr(self) -> None:
        assert self._proc.stderr is not None
        for raw in self._proc.stderr:
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                self._stderr_tail.append(line)

    @property
    def alive(self) -> bool:
        return not self._closed and self._proc.poll() is None and self.turns < self.max_turns

    def ask(self, prompt: str, timeout: float) -> tuple[bool, str, str]:
        if not self.alive or self._proc.stdin is None:
            return False, "", "worker_not_alive"
        self.last_generated_images = []
        self.last_subagent_conv_ids = []
        payload = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        try:
            self._proc.stdin.write(payload.encode("utf-8"))
            self._proc.stdin.flush()
        except Exception as exc:
            self.close()
            return False, "", f"stdin_write_error: {exc}"

        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                self.close()
                return False, "", f"timeout({int(timeout)}s)"
            try:
                line = self._out_q.get(timeout=min(rem, 1.0))
            except queue.Empty:
                if self._proc.poll() is not None:
                    err = " | ".join(self._stderr_tail) or f"exit({self._proc.returncode})"
                    self.close()
                    return False, "", err[:300]
                continue
            if line is None:
                err = " | ".join(self._stderr_tail) or "stream_eof"
                self.close()
                return False, "", err[:300]
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("conversation_id"):
                self.conversation_id = str(ev["conversation_id"]).strip()
            if ev.get("event") == "step_update":
                su = ev.get("step_update") or {}
                if su.get("conversation_id"):
                    self.conversation_id = str(su["conversation_id"]).strip()
                tname = str(su.get("tool_name") or "")
                sinfo = su.get("subagent_info") or {}
                for sub in (sinfo.get("subagents") or []) if isinstance(sinfo, dict) else []:
                    if isinstance(sub, dict) and sub.get("conversation_id"):
                        scid = str(sub["conversation_id"]).strip()
                        if scid and scid not in self.last_subagent_conv_ids:
                            self.last_subagent_conv_ids.append(scid)
                if tname in {"generate_image", "invoke_subagent"} or any(
                    k in str(su) for k in ("generate_image", "image-generator")
                ):
                    for found in _IMG_PATH_RE.findall(line):
                        if found not in self.last_generated_images and Path(found).is_file():
                            self.last_generated_images.append(found)
                continue
            if ev.get("event") != "result":
                continue
            res = ev.get("result") or {}
            if res.get("conversation_id"):
                self.conversation_id = str(res["conversation_id"]).strip()
            raw_reply = str(res.get("response") or "").strip()
            for found in _IMG_PATH_RE.findall(raw_reply):
                if found not in self.last_generated_images and Path(found).is_file():
                    self.last_generated_images.append(found)
            reply = strip_leaked_image_paths(raw_reply)
            if not reply and self.last_generated_images:
                reply = "哼，拿去吧，才不是特意给你画的呢"
            status = str(res.get("status") or "").upper()
            err = str(res.get("error") or "").strip()
            if status == "SUCCESS" and reply:
                self.turns += 1
                return True, reply, ""
            self.close()
            return False, reply, (err or status or "empty_response")[:300]

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._proc.stdin:
                self._proc.stdin.close()
        except Exception:
            pass
        try:
            if self._proc.poll() is None:
                self._proc.terminate()
                self._proc.wait(timeout=1.5)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
