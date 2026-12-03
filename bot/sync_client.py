from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import os
import sys
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import urlparse

_PROTECTED_ROOTS = {"data", "logs", "vm_iso", ".git", ".venv"}
_LIVE_BAT_NAMES = {"虚拟机启动微信机器人.bat"}


def _is_broken_live_bat(path: Path) -> bool:
    """识别旧版含 cmd 括号语法错误 `(exit=42)` 的看门狗脚本，允许自动一次性自愈修复。"""
    if path.name not in _LIVE_BAT_NAMES or not path.is_file():
        return False
    try:
        return "(exit=42)" in path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return False


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def derive_gateway_origin(api_base: str) -> str:
    env_origin = (os.environ.get("HOST_GATEWAY_ORIGIN") or "").strip().rstrip("/")
    if env_origin:
        return env_origin
    parsed = urlparse((api_base or "").strip())
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in {"http", "https"} or not host or host in {"127.0.0.1", "localhost", "::1"}:
        return ""
    if parsed.port == 8142:
        return f"{parsed.scheme}://{parsed.netloc}"
    try:
        addr = ipaddress.ip_address(host)
        if not addr.is_loopback and (addr.is_private or addr in _CGNAT_NET):
            return f"{parsed.scheme}://{parsed.netloc}"
        return ""
    except ValueError:
        return ""


def _read_dotenv_api_base(root: Path) -> str:
    env_file = root / ".env"
    if not env_file.is_file():
        return ""
    for line in env_file.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        if k.strip() == "OPENAI_API_BASE":
            return v.strip().strip('"').strip("'")
    return ""


def _is_safe_relpath(rel: str) -> bool:
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts or not p.parts:
        return False
    if p.parts[0] in _PROTECTED_ROOTS:
        return False
    if p.name == ".env" or (p.name.startswith(".env.") and not p.name.endswith(".example")):
        return False
    return True


def apply_sync_bundle(root: Path, zip_bytes: bytes, *, include_live_bat: bool = False) -> list[str]:
    updated: list[str] = []
    base = root.resolve()
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = info.filename.replace("\\", "/").lstrip("/")
            if not _is_safe_relpath(rel):
                continue
            target = (base / rel).resolve()
            if not str(target).startswith(str(base)):
                continue
            # 防止运行中的看门狗 .bat 被覆写导致 Windows cmd.exe 字节偏移错位中断循环（旧版含语法错误允许自愈）
            if not include_live_bat and target.name in _LIVE_BAT_NAMES and target.exists() and not _is_broken_live_bat(target):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(zf.read(info))
            updated.append(rel)
    return updated


def sync_from_gateway(
    root: Path,
    gateway_origin: str = "",
    *,
    timeout: float = 10.0,
    include_live_bat: bool = False,
) -> tuple[bool, list[str], str]:
    """从宿主机网关增量拉取变更文件（绝不覆盖 .env / data / logs）。"""
    origin = (gateway_origin or derive_gateway_origin(_read_dotenv_api_base(root))).rstrip("/")
    if not origin:
        return False, [], "未配置宿主机跨网网关（宿主机本地无需拉取更新）"

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"{origin}/sync/manifest", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        remote_files: dict[str, str] = data.get("files") or {}
    except Exception as exc:
        return False, [], f"连接宿主机网关失败 ({origin}): {exc}"

    changed: list[str] = []
    for rel, remote_hash in remote_files.items():
        if not _is_safe_relpath(rel):
            continue
        local_path = root / rel
        if not local_path.is_file():
            changed.append(rel)
            continue
        if not include_live_bat and local_path.name in _LIVE_BAT_NAMES and not _is_broken_live_bat(local_path):
            continue
        local_hash = hashlib.sha256(local_path.read_bytes()).hexdigest()[:16]
        if local_hash != remote_hash:
            changed.append(rel)

    if not changed:
        return True, [], "已是最新版本（0 个文件需要更新）"

    req = urllib.request.Request(
        f"{origin}/sync/bundle",
        data=json.dumps({"paths": changed}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener.open(req, timeout=max(timeout, 25.0)) as resp:
            zbytes = resp.read()
        updated = apply_sync_bundle(root, zbytes, include_live_bat=include_live_bat)
        return True, updated, f"已从宿主机增量更新 {len(updated)} 个文件"
    except Exception as exc:
        return False, [], f"拉取更新包失败: {exc}"


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    args = [a for a in sys.argv[1:] if a]
    include_bat = "--include-bat" in args
    origin = next((a for a in args if not a.startswith("--")), "")
    ok, updated, msg = sync_from_gateway(root, origin, include_live_bat=include_bat)
    prefix = "[sync]" if ok else "[sync 跳过]"
    print(f"{prefix} {msg}", flush=True)
    for rel in updated[:15]:
        print(f"  + {rel}", flush=True)
    if len(updated) > 15:
        print(f"  ... 等共 {len(updated)} 个文件", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
