"""Key pool + model fallback router.

Agents never pick a model. They ask for a *role* (manager, coder, ...) and the
router walks that role's model list, rotating through every API key of each
provider. A rate-limited key is put on cooldown, a dead key (401/403) is
disabled, and the next key / next model takes over.
"""
import asyncio
import os
import re
import time

import httpx

from events import NullBus


class AllExhausted(Exception):
    pass


class _Retry(Exception):  # this key failed, try the next one
    pass


class _Skip(Exception):  # this model is unusable on this provider, try next spec
    pass


class _Key:
    def __init__(self, value, label):
        self.value, self.label = value, label
        self.until = 0.0   # cooldown end (unix time)
        self.dead = False
        self.fails = 0     # consecutive 429s, for backoff
        self.calls = 0


class Router:
    def __init__(self, cfg, notify=None):
        self.cfg = cfg
        self.notify = notify  # async fn(str) -> None
        self.sem = asyncio.Semaphore(cfg.get("max_parallel", 4))
        self.http = httpx.AsyncClient(timeout=cfg.get("request_timeout", 120))
        self.keys, self.rr = {}, {}
        self._last_warn = 0.0
        self.bus = NullBus()  # set by main when the web UI is on
        for name, p in cfg["providers"].items():
            vals = [v.strip() for v in os.getenv(p["keys_env"], "").split(",") if v.strip()]
            self.keys[name] = [_Key(v, f"{name}#{i + 1}") for i, v in enumerate(vals)]
            self.rr[name] = 0

    # ---------- public ----------
    async def complete(self, role, messages, temperature=0.3):
        specs = self.cfg["roles"][role]
        deadline = time.time() + self.cfg.get("max_total_wait", 7200)
        while True:
            for spec in specs:
                prov, model = spec.split("/", 1)
                for k in self._available(prov):
                    try:
                        async with self.sem:
                            return await self._call(prov, k, model, messages, temperature)
                    except _Skip:
                        break
                    except _Retry:
                        continue
            wait = self._soonest_free(specs)
            if wait is None:
                raise AllExhausted(f"role '{role}': no live keys at all (check .env / dead keys)")
            if time.time() + wait > deadline:
                raise AllExhausted(f"role '{role}': limits not recovering in time")
            self.bus.emit("limit", role=role, wait=int(wait))
            if wait > self.cfg.get("warn_wait", 90):
                await self._warn(f"⏳ '{role}' er shob key limit e. ~{int(wait // 60) + 1} min wait korchi.")
            await asyncio.sleep(min(wait, 300) + 1)

    def stats(self):
        now = time.time()
        return {p: {"live": sum(1 for k in ks if not k.dead and k.until <= now),
                    "cooling": sum(1 for k in ks if not k.dead and k.until > now),
                    "dead": sum(1 for k in ks if k.dead), "calls": sum(k.calls for k in ks)}
                for p, ks in self.keys.items()}

    def status(self):
        now, lines = time.time(), []
        for prov, ks in self.keys.items():
            live = sum(1 for k in ks if not k.dead and k.until <= now)
            cool = sum(1 for k in ks if not k.dead and k.until > now)
            dead = sum(1 for k in ks if k.dead)
            calls = sum(k.calls for k in ks)
            lines.append(f"{prov}: {live} live, {cool} cooling, {dead} dead, {calls} calls")
        return "\n".join(lines) or "no providers"

    # ---------- internals ----------
    def _available(self, prov):
        ks = self.keys.get(prov, [])
        if not ks:
            return []
        start = self.rr[prov] % len(ks)
        self.rr[prov] += 1  # round-robin so load spreads over all accounts
        now = time.time()
        return [k for k in ks[start:] + ks[:start] if not k.dead and k.until <= now]

    def _soonest_free(self, specs):
        now, best = time.time(), None
        for spec in specs:
            for k in self.keys.get(spec.split("/", 1)[0], []):
                if k.dead:
                    continue
                w = max(0.0, k.until - now)
                best = w if best is None else min(best, w)
        return best

    async def _warn(self, text):
        if self.notify and time.time() - self._last_warn > 600:
            self._last_warn = time.time()
            await self.notify(text)

    async def _call(self, prov, k, model, messages, temperature):
        base = self.cfg["providers"][prov]["base_url"].rstrip("/")
        now = time.time()
        try:
            r = await self.http.post(
                base + "/chat/completions",
                headers={"Authorization": f"Bearer {k.value}"},
                json={"model": model, "messages": messages, "temperature": temperature},
            )
        except (httpx.TimeoutException, httpx.TransportError):
            k.until = now + 20
            raise _Retry
        s = r.status_code
        if s == 200:
            try:
                text = r.json()["choices"][0]["message"]["content"] or ""
            except Exception:
                k.until = now + 20
                raise _Retry
            text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
            if not text:
                k.until = now + 10
                raise _Retry
            k.fails = 0
            k.calls += 1
            return text
        body = r.text[:400].lower()
        if s == 429:
            k.fails += 1
            ra = r.headers.get("retry-after", "")
            wait = float(ra) if ra.replace(".", "", 1).isdigit() else 30.0
            wait = max(wait, min(30 * 2 ** (k.fails - 1), 900))
            if "per day" in body or "daily" in body or "perday" in body:
                wait = max(wait, 3600)
            k.until = now + wait
            raise _Retry
        if s == 402:
            k.until = now + 3600
            raise _Retry
        if s in (401, 403):
            k.dead = True
            if self.notify:
                asyncio.create_task(self.notify(f"🔑 {k.label} reject hoise ({s}). Key ta thik/valid kina dekho."))
            raise _Retry
        if s in (400, 404):
            raise _Skip
        k.until = now + 20  # 5xx etc.
        raise _Retry
