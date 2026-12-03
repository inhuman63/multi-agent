"""Offline test of the office UI backend: event stream, task submit, ask round-trip, security."""
import asyncio, json, os
import aiohttp, yaml
from channels import Fanout
from events import Bus
from manager import Manager
from builder import Builder
from router import Router
from server import start_web

class FakeRouter:
    async def complete(self, role, msgs, temperature=0.3):
        sysm, user = msgs[0]["content"], msgs[-1]["content"]
        await asyncio.sleep(0.05)
        if "manager of an agent team" in sysm:
            return json.dumps({"tasks": [
                {"id": 1, "dept": "research", "title": "Compare APIs", "instruction": "compare", "depends_on": []},
                {"id": 2, "dept": "coding", "title": "Write bot", "instruction": "code it", "depends_on": [1]}]})
        if "Split this into" in user:
            return json.dumps({"subtasks": [{"instruction": "part a"}, {"instruction": "part b"}]})
        if "strict reviewer" in sysm:
            return "PASS"
        if "worker 1 of 2" in sysm and "ASKME" in user and "Human answered" not in user:
            return "ASK_USER: which API key do I use?"
        return "result text"

async def main():
    cfg = yaml.safe_load(open("config.yaml"))
    cfg["web"] = {"enabled": True, "port": 8791}
    cfg["autopilot"]["enabled"] = False
    cfg["departments"]["research"]["search"] = False
    if os.path.exists('/tmp/web_office.json'): os.remove('/tmp/web_office.json')
    bus = Bus(cfg, store='/tmp/web_office.json')
    chan = Fanout(None, bus, {"/status": lambda t: "all good"}, outdir="/tmp/web_out")
    os.makedirs("/tmp/web_out", exist_ok=True)
    mgr = Manager(cfg, FakeRouter(), chan, outdir="/tmp/web_out", db="/tmp/web.db", bus=bus)
    cfg["key_store"] = "/tmp/web_keys.json"; cfg["models_store"] = "/tmp/web_models.json"
    if os.path.exists(cfg["models_store"]): os.remove(cfg["models_store"])
    if os.path.exists(cfg["key_store"]): os.remove(cfg["key_store"])
    router = Router(cfg)
    builder = Builder(cfg, FakeRouter(), chan, last_file="/tmp/web_last.json")
    runner, token = await start_web(bus, chan, cfg, outdir="/tmp/web_out", router=router, builder=builder)
    base = "http://127.0.0.1:8791"

    async def loop():
        while True:
            await mgr.handle(await chan.next_goal())
    asyncio.create_task(loop())

    async with aiohttp.ClientSession() as http:
        # --- security
        r = await http.get(base + "/", headers={"Host": "evil.com"}); assert r.status == 403, "DNS rebinding not blocked"
        html = await (await http.get(base + "/")).text() if os.path.exists("web/index.html") else ""
        assert (await http.get(base + "/events")).status == 403, "events open without token"
        assert (await http.post(base + "/api/task", json={"goal": "x"})).status == 403, "task open without token"
        assert (await http.get(base + "/outputs/../config.yaml?k=" + token)).status in (404, 403)
        if html: assert token in html and "__OFFICE_TOKEN__" not in html

        # --- per-department keys: masked everywhere, saved privately, removable
        SECRET = "AIzaSyDEPARTMENTSECRET123456789xyz"
        H = {"X-Token": token}
        bad = await http.post(base + "/api/keys", json={"provider": "gemini", "key": "short", "name": "x", "role": "research"}, headers=H)
        assert bad.status == 422
        r = await http.post(base + "/api/keys", json={"provider": "gemini", "key": SECRET, "name": "Aria's key", "role": "research"}, headers=H)
        body = await r.text(); assert r.status == 200 and SECRET not in body, body
        dup = await http.post(base + "/api/keys", json={"provider": "gemini", "key": SECRET, "name": "again", "role": "research"}, headers=H)
        assert dup.status == 422 and SECRET not in await dup.text()
        lst = router.list_keys(); mine = [k for k in lst if k["name"] == "Aria's key"]
        assert len(mine) == 1 and mine[0]["masked"] == "AIz***xyz" and mine[0]["role"] == "research" and mine[0]["removable"]
        assert SECRET not in json.dumps(lst) and SECRET not in json.dumps(bus.snapshot())
        assert oct(os.stat(cfg["key_store"]).st_mode & 0o777) == "0o600" or os.name == "nt"
        assert SECRET in open(cfg["key_store"]).read()
        # a fresh router reads it back; research uses it first, coder never sees it
        r2 = Router(cfg)
        assert r2._available("gemini", "research")[0].value == SECRET
        assert all(k.value != SECRET for k in r2._available("gemini", "coder"))
        r3 = await http.post(base + "/api/keys", json={"action": "remove", "id": mine[0]["id"]}, headers=H)
        assert (await r3.json())["ok"] and not [k for k in router.list_keys() if k["name"] == "Aria's key"]
        assert SECRET not in open(cfg["key_store"]).read()
        assert (await http.post(base + "/api/keys", json={"provider": "gemini", "key": SECRET, "name": "n", "role": "research"})).status == 403

        # --- providers / models: add a custom provider, priority, never leaks the key
        PK = "ds-PROVIDERSECRET-1234567890"
        r = await http.post(base + "/api/models", json={"action": "add", "role": "coder", "new": {"name": "deepseek", "base_url": "https://api.deepseek.example/v1", "type": "openai"},
                                                        "model": "deepseek-chat", "key": PK, "key_name": "DS", "position": "first"}, headers=H)
        body = await r.text(); assert r.status == 200 and PK not in body, body
        assert router.cfg["roles"]["coder"][0] == "deepseek/deepseek-chat" and PK not in json.dumps(bus.snapshot()) and bus.snapshot()["models"]["roles"]["coder"][0] == "deepseek/deepseek-chat"
        r = await http.post(base + "/api/models", json={"action": "order", "role": "coder", "specs": list(reversed(router.cfg["roles"]["coder"]))}, headers=H)
        assert r.status == 200 and router.cfg["roles"]["coder"][-1] == "deepseek/deepseek-chat"
        assert (await http.post(base + "/api/models", json={"action": "add", "role": "coder", "new": {"name": "x1", "base_url": "http://evil.example.com"}, "key": PK, "model": "m"}, headers=H)).status == 422
        assert (await http.post(base + "/api/models", json={"action": "remove_provider", "name": "deepseek"}, headers=H)).status == 200
        assert (await http.post(base + "/api/models", json={"action": "order", "role": "coder", "specs": []})).status == 403

        # --- editing agents and departments, starting a project
        r = await http.post(base + "/api/edit", json={"kind": "agent", "id": "research-1", "name": "Imran <b>H</b>", "role": "Senior Researcher"}, headers=H)
        assert r.status == 200
        a = next(p for d in bus.office["depts"] for p in [d["lead"]] + d["workers"] if p["id"] == "research-1")
        assert a["name"] == "Imran bH/b" or "<" not in a["name"], a
        assert (await http.post(base + "/api/edit", json={"kind": "agent", "id": "nope", "name": "x", "role": "y"}, headers=H)).status == 422
        r = await http.post(base + "/api/edit", json={"kind": "dept", "id": "research", "title": "Insights", "system": "You are a very careful researcher."}, headers=H)
        assert r.status == 200 and cfg["departments"]["research"]["system"].startswith("You are a very careful")
        assert json.load(open("/tmp/web_office.json"))["depts"]["research"]["title"] == "Insights"
        assert (await http.post(base + "/api/edit", json={"kind": "agent", "id": "manager", "name": "N", "role": "R"})).status == 403
        r = await http.post(base + "/api/build", json={"folder": "/"}, headers=H)
        assert r.status == 422, await r.text()
        import tempfile
        empty = tempfile.mkdtemp()
        r = await http.post(base + "/api/build", json={"folder": empty}, headers=H)
        j = await r.json(); assert r.status == 422 and j.get("need_idea") and not builder.running(), j

        # --- command through the API
        r = await http.post(base + "/api/task", json={"goal": "/status"}, headers={"X-Token": token})
        assert (await r.json())["reply"] == "all good"

        # --- stream + job with an ask round-trip
        events, ask_id = [], None
        async with http.get(base + "/events?k=" + token) as sse:
            r = await http.post(base + "/api/task", json={"goal": "build a bot ASKME"}, headers={"X-Token": token})
            assert r.status == 202
            async def reader():
                nonlocal ask_id
                async for line in sse.content:
                    if line.startswith(b"data: "):
                        ev = json.loads(line[6:]); events.append(ev)
                        if ev["t"] == "ask":  # every worker that asks gets an answer through the web API
                            ask_id = ev["id"]
                            r = await http.post(base + "/api/answer", json={"id": ask_id, "text": "use key 1"}, headers={"X-Token": token})
                            assert (await r.json())["ok"]
                        if ev["t"] == "file":
                            return
            try:
                await asyncio.wait_for(reader(), 20)
            except asyncio.TimeoutError:
                print("TIMEOUT; last events:", [(e["t"], e.get("id") or e.get("status") or e.get("text","")[:30]) for e in events[-12:]]); raise

    t = [e["t"] for e in events]
    assert t[0] == "snapshot" and {"run", "plan", "handoff", "agent", "task", "review", "msg", "file", "done", "ask", "answered"} <= set(t), set(t)
    hand = [(e["frm"], e["to"]) for e in events if e["t"] == "handoff"]
    assert ("manager", "research-lead") in hand and any(f.endswith("-lead") and "research-" in to for f, to in hand), hand
    ags = {e["id"] for e in events if e["t"] == "agent"}
    assert {"manager", "research-lead", "research-1", "research-2", "coding-lead", "coding-1", "review-lead"} <= ags, ags
    prog = [e["progress"] for e in events if e["t"] == "task" and e["id"] == 1]
    assert prog and max(prog) == 1 and prog == sorted(prog), prog
    assert any(e["t"] == "agent" and e["id"] == "research-1" and e["status"] == "waiting" for e in events)
    snap = bus.snapshot()
    assert snap["run"]["status"] == "done" and all(x["status"] == "done" for x in snap["tasks"]), snap["tasks"]
    assert not snap["asks"] and snap["feed"] and snap["office"]["depts"][0]["workers"]
    print("events:", len(events), "| layout:", [(d["id"], len(d["workers"])) for d in snap["office"]["depts"]])
    print("OK")
    await runner.cleanup()

asyncio.run(main())
