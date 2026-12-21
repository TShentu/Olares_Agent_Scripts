"""Stateless git operations. No checkout, hooks, Chart execution or implicit credentials."""

import concurrent.futures as cf
import fcntl
import json
import os
import re
import signal
import subprocess as sp
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
CACHE = STATE / "cache.git"


class Stop(Exception):
    pass


class Retry(Stop):
    pass


@contextmanager
def lock(key, wait=0):
    with (STATE / (key + ".lock")).open("a") as f:
        end = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise Retry("任务仍在执行")
                time.sleep(0.1)
        yield


def config():
    c = json.loads((ROOT / "repos.json").read_text())
    for v in c["repos"].values():
        for name in ("repo", "fork"):
            if name in v and not re.fullmatch(r"[\w.-]+/[\w.-]+", v[name]):
                raise Stop("仓库配置无效")
        if not re.fullmatch(r"[\w./-]+", v["branch"]):
            raise Stop("分支配置无效")
    return c


def route(c, src):
    dst = {"test": "preview", "preview": "prod"}.get(src)
    repos = c["repos"]
    if not dst or src not in repos or not repos.get(dst, {}).get("fork"):
        raise Stop(f"{src} → {dst or '?'} 未配置，未执行")
    if repos[dst]["fork"].split("/")[0].lower() != c["login"].lower():
        raise Stop("fork 与 gh 身份不匹配")
    return dst


def run(stage, *args, data=None, timeout=10, again=True):
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GH_TOKEN", "GITHUB_TOKEN", "GH_DEBUG", "GH_HOST") and not k.startswith("GIT_")
    }
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GH_PROMPT_DISABLED="1",
        GH_NO_UPDATE_NOTIFIER="1",
        GIT_AUTHOR_NAME="Tori",
        GIT_COMMITTER_NAME="Tori",
        GIT_AUTHOR_EMAIL="tori@users.noreply.github.com",
        GIT_COMMITTER_EMAIL="tori@users.noreply.github.com",
        LC_ALL="C",
    )
    for attempt in range(2 if again else 1):
        p = sp.Popen(
            args, env=env, stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.PIPE, start_new_session=True
        )
        try:
            out, err = p.communicate(data, timeout=timeout)
        except sp.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.communicate()
            raise Retry(stage + " 超时，请检查 GitHub 连接")
        if not p.returncode:
            return out.decode().strip()
        msg = err.decode(errors="replace")
        if re.search(
            "could not resolve|no such host|network is unreachable|failed to connect|connection refused",
            msg,
            re.I,
        ):
            raise Retry(stage + " 无法连接 GitHub，请检查网络")
        if re.search(
            "timed out|reset by peer|TLS|HTTP 5..|unexpected EOF|early EOF|connection.*closed|RPC failed|HTTP/2|HTTP 429|rate limit|shallow.lock",
            msg,
            re.I,
        ):
            if again and not attempt:
                time.sleep(0.4)
                continue
            raise Retry(stage + " GitHub 连接异常或限流")
        if "Resource not accessible by personal access token" in msg:
            raise Stop(stage + " HTTP 403，gh 凭据无权执行，请核对目标仓库权限")
        code = re.search(
            r"HTTP \d{3}|authentication failed|permission denied|non-fast-forward|not logged in|stale info|not found|protected branch|[^\s]+ already exists",
            msg,
            re.I,
        )
        raise Stop(stage + " 失败 " + (code.group() if code else f"exit={p.returncode}"))


def git(*args, **kw):
    return run(
        "git " + args[0],
        "git",
        "-C",
        str(CACHE),
        "-c",
        "credential.helper=",
        "-c",
        "credential.helper=!gh auth git-credential",
        "-c",
        "core.hooksPath=/dev/null",
        *args,
        **kw,
    )


def api(path, body=None, *, again=True):
    args = ["gh", "api", "--hostname", "github.com", path]
    if body is None:
        return json.loads(
            run(
                "读取 " + path.split("?")[0],
                *args,
                timeout=4 if path == "user" else 9,
                again=again and path != "user",
            )
        )
    return json.loads(
        run(
            "创建 PR",
            *args,
            "--method",
            "POST",
            "--input",
            "-",
            data=json.dumps(body).encode(),
            again=False,
            timeout=12,
        )
    )


def pages(path):
    for n in range(1, 31):
        rows = api(path + ("&" if "?" in path else "?") + f"per_page=100&page={n}")
        yield from rows
        if len(rows) < 100:
            return
    raise Stop("GitHub 列表过长，无法确认是否重复")


def pulls(target):
    from urllib.parse import quote

    return list(
        pages(f"repos/{target['repo']}/pulls?state=open&base=" + quote(target["branch"], safe=""))
    )


def matches(pr, app, target):
    head = pr["head"]
    if re.search(r"\[" + re.escape(app) + r"\]", pr["title"], re.I) or head["ref"].startswith(
        "tori/promote/" + app + "/"
    ):
        return True
    if re.match(r"^\[(NEW|UPDATE|SUSPEND|REMOVE)\]\[[\w.-]+\]\[", pr["title"], re.I):
        return False
    return any(
        f["filename"].startswith(app + "/")
        for f in pages(f"repos/{target['repo']}/pulls/{pr['number']}/files")
    )


def fetch(env):
    ref = "refs/tori/" + env["repo"]
    git(
        "fetch",
        "--quiet",
        "--no-tags",
        "--depth=1",
        url(env["repo"]),
        "+refs/heads/" + env["branch"] + ":" + ref,
        timeout=13,
    )
    return git("rev-parse", ref)


