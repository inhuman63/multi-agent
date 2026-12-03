"""Event bus for the office UI.

Everything that happens (a job starts, an agent starts thinking, a task is handed to a department...)
is emitted here once. The web server streams these events to the browser; the bus also keeps a
small state snapshot so a page opened mid-job immediately shows the current picture.
"""
import asyncio
import json
import os
import re
import time
from collections import deque

PALETTE = ["#2f7f9d", "#7a5cf0", "#d98a2b", "#cf4f78", "#3a9d6e", "#5b6b82", "#b5651d", "#2e8b8b"]
NAMES = ["Aria", "Imran", "Sadia", "Tanvir", "Nadia", "Farhan", "Mim", "Rafi", "Tania", "Zayan",
         "Lamia", "Sakib", "Ishrat", "Nabil", "Ruma", "Jahid", "Priya", "Omar", "Sumi", "Kabir",
         "Anika", "Shafin", "Dina", "Hasan", "Eshita", "Rayan", "Mou", "Sami", "Fariha", "Tahmid"]
ROLE_WORDS = {"research": "Research", "coding": "Engineering", "writing": "Content", "review": "Quality"}


class NullBus:
    """Used when the web UI is off: every call is a no-op."""
    def emit(self, *a, **k):
        return None

    def agent(self, *a, **k):
        return None


def build_office(cfg, ov=None):
    """Desk layout derived from config.yaml: manager + one room per department (lead + workers)."""
    names = iter(NAMES + [f"Agent{i}" for i in range(100)])
    depts = []
    for i, (key, d) in enumerate(cfg["departments"].items()):
        title = d.get("title") or ROLE_WORDS.get(key) or key.title()
        n_workers = 0 if d.get("reviewer") else max(1, d.get("max_workers", 1))
        depts.append({
            "id": key, "title": title, "role": d.get("role"), "system": d.get("system"), "color": d.get("color") or PALETTE[i % len(PALETTE)],
            "reviewer": bool(d.get("reviewer")),
            "lead": {"id": f"{key}-lead", "name": next(names), "role": f"Head of {title}"},
            "workers": [{"id": f"{key}-{w + 1}", "name": next(names), "role": f"{title} Associate"}
                        for w in range(n_workers)],
        })
    if cfg.get("builder", {}).get("enabled", True):
        depts.append({"id": "build", "title": "Project Studio", "role": None, "color": "#c0553a", "reviewer": False, "studio": True,
                      "lead": {"id": "build-lead", "name": next(names), "role": "Project Manager"},
                      "workers": [{"id": "build-1", "name": next(names), "role": "Developer"},
                                  {"id": "build-2", "name": next(names), "role": "Checker"}]})
    # Night Shift is always on the floor; when autopilot is switched off in config.yaml its desk says so.
    depts.append({"id": "autopilot", "title": "Night Shift", "role": None, "color": "#3a9d6e", "reviewer": False,
                  "off": not cfg.get("autopilot", {}).get("enabled"),
                  "lead": {"id": "autopilot", "name": next(names), "role": "Autonomous Engineer"}, "workers": []})
    office = {"name": cfg.get("office_name", "InHumanZ & Co."),
            "you": {"id": "you", "name": "You", "role": "Founder"},
            "manager": {"id": "manager", "name": next(names), "role": "Manager", "keyrole": cfg.get("manager_role", "manager")},
            "depts": depts, "providers": list(cfg.get("providers", {}))}
    return _with_overrides(office, ov)


def _with_overrides(office, ov):
    """Names / job titles / department titles you edited in the UI (office.local.json) win over the defaults."""
    ov = ov or {}
    people = [office["manager"]] + [p for d in office["depts"] for p in [d["lead"]] + d["workers"]]
    for p in people:
        o = ov.get("agents", {}).get(p["id"])
        if o:
            p["name"], p["role"] = o.get("name", p["name"]), o.get("role", p["role"])
    for d in office["depts"]:
        o = ov.get("depts", {}).get(d["id"])
        if o and o.get("title"):
            d["title"] = o["title"]
    return office


def _clean(text, n):
    return re.sub(r"[\x00-\x1f<>]", "", str(text)).strip()[:n]


