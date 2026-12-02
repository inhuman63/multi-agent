"""Manager -> departments -> workers.

1. Manager splits your goal into department tasks (with dependencies).
2. Each department lead splits its task into small subtasks.
3. Workers run them in parallel (small prompts = fewer limit hits).
4. Lead merges, reviewer checks, manager writes the final answer to you.

Any agent can stop and ask YOU by replying with a line starting `ASK_USER:`.
"""
import asyncio
import json
import os
import re
import sqlite3
import time

from events import NullBus

ASK = "ASK_USER:"
SEARCH = "SEARCH:"
SEARCH_RULE = (
    "\nYou can search the web. To search, reply with ONE line: `SEARCH: <short specific query>` "
    "and you will get results (max {n} searches). Today is {today}. Search for anything that can "
    "be outdated: prices, limits, versions, current status. Cite the source URL next to facts you "
    "took from results. When you have enough, write your final answer with NO SEARCH line."
)
ASK_RULE = (
    "\nIf you cannot continue without something only the human can give (an API key, a login, "
    "a permission, a decision), reply with ONE line: `ASK_USER: <your question>`. "
    "Never use it for things you can decide yourself."
)


def clip(text, n=16000):
    return text if len(text) <= n else text[:n] + "\n...[clipped]"


def extract_json(text):
    text = re.sub(r"```(?:json)?", "", text)
    s, e = text.find("{"), text.rfind("}")
    if s < 0 or e < s:
        raise ValueError("no json found")
    return json.loads(text[s:e + 1])


