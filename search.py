"""Tavily web search with a key pool (one key per account), same idea as router.py.

Agents ask for a search by replying with one line: `SEARCH: <query>`.
Never raises: if every key is dead/limited it returns a '(search unavailable...)' note,
so the agent can still answer and say the facts are unverified.
"""
import os
import time

import httpx

UNAVAILABLE = ("(search unavailable: all Tavily keys are exhausted or missing. "
               "Answer from your own knowledge and clearly mark the facts as unverified.)")


class _Key:
    def __init__(self, value, label):
        self.value, self.label = value, label
        self.until, self.dead, self.calls = 0.0, False, 0


class Search:
    def __init__(self, cfg, notify=None):
        c = cfg.get("search") or {}
        self.url = c.get("base_url", "https://api.tavily.com").rstrip("/") + "/search"
        self.max_results = c.get("max_results", 5)
        self.depth = c.get("depth", "basic")  # basic = 1 credit, advanced = 2
        self.notify = notify
        vals = [v.strip() for v in os.getenv(c.get("keys_env", "TAVILY_KEYS"), "").split(",") if v.strip()]
        self.keys = [_Key(v, f"tavily#{i + 1}") for i, v in enumerate(vals)]
        self.rr, self.cache, self.log = 0, {}, []  # log = every query asked, for transparency
        self.http = httpx.AsyncClient(timeout=30)

    def has_keys(self):
        return any(not k.dead for k in self.keys)

    def status(self):
        now = time.time()
        live = sum(1 for k in self.keys if not k.dead and k.until <= now)
        cool = sum(1 for k in self.keys if not k.dead and k.until > now)
        dead = sum(1 for k in self.keys if k.dead)
        return f"tavily: {live} live, {cool} cooling, {dead} dead, {sum(k.calls for k in self.keys)} searches"

    def stats(self):
        now = time.time()
        return {"live": sum(1 for k in self.keys if not k.dead and k.until <= now),
                "cooling": sum(1 for k in self.keys if not k.dead and k.until > now),
                "dead": sum(1 for k in self.keys if k.dead), "calls": sum(k.calls for k in self.keys)}

    async def query(self, q):
        q = q.strip()[:300]
        self.log.append(q)
        if q in self.cache:  # parallel workers often ask the same thing; don't pay twice
            return self.cache[q]
        out = await self._search(q)
        if out != UNAVAILABLE:
            self.cache[q] = out
        return out

    async def _search(self, q):
        if not self.keys:
            return UNAVAILABLE
        n = len(self.keys)
        start, self.rr = self.rr % n, self.rr + 1
        for k in self.keys[start:] + self.keys[:start]:
            now = time.time()
            if k.dead or k.until > now:
                continue
            try:
                r = await self.http.post(
                    self.url, headers={"Authorization": f"Bearer {k.value}"},
                    json={"query": q, "search_depth": self.depth,
                          "max_results": self.max_results, "include_answer": False})
            except (httpx.TimeoutException, httpx.TransportError):
                k.until = now + 20
                continue
            s = r.status_code
            if s == 200:
                k.calls += 1
                return self._fmt(r.json().get("results", []))
            if s == 429:
                k.until = now + 60
            elif s in (432, 433):  # plan / credit limit reached
                k.until = now + 6 * 3600
            elif s in (401, 403):
                k.dead = True
                if self.notify:
                    import asyncio
                    asyncio.create_task(self.notify(f"🔑 {k.label} reject hoise ({s}). Tavily key check koro."))
            elif s == 400:
                return "(search failed: bad query)"
            else:
                k.until = now + 20
        return UNAVAILABLE

    @staticmethod
    def _fmt(results):
        if not results:
            return "(no results)"
        return "\n\n".join(
            f"[{i}] {r.get('title', '')}\n{r.get('url', '')}\n{(r.get('content') or '')[:600]}"
            for i, r in enumerate(results, 1))