class Bus:
    def __init__(self, cfg, store="office.local.json"):
        self.cfg, self.store = cfg, store
        try:
            self.ov = json.load(open(store, encoding="utf-8"))
        except (OSError, ValueError):
            self.ov = {}
        for did, o in self.ov.get("depts", {}).items():  # edited department instructions go straight into the live config
            if did in cfg["departments"] and o.get("system"):
                cfg["departments"][did]["system"] = o["system"]
        self.project = None
        self.office = build_office(cfg, self.ov)
        self.agents = {}
        for d in self.office["depts"]:
            for p in [d["lead"]] + d["workers"]:
                self.agents[p["id"]] = {"status": "idle", "say": ""}
        self.agents["manager"] = {"status": "idle", "say": ""}
        self.tasks = {}            # "run:id" -> task dict (current + last run)
        self.run = None            # {"id", "goal", "status"}
        self.feed = deque(maxlen=150)
        self.keys = {}
        self.stats = {"jobs": 0, "searches": 0}
        self.messages = deque(maxlen=20)
        self.asks = {}             # id -> question (unanswered)
        self.subs = set()
        self._seq = 0

    # ---------- editing the office from the UI ----------
    def _persist(self):
        tmp = self.store + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.ov, f, indent=1, ensure_ascii=False)
        os.replace(tmp, self.store)
        self.office = build_office(self.cfg, self.ov)
        for d in self.office["depts"]:
            for p in [d["lead"]] + d["workers"]:
                self.agents.setdefault(p["id"], {"status": "idle", "say": ""})
        self.emit("office", office=self.office)

    def edit_agent(self, aid, name, role):
        known = {p["id"] for d in self.office["depts"] for p in [d["lead"]] + d["workers"]} | {"manager"}
        name, role = _clean(name, 24), _clean(role, 40)
        if aid not in known or not name or not role:
            return False, "Name and job title can not be empty."
        self.ov.setdefault("agents", {})[aid] = {"name": name, "role": role}
        self._persist()
        return True, "Saved."

    def edit_dept(self, did, title, system=None):
        d = next((x for x in self.office["depts"] if x["id"] == did), None)
        title = _clean(title, 30)
        if not d or not title:
            return False, "Department name can not be empty."
        o = self.ov.setdefault("depts", {}).setdefault(did, {})
        o["title"] = title
        if system is not None and did in self.cfg["departments"]:
            system = str(system).strip()[:2000]
            if not system:
                return False, "Instructions can not be empty."
            o["system"] = system
            self.cfg["departments"][did]["system"] = system  # takes effect on the next task
        self._persist()
        return True, "Saved."

    # ---------- emitting ----------
    def emit(self, t, **data):
        self._seq += 1
        ev = {"t": t, "n": self._seq, "ts": round(time.time(), 2), **data}
        self._apply(ev)
        for q in list(self.subs):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                self.subs.discard(q)  # a stuck browser tab must never slow the agents down
        return ev

    def agent(self, id, status, say="", task=None):
        self.emit("agent", id=id, status=status, say=say, task=task)

    def _apply(self, ev):
        t = ev["t"]
        if t == "run":
            self.run = {"id": ev["run"], "goal": ev["goal"], "status": "running"}
            self.tasks = {k: v for k, v in self.tasks.items() if v.get("run") == "autopilot"}
            self.stats["jobs"] += 1
        elif t == "plan":
            for k in ev["tasks"]:
                self.tasks[f"{ev['run']}:{k['id']}"] = {**k, "run": ev["run"], "status": "queued", "progress": 0}
        elif t == "task":
            key = f"{ev['run']}:{ev['id']}"
            cur = self.tasks.setdefault(key, {"id": ev["id"], "run": ev["run"]})
            cur.update({k: v for k, v in ev.items() if k in ("status", "progress", "dept", "title")})
        elif t == "agent":
            self.agents.setdefault(ev["id"], {})
            self.agents[ev["id"]].update(status=ev["status"], say=ev.get("say", ""))
        elif t == "feed":
            self.feed.append({k: ev[k] for k in ("who", "text", "ts") if k in ev})
        elif t == "done" and self.run:
            self.run["status"] = ev.get("status", "done")
        elif t == "msg":
            self.messages.append({"text": ev["text"], "ts": ev["ts"]})
        elif t == "ask":
            self.asks[ev["id"]] = ev["q"]
        elif t == "answered":
            self.asks.pop(ev["id"], None)
        elif t == "office":
            self.office = ev["office"]
        elif t == "project":
            self.project = ev["project"]
        elif t == "models":
            self.models = ev["models"]
        elif t == "keys":
            self.keys = ev["keys"]
            self.keylist = ev.get("list", [])
            self.stats["searches"] = ev.get("searches", self.stats["searches"])

    # ---------- subscribers ----------
    def subscribe(self):
        q = asyncio.Queue(maxsize=500)
        self.subs.add(q)
        return q

    def unsubscribe(self, q):
        self.subs.discard(q)

    def snapshot(self):
        return {"t": "snapshot", "office": self.office, "agents": self.agents, "tasks": list(self.tasks.values()),
                "run": self.run, "feed": list(self.feed), "keys": self.keys, "keylist": getattr(self, "keylist", []), "project": self.project, "models": getattr(self, "models", None), "stats": self.stats,
                "messages": list(self.messages), "asks": [{"id": i, "q": q} for i, q in self.asks.items()]}
