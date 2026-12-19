#!/usr/bin/env python3
"""One fresh Hermes child per request. No conversation or model calls in the write path."""

import json
import os
import signal
import threading
import sys
import time
import uuid
from contextlib import closing
from pathlib import Path

import engine as e
import tasks as q

HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
os.environ["PATH"] = str(HOME / "npm-global/bin") + ":" + os.environ["PATH"]


def report(d, key):
    b = q.batch(d, key)
    rows = q.jobs(d, key)
    label = {
        "ready": "待审核",
        "open": "Draft PR 已创建",
        "merged": "已合并",
        "closed": "已关闭",
        "queued": "已入队",
        "failed": "未提交",
        "retry": "待重试",
        "checked": "预检通过",
        "pushing": "推送中",
        "creating": "开 PR 中",
    }
    lines = [f"{b['src']} → {b['dst']} · {key}" + (" · 只预检" if b["dry"] else "")]
    for r in rows:
        lines.append(" ".join(x for x in (r["app"], label[r["status"]], r["link"], r["detail"]) if x))
    return "\n".join(lines)


def reply(b, text):
    import urllib.request
    from dotenv import dotenv_values

    creds = dotenv_values(HOME / ".env")

    def post(path, obj, token=None):
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/" + path,
            json.dumps(obj).encode(),
            {"Content-Type": "application/json; charset=utf-8"},
        )
        if token:
            req.add_header("Authorization", "Bearer " + token)
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.load(resp)
        if data.get("code") != 0:
            raise e.Stop("飞书回复错误 " + str(data.get("code")))
        return data

    token = post(
        "auth/v3/tenant_access_token/internal",
        {"app_id": creds["FEISHU_APP_ID"], "app_secret": creds["FEISHU_APP_SECRET"]},
    )["tenant_access_token"]
    thread = b["thread"]
    for n in range(0, len(text), 3000):
        data = post(
            "im/v1/messages/" + b["message"] + "/reply",
            {
                "msg_type": "text",
                "content": json.dumps({"text": text[n : n + 3000]}, ensure_ascii=False),
                "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, b["id"] + str(n) + text)),
                "reply_in_thread": b["thread"] != "dm",
            },
            token,
        )["data"]
        if thread != "dm":
            thread = data.get("thread_id") or thread
            if not thread:
                raise e.Stop("飞书未返回话题 ID")
    return thread


def bounded_reply(b, text):
    # urllib socket timeouts do not cover the system DNS resolver.
    if threading.current_thread() is not threading.main_thread():
        return reply(b, text)

    def expired(*_):
        raise TimeoutError("Feishu delivery timeout")

    old = signal.signal(signal.SIGALRM, expired)
    try:
        signal.alarm(6)
        return reply(b, text)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def notify(key):
    with closing(q.db()) as d:
        b = q.batch(d, key)
        if not b["chat"]:
            return
        text = report(d, key)
        if text == b["reported"]:
            d.execute("UPDATE batches SET delivery_error=NULL WHERE id=?", (key,))
            return
        try:
            thread = bounded_reply(b, text)
            d.execute(
                "UPDATE batches SET reported=?,thread=?,delivery_error=NULL WHERE id=?",
                (text, thread, key),
            )
        except Exception as exc:
            d.execute(
                "UPDATE batches SET delivery_error=? WHERE id=?",
                (str(exc) if isinstance(exc, e.Stop) else type(exc).__name__, key),
            )


def child(b):
    from agent.delegation_context import delegated_child_context
    from run_agent import AIAgent

    class PromoteAgent(AIAgent):
        def execute(self):
            q.process(self.session_id.removeprefix("tori-"))

    sid = "tori-" + b["id"]
    with delegated_child_context(sid):
        agent = PromoteAgent(
            platform="subagent",
            session_id=sid,
            parent_session_id=b["parent"] or None,
            chat_id=b["chat"],
            thread_id=b["thread"] or None,
            side_agent=True,
            quiet_mode=True,
            enabled_toolsets=[],
            skip_context_files=True,
            skip_memory=True,
            skip_background_review=True,
            memory_agent_context="subagent",
            max_iterations=1,
        )
        agent.execute()


