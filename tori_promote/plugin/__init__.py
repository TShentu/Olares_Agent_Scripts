"""Hermes invokes slash commands after platform admission, before any model turn."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
ROOT = HOME / "workspace/Olares_Agent_Scripts/tori_promote"


def owner():
    from ruamel.yaml import YAML

    cfg = YAML(typ="safe").load((HOME / "config.yaml").read_text())
    return cfg["platforms"]["feishu"]["home_channel"]["user_id"]


def app(raw_args, *, source, session_id="", platform="", **kw):
    try:
        if (
            platform != "feishu"
            or source.is_bot
            or not source.user_id
            or source.user_id != owner()
            or not source.chat_id
            or not re.fullmatch(r"om_[\w-]+", source.message_id or "")
        ):
            return "仅限 Tori 绑定的飞书用户执行。"
        parts = raw_args.strip().split(None, 1)
        if not parts or parts[0] != "promote" or len(parts) == 1 or parts[1] in ("help", "--help"):
            return "用法 /app promote APP 或 /app promote --batch APP1 APP2 [--from test|preview] [--dry-run]"
        raw_args = parts[1]
        payload = dict(
            raw=raw_args,
            acknowledge=source.chat_type in ("group", "thread"),
            message=source.message_id,
            chat=source.chat_id,
            actor=source.user_id,
            parent=session_id,
            thread="dm" if source.chat_type == "dm" else (source.thread_id or ""),
        )
        result = subprocess.run(
            [sys.executable, str(ROOT / "tori.py"), "intake"],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            timeout=6,
            env={**os.environ, "PYTHONPATH": "/opt/hermes", "HOME": str(HOME)},
        )
        if result.returncode:
            return "任务受理异常，请核对队列。"
        return result.stdout.strip() or None
    except Exception:
        return "任务受理异常，请核对权限或队列。"


def register(ctx):
    ctx.register_command(
        "app",
        app,
        description="Tori · 晋级应用 Draft PR",
        args_hint="promote APP | promote --batch APP1 APP2 [--from test|preview] [--dry-run]",
    )
