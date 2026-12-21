"""Bind model decisions to a fresh user reply and its already delivered proposal."""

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
INTENTS = {
    "dry_run": "只预检 dry_run=true",
    "inherit": "沿用名单 inherit=true",
    "preview": "目标 preview",
    "prod": "目标 prod",
    "add": "向原名单追加 apps",
    "exclude": "从原名单剔除 exclude",
    "clarify": "先追问",
    "forget": "删除旧用语",
}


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
    with closing(sqlite3.connect(ROOT / "state/tasks.sqlite", timeout=1)) as d:
        row = d.execute(
            """SELECT id,src,apps FROM proposals WHERE actor=? AND chat=? AND thread=?
                   AND status='pending' AND delivered<? AND expires>?""",
            (s.user_id, s.chat_id, tid, stamp, time.time()),
        ).fetchone()
        media = getattr(event, "media_urls", None)
        if media:
            row = None
        # Keep app-like tokens only briefly, never a transcript. No model-provided identity.
        words = [
            app_fingerprint(s.message_id, w)
            for w in set(re.findall(r"[A-Za-z0-9_-]+", text))
            if len(w) <= 100
        ]
        added = d.execute(
            "INSERT OR IGNORE INTO inbound VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                s.message_id,
                s.user_id,
                s.chat_id,
                tid,
                quote,
                stamp,
                "" if media else app_fingerprint(s.message_id, text),
                row[0] if row else None,
                json.dumps(words),
                time.time(),
            ),
        ).rowcount
        d.commit()
    if row and added:
        target = "prod" if row[1] == "preview" else "preview"
        hint = (
            f"当前有 {len(json.loads(row[2]))} 个应用到 {target} 的待确认文本清单。"
            "只看本轮正文，明确同意整单提交或取消时直接 tool_call 调 decide_promote(action=confirm/cancel, reply=本轮原文)。"
            "修改用 prepare_promote。疑问或含糊不提交，查版本用 inherit=true,dry_run=true。纠正用语用 learn_promote。"
        )
        return {"action": "rewrite", "text": f"[{hint}]\n{text}"}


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
        parts = raw_args.strip().split(None, 1)
        if not parts or parts[0] != "promote" or len(parts) == 1 or parts[1] in ("help", "--help"):
            return "用法 /app promote APP 或 /app promote --batch APP1 APP2 [--from test|preview] [--dry-run]"
        return invoke("intake", dict(payload, raw=parts[1]))
    except Exception:
        return "任务受理异常，请核对权限或队列。"


def model_request(op, args):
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
            return "仅限 Tori 绑定的飞书用户在原会话操作。"
        payload = dict(
            actor=field("ACTOR_ID"),
            chat=field("CHAT_ID"),
            message=field("MESSAGE_ID"),
            thread=thread(field("CHAT_TYPE"), field("THREAD_ID")),
            args=args,
        )
        if op == "decide":
            payload.update(parent=field("ID"), acknowledge=field("CHAT_TYPE") in ("group", "thread"))
        return invoke(op, payload)
    except Exception:
        return "操作结果未知，请核对原话题和队列，勿重复提交。"


def prepare(args, **kw):
    return model_request("propose", args)


def decide(args, **kw):
    return model_request("decide", args)


def learn(args, **kw):
    return model_request("learn", args)


def register(ctx):
    ctx.register_command(
        "app",
        app,
        description="Tori · 晋级应用 Draft PR",
        args_hint="promote APP | promote --batch APP1 APP2 [--from test|preview] [--dry-run]",
    )
    ctx.register_hook("pre_gateway_dispatch", ingress)
    ctx.register_tool(
        name="learn_promote",
        toolset="skills",
        handler=learn,
        schema={
            "name": "learn_promote",
            "description": "用户明确纠正晋级用语或要求忘记时记录。仅取本轮短语，不记录身份、应用名或命令，不提交。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["reply", "phrase", "intent"],
                "properties": {
                    "reply": {"type": "string", "description": "本轮正文原文，去掉引用、@和提示"},
                    "phrase": {"type": "string", "description": "原文中的通用短语，2–16 字"},
                    "intent": {"type": "string", "enum": list(INTENTS)},
                },
            },
        },
    )
    names = {"type": "array", "items": {"type": "string"}}
    ctx.register_tool(
        name="prepare_promote",
        toolset="skills",
        handler=prepare,
        schema={
            "name": "prepare_promote",
            "description": "晋级预检并发文本清单。只传本句明确应用。继续或修改用 inherit。确认用 decide_promote。",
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
    ctx.register_tool(
        name="decide_promote",
        toolset="skills",
        handler=decide,
        schema={
            "name": "decide_promote",
            "description": "本轮用户明确同意整份晋级清单则提交，明确取消则取消。仅看新正文，忽略引用。提问、修改、附条件或含糊时禁用。",
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["action", "reply"],
                "properties": {
                    "action": {"type": "string", "enum": ["confirm", "cancel"]},
                    "reply": {
                        "type": "string",
                        "description": "逐字复制本轮用户正文，保留标点，去掉引用、@和提示。",
                    },
                },
            },
        },
    )
