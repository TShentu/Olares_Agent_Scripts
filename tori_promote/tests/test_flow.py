"""Offline: real git repositories and child processes, local GitHub/Feishu substitutes."""

import json
from contextlib import closing
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine as e
import tasks as q
import tori


class Integration(unittest.TestCase):
    def test_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for f in ("engine.py", "tasks.py", "tori.py"):
                shutil.copyfile(Path(__file__).resolve().parents[1] / f, base / f)
            gh = base / "gh"
            gh.write_text("""#!/usr/bin/env python3
import sys,json,os
from pathlib import Path
path=sys.argv[4]
if path=="user":
    print('{"login":"fixture"}')
elif "--input" in sys.argv:
    spec=json.load(sys.stdin)
    app=spec["head"].split("/")[2]
    Path(os.environ["HOME"],app+".json").write_text(json.dumps(spec))
    print(json.dumps({"number":1,"state":"open","html_url":"https://example.invalid/"+app}))
else:
    print("[]")
""")
            gh.chmod(0o700)
            (base / "npm-global/bin").mkdir(parents=True)
            (base / "npm-global/bin/gh").symlink_to(gh)
            conf = {
                "login": "fixture",
                "repos": {
                    "test": {"repo": "org/test", "branch": "main"},
                    "preview": {"repo": "org/preview", "branch": "main", "fork": "fixture/preview"},
                },
            }
            (base / "repos.json").write_text(json.dumps(conf))
            (base / ".gitconfig").write_text(
                "[user]\n name=Fixture\n email=fixture@example.invalid\n"
                f'[url "{base.as_uri()}/"]\n insteadOf = https://github.com/\n'
            )

            def git(repo, *argv):
                return subprocess.check_output(["git", "-C", str(repo), *argv], text=True).strip()

            env = {
                "PATH": tmp + os.pathsep + os.environ["PATH"],
                "HOME": tmp,
                "HERMES_HOME": tmp,
                "GH_CONFIG_DIR": tmp,
                "XDG_CONFIG_HOME": tmp,
            }
            with (
                patch.dict(os.environ, env),
                patch.object(e, "ROOT", base),
                patch.object(e, "STATE", base / "state"),
                patch.object(e, "CACHE", base / "state/cache.git"),
            ):
                for name, apps in [
                    ("org/test", {"alpha": "1.0.0", "beta": "2.0.0", "same": "1.0.0"}),
                    ("org/preview", {"beta": "1.0.0", "same": "1.0.0"}),
                    ("fixture/preview", {}),
                ]:
                    repo = base / (name + ".git")
                    repo.mkdir(parents=True)
                    git(repo, "init", "-q", "-b", "main")
                    for app, v in apps.items():
                        (repo / app).mkdir()
                        (repo / app / "Chart.yaml").write_text("version: " + v)
                    git(repo, "add", ".")
                    git(repo, "commit", "-q", "--allow-empty", "-m", "test")
                git(
                    base / "fixture/preview.git",
                    "fetch",
                    "-q",
                    str(base / "org/preview.git"),
                    "refs/heads/main:refs/heads/upstream",
                )
                k, _ = q.enqueue("--batch alpha beta same beta missing", "om_batch", "group", "user")
                with (
                    patch.object(tori, "child", side_effect=lambda b: q.process(b["id"])),
                    patch.object(tori, "reply", return_value="omt_fixture") as send,
                ):
                    tori.worker(k)
                    tori.worker(k)
                    self.assertEqual(send.call_count, 2)
                with closing(q.db()) as d:
                    rows = q.jobs(d, k)
                    self.assertEqual(
                        [r["status"] for r in rows],
                        ["confirming", "confirming", "failed", "failed"],
                        tori.report(d, k),
                    )
                    self.assertEqual(q.batch(d, k)["thread"], "omt_fixture")
                    self.assertFalse((base / (k + ".json")).exists())
                    self.assertTrue(all(r["link"] for r in rows[:2]))
                    d.execute("UPDATE jobs SET updated=0")
                    with (
                        patch.object(
                            e,
                            "api",
                            side_effect=[
                                dict(number=1, state=state, html_url=r["link"])
                                for r, state in zip(rows, ["open", "closed"])
                            ],
                        ) as api,
                        patch.object(tori, "reply", return_value="omt_fixture") as reply,
                        patch.object(tori, "child") as child,
                    ):
                        tori.worker(k)
                        tori.worker(k)
                        self.assertEqual(
                            [r["status"] for r in q.jobs(d, k)], ["done", "closed", "failed", "failed"]
                        )
                        self.assertEqual(api.call_count, 2)
                        reply.assert_called_once()
                        child.assert_not_called()
                for app in ("alpha", "beta"):
                    spec = json.loads((base / (app + ".json")).read_text())
                    self.assertTrue(spec["draft"])
                    ref = spec["head"].split(":")[1]
                    paths = git(base / "fixture/preview.git", "diff", "--name-only", ref + "^", ref)
                    self.assertEqual(paths, app + "/Chart.yaml")
                self.assertFalse((base / "same.json").exists())
                self.assertFalse((base / "missing.json").exists())
