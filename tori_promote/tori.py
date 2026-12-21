#!/usr/bin/env python3
"""One fresh Hermes child per request. No conversation or model calls in the write path."""

import json
import os
import shlex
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
        "confirming": "PR 已创建",
        "done": "PR 已创建",
        "abnormal": "PR 异常",
        "unconfirmed": "PR 已创建，状态未确认",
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


def feishu_client():
    import urllib.request
    from dotenv import dotenv_values

    creds = dotenv_values(HOME / ".env")

    def request(path, obj=None, token=None):
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/" + path,
            json.dumps(obj).encode() if obj is not None else None,
            {"Content-Type": "application/json; charset=utf-8"},
        )
        if token:
            req.add_header("Authorization", "Bearer " + token)
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.load(resp)
        if data.get("code") != 0:
            raise e.Stop("飞书回复错误 " + str(data.get("code")))
        return data

    token = request(
        "auth/v3/tenant_access_token/internal",
        {"app_id": creds["FEISHU_APP_ID"], "app_secret": creds["FEISHU_APP_SECRET"]},
    )["tenant_access_token"]
    return request, token, creds["FEISHU_APP_ID"]


def react(message, reconcile):
    request, token, app_id = feishu_client()
    path = "im/v1/messages/" + message + "/reactions"
    if reconcile:
        from urllib.parse import quote

        query = path + "?reaction_type=Get&page_size=50"
        url = query
        while True:
            data = request(url, token=token)["data"]
            for item in data.get("items") or []:
                operator = item.get("operator", {})
                if (
                    operator.get("operator_type") == "app"
                    and operator.get("operator_id") == app_id
                    and item["reaction_type"]["emoji_type"] == "Get"
                ):
                    return
            if not data.get("has_more"):
                break
            url = query + "&page_token=" + quote(data["page_token"], safe="")
    data = request(path, {"reaction_type": {"emoji_type": "Get"}}, token)["data"]
    if not data.get("reaction_id"):
        raise e.Stop("飞书未返回表情 ID")


def receipt(key):
    # A separate process keeps DNS and the Feishu API off the GitHub path.
    try:
        with e.lock("receipt-" + key), closing(q.db()) as d:
            row = d.execute(
                """SELECT r.attempts,b.message FROM receipts r JOIN batches b ON b.id=r.batch
                        WHERE r.batch=? AND r.sent IS NULL AND r.attempts<3""",
                (key,),
            ).fetchone()
            if not row:
                return
            d.execute("UPDATE receipts SET attempts=attempts+1 WHERE batch=?", (key,))
            try:
                bounded(react, row["message"], bool(row["attempts"]))
            except Exception as exc:
                d.execute(
                    "UPDATE receipts SET error=? WHERE batch=?",
                    (str(exc) if isinstance(exc, e.Stop) else type(exc).__name__, key),
                )
            else:
                d.execute("UPDATE receipts SET sent=?,error=NULL WHERE batch=?", (time.time(), key))
    except e.Retry:
        return


def reply(b, text, delivered=None):
    post, token, _ = feishu_client()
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
        if delivered is not None:
            delivered.append((data["message_id"], int(data.get("create_time") or time.time() * 1000)))
        elif data.get("message_id"):
            with closing(q.db()) as db:
                db.execute(
                    "INSERT OR IGNORE INTO anchors VALUES(?,?)", (data["message_id"], b["message"])
                )
        if thread != "dm":
            thread = data.get("thread_id") or thread
            if not thread:
                raise e.Stop("飞书未返回话题 ID")
    return thread


def bounded(func, *args):
    # urllib socket timeouts do not cover the system DNS resolver.
    if threading.current_thread() is not threading.main_thread():
        return func(*args)

    def expired(*_):
        raise TimeoutError("Feishu delivery timeout")

    old = signal.signal(signal.SIGALRM, expired)
    try:
        signal.alarm(6)
        return func(*args)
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
            thread = bounded(reply, b, text)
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
            group_ack = d.execute("SELECT 1 FROM receipts WHERE batch=?", (key,)).fetchone()
            if (
                not group_ack
                and not b["reported"]
                and any(r["status"] == "queued" for r in q.jobs(d, key))
            ):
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
                # The request lock serializes confirmation with delivery and batch retries.
                cutoff = time.time() - q.CONFIRM_DELAY
                for row in q.jobs(d, key):
                    if row["status"] == "confirming" and row["updated"] <= cutoff:
                        q.confirm(d, b, row)
                notify(key)
    except e.Retry:
        return


def heartbeat():
    with e.lock("heartbeat"), closing(q.db()) as d:
        d.execute("DELETE FROM inbound WHERE seen<?", (time.time() - 900,))
        d.execute(
            "UPDATE proposals SET status='expired' WHERE status IN ('pending','preparing') AND expires<=?",
            (time.time(),),
        )
        for ack in d.execute("SELECT batch FROM receipts WHERE sent IS NULL AND attempts<3"):
            q.spawn("receipt", ack[0], detached=True)
        # Recover orphaned work and failed notifications. A live worker holds its request lock.
        waiting = d.execute(
            """SELECT DISTINCT b.id FROM batches b JOIN jobs j ON b.id=j.batch
            WHERE j.status IN ('queued','retry','pushing','creating') OR b.delivery_error IS NOT NULL
            OR (j.status='confirming' AND j.updated<=?)
            OR (b.chat!='' AND b.reported IS NULL)""",
            (time.time() - q.CONFIRM_DELAY,),
        ).fetchall()
        for row in waiting:
            q.spawn("worker", row[0], detached=True)


def main(argv):
    op, *args = argv
    if op == "learn":
        import skill_review

        try:
            print(skill_review.learn(json.load(sys.stdin)))
        except e.Stop as ex:
            print(str(ex))
        return
    if op == "propose":
        import proposals

        try:
            print(
                proposals.prepare(
                    json.load(sys.stdin), lambda b, text, out: bounded(reply, b, text, out)
                )
            )
        except e.Stop as ex:
            print(str(ex))
    elif op in ("intake", "decide"):
        try:
            payload = json.load(sys.stdin)
            if op == "decide":
                import proposals

                key, new = proposals.decide(payload)
            else:
                key, new = q.enqueue(**payload)
            if new:
                q.spawn("worker", key, detached=True)
                if payload.get("acknowledge"):
                    q.spawn("receipt", key, detached=True)
                if op == "decide":
                    print(f"已入队 {key}，结果将回复原话题。")
        except e.Stop as exc:
            print(str(exc))
    elif op == "receipt":
        receipt(*args)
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
        key, _ = q.enqueue(shlex.join(args), uuid.uuid4().hex)
        print(key, flush=True)
        q.spawn("worker", key, detached=True)
    elif op == "check":
        key, _ = q.enqueue(shlex.join(args) + " --dry-run", uuid.uuid4().hex)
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