def worker(key):
    try:
        with e.lock("request-" + key), closing(q.db()) as d:
            b = q.batch(d, key)
            if not b["reported"] and any(r["status"] == "queued" for r in q.jobs(d, key)):
                notify(key)
            if any(r["status"] in ("queued", "retry", "creating", "pushing") for r in q.jobs(d, key)):
                try:
                    child(q.batch(d, key))
                except Exception as ex:
                    for r in q.jobs(d, key):
                        if r["status"] in ("queued", "retry", "creating", "pushing"):
                            q.refuse(d, r, e.Stop("子 Agent 启动或执行失败 " + type(ex).__name__))
                    raise
                finally:
                    notify(key)
            else:
                notify(key)
    except e.Retry:
        return


def heartbeat():
    with e.lock("heartbeat"), closing(q.db()) as d:
        # Recover orphaned work and failed notifications. A live worker holds its request lock.
        waiting = d.execute("""SELECT DISTINCT b.id FROM batches b JOIN jobs j ON b.id=j.batch
            WHERE j.status IN ('queued','retry','pushing','creating') OR b.delivery_error IS NOT NULL
            OR (b.chat!='' AND (b.reported IS NULL OR b.reported LIKE '%已入队%'))""").fetchall()
        for row in waiting:
            q.spawn("worker", row[0], detached=True)
        rows = d.execute(
            """SELECT j.*,b.dst FROM jobs j JOIN batches b ON b.id=j.batch
            WHERE status IN ('open','ready') AND updated<? ORDER BY updated LIMIT 15""",
            (time.time() - 50,),
        ).fetchall()
        changed = set()
        for row in rows:
            try:
                target = e.config()["repos"][row["dst"]]
                pr = e.api(f"repos/{target['repo']}/pulls/{row['pr']}")
                if pr["html_url"] != row["link"]:
                    raise e.Stop("配置已变化，无法核实原 PR")
                q.complete(d, row["batch"], row["app"], pr)
                if (
                    pr["state"] != "open"
                    or row["detail"]
                    or (row["status"] == "open") != pr.get("draft", True)
                ):
                    changed.add(row["batch"])
            except e.Stop as ex:
                q.update(d, row["batch"], row["app"], detail="状态查询失败 " + str(ex))
                changed.add(row["batch"])
                if isinstance(ex, e.Retry):
                    break
        for key in changed:
            notify(key)


def main(argv):
    op, *args = argv
    if op == "intake":
        try:
            key, new = q.enqueue(**json.load(sys.stdin))
            if new:
                q.spawn("worker", key, detached=True)
        except e.Stop as exc:
            print(str(exc))
    elif op == "resume":
        (key,) = args
        with closing(q.db()) as d:
            if not q.batch(d, key):
                raise e.Stop("任务不存在")
            changed = d.execute(
                """UPDATE jobs SET tries=0,status='retry',detail='手动恢复'
                WHERE batch=? AND status='failed' AND rev IS NOT NULL""",
                (key,),
            ).rowcount
            if not changed:
                raise e.Stop("没有待恢复的已生成提交")
        worker(key)
        with closing(q.db()) as d:
            print(report(d, key))
    elif op == "worker":
        worker(*args)
    elif op == "one":
        q.one(*args)
    elif op == "beat":
        heartbeat()
    elif op == "status":
        with closing(q.db()) as d:
            print(report(d, args[0]))
    elif op == "submit":
        key, _ = q.enqueue(" ".join(args), uuid.uuid4().hex)
        print(key, flush=True)
        q.spawn("worker", key, detached=True)
    elif op == "check":
        key, _ = q.enqueue(" ".join(args) + " --dry-run", uuid.uuid4().hex)
        worker(key)
        with closing(q.db()) as d:
            print(report(d, key))
    else:
        raise e.Stop("unknown operation")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except e.Stop as exc:
        sys.exit(str(exc))
