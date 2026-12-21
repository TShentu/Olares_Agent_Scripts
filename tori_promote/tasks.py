"""Durable intake and per-application state machine."""

import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import engine as e

os.umask(0o077)

CONFIRM_DELAY = 30


def db():
    e.STATE.mkdir(mode=0o700, exist_ok=True)
    d = sqlite3.connect(e.STATE / "tasks.sqlite", timeout=4, isolation_level=None)
    d.row_factory = sqlite3.Row
    d.executescript("""
    CREATE TABLE IF NOT EXISTS batches(
      id TEXT PRIMARY KEY, message TEXT UNIQUE, chat TEXT, actor TEXT, thread TEXT,
      src TEXT, dst TEXT, sha TEXT, dry INTEGER, created REAL, parent TEXT,
      reported TEXT, delivery_error TEXT, attempts INTEGER DEFAULT 0, description TEXT);
    CREATE TABLE IF NOT EXISTS jobs(
      batch TEXT, app TEXT, status TEXT DEFAULT 'queued', detail TEXT DEFAULT '',
      rev TEXT, base TEXT, title TEXT, pushed INTEGER DEFAULT 0, pr INTEGER, link TEXT,
      tries INTEGER DEFAULT 0, updated REAL, PRIMARY KEY(batch,app));
    CREATE TABLE IF NOT EXISTS receipts(
      batch TEXT PRIMARY KEY, attempts INTEGER DEFAULT 0, sent REAL, error TEXT);
    CREATE TABLE IF NOT EXISTS inbound(
      message TEXT PRIMARY KEY, actor TEXT, chat TEXT, thread TEXT, quoted TEXT, stamp INTEGER,
      decision TEXT, candidate TEXT, words TEXT, seen REAL);
    CREATE TABLE IF NOT EXISTS proposals(
      id TEXT PRIMARY KEY, actor TEXT, chat TEXT, thread TEXT, stamp INTEGER, src TEXT,
      apps TEXT, status TEXT, delivered INTEGER, expires REAL);
    CREATE UNIQUE INDEX IF NOT EXISTS current_proposal ON proposals(actor,chat,thread)
      WHERE status IN ('preparing','pending');
    CREATE TABLE IF NOT EXISTS anchors(message TEXT PRIMARY KEY, origin TEXT);
    CREATE TABLE IF NOT EXISTS corrections(phrase TEXT PRIMARY KEY, intent TEXT, stamp INTEGER);
    CREATE INDEX IF NOT EXISTS pending ON jobs(status,updated);
    CREATE TRIGGER IF NOT EXISTS notify_change AFTER UPDATE OF status,detail ON jobs
    WHEN NEW.status<>OLD.status OR NEW.detail<>OLD.detail
    BEGIN
        UPDATE batches SET delivery_error='pending' WHERE id=NEW.batch AND chat<>'';
    END;
    """)
    if not any(col["name"] == "description" for col in d.execute("PRAGMA table_info(batches)")):
        # Older queues can be opened by the gateway and heartbeat concurrently.
        d.execute("BEGIN IMMEDIATE")
        if not any(col["name"] == "description" for col in d.execute("PRAGMA table_info(batches)")):
            d.execute("ALTER TABLE batches ADD COLUMN description TEXT")
        d.commit()
    return d


def request(raw):
    try:
        words = shlex.split(raw)
    except ValueError:
        raise e.Stop("参数引号未闭合") from None
    src, names, title, description = "test", [], "", None
    dry = "--dry-run" in words
    if dry and "--apply" in words:
        raise e.Stop("--dry-run 与 --apply 互斥")
    if any(
        words.count(flag) > 1
        for flag in ("--batch", "--from", "--title", "--description", "--apply", "--dry-run")
    ):
        raise e.Stop("命令参数重复")
    multi = False
    while words:
        w = words.pop(0)
        if w == "--from" and words:
            src = words.pop(0)
            if src not in ("test", "preview"):
                raise e.Stop("来源仅支持 test 和 preview")
        elif w == "--batch" and not names:
            multi = True
        elif w == "--title" and words:
            title = " ".join(words.pop(0).split())
            if not title or title.startswith("--") or len(title) > 180:
                raise e.Stop("标题无效，含空格请用引号")
        elif w == "--description":
            if not words or words[0].startswith("--"):
                raise e.Stop("缺少正文说明，含空格请用引号")
            description = words.pop(0).strip()
        elif w in ("--dry-run", "--apply"):
            continue
        else:
            for name in re.split(r"[，,\s]+", w):
                if not name:
                    continue
                if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}", name):
                    raise e.Stop(
                        "用法 /app promote APP 或 /app promote --batch APP1 APP2 [--from test|preview] [--dry-run]"
                    )
                names.append(name)
    if not names:
        raise e.Stop("需要 appname")
    if len(names) > 1 and not multi:
        raise e.Stop("多个应用请用 /app promote --batch APP1 APP2")
    return src, dry, list(dict.fromkeys(names)), title, description