def url(repo):
    return "https://github.com/" + repo + ".git"


def prepare(c, src, dst, pinned):
    def sync():
        with lock("fetch", 25):
            if not CACHE.exists():
                run("初始化缓存", "git", "init", "--bare", str(CACHE))
            return pinned or fetch(c["repos"][src]), fetch(c["repos"][dst])

    # Fail on identity or network errors before contending for the shared fetch lock.
    if api("user")["login"].lower() != c["login"].lower():
        raise Stop("gh 登录身份不匹配")
    with cf.ThreadPoolExecutor(2) as pool:
        opened = pool.submit(pulls, c["repos"][dst])
        refs = pool.submit(sync)
        return (*refs.result(), opened.result())


def version(v):
    m = re.fullmatch(
        r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?", v
    )
    if not m:
        raise Stop("无法比较 Chart.version")
    pre = m[4]
    parts = pre.split(".") if pre else []
    if any(not x or (x.isdigit() and len(x) > 1 and x.startswith("0")) for x in parts):
        raise Stop("无法比较 Chart.version")
    return (
        int(m[1]),
        int(m[2]),
        int(m[3]),
        not pre,
        tuple((0, int(x)) if x.isdigit() else (1, x) for x in parts),
    )


def chart(ref, app):
    raw = git("show", f"{ref}:{app}/Chart.yaml")
    match = re.search(r"""(?m)^version:[ \t]*['"]?([^\s#'"]+)""", raw)
    if not match:
        raise Stop("缺少 Chart.version")
    return match[1]


def manifest_field(raw, section, key):
    # Parse only the requested section. Other sections can contain Helm directives.
    block = re.search(rf"(?ms)^{section}:.*?(?=^[^\s#]|\Z)", raw)
    if block:
        try:
            from ruamel.yaml import YAML

            value = YAML(typ="safe").load(block[0])[section].get(key)
            return value.strip() if isinstance(value, str) else ""
        except Exception:
            pass
    return ""


def pr_body(app_title, description):
    return (
        f"### App Title\n\n{app_title}\n\n"
        f"### Description\n\n{description}\n\n"
        "### Statement\n\n"
        "- I have tested this application to ensure it is compatible with the Olares OS version "
        "stated in the `OlaresManifest.yaml`"
    )


def inspect_app(src, base, app, *, title_suffix="", description=None, brief=False):
    if not git("ls-tree", src, "--", app).startswith("040000 tree "):
        raise Stop("来源没有该应用")
    remove, suspend, manifest = (
        app + "/" + name for name in (".remove", ".suspend", "OlaresManifest.yaml")
    )
    files = git("ls-tree", "--name-only", src, "--", remove, suspend, manifest).splitlines()
    if remove in files:
        raise Stop("一期不支持 REMOVE")
    v = chart(src, app)
    key = version(v)
    kind = "NEW"
    resume = False
    if git("ls-tree", base, "--", app):
        old = chart(base, app)
        other = version(old)
        if key == other:
            raise Stop("版本相同 " + v)
        if key < other:
            raise Stop(f"目标版本更高 {old} > {v}")
        kind = "SUSPEND" if suspend in files else "UPDATE"
        resume = kind == "UPDATE" and bool(git("ls-tree", base, "--", suspend))
    elif suspend in files:
        raise Stop("目标没有该应用，无法下架")
    prefix = f"[{kind}][{app}][{v}]"
    if brief:
        return prefix + (" Resume" if resume else ""), ""
    raw = ""
    if manifest in files:
        try:
            raw = git("show", src + ":" + manifest, again=False)
        except (Stop, UnicodeError):
            pass
    app_title = manifest_field(raw, "metadata", "title")
    upgrade = manifest_field(raw, "spec", "upgradeDescription")
    body = pr_body(app_title, upgrade if description is None else description)
    # Only the title is shortened. Status changes keep their own title convention.
    suffix = title_suffix
    if resume:
        if not re.match(r"Resume\b", suffix, re.I):
            suffix = "Resume " + app + (" - " + suffix if suffix else "")
    elif kind == "SUSPEND":
        suffix = suffix or "Suspend " + app
    elif not suffix:
        suffix = " ".join(upgrade.split()[:20])[:160] or f"Promote {app} {v}"
    return prefix + " " + suffix, body


def snapshot(src, base, app, title):
    # Construct the new root tree directly. Only this app entry can change.
    root = [x for x in git("ls-tree", "-z", base).split("\0") if x and x.split("\t", 1)[1] != app]
    root.append(git("ls-tree", src, "--", app))
    tree = git("mktree", "-z", data=("\0".join(root) + "\0").encode())
    return git("commit-tree", tree, "-p", base, "-m", title, "-m", "Tori-Source: " + src)


def push(target, branch, commit):
    git(
        "push",
        "--quiet",
        "--force-with-lease=refs/heads/" + branch + ":",
        url(target["fork"]),
        commit + ":refs/heads/" + branch,
        again=False,
        timeout=14,
    )


def remote(target, branch):
    result = git("ls-remote", url(target["fork"]), "refs/heads/" + branch)
    return result.split()[0] if result else None


def create(target, branch, title, body):
    return api(
        f"repos/{target['repo']}/pulls",
        {
            "title": title,
            "head": target["fork"].split("/")[0] + ":" + branch,
            "base": target["branch"],
            "draft": True,
            "maintainer_can_modify": False,
            "body": body,
        },
    )
