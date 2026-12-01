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


def _harden_windows_runtime() -> None:
    """虚拟机/挂机防假死加固：禁用 CMD 快速编辑模式(点击黑框不再冻住) + 阻止自动息屏休眠。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        # 1. 禁用控制台 QuickEdit Mode (0x0040)，防止鼠标误点黑框冻结整个 Python 进程
        h_in = k32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if h_in and k32.GetConsoleMode(h_in, ctypes.byref(mode)):
            new_mode = (mode.value & ~0x0040) | 0x0080  # ~ENABLE_QUICK_EDIT_MODE | ENABLE_EXTENDED_FLAGS
            k32.SetConsoleMode(h_in, new_mode)
        # 2. 阻止虚拟机自动息屏/睡眠（锁屏后 Windows UIA 会失灵导致微信操作卡死）
        k32.SetThreadExecutionState(0x80000000 | 0x00000001 | 0x00000002)
    except Exception:
        pass


def setup_logging(root_dir: Path, to_console: bool = True) -> None:
    from logging.handlers import RotatingFileHandler

    log_dir = root_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    fh = RotatingFileHandler(log_dir / "bot.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    handlers: list[logging.Handler] = [fh]
    if to_console:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        handlers.append(sh)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )
    # 独立挂载到 bot 命名空间并关闭 propagate，防止 wechatauto 内部重置 root logger 导致 bot.log 彻底停写
    bot_logger = logging.getLogger("bot")
    bot_logger.setLevel(logging.INFO)
    bot_logger.handlers.clear()
    for h in handlers:
        bot_logger.addHandler(h)
    bot_logger.propagate = False

    def _log_unhandled(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        logging.getLogger("bot.crash").critical(
            "未捕获致命异常导致进程退出:", exc_info=(exc_type, exc_value, exc_tb)
        )

    sys.excepthook = _log_unhandled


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
    _harden_windows_runtime()

    channel = create_channel(cfg)
    app = BotApp(cfg, channel=channel)
    app.hard_exit_on_restart = True

    loop = asyncio.get_running_loop()

    def _loop_exc_handler(_loop: asyncio.AbstractEventLoop, context: dict) -> None:
        exc = context.get("exception")
        msg = context.get("message") or "asyncio 后台任务异常"
        if exc is not None:
            logging.getLogger("bot.async").error("%s: %s", msg, exc, exc_info=exc)
        else:
            logging.getLogger("bot.async").error("%s", msg)

    loop.set_exception_handler(_loop_exc_handler)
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
        return 0
    except Exception:
        logging.getLogger("bot.crash").critical("主循环异常退出，立即交由看门狗重启:", exc_info=True)
        logging.shutdown()
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        os._exit(1)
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
    rc = main()
    if rc != 0:
        # 跳过 Py_FinalizeEx 阶段的线程 join，彻底防止 wechatauto / COM STA 线程卡住导致 /update 或看门狗无法重启
        logging.shutdown()
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        os._exit(rc)
    raise SystemExit(0)
