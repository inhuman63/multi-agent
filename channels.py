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
                    text = m.get("text")
                    if not text or m.get("chat", {}).get("id") != self.chat_id:
                        continue  # ignore everyone except you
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


async def find_chat_id(token):
    """Send any message to your bot, then run `python main.py --chat-id`."""
    async with httpx.AsyncClient(timeout=30) as http:
        r = await http.get(f"https://api.telegram.org/bot{token}/getUpdates")
        seen = {u["message"]["chat"]["id"] for u in r.json().get("result", []) if "message" in u}
        print("chat ids:", seen or "none yet - message your bot first")