class Manager:
    def __init__(self, cfg, router, chan, outdir="outputs", db="agent_team.db", search=None, bus=None):
        self.cfg, self.router, self.chan, self.search = cfg, router, chan, search
        self.bus = bus or NullBus()  # office UI events (no-op when the web UI is off)
        self.depts = cfg["departments"]
        self.outdir = outdir
        self.db = sqlite3.connect(db)
        self.db.execute("CREATE TABLE IF NOT EXISTS tasks(run TEXT, tid INT, dept TEXT, title TEXT, status TEXT, result TEXT)")

    # ---------- one LLM call, with the ask-the-human loop ----------
    async def agent(self, role, system, user, search=False, who="manager", doing="Thinking..."):
        use_search = bool(search and self.search and self.search.has_keys())
        max_s = self.cfg.get("max_searches", 3)
        system += ASK_RULE
        if use_search:
            system += SEARCH_RULE.format(n=max_s, today=time.strftime("%Y-%m-%d"))
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        asks = searches = 0
        out = ""
        for _ in range(12):
            self.bus.agent(who, "thinking", doing)
            try:
                out = await self.router.complete(role, msgs)
            except Exception as e:
                self.bus.agent(who, "error", str(e)[:90])
                raise
            head = out.lstrip()
            if head.startswith(ASK) and asks < 3:
                asks += 1
                self.bus.agent(who, "waiting", "Needs your input")
                ans = await self.chan.ask(head[len(ASK):].strip())
                msgs += [{"role": "assistant", "content": out}, {"role": "user", "content": f"Human answered: {ans}"}]
                continue
            if use_search and head.startswith(SEARCH):
                msgs.append({"role": "assistant", "content": out})
                if searches >= max_s:
                    msgs.append({"role": "user", "content": "Search limit reached. Write your final answer now with what you have."})
                else:
                    searches += 1
                    q = head[len(SEARCH):].split("\n", 1)[0].strip()
                    self.bus.agent(who, "working", f"Searching: {q[:60]}")
                    self.bus.emit("feed", who=who, text=f"Searching the web: {q[:80]}")
                    res = await self.search.query(q)
                    msgs.append({"role": "user", "content": f"SEARCH RESULTS for '{q}':\n{res}\n\nSearch again only if truly needed; otherwise write your answer now."})
                continue
            return out
        return out

    # ---------- main entry ----------
    async def handle(self, goal):
        run = time.strftime("%Y%m%d-%H%M%S")
        os.makedirs(f"{self.outdir}/{run}", exist_ok=True)
        n_search0 = len(self.search.log) if self.search else 0
        self._reset_agents()
        self.bus.emit("run", run=run, goal=goal)
        self.bus.emit("feed", who="you", text=goal[:200])
        plan = await self.plan(goal)
        if "direct_reply" in plan:
            self.bus.agent("manager", "idle", "")
            self.bus.emit("done", run=run, status="reply")
            await self.chan.send(plan["direct_reply"])
            return
        tasks = plan["tasks"]
        self.bus.emit("plan", run=run, tasks=[{"id": t["id"], "dept": t["dept"], "title": t["title"],
                                               "depends_on": t["depends_on"]} for t in tasks])
        self.bus.agent("manager", "working", f"Delegating {len(tasks)} task{'s' if len(tasks) != 1 else ''}")
        await self.chan.send("📋 Plan:\n" + "\n".join(
            f"{t['id']}. [{t['dept']}] {t['title']}" for t in tasks))

        done = await self.execute(run, goal, tasks)
        self.bus.agent("manager", "thinking", "Waiting for review")

        report = "\n\n".join(f"### {t['dept']}: {t['title']}\n{clip(done[t['id']])}" for t in tasks)
        review = ""
        rev = next((n for n, d in self.depts.items() if d.get("reviewer")), None)
        if rev:
            d = self.depts[rev]
            lead = f"{rev}-lead"
            self.bus.emit("handoff", frm="manager", to=lead, label="Review the work")
            review = await self.agent(
                d["role"], d["system"], who=lead, doing="Reviewing everything",
                user=
                f"Goal:\n{goal}\n\nWork done:\n{report}\n\n"
                "Check correctness and completeness. Text marked [clipped] was cut only for length by the "
                "pipeline; that is NOT an error in the work, so never fail something for it. "
                "Reply `PASS` or `FAIL: <specific issues>`.")
            verdict = "PASS" if review.strip().upper().startswith("PASS") else "FAIL"
            self.bus.agent(lead, "done" if verdict == "PASS" else "error", verdict)
            self.bus.emit("review", verdict=verdict, text=clip(review, 300))
            self.bus.emit("feed", who=lead, text=f"Review {verdict}: {clip(review, 140)}")
            self.bus.emit("handoff", frm=lead, to="manager", label=verdict)
            await self.chan.send(f"🔎 Review: {clip(review, 600)}")

        final = await self.agent(
            self.cfg.get("manager_role", "manager"), who="manager", doing="Writing the final answer", system=
            "You are the manager. Write the final deliverable for the user, in the language AND script the user wrote in (Banglish stays Banglish, not Bengali script; code and technical terms stay English). "
            "Merge the department work, keep the source URLs next to facts that came from research, fix reviewer issues if you can, and state honestly "
            "anything that is still unresolved. Be direct, no filler.",
            user=f"User goal:\n{goal}\n\nDepartment results:\n{report}\n\nReviewer verdict:\n{review or 'none'}")

        used = self.search.log[n_search0:] if self.search else []
        if self.search:
            await self.chan.send(f"🔍 {len(used)} web search" + ("es" if len(used) != 1 else "") + " use hoyeche")
        path = f"{self.outdir}/{run}/result.md"
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"# {goal}\n\n{final}\n\n---\n\n## Web searches used\n\n"
                    + ("\n".join(f"- {q}" for q in used) or "none") + f"\n\n## Raw department output\n\n{report}\n")
        self.bus.agent("manager", "done", "Delivered to you")
        self.bus.emit("feed", who="manager", text="Final answer delivered")
        self.bus.emit("done", run=run, status="done")
        await self.chan.send("✅ Done.\n\n" + clip(final, 3500))
        await self.chan.send_file(path)

    # ---------- planning ----------
    async def plan(self, goal):
        names = "\n".join(f"- {n}: {d['description']}" for n, d in self.depts.items() if not d.get("reviewer"))
        system = (
            "You are the manager of an agent team. Departments:\n" + names + "\n\n"
            f"Split the user's goal into at most {self.cfg.get('max_tasks', 6)} tasks, but use the FEWEST "
            "tasks that make sense: a small program, script or question is ONE task. Split only when parts "
            "are large and truly independent (e.g. research first, then code). Never split one program into "
            "design/functions/UI/main-loop pieces. Reply with ONLY JSON:\n"
            '{"tasks":[{"id":1,"dept":"<name>","title":"short","instruction":"full self-contained brief",'
            '"depends_on":[]}]}\n'
            'If the message is just a question or chat that needs no team, reply {"direct_reply":"..."} '
            "in the user's language. Reviewing is automatic; never create review tasks.")
        valid = [n for n, d in self.depts.items() if not d.get("reviewer")]
        for _ in range(2):
            try:
                data = extract_json(await self.agent(self.cfg.get("manager_role", "manager"), system, goal,
                                                     who="manager", doing="Planning the work"))
                if "direct_reply" in data:
                    return data
                tasks = data["tasks"]
                ids = {int(t["id"]) for t in tasks}
                for t in tasks:
                    t["id"] = int(t["id"])
                    t["dept"] = t["dept"] if t["dept"] in valid else valid[0]
                    t["depends_on"] = [int(i) for i in t.get("depends_on", []) if int(i) in ids and int(i) != t["id"]]
                    t.setdefault("title", t["dept"])
                if tasks:
                    return {"tasks": tasks}
            except Exception:
                continue
        return {"tasks": [{"id": 1, "dept": valid[0], "title": "whole task", "instruction": goal, "depends_on": []}]}

    # ---------- execution ----------
    async def execute(self, run, goal, tasks):
        done, pending = {}, {t["id"]: t for t in tasks}
        while pending:
            ready = [t for t in pending.values() if all(d in done for d in t["depends_on"])]
            ready = ready or list(pending.values())  # break dependency cycles
            res = await asyncio.gather(*(self.run_task(run, goal, t, done) for t in ready), return_exceptions=True)
            for t, r in zip(ready, res):
                ok = not isinstance(r, Exception)
                done[t["id"]] = r if ok else f"[FAILED: {r}]"
                self.bus.emit("task", run=run, id=t["id"], status="done" if ok else "failed", progress=1)
                pending.pop(t["id"])
                self.db.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?)",
                                (run, t["id"], t["dept"], t["title"], "ok" if ok else "failed", done[t["id"]]))
                self.db.commit()
            await self.chan.send(f"⚙️ {len(done)}/{len(tasks)} task done")
        return done

    async def run_task(self, run, goal, task, done):
        d = self.depts[task["dept"]]
        dn = task["dept"]
        lead = f"{dn}-lead"
        ctx = "\n\n".join(f"[Result of task {i}]\n{clip(done[i], 12000)}" for i in task["depends_on"] if i in done)
        base = f"Overall goal: {goal}\n\nYour department task: {task['instruction']}\n\n{ctx}"
        tid = task["id"]

        def progress(p):
            self.bus.emit("task", run=run, id=tid, status="running", progress=round(p, 2))

        progress(0.05)
        self.bus.emit("handoff", frm="manager", to=lead, label=task["title"])
        self.bus.emit("feed", who="manager", text=f"Assigned to {dn}: {task['title']}")

        subs = [{"instruction": task["instruction"]}]
        if d.get("max_workers", 1) > 1:
            try:
                out = await self.agent(
                    d["role"], d["system"] + "\nYou are the department lead.",
                    base + f"\n\nSplit this into at most {d['max_workers']} independent subtasks for workers. "
                    'Reply ONLY JSON: {"subtasks":[{"instruction":"..."}]}. Default to ONE subtask; use more '
                    "only if the work is large and the parts are independent (separate files/modules/topics).",
                    who=lead, doing="Splitting the work")
                subs = extract_json(out)["subtasks"][: d["max_workers"]] or subs
            except Exception:
                pass
        progress(0.15)
        self.bus.agent(lead, "working", f"Managing {len(subs)} worker{'s' if len(subs) != 1 else ''}")

        finished = 0

        async def work(i, s):
            nonlocal finished
            w = f"{dn}-{i + 1}"
            self.bus.emit("handoff", frm=lead, to=w, label=s["instruction"][:48])
            r = await self.agent(
                d["role"], d["system"] + f"\nYou are worker {i + 1} of {len(subs)}.",
                base + f"\n\nYOUR SUBTASK: {s['instruction']}"
                + ("\nDo ONLY this subtask. Do not rewrite or repeat other parts of the project."
                   if len(subs) > 1 else ""),
                search=d.get("search"), who=w, doing="Working on it")
            finished += 1
            self.bus.agent(w, "done", "Delivered")
            self.bus.emit("handoff", frm=w, to=lead, label="Done")
            self.bus.emit("feed", who=w, text=clip(" ".join(r.split()), 110))
            progress(0.15 + 0.7 * finished / len(subs))
            return r

        results = await asyncio.gather(*(work(i, s) for i, s in enumerate(subs)))
        if len(results) == 1:
            out = results[0]
        else:
            joined = "\n\n".join(f"[Worker {i + 1}]\n{clip(r, 4000)}" for i, r in enumerate(results))
            out = await self.agent(d["role"], d["system"] + "\nYou are the department lead.",
                                   base + f"\n\nMerge the workers' outputs into one coherent result (keep source URLs):\n{joined}",
                                   who=lead, doing="Merging the results")
        progress(0.95)
        self.bus.agent(lead, "done", "Task complete")
        self.bus.emit("handoff", frm=lead, to="manager", label=task["title"])
        return out

    def _reset_agents(self):
        for aid in list(getattr(self.bus, "agents", {})):
            if aid.startswith("build-") or aid == "autopilot":  # those teams keep working on their own jobs
                continue
            self.bus.agent(aid, "idle", "")
