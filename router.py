"""Key pool + model fallback router.

Agents never pick a model. They ask for a *role* (manager, coder, ...) and the
router walks that role's model list, rotating through every API key of each
provider. A rate-limited key is put on cooldown, a dead key (401/403) is
disabled, and the next key / next model takes over.
"""
import asyncio
import json
import os
import re
import secrets
import time

import httpx

from events import NullBus


class AllExhausted(Exception):
    pass


class NoKeys(AllExhausted):
    """Every key for this role is dead (rejected). Waiting will not help; a human has to fix the keys."""


class LimitsHit(AllExhausted):
    """Keys are fine but all of them are cooling down. `wait` = seconds until the first one is free."""
    def __init__(self, msg, wait=None):
        super().__init__(msg)
        self.wait = wait


class _Retry(Exception):  # this key failed, try the next one
    pass


class _Skip(Exception):  # this model is unusable on this provider, try next spec
    pass


def mask(value):
    """First 3 and last 3 characters only. A fixed '***' in the middle, so the length is not leaked either."""
    return value[:3] + "***" + value[-3:] if len(value) >= 12 else "***"


KEY_RE = re.compile(r"^[A-Za-z0-9_.:/+=-]{8,300}$")


class _Key:
    def __init__(self, value, label, provider="", role=None, source="env", kid=None):
        self.value, self.label = value, label
        self.provider, self.role, self.source = provider, role, source  # role None = shared by every department
        self.id = kid or secrets.token_hex(4)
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
        self.store = cfg.get("key_store", "keys.local.json")  # keys added from the web UI live here (git-ignored)
        for name, p in cfg["providers"].items():
            vals = [v.strip() for v in os.getenv(p["keys_env"], "").split(",") if v.strip()]
            self.keys[name] = [_Key(v, f"{name}#{i + 1}", name) for i, v in enumerate(vals)]
            self.rr[name] = 0
        self._load_store()

    # ---------- keys added by hand (per department) ----------
    def _load_store(self):
        try:
            with open(self.store, encoding="utf-8") as f:
                items = json.load(f)
        except (OSError, ValueError):
            return
        for it in items if isinstance(items, list) else []:
            try:
                prov, val = it["provider"], it["key"]
                if prov in self.keys and it.get("role") in self.cfg["roles"] and KEY_RE.match(val):
                    self.keys[prov].append(_Key(val, str(it.get("name", ""))[:40] or f"{prov} key", prov,
                                                it["role"], "ui", str(it.get("id") or "")[:16] or None))
            except (KeyError, TypeError):
                continue

    def _save_store(self):
        items = [{"id": k.id, "provider": k.provider, "name": k.label, "role": k.role, "key": k.value}
                 for ks in self.keys.values() for k in ks if k.source == "ui"]
        tmp = self.store + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(items, f, indent=1)
        os.replace(tmp, self.store)

    def add_key(self, provider, value, name, role):
        """Returns (ok, message). The message never contains the key."""
        value, name = str(value).strip(), re.sub(r"[\x00-\x1f<>]", "", str(name)).strip()[:40]
        if provider not in self.keys:
            return False, "Unknown provider."
        if role not in self.cfg["roles"]:
            return False, "Unknown department role."
        if not name:
            return False, "Give the key a name."
        if not KEY_RE.match(value):
            return False, "That does not look like an API key (8+ letters, digits or - _ . only, no spaces)."
        if any(k.value == value for k in self.keys[provider]):
            return False, "This key is already added."
        self.keys[provider].append(_Key(value, name, provider, role, "ui"))
        try:
            self._save_store()
        except OSError:
            return True, "Added for this session, but it could not be saved to disk."
        return True, "Added."

    def remove_key(self, kid):
        for ks in self.keys.values():
            for k in ks:
                if k.id == kid and k.source == "ui":
                    ks.remove(k)
                    try:
                        self._save_store()
                    except OSError:
                        pass
                    return True
        return False

    def list_keys(self):
        now = time.time()
        return [{"id": k.id, "provider": k.provider, "name": k.label, "role": k.role, "masked": mask(k.value),
                 "state": "dead" if k.dead else "cooling" if k.until > now else "live",
                 "removable": k.source == "ui", "calls": k.calls}
                for ks in self.keys.values() for k in ks]

    # ---------- public ----------
    async def complete(self, role, messages, temperature=0.3, max_wait=None):
        """max_wait: give up (LimitsHit) instead of sleeping when the wait would be longer than this many seconds."""
        specs = self.cfg["roles"][role]
        deadline = time.time() + (self.cfg.get("max_total_wait", 7200) if max_wait is None else max_wait)
        while True:
            skips = retries = 0
            why = []
            for spec in specs:
                prov, model = spec.split("/", 1)
                for k in self._available(prov, role):
                    try:
                        async with self.sem:
                            return await self._call(prov, k, model, messages, temperature)
                    except _Skip as e:
                        skips += 1
                        why.append(f"{spec} -> {e}")
                        break
                    except _Retry:
                        retries += 1
                        continue
            if skips and not retries:  # every model said 400/404: waiting will never fix a wrong model id
                raise AllExhausted(f"role '{role}': no model accepted the request. " + " | ".join(why[:3]))
            wait = self._soonest_free(specs, role)
            if wait is None:
                raise NoKeys(f"role '{role}': no live keys at all (check .env / dead keys)")
            if time.time() + wait > deadline:
                raise LimitsHit(f"role '{role}': limits not recovering in time", wait)
            self.bus.emit("limit", role=role, wait=int(wait))
            if wait > self.cfg.get("warn_wait", 90):
                await self._warn(f"⏳ '{role}' er shob key limit e. ~{int(wait // 60) + 1} min wait korchi.")
            await asyncio.sleep(min(wait, 300) + 1)

    def next_free(self, role):
        """Seconds until some key of this role is usable again (0 = now), None = no usable key at all."""
        return self._soonest_free(self.cfg["roles"][role], role)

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
    def _available(self, prov, role=None):
        """Keys owned by this department first, then the shared pool; round-robin inside each group."""
        ks = self.keys.get(prov, [])
        if not ks:
            return []
        n = self.rr[prov]
        self.rr[prov] += 1  # round-robin so load spreads over all accounts
        now = time.time()
        out = []
        for group in ([k for k in ks if k.role == role and role], [k for k in ks if k.role is None]):
            if group:
                start = n % len(group)
                out += [k for k in group[start:] + group[:start] if not k.dead and k.until <= now]
        return out

    def _soonest_free(self, specs, role=None):
        now, best = time.time(), None
        for spec in specs:
            for k in self.keys.get(spec.split("/", 1)[0], []):
                if k.dead or k.role not in (None, role):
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
        if s == 400 and ("api key not valid" in body or "api_key_invalid" in body):  # Gemini says 400 for a bad key
            k.dead = True
            if self.notify:
                asyncio.create_task(self.notify(f"🔑 {k.label} reject hoise (400, key valid na). Key ta thik kore daw."))
            raise _Retry
        if s in (400, 404, 413):
            raise _Skip(f"HTTP {s} {body[:140].replace(chr(10), ' ')}")
        k.until = now + 20  # 5xx etc.
        raise _Retry
