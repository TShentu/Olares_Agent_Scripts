"""Feishu proposals are separate from jobs. Only decide() can consume one."""

import json
import re
import time
from contextlib import closing

import engine as e
import tasks as q
from plugin import app_fingerprint

TTL = 600
ACTIVE = "status IN ('preparing','pending')"


def inbound(d, p):
    row = d.execute(
        "SELECT * FROM inbound WHERE message=? AND actor=? AND chat=? AND thread=? AND seen>?",
        (p["message"], p["actor"], p["chat"], p["thread"], time.time() - 900),
    ).fetchone()
    if not row or not row["stamp"]:
        raise e.Stop("无法核对原始飞书消息，请重新发起。")
    return row


def origin(d, mid):
    anchor = d.execute("SELECT origin FROM anchors WHERE message=?", (mid,)).fetchone()
    return anchor[0] if anchor else mid


def previous(d, event, active):
    who = (event["actor"], event["chat"])
    ref = origin(d, event["quoted"])
    if active and (not ref or ref == active["id"]):
        return json.loads(active["apps"]), active["src"]
    if ref:
        batch = d.execute(
            "SELECT id FROM batches WHERE actor=? AND chat=? AND message=?", (*who, ref)
        ).fetchone()
        if batch:
            return [r["app"] for r in q.jobs(d, batch[0])], None
        prior = d.execute(
            """SELECT apps FROM proposals WHERE actor=? AND chat=? AND id=?
                        AND status IN ('consumed','checked')""",
            (*who, ref),
        ).fetchone()
        if prior:
            return json.loads(prior[0]), None
    elif event["thread"] and event["thread"] != "dm":
        batches = d.execute(
            "SELECT id FROM batches WHERE actor=? AND chat=? AND thread=?", (*who, event["thread"])
        ).fetchall()
        if len(batches) == 1:
            return [r["app"] for r in q.jobs(d, batches[0]["id"])], None
    raise e.Stop("请明确应用名或引用唯一的原任务。")


