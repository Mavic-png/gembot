from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

from bot.app import BotApp
from bot.channels import create_channel
from bot.config import BotConfig, load_config
from bot.llm import AgyCLILLM


def setup_logging(root_dir: Path, to_console: bool = True) -> None:
    log_dir = root_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.FileHandler(log_dir / "bot.log", encoding="utf-8"),
    ]
    if to_console:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )


def run_self_check(cfg: BotConfig) -> int:
    print("=== gemini-bot 环境自检 ===")
    print(f"项目目录  : {cfg.root_dir}")
    print(f"Python    : {sys.executable} ({sys.version.split()[0]})")
    print(f"默认通道  : {cfg.channel}")
    print(f"默认引擎  : {cfg.llm_provider} (兜底: {cfg.llm_fallback_provider or '无'})")
    print(f"反重力CLI : {AgyCLILLM._resolve_bin(cfg.agy_bin)}")
    print(f"候选模型  : {', '.join(cfg.agy_models)}")
    print(f"代理配置  : {cfg.https_proxy or cfg.http_proxy or '未设置'}")
    print(f"人设文件  : {cfg.resolve_path(cfg.persona_file)} (存在={cfg.resolve_path(cfg.persona_file).exists()})")
    vconf = cfg.load_voice_config()
    print(f"音频管线  : enabled={vconf.get('enabled')} | TTS={vconf.get('tts_url')} | RVC={vconf.get('rvc_url')}")
    return 0


async def run_bot(args: argparse.Namespace) -> int:
    cfg = load_config()
    if args.channel:
        cfg.channel = args.channel
    if args.provider:
        cfg.llm_provider = args.provider
    setup_logging(cfg.root_dir, to_console=(cfg.channel != "cli"))

    channel = create_channel(cfg)
    app = BotApp(cfg, channel=channel)

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, lambda: asyncio.create_task(app.stop()))
            except NotImplementedError:
                pass
    try:
        await app.run()
    except KeyboardInterrupt:
        await app.stop()
    return 42 if getattr(app, "restart_requested", False) else 0


def main() -> int:
    os.environ.setdefault("PYTHONUTF8", "1")
    parser = argparse.ArgumentParser(description="Gemini WeChat Bot")
    parser.add_argument("--channel", choices=["ilink", "wx4", "cli"], help="覆盖 .env 中的通道")
    parser.add_argument("--provider", choices=["agy_cli", "gemini_api", "openai_compat"], help="覆盖模型后端")
    parser.add_argument("--check", action="store_true", help="仅检查环境与配置")
    args = parser.parse_args()
    if args.check:
        return run_self_check(load_config())
    return asyncio.run(run_bot(args))


if __name__ == "__main__":
    raise SystemExit(main())
