"""Offline end-to-end test: fake OpenAI-style server with a dead key, a rate-limited key and a good key."""
import asyncio, json, os, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import yaml
from manager import Manager
from router import Router

hits = {"bad": 0, "limited": 0, "good": 0}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        key = self.headers["Authorization"].split()[-1]
        hits[key] += 1
        if key == "bad":
            self.send_response(401); self.end_headers(); self.wfile.write(b"{}"); return
        if key == "limited":
            self.send_response(429); self.send_header("retry-after", "1"); self.end_headers(); self.wfile.write(b"rate"); return
        sysm, user = body["messages"][0]["content"], body["messages"][-1]["content"]
        if "manager of an agent team" in sysm:
            out = json.dumps({"tasks": [
                {"id": 1, "dept": "research", "title": "research", "instruction": "find x", "depends_on": []},
                {"id": 2, "dept": "coding", "title": "code", "instruction": "write y", "depends_on": [1]}]})
        elif "department lead" in sysm and "Split" in user:
            out = json.dumps({"subtasks": [{"instruction": "a"}, {"instruction": "b"}]})
        elif "strict reviewer" in sysm:
            out = "PASS"
        elif "Human answered" not in user and "needs-key" in user:
            out = "ASK_USER: kon API key use korbo?"
        else:
            out = "<think>hmm</think>work output"
        resp = json.dumps({"choices": [{"message": {"content": out}}]}).encode()
        self.send_response(200); self.send_header("content-type", "application/json"); self.end_headers(); self.wfile.write(resp)

srv = HTTPServer(("127.0.0.1", 8765), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ["NO_PROXY"] = "127.0.0.1"; os.environ["no_proxy"] = "127.0.0.1"
os.environ["FAKE_KEYS"] = "bad,limited,good"

class Chan:
    def __init__(self): self.msgs, self.asked = [], []
    async def send(self, t): self.msgs.append(t)
    async def send_file(self, p): self.msgs.append("FILE " + p)
    async def ask(self, q): self.asked.append(q); return "gemini"

async def main():
    cfg = yaml.safe_load(open("config.yaml"))
    cfg["providers"] = {"fake": {"base_url": "http://127.0.0.1:8765", "keys_env": "FAKE_KEYS"}}
    cfg["roles"] = {r: ["fake/m"] for r in cfg["roles"]}
    chan = Chan()
    m = Manager(cfg, Router(cfg, notify=chan.send), chan, outdir="/tmp/out_test", db="/tmp/t.db")
    await m.handle("test goal needs-key")
    print("\n".join(chan.msgs)); print("asked:", chan.asked); print("hits:", hits); print(m.router.status())
    assert hits["good"] > 0 and hits["bad"] == 1 and chan.asked and any("FILE" in x for x in chan.msgs)
    print("OK")
asyncio.run(main())
