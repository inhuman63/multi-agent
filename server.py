"""Tiny web server for the office UI: serves web/index.html, streams events (SSE), takes tasks.

Security: bound to localhost, Host-header allowlist (blocks DNS rebinding), and every route except
the page itself needs a random per-start token that only the served page knows. Anyone who gets
that token can give your agents work, so keep it on localhost unless you really know the network.
"""
import asyncio
import json
import os
import secrets
from pathlib import Path

from aiohttp import web

WEB_DIR = Path(__file__).parent / "web"


def make_app(bus, chan, outdir, token, allowed_hosts, router=None, builder=None):
    def ok_token(request):
        given = request.headers.get("X-Token") or request.query.get("k", "")
        return secrets.compare_digest(given, token)

    @web.middleware
    async def guard(request, handler):
        raw = request.headers.get("Host", "")
        host = raw.split("]")[0] + "]" if raw.startswith("[") else raw.split(":")[0]
        if host not in allowed_hosts:
            return web.Response(status=403, text="host not allowed")
        if request.path != "/" and not ok_token(request):
            return web.Response(status=403, text="bad token")
        return await handler(request)

    async def index(request):
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8").replace("__OFFICE_TOKEN__", token)
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def events(request):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                           "X-Accel-Buffering": "no"})
        await resp.prepare(request)
        q = bus.subscribe()
        try:
            await resp.write(f"data: {json.dumps(bus.snapshot())}\n\n".encode())
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), 15)
                    await resp.write(f"data: {json.dumps(ev)}\n\n".encode())
                except asyncio.TimeoutError:
                    await resp.write(b": ping\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            bus.unsubscribe(q)
        return resp

    async def api_task(request):
        try:
            goal = str((await request.json()).get("goal", "")).strip()[:4000]
        except Exception:
            return web.json_response({"error": "bad json"}, status=400)
        if not goal:
            return web.json_response({"error": "empty"}, status=400)
        if goal.startswith("/"):
            return web.json_response({"ok": True, "reply": await chan.run_command(goal)})
        chan.submit(goal)
        return web.json_response({"ok": True}, status=202)

    async def api_answer(request):
        try:
            data = await request.json()
            done = chan.answer(str(data["id"]), str(data["text"])[:4000])
        except Exception:
            return web.json_response({"error": "bad request"}, status=400)
        return web.json_response({"ok": done})

    async def api_build(request):
        """Start (or resume) building a project in a folder you choose."""
        if not builder:
            return web.json_response({"ok": False, "message": "The project builder is turned off in config.yaml."}, status=400)
        try:
            d = await request.json()
            if not str(d.get("spec_text", "")).strip() and not str(d.get("spec_name", "")).strip() and builder.needs_idea(str(d["folder"])):
                return web.json_response({"ok": False, "need_idea": True, "message": "Folder e kono .md file nai. 'What should it build?' box e project ta ek-dui line e likho, team nijei SPEC.md likhe nibe."}, status=422)
            msg = builder.start(str(d["folder"]), str(d.get("spec_name", "")), str(d.get("spec_text", ""))[:200_000])
        except Exception:
            return web.json_response({"ok": False, "message": "Bad request."}, status=400)
        return web.json_response({"ok": not msg.startswith("❌"), "message": msg}, status=200 if not msg.startswith("❌") else 422)

    async def api_edit(request):
        """Rename an agent / department or change a department's instructions."""
        try:
            d = await request.json()
            if d.get("kind") == "agent":
                ok, msg = bus.edit_agent(str(d["id"]), d["name"], d["role"])
            else:
                ok, msg = bus.edit_dept(str(d["id"]), d["title"], d.get("system"))
        except Exception:
            return web.json_response({"ok": False, "message": "Bad request."}, status=400)
        return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 422)

    async def api_models(request):
        """Custom providers, their keys, and which model a department tries first. Replies never contain a key."""
        if not router:
            return web.json_response({"ok": False, "message": "no router"}, status=400)
        try:
            d = await request.json()
            act = d.get("action")
            if act == "add":
                ok, msg = router.add_source(str(d["role"]), d.get("provider"), d.get("model", ""), d.get("key", ""), d.get("key_name", ""),
                                            bool(d.get("shared")), "last" if d.get("position") == "last" else "first", d.get("new"))
            elif act == "order":
                ok, msg = router.set_order(str(d["role"]), d.get("specs"))
            elif act == "remove_provider":
                ok, msg = router.remove_provider(str(d["name"]))
            else:
                ok, msg = False, "Unknown action."
        except Exception:
            return web.json_response({"ok": False, "message": "Bad request."}, status=400)
        bus.emit("models", models=router.models_view())
        bus.emit("keys", keys={"llm": router.stats(), "search": None}, list=router.list_keys())
        return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 422)

    async def api_keys(request):
        """Add or remove an API key. Replies never contain a key, only the masked list."""
        if not router:
            return web.json_response({"error": "no router"}, status=400)
        try:
            d = await request.json()
            if d.get("action") == "remove":
                ok = router.remove_key(str(d["id"]))
                msg = "Removed." if ok else "That key cannot be removed here."
            else:
                ok, msg = router.add_key(str(d["provider"]), d["key"], d["name"], str(d["role"]))
        except Exception:
            return web.json_response({"ok": False, "message": "Bad request."}, status=400)
        bus.emit("keys", keys={"llm": router.stats(), "search": None}, list=router.list_keys())
        return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 422)

    async def outputs(request):
        root = Path(outdir).resolve()
        p = (root / request.match_info["path"]).resolve()
        if root not in p.parents or not p.is_file():
            return web.Response(status=404, text="not found")
        return web.Response(body=p.read_bytes(), content_type="text/plain", charset="utf-8")

    app = web.Application(middlewares=[guard])
    app.add_routes([web.get("/", index), web.get("/events", events), web.post("/api/task", api_task),
                    web.post("/api/answer", api_answer), web.post("/api/keys", api_keys), web.post("/api/models", api_models), web.post("/api/build", api_build), web.post("/api/edit", api_edit), web.get("/outputs/{path:.*}", outputs)])
    return app


async def keys_loop(bus, router, search):
    """Push key health to the UI whenever it changes."""
    last = None
    while True:
        cur = {"llm": router.stats(), "search": search.stats() if search else None}
        lst = router.list_keys()
        if (cur, lst) != last:
            last = (cur, lst)
            bus.emit("keys", keys=cur, list=lst, searches=len(search.log) if search else 0)
        await asyncio.sleep(2)


async def start_web(bus, chan, cfg, outdir="outputs", router=None, search=None, token=None, builder=None):
    wc = cfg.get("web", {})
    host, port = wc.get("host", "127.0.0.1"), int(wc.get("port", 8787))
    token = token or secrets.token_urlsafe(24)
    allowed = set(wc.get("allowed_hosts", ["localhost", "127.0.0.1", "[::1]"]))
    runner = web.AppRunner(make_app(bus, chan, outdir, token, allowed, router, builder))
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    if router:
        bus.emit("models", models=router.models_view())
        asyncio.create_task(keys_loop(bus, router, search))
    print(f"Office UI: http://localhost:{port}" + ("" if host in ("127.0.0.1", "localhost") else f"  (bound to {host}!)"))
    return runner, token
