"""Run inside Hermes. Isolated queue and fake Feishu. Only GitHub reads are allowed."""

import argparse
import asyncio
from contextlib import closing
from pathlib import Path
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace as NS
from unittest.mock import patch

from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource, Platform, build_session_key
from gateway.session_context import set_session_vars, clear_session_vars

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
import engine as e  # noqa:E402
import tasks as q  # noqa:E402
import plugin  # noqa:E402


def smoke(live, reply="确认提交", expect="confirm", fixture=False):
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        for f in ("proposals.py", "tasks.py", "engine.py", "repos.json", "skill_review.py", "SKILL.md"):
            shutil.copyfile(root / f, dest / f)
        shutil.copytree(root / "plugin", dest / "plugin")
        if not fixture:
            with e.lock("fetch", 5):
                shutil.copytree(e.CACHE, dest / "state/cache.git")
        main = (root / "tori.py").read_text().split('if __name__ == "__main__":')[0]
        (dest / "tori.py").write_text(
            main
            + """
def disabled(*a,**kw): raise AssertionError("no external writes")
e.create=e.push=feishu_client=disabled
def reply(b,text,out):
    (e.STATE/"summary").write_text(text)
    (e.STATE/"ts").write_text(str(time.monotonic()))
    out.append(("om_simulated_"+b["id"], int(time.time()*1000)))
    return b["thread"]
def spawn(*a,**kw):
    with (e.STATE/"started").open("a") as f: print(*a,file=f)
q.spawn=spawn
import plugin
plugin.HOME=e.ROOT
assert sys.argv[1] in ("propose","decide","learn")
main(sys.argv[1:])
"""
        )
        if fixture:
            (dest / "state").mkdir()
            (dest / "tori.py").write_text(
                (dest / "tori.py")
                .read_text()
                .replace(
                    "main(sys.argv[1:])",
                    'import proposals\nproposals.preview=lambda *a:"preview → prod · colibri affine"\nmain(sys.argv[1:])',
                )
            )
        with (
            patch.object(e, "STATE", dest / "state"),
            patch.object(plugin, "ROOT", dest),
            closing(q.db()) as d,
        ):
            owner = plugin.owner()
            key, _ = q.enqueue("--batch colibri affine", "om_root", "oc_fixture", owner, "omt_group")
            d.execute("UPDATE jobs SET status='failed' WHERE batch=?", (key,))

            def incoming(text, mid, ref):
                s = SessionSource(
                    platform=Platform.FEISHU,
                    user_id=owner,
                    chat_id="oc_fixture",
                    chat_type="group",
                    thread_id="omt_group",
                    message_id=mid,
                )
                raw = NS(
                    event=NS(
                        message=NS(
                            message_id=mid, create_time=str(int(time.time() * 1000)), root_id="om_root"
                        )
                    )
                )
                return MessageEvent(
                    text=text, source=s, raw_message=raw, message_id=mid, reply_to_message_id=ref
                )

            def dispatch(event):
                if live:
                    from gateway.run_inbound_hooks import GatewayInboundHooksMixin
                    from hermes_cli.plugins import discover_plugins, get_plugin_command_handler

                    discover_plugins()
                    handler = get_plugin_command_handler("app")
                    assert handler and handler.__globals__["ROOT"] == root
                    with patch.dict(handler.__globals__, {"ROOT": dest}):
                        return asyncio.run(
                            GatewayInboundHooksMixin()._hm_pre_gateway_dispatch_hook(event, event.source)
                        )
                rewrite = plugin.ingress(event)
                if rewrite:
                    event.text = rewrite["text"]
                return event

            event = incoming("继续 promote 到 prod", "om_new", "om_root")
            s = event.source
            assert dispatch(event).text == event.text
            tokens = set_session_vars(
                platform="feishu",
                session_key=build_session_key(s),
                chat_id=s.chat_id,
                chat_type=s.chat_type,
                thread_id=s.thread_id,
                user_id=owner,
                message_id=s.message_id,
                turn_event=event,
            )
            start = time.monotonic()
            try:
                if live and not fixture:
                    run_model(event, dest)
                else:
                    print(plugin.prepare({"inherit": True, "to": "prod"}))
            finally:
                clear_session_vars(tokens)
            summary = (e.STATE / "summary").read_text()
            print(
                "proposal seconds",
                round(float((e.STATE / "ts").read_text()) - start, 3),
                "total",
                round(time.monotonic() - start, 3),
                summary,
            )
            assert "preview → prod" in summary and "colibri" in summary and "affine" in summary
            assert d.execute("SELECT count(*) FROM batches").fetchone()[0] == 1
            time.sleep(0.02)
            event = dispatch(incoming(reply, "om_yes", "om_root"))
            assert "decide_promote" in event.text
            s = event.source
            tokens = set_session_vars(
                platform="feishu",
                session_key=build_session_key(s),
                session_id="session",
                chat_id=s.chat_id,
                chat_type=s.chat_type,
                thread_id=s.thread_id,
                user_id=owner,
                message_id=s.message_id,
                turn_event=event,
            )
            start = time.monotonic()
            try:
                args = dict(action=expect, reply=reply)
                if live:
                    run_model(event, dest, decision=True)
                elif expect == "learn":
                    print(plugin.learn(dict(reply=reply, phrase="晾一下", intent="dry_run")))
                else:
                    assert "已入队" in plugin.decide(args)
                status = d.execute("SELECT status FROM proposals WHERE id='om_new'").fetchone()[0]
                print("decision seconds", round(time.monotonic() - start, 3), status)
                if expect != "confirm":
                    assert not (e.STATE / "started").exists()
                    assert d.execute("SELECT count(*) FROM batches").fetchone()[0] == 1
                    if expect == "learn":
                        assert status == "pending"
                        example = (
                            (dest / "skills/tori-promote/SKILL.md").read_text().split("## 用语示例")[-1]
                        )
                        assert "晾一下" in example and "dry_run" in example, example
                        print("PASS isolated correction, submission unchanged")
                    else:
                        assert (
                            status
                            == {"cancel": "cancelled", "wait": "pending", "edit": "replaced"}[expect]
                        )
                    return
                assert status == "consumed"
                assert "已入队" not in plugin.decide(args)
            finally:
                clear_session_vars(tokens)
            batch = d.execute("SELECT * FROM batches WHERE message='om_yes'").fetchone()
            assert batch["dst"] == "prod" and batch["thread"] == "omt_group"
            assert [r["app"] for r in q.jobs(d, batch["id"])] == ["colibri", "affine"]
            assert len((e.STATE / "started").read_text().splitlines()) == 2
            print("PASS one simulated worker, one receipt, correct scope, replay refused")


