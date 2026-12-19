"""Run inside Hermes. Real isolated subprocesses and GitHub reads, never reply to Feishu."""

import json
from contextlib import closing
from pathlib import Path
import shutil
import sys
import tempfile
import time

from gateway.session import SessionSource, Platform, build_session_key
from hermes_cli.plugin_command_dispatch import invoke_plugin_command

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
import plugin  # noqa: E402
import engine as e  # noqa: E402
import tasks as q  # noqa: E402


def smoke(app, expected):
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        for name in ("engine.py", "tasks.py", "repos.json"):
            shutil.copyfile(root / name, dest / name)
        (dest / "state").mkdir()
        shutil.copytree(root / "state/cache.git", dest / "state/cache.git")
        plugin.ROOT = dest
        e.STATE = dest / "state"
        # This wrapper lives only in the temporary tree, including for detached children.
        base = (root / "tori.py").read_text().split('if __name__ == "__main__":')[0]
        (dest / "tori.py").write_text(
            base
            + """
def feishu_client():
    raise AssertionError("live Feishu calls disabled")
def react(message,reconcile):
    assert not reconcile
    (e.STATE/(message+'.ack')).touch(exist_ok=False)
def reply(b,text):
    thread = b['thread'] or 'omt_'+b['message']
    with (e.STATE/(b['id']+'.out')).open('a') as f:
        f.write(json.dumps([thread,text])+'\\n')
    return thread
main(sys.argv[1:])
"""
        )
        clock = time.monotonic()
        ids = []
        sessions = []
        for i, args in enumerate(
            (
                "promote " + app + " --dry-run",
                "promote --batch\n" + app + "\n" + app + "\nnonexistent_fixture --dry-run",
            )
        ):
            source = SessionSource(
                platform=Platform.FEISHU,
                user_id=plugin.owner(),
                chat_id="oc_fixture",
                chat_type="group",
                message_id="om_fixture" + str(i),
            )
            result = invoke_plugin_command(
                plugin.app, args, source=source, session_id="parent", platform="feishu"
            )
            assert result is None, result
            print("accepted", i, round(time.monotonic() - clock, 3), flush=True)
        with closing(q.db()) as d:
            while time.monotonic() - clock < 37:
                bs = d.execute("SELECT * FROM batches ORDER BY created").fetchall()
                if (
                    len(bs) == 2
                    and d.execute(
                        "SELECT count(*) FROM receipts WHERE sent IS NOT NULL AND attempts=1"
                    ).fetchone()[0]
                    == 2
                    and all(
                        b["reported"]
                        and b["thread"]
                        and not b["delivery_error"]
                        and all(
                            r["status"] in ("failed", "retry", "checked") for r in q.jobs(d, b["id"])
                        )
                        for b in bs
                    )
                ):
                    break
                time.sleep(0.25)
            assert len(bs) == 2
            for i, b in enumerate(bs):
                k = b["id"]
                lines = [json.loads(x) for x in (e.STATE / (k + ".out")).read_text().splitlines()]
                assert (e.STATE / (b["message"] + ".ack")).exists()
                assert d.execute("SELECT sent FROM receipts WHERE batch=?", (k,)).fetchone()[0]
                assert len(lines) == 1 and lines[0][0] == "omt_om_fixture" + str(i), lines
                assert b["dry"]
                rows = q.jobs(d, k)
                assert rows[0]["app"] == app
                if expected == "open":
                    assert "已有 PR" in rows[0]["detail"], b["reported"]
                elif expected == "closed":
                    assert rows[0]["status"] == "checked", b["reported"]
                else:
                    raise ValueError("pass open or closed for the sample PR")
                if i:
                    assert "来源没有" in rows[1]["detail"], b["reported"]
                print(b["reported"])
                assert len(q.jobs(d, k)) == i + 1
                assert all(not r["rev"] for r in q.jobs(d, k))
                ids.append(k)
                source.thread_id = b["thread"]
                sessions.append(build_session_key(source))
                print(
                    k, b["thread"], "1 reaction", len(lines), "thread replies", len(q.jobs(d, k)), "apps"
                )
            assert len(set(ids)) == len(set(sessions)) == 2
            print("elapsed", round(time.monotonic() - clock, 2))


if __name__ == "__main__":
    smoke(sys.argv[1], sys.argv[2])
