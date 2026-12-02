"""How the manager talks to you: Telegram (default) or the terminal (no token set)."""
import asyncio
import os

import httpx


class Console:
    async def send(self, text):
        print(f"\n[manager] {text}\n")

    async def send_file(self, path):
        print(f"[file] {path}")

    async def ask(self, question):
        return await asyncio.to_thread(input, f"\n[manager asks] {question}\n> ")

    async def next_goal(self):
        return await asyncio.to_thread(input, "\nTask dao > ")

    async def poll(self):
        await asyncio.Event().wait()


class Telegram:
    ASK_TIMEOUT = 3600

    def __init__(self, token, chat_id, commands=None):
        self.base = f"https://api.telegram.org/bot{token}"
        self.file_base = f"https://api.telegram.org/file/bot{token}"
        self.incoming = "incoming"  # spec files you send the bot land here; /build moves them into the project folder
        self.chat_id = int(chat_id) if chat_id else None
        self.commands = commands if commands is not None else {}  # "/status" -> fn(text) -> str
        self.http = httpx.AsyncClient(timeout=70)
        self.inbox = asyncio.Queue()
        self._waiter = None
        self._lock = asyncio.Lock()

    async def send(self, text):
        for i in range(0, max(len(text), 1), 3900):
            await self.http.post(f"{self.base}/sendMessage",
                                 json={"chat_id": self.chat_id, "text": text[i:i + 3900]})

    async def send_file(self, path):
        with open(path, "rb") as f:
            await self.http.post(f"{self.base}/sendDocument",
                                 data={"chat_id": str(self.chat_id)},
                                 files={"document": (os.path.basename(path), f)})

    async def ask(self, question):
        async with self._lock:  # one question at a time, so replies match
            self._waiter = asyncio.get_running_loop().create_future()
            await self.send("❓ " + question)
            try:
                return await asyncio.wait_for(self._waiter, self.ASK_TIMEOUT)
            except asyncio.TimeoutError:
                return "(user did not reply; use your best judgment and state your assumption)"
            finally:
                self._waiter = None

    async def next_goal(self):
        return await self.inbox.get()

    async def poll(self):
        offset = 0
        while True:
            try:
                r = await self.http.get(f"{self.base}/getUpdates",
                                        params={"timeout": 50, "offset": offset})
                for u in r.json().get("result", []):
                    offset = u["update_id"] + 1
                    m = u.get("message") or {}
                    if m.get("chat", {}).get("id") != self.chat_id:
                        continue  # ignore everyone except you
                    text = m.get("text") or m.get("caption")
                    if m.get("document"):
                        await self._save_document(m["document"], has_caption=bool(text))
                    if not text:
                        continue
                    cmd = text.split()[0].split("@")[0].lower()  # "/status@MyBot" -> "/status"
                    if cmd in self.commands:
                        res = self.commands[cmd](text)  # handlers get the full text, may be async
                        if asyncio.iscoroutine(res):
                            res = await res
                        await self.send(res)
                    elif self._waiter and not self._waiter.done():
                        self._waiter.set_result(text)
                    else:
                        await self.inbox.put(text)
            except Exception:
                await asyncio.sleep(5)


    async def _save_document(self, doc, has_caption):
        """A .md/.txt you send the bot is kept as a project spec (max 1 MB). Anything else is ignored."""
        name = os.path.basename(doc.get("file_name") or "")
        if not name.lower().endswith((".md", ".markdown", ".txt")) or doc.get("file_size", 0) > 1_000_000:
            await self.send("Shudhu .md / .txt spec file nite pari (1 MB er niche).")
            return
        r = await self.http.get(f"{self.base}/getFile", params={"file_id": doc["file_id"]})
        path = r.json()["result"]["file_path"]
        data = (await self.http.get(f"{self.file_base}/{path}")).content
        safe = "".join(c for c in name if c.isalnum() or c in "._- ")[:80] or "spec.md"
        os.makedirs(self.incoming, exist_ok=True)
        with open(os.path.join(self.incoming, safe), "wb") as f:
            f.write(data)
        if not has_caption:
            await self.send(f"📥 {safe} peyechi. Ekhon /build <folder> dao, eta oi project er spec hobe.")


async def find_chat_id(token):
    """Send any message to your bot, then run `python main.py --chat-id`."""
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.get(f"https://api.telegram.org/bot{token}/getUpdates")
        seen = {u["message"]["chat"]["id"] for u in r.json().get("result", []) if "message" in u}
        print("chat ids:", seen or "none yet - message your bot first")


class Fanout:
    """Telegram and the web UI as ONE channel: messages go to both, the first answer wins."""

    def __init__(self, tg, bus, commands, outdir="outputs"):
        self.tg, self.bus, self.commands, self.outdir = tg, bus, commands, outdir
        self.inbox = asyncio.Queue()
        self.web_waiters = {}  # ask id -> Future

    async def send(self, text):
        self.bus.emit("msg", text=text)
        if self.tg:
            await self.tg.send(text)

    async def send_file(self, path):
        rel = os.path.relpath(path, self.outdir).replace(os.sep, "/")
        if not rel.startswith(".."):
            self.bus.emit("file", name=os.path.basename(path), url="/outputs/" + rel)
        if self.tg:
            await self.tg.send_file(path)

    async def ask(self, question):
        import uuid
        aid = uuid.uuid4().hex[:8]
        fut = asyncio.get_running_loop().create_future()
        self.web_waiters[aid] = fut
        self.bus.emit("ask", id=aid, q=question)
        waits = {fut}
        tg_task = None
        if self.tg:
            tg_task = asyncio.ensure_future(self.tg.ask(question))
            waits.add(tg_task)
        try:
            done, _ = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            return done.pop().result()
        finally:
            self.web_waiters.pop(aid, None)
            if tg_task and not tg_task.done():
                tg_task.cancel()
            if not fut.done():
                fut.cancel()
            self.bus.emit("answered", id=aid)

    def answer(self, aid, text):
        fut = self.web_waiters.get(aid)
        if fut and not fut.done():
            fut.set_result(text)
            return True
        return False

    def submit(self, goal):
        self.inbox.put_nowait(goal)

    async def run_command(self, text):
        cmd = text.split()[0].split("@")[0].lower()
        fn = self.commands.get(cmd)
        if not fn:
            return f"Unknown command {cmd}. Try: {', '.join(sorted(self.commands))}"
        res = fn(text)
        if asyncio.iscoroutine(res):
            res = await res
        return res

    async def next_goal(self):
        return await self.inbox.get()

    async def _pump(self):
        while True:
            self.inbox.put_nowait(await self.tg.next_goal())

    async def poll(self):
        if self.tg:
            asyncio.create_task(self._pump())
            await self.tg.poll()
        else:
            await asyncio.Event().wait()
