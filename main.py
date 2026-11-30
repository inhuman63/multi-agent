import asyncio
import os
import sys

import yaml

from channels import Console, Telegram, find_chat_id
from manager import Manager
from autopilot import Autopilot
from router import Router
from search import Search


def load_env(path=".env"):
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"'))


async def main():
    load_env()
    token = os.getenv("TELEGRAM_TOKEN")
    if "--chat-id" in sys.argv:
        return await find_chat_id(token)

    cfg = yaml.safe_load(open("config.yaml", encoding="utf-8"))
    holder = {}
    commands = {"/status": lambda t: "\n".join(
        [holder["router"].status(), holder["search"].status()]
        + ([holder["ap"].status()] if "ap" in holder else []))}
    chan = Telegram(token, os.getenv("TELEGRAM_CHAT_ID"), commands) if token else Console()
    router = holder["router"] = Router(cfg, notify=chan.send)
    search = holder["search"] = Search(cfg, notify=chan.send)
    manager = Manager(cfg, router, chan, search=search)

    if cfg.get("autopilot", {}).get("enabled"):
        if token:
            holder["ap"] = Autopilot(cfg, router, chan, search=search)
            commands.update(holder["ap"].commands())
            asyncio.create_task(holder["ap"].run_forever())
        else:
            print("autopilot needs Telegram (set TELEGRAM_TOKEN); skipping it.")

    asyncio.create_task(chan.poll())
    await chan.send("Manager online. Task pathao. (/status key health, /work kaj dao, /backlog, /today)"
                    if "ap" in holder else "Manager online. Task pathao. (/status diye key health dekho)")
    while True:
        goal = await chan.next_goal()
        try:
            await manager.handle(goal)
        except Exception as e:
            await chan.send(f"❌ Error: {e}")


if __name__ == "__main__":
    asyncio.run(main())