def run_model(event, dest, decision=False):
    # Exercise the installed plugin in a disposable queue with no worker or sender.
    from hermes_cli.config import load_config
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from hermes_cli.plugins import discover_plugins
    from tools.registry import registry
    from run_agent import AIAgent

    discover_plugins()
    c = load_config()["model"]
    runtime = resolve_runtime_provider(requested=c["provider"])
    entry = registry.get_entry("prepare_promote")
    assert (
        entry and registry.get_entry("decide_promote").handler.__globals__ is entry.handler.__globals__
    )
    with patch.dict(entry.handler.__globals__, {"ROOT": dest}):
        agent = AIAgent(
            model=c["default"],
            **{k: runtime[k] for k in ("provider", "api_mode", "api_key", "base_url")},
            platform="feishu",
            enabled_toolsets=["skills"],
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            skip_background_review=True,
            session_id="tori-smoke-" + dest.name,
            max_iterations=5,
            run_budget_seconds=60,
            side_agent=True,
        )
        agent.tools = [
            v
            for v in agent.tools
            if v["function"]["name"]
            in (
                "skill_view",
                "prepare_promote",
                "decide_promote",
                "learn_promote",
                "tool_search",
                "tool_describe",
                "tool_call",
            )
        ]
        assert "prepare_promote" in str(agent.tools) and "skill_view" in str(agent.tools)
        text = event.text
        if decision:
            text = '[Replying to: "@Tori /app promote --batch colibri affine"]\n\n' + text
        result = agent.run_conversation(text)
        print("response", str(result.get("final_response", ""))[:170])
        calls = [
            t["function"]["name"]
            for m in result.get("messages", [])
            for t in m.get("tool_calls", []) or []
        ]
        print(
            "model",
            c["default"],
            "tools",
            calls,
            "calls",
            result.get("api_calls"),
            "usage",
            getattr(agent, "session_prompt_tokens", None),
            getattr(agent, "session_completion_tokens", None),
        )
        assert (dest / "state/summary").exists(), "prepared list was not delivered"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", action="store_true")
    parser.add_argument("--reply", default="确认提交")
    parser.add_argument(
        "--expect", choices=["confirm", "cancel", "wait", "edit", "learn"], default="confirm"
    )
    parser.add_argument("--fixture", action="store_true")
    args = parser.parse_args()
    smoke(args.model, args.reply, args.expect, args.fixture)
