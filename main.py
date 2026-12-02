import asyncio
import os
import sys

import yaml

from channels import Console, Fanout, Telegram, find_chat_id
from manager import Manager
from autopilot import Autopilot
from events import Bus, NullBus
from router import Router
from builder import Builder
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
    web_on = bool(cfg.get("web", {}).get("enabled"))
    bus = Bus(cfg) if web_on else NullBus()
    tg = Telegram(token, os.getenv("TELEGRAM_CHAT_ID"), commands) if token else None
    if web_on:
        chan = Fanout(tg, bus, commands)  # Telegram + browser, first answer wins
    else:
        chan = tg or Console()
    router = holder["router"] = Router(cfg, notify=chan.send)
    router.bus = bus
    search = holder["search"] = Search(cfg, notify=chan.send)
    manager = Manager(cfg, router, chan, search=search, bus=bus)

    if cfg.get("autopilot", {}).get("enabled"):
        if token or web_on:
            holder["ap"] = Autopilot(cfg, router, chan, search=search, bus=bus)
            commands.update(holder["ap"].commands())
            asyncio.create_task(holder["ap"].run_forever())
        else:
            print("autopilot needs Telegram (TELEGRAM_TOKEN) or the web UI (web.enabled); skipping it.")

    builder = None
    if cfg.get("builder", {}).get("enabled", True) and (token or web_on):
        builder = holder["builder"] = Builder(cfg, router, chan, search=search, bus=bus)
        commands.update(builder.commands())

    if web_on:
        from server import start_web
        await start_web(bus, chan, cfg, outdir=manager.outdir, router=router, search=search, builder=builder)

    asyncio.create_task(chan.poll())
    await chan.send("Manager online. Task pathao. (/status key health, /work kaj dao, /backlog, /today)"
                    if "ap" in holder else "Manager online. Task pathao. (/status diye key health dekho)")
    if builder and (note := builder.resume_last()):
        await chan.send("🔁 Agekar project ta ashomapto chhilo, abar chalu korchi.\n" + note)
    while True:
        goal = await chan.next_goal()
        try:
            await manager.handle(goal)
        except Exception as e:
            await chan.send(f"❌ Error: {e}")


if __name__ == "__main__":
    asyncio.run(main())
