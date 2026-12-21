import json
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine as e
import tasks as q
import tori
import plugin


class Cases(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        for name, v in (
            ("ROOT", self.path),
            ("STATE", self.path / "state"),
            ("CACHE", self.path / "cache.git"),
        ):
            p = patch.object(e, name, v)
            p.start()
            self.addCleanup(p.stop)
        self.cfg = dict(
            login="bot",
            repos=dict(
                test=dict(repo="org/a", branch="main"),
                preview=dict(repo="org/b", branch="main", fork="bot/b"),
            ),
        )
        (self.path / "repos.json").write_text(json.dumps(self.cfg))
        self.d = q.db()
        self.addCleanup(self.d.close)
        self.key, _ = q.enqueue("sample", "m1", "chat", "owner")
        self.d.execute("UPDATE batches SET sha='s' WHERE id=?", (self.key,))
        self.b = q.batch(self.d, self.key)
        self.pr = dict(
            number=4,
            html_url="https://github.com/org/b/pull/4",
            state="open",
            title="[NEW][sample][1.0.0]",
            base={"ref": "main"},
            head=dict(ref="tori/promote/sample/" + self.key, repo=dict(full_name="bot/b")),
        )

    def row(self):
        return q.jobs(self.d, self.key)[0]

    def test_route(self):
        self.assertEqual(e.route(self.cfg, "test"), "preview")
        with self.assertRaises(e.Stop):
            e.route(self.cfg, "preview")
        self.cfg["repos"]["prod"] = dict(repo="org/c", fork="bot/c", branch="main")
        self.assertEqual(e.route(self.cfg, "preview"), "prod")
        self.assertEqual(q.request("--batch a b")[0], "test")
        self.assertEqual(q.request("a --from preview")[0], "preview")

    def test_batch_dedup(self):
        key, _ = q.enqueue("--batch a,b a，c\nb", "m2", "chat")
        self.assertEqual([r["app"] for r in q.jobs(self.d, key)], ["a", "b", "c"])
        self.assertEqual(q.enqueue("sample", "m1", "chat"), (self.key, False))

    def test_haro_args(self):
        self.assertEqual(
            q.request('--from test --batch\nabc\ndef,abc --dry-run --title "fix image"'),
            ("test", True, ["abc", "def"], "fix image", None),
        )
        for raw in ("a b", "a --apply --dry-run", "--batch", "a --actor user", "--batch a --force"):
            with self.assertRaises(e.Stop):
                q.request(raw)

    def test_untrusted(self):
        for text in [
            "..",
            "a/evil",
            "$foo",
            "x ;",
            "a --from prod",
            "--force",
            "--apps",
            "",
            "/tmp/keys",
        ]:
            with self.assertRaises(e.Stop):
                q.request(text)

    def test_description_option(self):
        key, _ = q.enqueue(
            'sample --title "Short title" --description "Line one\n\n- More details"', "body"
        )
        self.assertEqual(q.batch(self.d, key)["description"], "Line one\n\n- More details")
        self.assertEqual(q.jobs(self.d, key)[0]["title"], "Short title")
        self.assertEqual(q.request('sample --description ""')[-1], "")
        for text in (
            "sample --description",
            "sample --description --dry-run",
            "sample --description x --description y",
        ):
            with self.assertRaises(e.Stop):
                q.request(text)

    def test_exact_body(self):
        self.assertEqual(
            e.pr_body("Dify Shared", "Line 1\n\n- Line 2"),
            "### App Title\n\nDify Shared\n\n### Description\n\nLine 1\n\n- Line 2\n\n"
            "### Statement\n\n- I have tested this application to ensure it is compatible with the "
            "Olares OS version stated in the `OlaresManifest.yaml`",
        )

    def test_manifest_fields(self):
        raw = (
            "metadata:\n  title: 'Dify Shared'\nentrances:\n  title: Dify\n"
            "spec:\n  upgradeDescription: |\n    First\n\n    - Second\n  version: 1\n{{- end }}"
        )
        self.assertEqual(e.manifest_field(raw, "metadata", "title"), "Dify Shared")
        self.assertEqual(e.manifest_field(raw, "spec", "upgradeDescription"), "First\n\n- Second")
        raw = "metadata:\n  title: [\nspec:\n  upgradeDescription: OK"
        self.assertEqual(e.manifest_field(raw, "metadata", "title"), "")
        self.assertEqual(e.manifest_field(raw, "spec", "upgradeDescription"), "OK")
        self.assertEqual(e.manifest_field("spec:\n  version: 1", "spec", "upgradeDescription"), "")

    def test_unreadable_manifest_does_not_block(self):
        src = self.make_ref("2.0.0", "OlaresManifest.yaml")
        dst = self.make_ref("1.0.0", "active")
        git = e.git

        def unreadable(*args, **kw):
            if args == ("show", src + ":sample/OlaresManifest.yaml"):
                self.assertFalse(kw["again"])
                raise e.Stop("unreadable")
            return git(*args, **kw)

        with patch.object(e, "git", side_effect=unreadable):
            for custom in (None, "Provided"):
                title, body = e.inspect_app(src, dst, "sample", description=custom)
                self.assertTrue(title.startswith("[UPDATE]"))
                self.assertEqual(body, e.pr_body("", custom or ""))

    def test_semver(self):
        self.assertLess(e.version("1.9.9"), e.version("1.10.1"))
        self.assertLess(e.version("1.2.0-rc.2"), e.version("1.2.0-rc.10"))
        self.assertLess(e.version("1.2.0-rc.2"), e.version("1.2.0"))
        self.assertEqual(e.version("1.0.0+x"), e.version("1.0.0"))

    def make_ref(self, ver, extra):
        if not e.CACHE.exists():
            subprocess.run(["git", "init", "--bare", "-q", str(e.CACHE)], check=True)

        def blob(s):
            return e.git("hash-object", "-w", "--stdin", data=s.encode())

        def tree(entries):
            return e.git(
                "mktree", data="".join(f"{kind} {sha}\t{name}\n" for kind, sha, name in entries).encode()
            )

        app = tree(
            [
                ("100644 blob", blob("version: " + ver), "Chart.yaml"),
                ("100755 blob", blob("x"), extra),
            ]
        )
        root = tree([("040000 tree", app, "sample"), ("100644 blob", blob(ver), "README")])
        return e.git("commit-tree", root, "-m", "fixture")

    def test_git_snapshot(self):
        a, b = self.make_ref("2.0.1", "new"), self.make_ref("1.0.0", "remove")
        title, _ = e.inspect_app(a, b, "sample")
        self.assertIn("[UPDATE]", title)
        rev = e.snapshot(a, b, "sample", title)
        self.assertEqual(e.git("rev-parse", a + ":sample"), e.git("rev-parse", rev + ":sample"))
        self.assertEqual(e.git("rev-parse", b + ":README"), e.git("rev-parse", rev + ":README"))
        for src, dst, msg in [(a, a, "版本相同"), (b, a, "目标版本更高")]:
            with self.assertRaisesRegex(e.Stop, msg):
                e.inspect_app(src, dst, "sample")

    def test_status_guards(self):
        on = self.make_ref("1.0.0", "active")
        off = self.make_ref("1.0.0", ".suspend")
        newer = self.make_ref("2.0.0", ".suspend")
        empty = e.git("mktree", data=b"")
        for src, dst, error in [
            (on, off, "版本相同"),
            (off, on, "版本相同"),
            (on, newer, "目标版本更高"),
            (off, empty, "无法下架"),
            (self.make_ref("2.0.0", ".remove"), on, "不支持 REMOVE"),
        ]:
            with self.assertRaisesRegex(e.Stop, error):
                e.inspect_app(src, dst, "sample")
        self.assertEqual(
            e.inspect_app(newer, off, "sample", brief=True), ("[SUSPEND][sample][2.0.0]", "")
        )

    def test_single_resume_dry_run(self):
        src = self.make_ref("2.0.0", "active")
        target = self.make_ref("1.0.0", ".suspend")
        key, _ = q.enqueue('sample --dry-run --title "Fix image"', "dry")
        b = dict(q.batch(self.d, key), sha=src)
        with patch.object(e, "snapshot") as snapshot:
            q.submit(self.d, b, q.jobs(self.d, key)[0], {}, target, [])
            snapshot.assert_not_called()
        self.assertEqual(
            q.jobs(self.d, key)[0]["detail"], "[UPDATE][sample][2.0.0] Resume sample - Fix image"
        )

    def submit(self, opened=None):
        q.submit(
            self.d,
            self.b,
            self.row(),
            self.cfg["repos"]["preview"],
            "base",
            opened or [],
        )

    def test_duplicate(self):
        with patch.object(e, "push") as push, self.assertRaisesRegex(e.Stop, "已有 PR"):
            self.submit([self.pr])
        push.assert_not_called()

    def test_lost_post(self):
        with (
            patch.object(e, "inspect_app", return_value=("title", "body")),
            patch.object(e, "snapshot", return_value="rev"),
            patch.object(e, "push") as push,
            patch.object(e, "create", side_effect=e.Retry("timeout")) as post,
        ):
            with self.assertRaises(e.Retry):
                self.submit()
            with patch.object(e, "api", return_value=[self.pr]):
                self.submit()
            self.assertEqual(self.row()["status"], "confirming")
            push.assert_called_once()
            post.assert_called_once()

    def test_lost_push(self):
        with (
            patch.object(e, "inspect_app", return_value=("title", "body")),
            patch.object(e, "snapshot", return_value="rev"),
            patch.object(e, "push", side_effect=e.Retry("timeout")),
            patch.object(e, "remote", return_value="rev"),
            patch.object(e, "create", return_value=self.pr) as post,
        ):
            self.submit()
            post.assert_called_once()
        self.assertEqual(self.row()["pr"], 4)

    def test_offline_before_lock(self):
        with patch.object(e, "api", side_effect=e.Retry("offline")), patch.object(e, "fetch") as fetch:
            with self.assertRaises(e.Retry):
                e.prepare(self.cfg, "test", "preview", None)
            fetch.assert_not_called()

    def test_notification_recovery(self):
        with patch.object(tori, "reply", side_effect=[TimeoutError(), "omt_2"]) as post:
            tori.notify(self.key)
            self.assertTrue(q.batch(self.d, self.key)["delivery_error"])
            tori.notify(self.key)
            tori.notify(self.key)
            self.assertEqual(post.call_count, 2)
            self.assertIsNone(q.batch(self.d, self.key)["delivery_error"])

    def test_connectivity(self):
        with patch.object(e, "prepare", side_effect=e.Retry("网络中断")):
            for expected in ["retry", "retry", "failed"]:
                q.process(self.key)
                self.assertEqual(self.row()["status"], expected)
        self.assertIn("网络中断", self.row()["detail"])

    def check_confirmation(self, result, expected):
        q.complete(self.d, self.key, "sample", self.pr)

        def dispatch(op, key, detached):
            self.assertEqual(op, "worker")
            tori.worker(key)

        with (
            patch.object(e, "api", side_effect=[result]) as api,
            patch.object(q, "spawn", side_effect=dispatch) as spawn,
            patch.object(tori, "child") as child,
            patch.object(tori, "reply", return_value="omt_1") as reply,
        ):
            tori.notify(self.key)
            tori.heartbeat()
            api.assert_not_called()
            spawn.assert_not_called()
            self.d.execute("UPDATE jobs SET updated=0")
            tori.heartbeat()
            self.assertEqual(self.row()["status"], expected)
            self.d.execute("UPDATE jobs SET updated=0")
            tori.heartbeat()
            tori.heartbeat()
            api.assert_called_once_with("repos/org/b/pulls/4", again=False)
            self.assertEqual(reply.call_count, 1 if expected == "done" else 2)
            spawn.assert_called_once()
            child.assert_not_called()
            self.assertIsNone(q.batch(self.d, self.key)["delivery_error"])

    def test_confirm_open_once(self):
        self.check_confirmation(dict(self.pr, draft=False), "done")

    def test_confirm_draft_once(self):
        self.check_confirmation(dict(self.pr, draft=True, mergeable=None), "done")

    def test_bot_closed(self):
        self.check_confirmation(dict(self.pr, state="closed"), "closed")

    def test_confirm_conflict(self):
        self.check_confirmation(dict(self.pr, mergeable=False), "abnormal")

    def test_confirm_timeout_terminal(self):
        self.check_confirmation(e.Retry("timeout"), "unconfirmed")

    def test_confirm_bad_response(self):
        self.check_confirmation(dict(self.pr, html_url="other"), "unconfirmed")

    def test_no_legacy_pr_monitoring(self):
        with patch.object(e, "api") as api, patch.object(q, "spawn") as spawn:
            for status in ("ready", "open", "closed", "merged"):
                self.d.execute("UPDATE jobs SET updated=0,status=?,pr=306", (status,))
                self.d.execute("UPDATE batches SET reported='already delivered',delivery_error=NULL")
                tori.heartbeat()
            api.assert_not_called()
            spawn.assert_not_called()

    def test_thread_isolation(self):
        key, _ = q.enqueue("--batch a b", "m3", "chat", "owner")
        with patch.object(tori, "reply", side_effect=lambda b, text: "omt_" + b["message"]) as post:
            for k in (key, self.key, key):
                tori.notify(k)
            self.assertEqual(post.call_count, 2)
            self.assertNotEqual(q.batch(self.d, key)["thread"], q.batch(self.d, self.key)["thread"])

    def test_only_new_group_requests(self):
        q.enqueue("sample", "m1", "chat", acknowledge=True)
        q.enqueue("sample", "dm", "chat", thread="dm", acknowledge=True)
        q.enqueue("sample", "cli")
        with self.assertRaises(e.Stop):
            q.enqueue("--batch", "bad", "chat", acknowledge=True)
        self.assertEqual(self.d.execute("SELECT count(*) FROM receipts").fetchone()[0], 0)
        key, _ = q.enqueue("--batch a b", "om_b", "chat", acknowledge=True)
        self.assertEqual(q.enqueue("--batch a b", "om_b", "chat", acknowledge=True), (key, False))
        self.assertEqual(self.d.execute("SELECT count(*) FROM receipts").fetchone()[0], 1)
        with patch.object(
            tori,
            "feishu_client",
            return_value=(
                unittest.mock.Mock(return_value={"data": {"reaction_id": "ok"}}),
                "token",
                "app",
            ),
        ) as client:
            tori.receipt(key)
            tori.receipt(key)
            client.return_value[0].assert_called_once_with(
                "im/v1/messages/om_b/reactions", {"reaction_type": {"emoji_type": "Get"}}, "token"
            )

    def test_lost_receipt(self):
        key, _ = q.enqueue("a", "om_a", "chat", acknowledge=True)

        def page(app, more):
            return {
                "data": {
                    "items": [
                        {
                            "operator": {"operator_id": app, "operator_type": "app"},
                            "reaction_type": {"emoji_type": "Get"},
                        }
                    ],
                    "has_more": more,
                    "page_token": "a/b",
                }
            }

        with patch.object(
            tori,
            "feishu_client",
            return_value=(
                unittest.mock.Mock(
                    side_effect=[TimeoutError(), page("other", True), page("bot", False)]
                ),
                "token",
                "bot",
            ),
        ) as client:
            tori.receipt(key)
            self.assertEqual(self.d.execute("SELECT error FROM receipts").fetchone()[0], "TimeoutError")
            tori.receipt(key)
            tori.receipt(key)
            row = self.d.execute("SELECT * FROM receipts").fetchone()
            self.assertTrue(row["sent"])
            self.assertEqual(row["attempts"], 2)
            self.assertIsNone(row["error"])
            calls = client.return_value[0].call_args_list
            self.assertEqual(len(calls), 3)
            self.assertTrue(calls[-1].args[0].endswith("page_token=a%2Fb"))
            self.assertEqual(q.jobs(self.d, key)[0]["tries"], 0)

    def test_receipt_heartbeat_limit(self):
        key, _ = q.enqueue("a", "om_3", "chat", acknowledge=True)
        self.d.execute("UPDATE batches SET reported='delivered'")
        self.d.execute("UPDATE jobs SET status='failed'")
        self.d.execute("UPDATE batches SET delivery_error=NULL")
        with (
            patch.object(tori, "react", side_effect=TimeoutError()) as react,
            patch.object(q, "spawn") as spawn,
        ):
            tori.receipt(key)
            tori.heartbeat()
            spawn.assert_called_once_with("receipt", key, detached=True)
            for _ in range(3):
                tori.receipt(key)
            tori.heartbeat()
            self.assertEqual(react.call_count, 3)
            self.assertEqual(spawn.call_count, 1)

    def test_plugin_gate(self):
        s = types.SimpleNamespace(
            user_id="stranger",
            chat_type="group",
            chat_id="group",
            thread_id=None,
            is_bot=False,
            message_id="om_msg",
        )
        with (
            patch.object(plugin, "owner", return_value="owner"),
            patch.object(plugin.subprocess, "run") as run,
        ):
            self.assertIn("仅限", plugin.app("promote sample", source=s, platform="feishu"))
            run.assert_not_called()
            s.user_id = "owner"
            run.return_value = types.SimpleNamespace(returncode=0, stdout="")
            self.assertIsNone(plugin.app("promote sample", source=s, platform="feishu"))
            self.assertEqual(json.loads(run.call_args.kwargs["input"])["message"], "om_msg")
            self.assertTrue(json.loads(run.call_args.kwargs["input"])["acknowledge"])
            s.chat_type = "dm"
            plugin.app("promote sample", source=s, platform="feishu")
            self.assertFalse(json.loads(run.call_args.kwargs["input"])["acknowledge"])


if __name__ == "__main__":
    unittest.main()
