"""Offline test: SEARCH: loop + Tavily key pool (dead / rate-limited / good key)."""
import asyncio, json, os, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import yaml
from manager import Manager
from router import Router
from search import Search

seen, hits = [], {}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, obj, hdr=None):
        self.send_response(code)
        for k, v in (hdr or {}).items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(json.dumps(obj).encode())
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        key = self.headers["Authorization"].split()[-1]
        if self.path == "/search":
            hits[key] = hits.get(key, 0) + 1
            if key == "tbad": return self._send(401, {})
            if key == "tlimit": return self._send(429, {})
            return self._send(200, {"results": [{"title": "OWM pricing", "url": "https://openweathermap.org/price", "content": "Free: 60 calls/min, 1,000,000 calls/month"}]})
        msgs = body["messages"]
        seen.append(msgs[-1]["content"])
        if "manager of an agent team" in msgs[0]["content"]:
            out = json.dumps({"tasks": [{"id": 1, "dept": "research", "title": "r", "instruction": "compare", "depends_on": []}]})
        elif "strict reviewer" in msgs[0]["content"]:
            out = "PASS"
        elif "You can search the web" in msgs[0]["content"] and "SEARCH RESULTS" not in msgs[-1]["content"]:
            out = "SEARCH: openweathermap free tier limits"
        elif "SEARCH RESULTS" in msgs[-1]["content"]:
            out = "OpenWeatherMap free: 1,000,000 calls/month (https://openweathermap.org/price)"
        else:
            out = "no search used"
        self._send(200, {"choices": [{"message": {"content": out}}]})

srv = HTTPServer(("127.0.0.1", 8766), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ.update(NO_PROXY="127.0.0.1", no_proxy="127.0.0.1", FAKE_KEYS="k", TAVILY_KEYS="tbad,tlimit,tgood")

class Chan:
    async def send(self, t): print("[chan]", t)
    async def ask(self, q): return ""
    async def send_file(self, p): pass

async def main():
    cfg = yaml.safe_load(open("config.yaml"))
    cfg["providers"] = {"fake": {"base_url": "http://127.0.0.1:8766", "keys_env": "FAKE_KEYS"}}
    cfg["roles"] = {r: ["fake/m"] for r in cfg["roles"]}
    cfg["search"]["base_url"] = "http://127.0.0.1:8766"
    chan = Chan()
    s = Search(cfg, notify=chan.send)
    m = Manager(cfg, Router(cfg, notify=chan.send), chan, outdir="/tmp/o2", db="/tmp/t2.db", search=s)

    # research-style agent with search enabled
    out = await m.agent("research", "You are a researcher.", "compare APIs", search=True)
    print("answer:", out)
    assert "1,000,000" in out and any("openweathermap.org/price" in x for x in seen)
    # same query again -> cache, no extra credit
    before = sum(hits.values())
    await m.agent("research", "You are a researcher.", "compare APIs again", search=True)
    assert sum(hits.values()) == before, "cache failed"
    # search disabled -> never searches
    out2 = await m.agent("coder", "You are a coder.", "write code", search=False)
    assert out2 == "no search used"
    print(s.status(), hits)
    assert hits["tbad"] == 1 and hits["tgood"] >= 1
    # full run through handle(): searches must be reported and saved in result.md
    s2 = Search(cfg, notify=chan.send)
    m2 = Manager(cfg, Router(cfg, notify=chan.send), chan, outdir="/tmp/o3", db="/tmp/t3.db", search=s2)
    await m2.handle("compare weather apis")
    import glob
    md = open(sorted(glob.glob("/tmp/o3/*/result.md"))[-1]).read()
    assert "## Web searches used" in md and "openweathermap free tier limits" in md, md[-600:]
    # every key dead/limited -> graceful note, no crash
    for k in s.keys: k.dead = True
    from search import UNAVAILABLE
    assert await s.query("new query") == UNAVAILABLE
    print("OK")
asyncio.run(main())
