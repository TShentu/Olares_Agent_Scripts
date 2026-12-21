"""Compile owner corrections into bounded examples, separate from the versioned rules."""

import os
import re
from contextlib import closing

import engine as e
import plugin
import proposals
import tasks as q


def render(d):
    base = (e.ROOT / "SKILL.md").read_text().rstrip()
    target = plugin.HOME / "skills/tori-promote/SKILL.md"
    groups = {}
    for phrase, intent in d.execute("SELECT phrase,intent FROM corrections ORDER BY stamp DESC LIMIT 6"):
        groups.setdefault(intent, []).append("「" + phrase + "」")
    lines = [base]
    if groups:
        lines += ["", "## 用语示例（不授予提交权限）", ""]
        for intent, phrases in sorted(groups.items()):
            lines.append("- " + "、".join(phrases) + " → " + plugin.INTENTS[intent])
    text = "\n".join(lines) + "\n"
    if target.exists() and target.read_text() == text:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = target.with_suffix(".new")
    stage.write_text(text)
    os.replace(stage, target)
    return True


def learn(p):
    a = p["args"]
    if not isinstance(a, dict) or set(a) != {"phrase", "intent", "reply"}:
        raise e.Stop("需要本轮原话、短语和纠正后的含义。")
    phrase, intent, reply = a["phrase"], a["intent"], a["reply"]
    if not (
        all(isinstance(x, str) for x in (phrase, intent, reply))
        and intent in plugin.INTENTS
        and re.fullmatch(r"[一-鿿A-Za-z0-9 ]{2,16}", phrase)
        and phrase == phrase.strip()
        and phrase in reply
        and phrase != reply.strip()
    ):
        raise e.Stop("未记录，请在本轮明确短语及含义。")
    with closing(q.db()) as d:
        d.execute("BEGIN IMMEDIATE")
        ev = proposals.inbound(d, p)
        if ev["decision"] != plugin.app_fingerprint(ev["message"], reply.strip()):
            raise e.Stop("未能核对本轮纠偏原话。")
        # A correction must not also be usable as an approval.
        d.execute(
            "UPDATE inbound SET candidate=NULL, decision='',stamp=0 WHERE message=?", (ev["message"],)
        )
        if intent == "forget":
            d.execute("DELETE FROM corrections WHERE phrase=?", (phrase,))
        else:
            d.execute(
                """INSERT INTO corrections VALUES(?,?,?)
                         ON CONFLICT(phrase) DO UPDATE SET intent=excluded.intent,stamp=excluded.stamp
                         WHERE excluded.stamp>corrections.stamp""",
                (phrase, intent, ev["stamp"]),
            )
        render(d)
        d.commit()
    return "已移除这条用语。" if intent == "forget" else "已记录纠偏，未提交。"


def review():
    with closing(q.db()) as d:
        d.execute("BEGIN IMMEDIATE")
        d.execute(
            "DELETE FROM corrections WHERE phrase NOT IN (SELECT phrase FROM corrections ORDER BY stamp DESC LIMIT 6)"
        )
        changed = render(d)
        d.commit()
        return changed


if __name__ == "__main__":
    if review():
        print("Tori 晋级用语已整理。")