def enqueue(raw, message, chat="", actor="cli", thread="", parent="", acknowledge=False):
    with closing(db()) as d:
        d.execute("BEGIN IMMEDIATE")
        result = insert_batch(d, raw, message, chat, actor, thread, parent, acknowledge)
        d.commit()
        return result


def insert_batch(d, raw, message, chat, actor, thread, parent, acknowledge):
    src, dry, apps, suffix, description = request(raw)
    dst = e.route(e.config(), src)
    key = hashlib.sha256((chat + "/" + message).encode()).hexdigest()[:20]
    now = time.time()
    if d.execute("SELECT 1 FROM batches WHERE id=?", (key,)).fetchone():
        return key, False
    d.execute(
        "INSERT INTO batches(id,message,chat,actor,thread,src,dst,dry,created,parent,description) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (key, message, chat, actor, thread, src, dst, int(dry), now, parent, description),
    )
    d.executemany(
        "INSERT INTO jobs(batch,app,updated,title) VALUES(?,?,?,?)",
        [(key, a, now, suffix) for a in apps],
    )
    if acknowledge and chat and thread != "dm":
        d.execute("INSERT INTO receipts(batch) VALUES(?)", (key,))
    return key, True


def batch(d, key):
    return d.execute("SELECT * FROM batches WHERE id=?", (key,)).fetchone()


def jobs(d, key):
    return d.execute("SELECT * FROM jobs WHERE batch=? ORDER BY rowid", (key,)).fetchall()


def update(d, key, app, **fields):
    fields["updated"] = time.time()
    d.execute(
        "UPDATE jobs SET " + ",".join(k + "=?" for k in fields) + " WHERE batch=? AND app=?",
        (*fields.values(), key, app),
    )


def refuse(d, row, ex):
    tries = row["tries"] + 1
    retry = isinstance(ex, e.Retry) and tries < 3
    update(
        d,
        row["batch"],
        row["app"],
        status="retry" if retry else "failed",
        tries=tries,
        detail=str(ex) + ("，心跳将重试" if retry else "，已停止"),
    )


def complete(d, key, app, pr):
    # Only newly created or recovered open PRs need a single delayed read.
    status = {"open": "confirming", "closed": "closed"}.get(pr.get("state"), "unconfirmed")
    update(d, key, app, status=status, pr=pr["number"], link=pr["html_url"], detail="")


def confirm(d, b, row):
    key, app = b["id"], row["app"]
    try:
        target = e.config()["repos"][b["dst"]]
        path = f"repos/{target['repo']}/pulls/{row['pr']}"
        pr = e.api(path, again=False)
        if pr.get("html_url") != row["link"] or pr.get("number") != row["pr"]:
            raise e.Stop("返回的 PR 与创建记录不一致")
        if pr.get("state") == "closed":
            status, detail = "closed", ""
        elif pr.get("state") != "open":
            raise e.Stop("未返回有效的 PR 状态")
        elif pr.get("mergeable") is False or pr.get("mergeable_state") == "dirty":
            status, detail = "abnormal", "存在合并冲突"
        else:
            status, detail = "done", ""
    except Exception as exc:
        # A known PR must never go back through the submission retry path.
        status = "unconfirmed"
        detail = str(exc) if isinstance(exc, e.Stop) else type(exc).__name__
    update(d, key, app, status=status, detail=detail)


