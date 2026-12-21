"""Trusted Feishu metadata enters here. Only the authenticated command can commit a proposal."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
ROOT = HOME / "workspace/Olares_Agent_Scripts/tori_promote"
YES = {"确认", "执行", "可以，执行吧", "可以,执行吧"}
NO = {"取消", "取消执行"}


def owner():
    from ruamel.yaml import YAML

    cfg = YAML(typ="safe").load((HOME / "config.yaml").read_text())
    return cfg["platforms"]["feishu"]["home_channel"]["user_id"]


def thread(kind, tid):
    return "dm" if kind == "dm" else (tid or "")


def app_fingerprint(mid, word):
    return hashlib.sha256((mid + "/" + word).encode()).hexdigest()[:24]


def ingress(event, **kw):
    # Runs before gateway authorization. No model, network, proposal changes or job submission.
    s = event.source
    text = (event.text or "").strip()
    if (
        getattr(s.platform, "value", s.platform) != "feishu"
        or s.is_bot
        or not text
        or text.startswith("/")
        or not s.user_id
        or s.user_id != owner()
        or not s.message_id
        or s.message_id != event.message_id
        or not s.chat_id
    ):
        return
    raw = getattr(getattr(getattr(event, "raw_message", None), "event", None), "message", None)
    stamp = int(getattr(raw, "create_time", 0) or 0)
    if getattr(raw, "message_id", None) != s.message_id:
        stamp = 0
    tid = thread(s.chat_type, s.thread_id)
    quote = event.reply_to_message_id or ""
    # Feishu supplies the topic root even when the user has not explicitly quoted anything.
    if tid and tid != "dm" and quote == getattr(raw, "root_id", None):
        quote = ""
    action = "yes" if text in YES else "no" if text in NO else ""
    if getattr(event, "media_urls", None):
        action = ""
    with closing(sqlite3.connect(ROOT / "state/tasks.sqlite", timeout=1)) as d:
        candidate = None
        if action:
            row = d.execute(
                """SELECT id FROM proposals WHERE actor=? AND chat=? AND thread=?
                        AND status IN ('preparing','pending')""",
                (s.user_id, s.chat_id, tid),
            ).fetchone()
            if not row:
                return
            candidate = row[0]
        # Keep app-like tokens only briefly, never a transcript. No model-provided identity.
        words = [
            app_fingerprint(s.message_id, w)
            for w in set(re.findall(r"[A-Za-z0-9_-]+", text))
            if len(w) <= 100
        ]
        d.execute(
            "INSERT OR IGNORE INTO inbound VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                s.message_id,
                s.user_id,
                s.chat_id,
                tid,
                quote,
                stamp,
                action,
                candidate,
                json.dumps(words),
                time.time(),
            ),
        )
        d.commit()
    if action:
        return {"action": "rewrite", "text": "/app _decision"}


def invoke(op, payload):
    result = subprocess.run(
        [sys.executable, str(ROOT / "tori.py"), op],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=48 if op == "propose" else 6,
        env={**os.environ, "PYTHONPATH": "/opt/hermes", "HOME": str(HOME)},
    )
    if result.returncode:
        return "预检异常，未提交。" if op == "propose" else "任务受理异常，请核对队列。"
    return result.stdout.strip() or None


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
        payload = dict(
            acknowledge=source.chat_type in ("group", "thread"),
            message=source.message_id,
            chat=source.chat_id,
            actor=source.user_id,
            parent=session_id,
            thread=thread(source.chat_type, source.thread_id),
        )
        if raw_args.strip() == "_decision":
            return invoke("decide", payload)
        parts = raw_args.strip().split(None, 1)
        if not parts or parts[0] != "promote" or len(parts) == 1 or parts[1] in ("help", "--help"):
            return "用法 /app promote APP 或 /app promote --batch APP1 APP2 [--from test|preview] [--dry-run]"
        return invoke("intake", dict(payload, raw=parts[1]))
    except Exception:
        return "任务受理异常，请核对权限或队列。"


def prepare(args, **kw):
    from gateway.session_context import bound_session_key, get_session_env

    def field(key):
        return get_session_env("HERMES_SESSION_" + key)

    try:
        if (
            not bound_session_key()
            or field("PLATFORM") != "feishu"
            or not field("ACTOR_ID")
            or field("ACTOR_ID") != owner()
            or not field("MESSAGE_ID")
        ):
            return "仅限 Tori 绑定的飞书用户在原会话预检。"
        return invoke(
            "propose",
            dict(
                actor=field("ACTOR_ID"),
                chat=field("CHAT_ID"),
                message=field("MESSAGE_ID"),
                thread=thread(field("CHAT_TYPE"), field("THREAD_ID")),
                args=args,
            ),
        )
    except Exception:
        return "预检未完成，请检查连接。不要代为提交。"


def register(ctx):
    ctx.register_command(
        "app",
        app,
        description="Tori · 晋级应用 Draft PR",
        args_hint="promote APP | promote --batch APP1 APP2 [--from test|preview] [--dry-run]",
    )
    ctx.register_hook("pre_gateway_dispatch", ingress)
    names = {"type": "array", "items": {"type": "string"}}
    ctx.register_tool(
        name="prepare_promote",
        toolset="skills",
        handler=prepare,
        schema={
            "name": "prepare_promote",
            "description": "飞书应用晋级预检并发清单，不能提交。只传本句明确应用。继续或修改用 inherit。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "to": {"type": "string", "enum": ["preview", "prod"]},
                    "apps": names,
                    "inherit": {"type": "boolean"},
                    "exclude": names,
                    "dry_run": {"type": "boolean"},
                },
            },
        },
    )
