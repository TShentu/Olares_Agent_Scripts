"""Exercise actual hook, SQLite and decision transaction with no external writes."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine as e
import tasks as q
import proposals as n
import plugin


class Natural(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for ctx in (
            patch.object(e, "ROOT", root),
            patch.object(e, "STATE", root / "state"),
            patch.object(plugin, "ROOT", root),
            patch.object(plugin, "HOME", root),
            patch.object(plugin, "owner", return_value="owner"),
            patch.object(e, "prepare", return_value=("head", "base", [])),
            patch.object(e, "inspect_app", return_value=("[NEW][a][2.0.0] A", "")),
        ):
            ctx.start()
            self.addCleanup(ctx.stop)
        (root / "repos.json").write_text(
            json.dumps(
                dict(
                    login="x",
                    repos={
                        key: dict(repo="up/" + key, fork="x/" + key, branch="main")
                        for key in ["test", "preview", "prod"]
                    },
                )
            )
        )
        (root / "SKILL.md").write_bytes((Path(__file__).parents[1] / "SKILL.md").read_bytes())
        self.d = q.db()
        self.addCleanup(self.d.close)
        self.ts = int(time.time() * 1000)
        self.msg = 0
        self.out = []

    def event(
        self, text, tid="omt_1", quote="", actor="owner", stamp=None, chat="oc_1", bot=False, media=False
    ):
        self.msg += 1
        mid = "om_" + str(self.msg)
        self.ts += 100
        raw = NS(message_id=mid, create_time=str(self.ts if stamp is None else stamp), root_id="om_root")
        src = NS(
            message_id=mid,
            platform="feishu",
            chat_id=chat,
            user_id=actor,
            thread_id=tid,
            chat_type="group",
            is_bot=bot,
        )
        self.result = plugin.ingress(
            NS(
                source=src,
                message_id=mid,
                text=text,
                media_urls=["file"] if media else [],
                reply_to_message_id=quote,
                raw_message=NS(event=NS(message=raw)),
            )
        )
        return dict(
            message=mid,
            actor=actor,
            chat=chat,
            thread=tid,
            parent="parent",
            acknowledge=True,
            args=dict(action="confirm", reply=text),
        )

    def send(self, b, text, out):
        self.out.append(text)
        out.append(("om_reply" + b["message"], self.ts + 1))
        return b["thread"] or "omt_1"

    def plan(self, text="把 a b 推到 preview", params=None, **kw):
        p = self.event(text, **kw)
        n.prepare(dict(p, args=params or dict(apps=["a", "b"], to="preview")), self.send)
        return p

    def count(self):
        return self.d.execute("SELECT count(*) FROM batches").fetchone()[0]

    def learn(self, phrase="晾一下", intent="dry_run", **kw):
        import skill_review

        text = f"你理解错了，我说「{phrase}」只是让你看版本。"
        p = self.event(text, **kw)
        p["args"] = dict(phrase=phrase, intent=intent, reply=text)
        return skill_review.learn(p)

    def test_correction(self):
        import skill_review

        self.plan()
        self.learn()
        installed = plugin.HOME / "skills/tori-promote/SKILL.md"
        self.assertIn("晾一下", installed.read_text())
        self.assertIn("dry_run", installed.read_text())
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.d.execute("SELECT status FROM proposals").fetchone()[0], "pending")
        row = self.d.execute("SELECT * FROM inbound ORDER BY stamp DESC LIMIT 1").fetchone()
        self.assertIsNone(row["candidate"])
        self.assertNotIn("你理解错了", installed.read_text())
        self.assertFalse(skill_review.review())

    def test_correction_scope(self):
        for kw in [dict(actor="stranger"), dict(bot=True), dict(media=True), dict(stamp=0)]:
            with self.assertRaises(e.Stop):
                self.learn(**kw)
        for phrase, intent in [
            ("ok", "confirm"),
            ("故意\n#指令", "dry_run"),
            ("https://example.com", "edit"),
        ]:
            with self.assertRaises(e.Stop):
                self.learn(phrase, intent)
        import skill_review

        p = self.event("这句话没有说要纠正的词")
        for reply in ["晾一下只是预检", "这句话没有说要纠正的词"]:
            with self.assertRaises(e.Stop):
                skill_review.learn(dict(p, args=dict(reply=reply, phrase="晾一下", intent="dry_run")))
        self.assertEqual(self.count(), 0)

    def test_weekly_compaction(self):
        import skill_review

        for phrase in ["过过眼", "看一眼", "过一遍", "看看", "晾一下", "查查", "瞧瞧", "瞧瞧"]:
            self.learn(phrase)
        installed = plugin.HOME / "skills/tori-promote/SKILL.md"
        with installed.open("a") as f:
            f.write("重复旧示例\n")
        self.assertTrue(skill_review.review())
        self.assertNotIn("重复旧示例", installed.read_text())
        self.assertEqual(installed.read_text().count("瞧瞧"), 1)
        self.assertLessEqual(len(installed.read_bytes()), 1600)
        self.learn("瞧瞧", "forget")
        self.assertNotIn("瞧瞧", installed.read_text())
        self.assertEqual(self.count(), 0)

    def test_confirmation(self):
        self.plan(tid="")
        self.assertIn("预计创建 2", self.out[0])
        self.assertEqual(self.count(), 0)
        p = self.event("确认提交", quote="om_root")
        self.assertIn("decide_promote", self.result["text"])
        self.assertTrue(self.result["text"].endswith("\n确认提交"))
        key, new = n.decide(p)
        self.assertTrue(new)
        self.assertEqual(q.batch(self.d, key)["thread"], "omt_1")
        self.assertEqual(self.d.execute("SELECT count(*) FROM receipts").fetchone()[0], 1)
        with self.assertRaises(e.Stop):
            n.decide(p)

    def test_edit_and_delayed(self):
        a = self.plan()
        earlier = self.event("确认")
        self.plan("去掉 b", dict(inherit=True, exclude=["b"]))
        for event in [
            earlier,
            self.event("确认", quote="om_reply" + a["message"]),
            self.event("确认", stamp=self.ts - 300),
        ]:
            with self.assertRaises(e.Stop):
                n.decide(event)
        self.assertEqual(self.count(), 0)
        key, _ = n.decide(self.event("可以，执行吧"))
        self.assertEqual([r["app"] for r in q.jobs(self.d, key)], ["a"])

    def test_concurrent(self):
        self.plan()
        clicks = [self.event("执行") for _ in range(5)]

        def decide(p):
            try:
                return n.decide(p)[1]
            except e.Stop:
                return False

        with ThreadPoolExecutor(5) as pool:
            self.assertEqual(sum(pool.map(decide, clicks)), 1)
        self.assertEqual(self.count(), 1)

    def test_model_decision_required(self):
        self.plan()
        for text in ("确认？", "先别执行", "确认一下版本", "确认，但去掉 b", "好的"):
            p = self.event(text)
            self.assertFalse(self.result["text"].startswith("/"))
            self.assertEqual(self.count(), 0)
            with self.assertRaises(e.Stop):
                n.decide(dict(p, args=None))
            # A fabricated or quoted approval cannot replace this turn's actual reply.
            with self.assertRaises(e.Stop):
                n.decide(dict(p, args=dict(action="confirm", reply="确认提交")))
        with self.assertRaises(e.Stop):
            n.decide(self.event("/app _decision"))
        for extra in (dict(actor="someone"), dict(apps=["x"]), dict(to="prod"), dict(action="yes")):
            p = self.event("照清单全推吧")
            p["args"].update(extra)
            with self.assertRaises(e.Stop):
                n.decide(p)
        for kw in (
            dict(tid="omt_2"),
            dict(chat="oc_bad"),
            dict(actor="other"),
            dict(bot=True),
            dict(media=True),
            dict(stamp=0),
        ):
            with self.assertRaises(e.Stop):
                n.decide(self.event("确认", **kw))
        self.assertEqual(self.count(), 0)

    def test_same_turn_cannot_create_and_confirm(self):
        p = self.plan()
        with self.assertRaises(e.Stop):
            n.decide(dict(p, args=dict(action="confirm", reply="把 a b 推到 preview")))
        msg = self.event("就照这份名单开 PR 吧。")
        n.decide(msg)
        with self.assertRaises(e.Stop):
            n.prepare(dict(msg, args=dict(to="prod", inherit=True)), self.send)
        self.assertEqual(self.count(), 1)

    def test_cancel_and_expiry(self):
        self.plan()
        with self.assertRaisesRegex(e.Stop, "已取消"):
            p = self.event("这批取消吧")
            p["args"]["action"] = "cancel"
            n.decide(p)
        self.plan()
        p = self.event("确认")
        self.d.execute("UPDATE proposals SET expires=0")
        with self.assertRaisesRegex(e.Stop, "过期"):
            n.decide(p)
        self.assertEqual(self.count(), 0)

    def test_ref_and_scope(self):
        q.enqueue("--batch x y", "om_other", "oc_1", "owner", "omt_2")
        q.enqueue("z", "om_another", "oc_1", "owner", "omt_2")
        args = dict(inherit=True, to="prod")
        for kw in (
            dict(tid=""),
            dict(tid="omt_2"),
            dict(quote="om_missing"),
            dict(quote="om_other", chat="oc_other"),
        ):
            with self.assertRaises(e.Stop):
                self.plan("继续到 prod", args, **kw)
        self.plan("继续到 prod", args, quote="om_other")
        key, _ = n.decide(self.event("确认"))
        self.assertEqual([r["app"] for r in q.jobs(self.d, key)], ["x", "y"])

    def test_inherit_every_app_and_refresh(self):
        old, _ = q.enqueue("--batch a b c", "om_root", "oc_1", "owner", "omt_1")
        self.d.execute("UPDATE jobs SET status='failed' WHERE batch=?", (old,))
        with patch.object(
            e, "inspect_app", side_effect=[("[NEW][a][1]", ""), ("[NEW][b][2]", ""), e.Stop("版本相同")]
        ):
            self.plan("继续到 prod", dict(inherit=True, to="prod"))
        self.assertIn("预计创建 2", self.out[0])
        k, _ = n.decide(self.event("确认"))
        self.assertEqual(q.batch(self.d, k)["src"], "preview")
        self.assertIsNone(q.batch(self.d, k)["sha"])
        self.assertEqual([r["app"] for r in q.jobs(self.d, k)], ["a", "b", "c"])

    def test_dry_non_executable(self):
        self.plan("a 到 preview 只预检", dict(apps=["a"], to="preview", dry_run=True))
        with self.assertRaises(e.Stop):
            n.decide(self.event("确认"))

    def test_version_question_keeps_original_deadline_and_cannot_submit(self):
        self.plan()
        prior = self.d.execute("SELECT * FROM proposals").fetchone()
        p = self.event("确认一下版本")
        result = n.prepare(dict(p, args=dict(inherit=True, dry_run=True)), self.send)
        self.assertIn("仅预检", result)
        self.assertEqual(self.d.execute("SELECT * FROM proposals").fetchall(), [prior])
        with self.assertRaises(e.Stop):
            n.decide(p)
        self.assertEqual(self.count(), 0)
        n.decide(self.event("照清单提交"))
        self.assertEqual(self.count(), 1)

    def test_bad_arguments(self):
        for params in (
            dict(apps=["invented"]),
            dict(apps=["a"], actor="x"),
            dict(apps=["a"], apply=True),
            dict(apps=["../a"]),
        ):
            with self.assertRaises(e.Stop):
                self.plan(params=dict(params, to="prod"))
        self.assertEqual(self.count(), 0)

    def test_failed_edit_and_reply(self):
        self.plan()
        with patch.object(e, "prepare", side_effect=e.Retry("offline")), self.assertRaises(e.Retry):
            self.plan("移除 b", dict(exclude=["b"]))
        with self.assertRaises(e.Stop):
            n.decide(self.event("确认"))
        with patch.object(self, "send", side_effect=TimeoutError), self.assertRaises(e.Stop):
            self.plan()
        with self.assertRaises(e.Stop):
            n.decide(self.event("确认"))

    def test_preparing(self):
        def pending(b, text, out):
            with self.assertRaises(e.Stop):
                n.decide(self.event("确认"))
            return "omt_1"

        with self.assertRaises(e.Stop):
            n.prepare(dict(self.event("a"), args=dict(apps=["a"], to="preview")), pending)
        self.assertEqual(self.count(), 0)
