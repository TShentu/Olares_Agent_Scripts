"""Install from the local checkout while running as the Hermes OS user."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

from dotenv import dotenv_values, set_key
from ruamel.yaml import YAML

import engine
import tasks

home = Path(os.environ.get("HERMES_HOME", "/opt/data"))
root = Path(__file__).resolve().parent


def install():
    if os.getuid() == 0 or root != home / "workspace/Olares_Agent_Scripts/tori_promote":
        sys.exit("Run as hermes in its workspace checkout")
    os.umask(0o077)
    engine.route(engine.config(), "test")
    c = YAML(typ="safe").load((home / "config.yaml").read_text())
    owner = c["platforms"]["feishu"]["home_channel"]["user_id"]
    if not owner or not owner.startswith("ou_"):
        sys.exit("Missing Feishu home user")
    env = dotenv_values(home / ".env")
    if env.get("FEISHU_ALLOWED_USERS") not in ("", None, owner):
        sys.exit("Existing Feishu access list requires review")
    tasks.db().close()
    for src, dst in [
        ("plugin/__init__.py", "plugins/tori-promote/__init__.py"),
        ("plugin/plugin.yaml", "plugins/tori-promote/plugin.yaml"),
        ("review.sh", "scripts/tori-skill-review.sh"),
        ("heartbeat.sh", "scripts/tori-heartbeat.sh"),
    ]:
        target = home / dst
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copyfile(root / src, target.with_suffix(".stage"))
        target.with_suffix(".stage").replace(target)
    import skill_review

    skill_review.review()
    if not env.get("FEISHU_ALLOWED_USERS"):
        set_key(home / ".env", "FEISHU_ALLOWED_USERS", owner, quote_mode="never")
        print("Bound Feishu sender enabled. Reload the gateway for adapter changes.")
    if "tori-promote" not in c.get("plugins", {}).get("enabled", []):
        subprocess.run(["hermes", "plugins", "enable", "tori-promote"], check=True, timeout=45)
    import json

    path = home / "cron/jobs.json"
    data = json.loads(path.read_text()) if path.exists() else []
    existing = data.get("jobs", []) if isinstance(data, dict) else data
    if not any(j.get("name") == "tori-skill-review" for j in existing):
        subprocess.run(
            [
                "hermes",
                "cron",
                "create",
                "0 4 * * 1",
                "--timezone",
                "Asia/Shanghai",
                "--name",
                "tori-skill-review",
                "--no-agent",
                "--script",
                "tori-skill-review.sh",
                "--deliver",
                "local",
            ],
            check=True,
            timeout=30,
        )
    if not any(j.get("name") == "tori-heartbeat" for j in existing):
        subprocess.run(
            [
                "hermes",
                "cron",
                "create",
                "* * * * *",
                "--name",
                "tori-heartbeat",
                "--no-agent",
                "--script",
                "tori-heartbeat.sh",
                "--deliver",
                "local",
            ],
            check=True,
            timeout=25,
        )


if __name__ == "__main__":
    install()