def submit(d, b, row, target, base, opened):
    key, app = b["id"], row["app"]
    branch = f"tori/promote/{app}/{key}"
    # A previous write may have succeeded even when no response arrived.
    if row["rev"]:
        from urllib.parse import quote

        head = target["fork"].split("/")[0] + ":" + branch
        prev = e.api(f"repos/{target['repo']}/pulls?state=all&head=" + quote(head, safe=""))
        for pr in prev:
            if (
                pr["head"]["ref"] == branch
                and pr["base"]["ref"] == target["branch"]
                and (pr["head"]["repo"] or {}).get("full_name") == target["fork"]
            ):
                return complete(d, key, app, pr)
    for pr in opened:
        if e.matches(pr, app, target):
            raise e.Stop("已有 PR " + pr["html_url"])
    title, body = e.inspect_app(
        b["sha"], base, app, title_suffix=row["title"], description=b["description"]
    )
    if row["rev"]:
        title = row["title"]
    if b["dry"]:
        update(d, key, app, status="checked", detail=title)
        return
    rev = row["rev"]
    if not rev:
        rev = e.snapshot(b["sha"], base, app, title)
        update(d, key, app, rev=rev, base=base, title=title, status="pushing", detail="")
    elif row["base"] != base:
        if e.git("ls-tree", row["base"], "--", app) != e.git("ls-tree", base, "--", app):
            raise e.Stop("目标应用已更新，请重新发起")
    remote = e.remote(target, branch) if row["rev"] else None
    if remote and remote != rev:
        raise e.Stop("远端分支已被修改")
    if not remote:
        try:
            e.push(target, branch, rev)
        except e.Retry as exc:
            if e.remote(target, branch) != rev:
                raise exc
    update(d, key, app, pushed=1, status="creating")
    try:
        pr = e.create(target, branch, title, body)
    except e.Stop as exc:
        # Never replay an ambiguous POST without checking the fork head first.
        if isinstance(exc, e.Retry) or "422" in str(exc):
            raise e.Retry("创建 PR 结果待核对") from exc
        raise
    complete(d, key, app, pr)


def one(key, app):
    with closing(db()) as d:
        b = batch(d, key)
        row = d.execute("SELECT * FROM jobs WHERE batch=? AND app=?", (key, app)).fetchone()
        if not row or row["status"] not in ("queued", "retry", "pushing", "creating"):
            return
        try:
            c = e.config()
            dst = e.route(c, b["src"])
            if dst != b["dst"]:
                raise e.Stop("目标配置已变化，请重新发起")
            prep = json.loads((e.STATE / (key + ".json")).read_text())
            with e.lock(dst + "-" + app, 20):
                # If another request ran after our list was read, refresh before writing.
                target = c["repos"][dst]
                recent = d.execute(
                    """SELECT 1 FROM jobs j JOIN batches b ON j.batch=b.id
                    WHERE j.app=? AND b.dst=? AND j.batch!=? AND j.updated>=? AND j.rev IS NOT NULL""",
                    (app, dst, key, prep["start"]),
                ).fetchone()
                opened = e.pulls(target) if recent else prep["opened"]
                submit(d, b, row, target, prep["base"], opened)
        except e.Stop as ex:
            refuse(d, row, ex)
        except Exception as ex:
            refuse(d, row, e.Stop(type(ex).__name__))


def spawn(*args, detached=False):
    with (e.STATE / "worker.log").open("a") as log:
        return subprocess.Popen(
            [sys.executable, str(e.ROOT / "tori.py"), *args],
            cwd=e.ROOT,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=detached,
        )


def process(key):
    from concurrent.futures import ThreadPoolExecutor

    with closing(db()) as d:
        b = batch(d, key)
        rows = [r for r in jobs(d, key) if r["status"] in ("queued", "retry", "pushing", "creating")]
        if not rows:
            return
        try:
            c = e.config()
            start = time.time()
            dst = e.route(c, b["src"])
            if dst != b["dst"]:
                raise e.Stop("目标配置已变化，请重新发起")
            sha, base, opened = e.prepare(c, b["src"], dst, b["sha"])
            d.execute("UPDATE batches SET sha=? WHERE id=?", (sha, key))
            prep = {
                "base": base,
                "start": start,
                "opened": [
                    {k: p[k] for k in ("number", "title", "html_url")}
                    | {"head": {"ref": p["head"]["ref"]}}
                    for p in opened
                ],
            }
            (e.STATE / (key + ".json")).write_text(json.dumps(prep))
        except Exception as ex:
            for r in rows:
                refuse(d, r, ex if isinstance(ex, e.Stop) else e.Stop(type(ex).__name__))
            return

        def execute(row):
            p = spawn("one", key, row["app"])
            try:
                if p.wait(timeout=58):
                    raise e.Retry("子进程中断")
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                raise e.Retry("执行超时")

        with ThreadPoolExecutor(3) as pool:
            futures = [(r, pool.submit(execute, r)) for r in rows]
            for r, f in futures:
                try:
                    f.result()
                except e.Retry as exc:
                    refuse(d, r, exc)
        (e.STATE / (key + ".json")).unlink(missing_ok=True)