def resolve(d, event, active, a):
    if not isinstance(a, dict) or set(a) - {"apps", "to", "inherit", "exclude", "dry_run"}:
        raise e.Stop("仅支持应用晋级预检。")
    for name in ("inherit", "dry_run"):
        if type(a.get(name, False)) is not bool:
            raise e.Stop("操作参数不明确。")
    words = set(json.loads(event["words"]))
    add, remove = a.get("apps", []), a.get("exclude", [])
    for names in (add, remove):
        if not isinstance(names, list) or any(
            not isinstance(x, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", x)
            or app_fingerprint(event["message"], x) not in words
            for x in names
        ):
            raise e.Stop("请提供本条消息中的准确应用名，或指定沿用原名单。")
    base, src = previous(d, event, active) if a.get("inherit") or remove else ([], None)
    if not set(remove).issubset(base) or set(remove).intersection(add):
        raise e.Stop("移除项与原清单不一致，请核对应用名。")
    apps = list(dict.fromkeys([x for x in base if x not in remove] + add))
    if not apps:
        raise e.Stop("请明确要晋级的应用。")
    if "to" in a:
        src = {"preview": "test", "prod": "preview"}.get(a["to"])
    if not src:
        raise e.Stop("请明确目标环境 preview 或 prod。")
    q.request(command(src, apps))
    return src, apps


def command(src, apps):
    return "--from " + src + " --batch " + " ".join(apps)


def preview(src, apps, dry):
    cfg = e.config()
    dst = e.route(cfg, src)
    sha, base, opened = e.prepare(cfg, src, dst, None)
    lines = []
    count = 0
    for name in apps:
        try:
            title, _ = e.inspect_app(sha, base, name, brief=True)
            for pr in opened:
                if e.matches(pr, name, cfg["repos"][dst]):
                    raise e.Stop("已有 PR " + pr["html_url"])
            lines.append(title + " · 可提交")
            count += 1
        except e.Retry:
            raise
        except e.Stop as ex:
            lines.append(name + " · 预计跳过 " + str(ex))
    head = f"{src} → {dst} · 共 {len(apps)} 个应用，当前预计创建 {count} 个 Draft PR"
    tail = (
        "仅预检，未提交。"
        if dry
        else f"确认范围为全部 {len(apps)} 个应用。执行时按最新版本重新检查，预计跳过项也可能提交。请在 10 分钟内在本话题说明是否提交整单，群里请 @Tori。"
    )
    return "\n".join([head, *lines, tail])


def prepare(p, send):
    with closing(q.db()) as d:
        d.execute("BEGIN IMMEDIATE")
        ev = inbound(d, p)
        mid = ev["message"]
        if d.execute(
            "SELECT 1 FROM proposals WHERE id=? UNION ALL SELECT 1 FROM batches WHERE message=?",
            (mid, mid),
        ).fetchone():
            raise e.Stop("此消息已处理，请查看原话题。")
        scope = (ev["actor"], ev["chat"], ev["thread"] or mid)
        old = d.execute(
            "SELECT * FROM proposals WHERE actor=? AND chat=? AND thread=? ORDER BY stamp DESC LIMIT 1",
            scope,
        ).fetchone()
        if old and old["stamp"] >= ev["stamp"]:
            raise e.Stop("消息早于当前清单，已忽略。")
        active = (
            old
            if old and old["status"] in ("pending", "preparing") and old["expires"] > time.time()
            else None
        )
        dry = p["args"].get("dry_run", False) if isinstance(p["args"], dict) else False
        if active and dry is True:
            # A read-only follow-up can never consume, replace or extend the pending list.
            d.execute("UPDATE inbound SET candidate=NULL WHERE message=?", (mid,))
            d.commit()
            src, apps = resolve(d, ev, active, p["args"])
            return preview(src, apps, True) + "\n本次只查询，原待确认清单及有效期不变。"
        d.execute(
            "UPDATE proposals SET status='replaced' WHERE actor=? AND chat=? AND thread=? AND " + ACTIVE,
            scope,
        )
        try:
            src, apps = resolve(d, ev, active, p["args"])
        except Exception:
            d.commit()  # Never restore the old list after an invalid edit.
            raise
        d.execute(
            "INSERT INTO proposals VALUES(?,?,?,?,?,?,?,'preparing',NULL,?)",
            (mid, *scope, ev["stamp"], src, json.dumps(apps), time.time() + TTL),
        )
        d.commit()
        try:
            text = preview(src, apps, dry)
            if d.execute("SELECT status FROM proposals WHERE id=?", (mid,)).fetchone()[0] != "preparing":
                raise e.Stop("该清单已失效。")
            out = []
            tid = send(dict(p, id=mid), text, out)
            if not tid or not out or (ev["thread"] and tid != ev["thread"]):
                raise e.Stop("未取得正确的话题回执。")
            d.execute("BEGIN IMMEDIATE")
            n = d.execute(
                """UPDATE proposals SET thread=?, status=?, delivered=?, expires=?
                WHERE id=? AND status='preparing'""",
                (tid, "checked" if dry else "pending", out[-1][1], time.time() + TTL, mid),
            ).rowcount
            if not n:
                raise e.Stop("清单已更新或取消。")
            d.executemany("INSERT INTO anchors VALUES(?,?)", [(m, mid) for m, _ in out])
            d.commit()
            return "只读预检已发送。" if dry else "清单已发至原话题，等待用户确认。"
        except Exception as ex:
            d.rollback()
            d.execute("UPDATE proposals SET status='failed' WHERE id=? AND status='preparing'", (mid,))
            if isinstance(ex, e.Stop):
                raise
            raise e.Stop("预检或清单投递失败，未提交。请检查连接。") from ex


def decide(p):
    p = p.copy()
    args = p.pop("args", None)
    if (
        not isinstance(args, dict)
        or set(args) != {"action", "reply"}
        or args["action"] not in ("confirm", "cancel")
        or not isinstance(args["reply"], str)
    ):
        raise e.Stop("请明确确认或取消当前清单。")
    with closing(q.db()) as d:
        d.execute("BEGIN IMMEDIATE")
        ev = inbound(d, p)
        item = d.execute(
            """SELECT * FROM proposals WHERE id=? AND actor=? AND chat=? AND thread=? AND """ + ACTIVE,
            (ev["candidate"], ev["actor"], ev["chat"], ev["thread"]),
        ).fetchone()
        if not item:
            raise e.Stop("没有匹配的有效清单。")
        if ev["decision"] != app_fingerprint(ev["message"], args["reply"].strip()):
            raise e.Stop("未能核对本轮回复，请在原话题明确说明是否提交。")
        if item["expires"] <= time.time():
            d.execute("UPDATE proposals SET status='expired' WHERE id=?", (item["id"],))
            d.commit()
            raise e.Stop("清单已过期，请重新预检。")
        if ev["quoted"] and origin(d, ev["quoted"]) != item["id"]:
            raise e.Stop("引用与当前清单不符，请引用最新清单。")
        if ev["stamp"] <= (item["delivered"] or item["stamp"]):
            raise e.Stop("消息早于当前清单，请查看最新清单。")
        if args["action"] == "cancel":
            d.execute("UPDATE proposals SET status='cancelled' WHERE id=?", (item["id"],))
            d.commit()
            raise e.Stop("已取消。")
        if item["status"] != "pending":
            raise e.Stop("预检尚未完成，请等清单送达后再确认。")
        result = q.insert_batch(d, command(item["src"], json.loads(item["apps"])), **p)
        d.execute("UPDATE proposals SET status='consumed' WHERE id=?", (item["id"],))
        d.commit()
        return result
