"""Project builder: build a whole project inside ONE folder you choose, file by file, and survive free-tier limits.

    /build <folder> [spec.md]

1. Reads every .md/.txt spec in the folder (and any you sent the bot on Telegram), asks the manager model for a
   folder structure + an ordered list of files to write, creates the folders.
2. Writes PROGRESS.md (human readable) and .agent_state.json (the real state) in that folder and keeps them current.
3. Takes the files one by one. After each write the system checks syntax itself (no model call needed).
4. When every free key is rate-limited it does NOT stop: it saves, tells you once, sleeps until the first key is
   free again (it also tries every other role's models first, so any key with quota left gets used) and carries on
   exactly where it was. If the PC restarts, run /build with the same folder (or start main.py: it resumes by itself).
5. When everything is done it sends "Task completed" on Telegram/web and stops.
"""
import asyncio
import datetime as dt
import json
import os
import hashlib
import re
import shlex
import time
from pathlib import Path

from events import NullBus
from manager import extract_json
from router import LimitsHit, NoKeys
from tools import Workspace, clip, parse_actions

STATE, PROGRESS = ".agent_state.json", "PROGRESS.md"
SPEC_EXT = (".md", ".markdown", ".txt")
SPEC_FIRST = ("spec", "project", "requirements", "readme", "idea", "plan")
BAD_ROOTS = ("/etc", "/usr", "/bin", "/sbin", "/var", "/sys", "/proc", "/boot", "/lib",
             "c:/windows", "c:/program files", "c:/program files (x86)", "c:/programdata")

SYSTEM = """You are a developer on a small team that is building ONE project inside the current folder.
Write exactly the files you are assigned: complete, runnable, consistent with the spec and with the files that already exist
(use their real file names, class names and function names). No placeholders, no "TODO: implement", no "..." in code.
Talk ONLY in commands. Each command starts with @@ at the beginning of a line:

@@write <path>           whole file; put the content on the next lines, end with a line that is exactly @@end
@@read <path>            read a file     |  @@ls [dir]  list a folder
@@run <command>          python / pytest / pip / node / npm only (no shell)
@@search <query>         web search (rarely)
@@done <one sentence>    finish

Write ALL assigned files in your FIRST reply (several @@write blocks), then @@done. Never put real secrets in files (use .env.example
with placeholders). PROGRESS.md and .agent_state.json belong to the project manager: never write them."""

SPEC_SYSTEM = """You are a product manager and tech lead. The owner gave you a short idea for a project. Turn it into a clear project spec in Markdown that a
small team of developers can build from, in one folder. Include: goal, features (must-have first), tech stack (pick simple, free, well known tools when the
owner did not say; avoid paid services and anything that needs a credit card), the file and folder layout, how configuration and secrets are handled
(environment variables, never hard-coded), how to run it, and what is out of scope. Be concrete and short (under 700 words). Reply with the Markdown only."""

PLAN_SYSTEM = """You are a software architect and project manager. Read the project spec and plan how a small team will build it in one folder.
Reply with ONE JSON object and nothing else:
{"summary": "2-3 sentences: what is being built and the tech used",
 "dirs": ["src", "src/models", "tests"],
 "verify": ["python -m unittest discover"],
 "items": [{"id": 1, "files": ["requirements.txt"], "title": "short title", "purpose": "what the file(s) must contain and how they connect to others", "depends_on": []}]}
Rules: at most {max_items} items; each item writes 1 to 3 closely related files; order items so everything a file depends on comes earlier
(config and data models before the code that uses them, the main entry point and README last); use the language and frameworks the spec asks for;
include a README.md, the dependency file, and tests only if they fit the project; relative paths only, forward slashes; never plan PROGRESS.md, .env or secrets
(a .env.example is fine); every file appears in exactly one item.
"verify" = 1 to 3 shell-free commands that FINISH BY THEMSELVES and prove the project works: the test suite and/or an import or smoke check. Write real tests in the
plan for anything testable. Never start a server, a bot or anything that waits for input or needs a real API key. Only python, pytest, pip, node and npm may be used;
prefer the standard library `python -m unittest discover` (or the project's own test runner) so that no extra install is needed."""

FIX_SYSTEM = """You are the developer who has to fix a project that fails its own checks. You get the failing command, its output and the files involved.
Find the REAL cause and fix it with @@write (always the whole file). Do not weaken or delete a test just to make it pass, unless the test itself is wrong.
If the output shows a missing package, fix requirements.txt (or the import), do not invent packages. Same commands as before: @@write ... @@end, @@read, @@ls, @@run, @@done.
PROGRESS.md and .agent_state.json belong to the project manager: never write them."""


class _Stopped(Exception):
    pass


def ver_label(v):
    return {"pending": "not run yet", "running": f"running (fix round {v.get('round', 0)})", "passed": "PASSED",
            "failed": "FAILED after the fix rounds, needs a human look", "skipped": "skipped: " + (v.get("last") or "no test available")}.get(v["status"], v["status"])


def now_s():
    return dt.datetime.now().strftime("%H:%M")


def check_folder(raw):
    """-> (Path, error). Refuses drive roots, your home folder itself and system folders."""
    if not raw or not raw.strip():
        return None, "Folder path dao."
    p = Path(os.path.expanduser(raw.strip().strip("\"'"))).resolve()
    low = p.as_posix().lower().rstrip("/")
    if p == Path(p.anchor) or p == Path.home().resolve():
        return None, "Eta drive root ba tomar home folder. Ekta alada project folder dao (jemon D:\\hackathon\\myproject)."
    if any(low == b or low.startswith(b + "/") for b in BAD_ROOTS):
        return None, "Eta system folder, ekhane build korbo na."
    if p.exists() and not p.is_dir():
        return None, "Eta folder na, file."
    return p, None


def gather_spec(root, limit=24000):
    """Every spec-like text file in the folder (and spec/, docs/). -> (text, [relative names])."""
    found = []
    for d in (root, root / "spec", root / "docs"):
        if d.is_dir():
            for f in sorted(d.iterdir()):
                if f.is_file() and f.suffix.lower() in SPEC_EXT and f.name.lower() != PROGRESS.lower():
                    found.append(f)
    found.sort(key=lambda f: (0 if f.stem.lower() in SPEC_FIRST else 1, f.as_posix()))
    parts, names, used = [], [], 0
    for f in found:
        try:
            t = f.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not t:
            continue
        t = t[:max(2000, limit - used)]
        parts.append(f"===== {f.relative_to(root).as_posix()} =====\n{t}")
        names.append(f.relative_to(root).as_posix())
        used += len(t)
        if used >= limit:
            break
    return "\n\n".join(parts), names


def norm(f):
    f = str(f).strip().replace("\\", "/")
    while f.startswith("./"):
        f = f[2:]
    return f


def digest(path, text):
    """Cheap interface summary of a written file, so later files use the right names."""
    if path.endswith(".py"):
        keep = [ln.rstrip() for ln in text.splitlines() if re.match(r"\s{0,4}(def |class |async def |from |import )", ln)]
    else:
        keep = [ln.rstrip() for ln in text.splitlines()[:6]]
    return "\n".join(keep[:35])


class Builder:
    def __init__(self, cfg, router, chan, search=None, bus=None, incoming="incoming", last_file="last_project.json"):
        self.cfg, self.router, self.chan, self.search = cfg, router, chan, search
        self.bc = cfg.get("builder", {})
        self.bus = bus or NullBus()
        self.incoming, self.last_file = incoming, last_file
        self.task = None
        self.stop = False
        self.root = self.state = None
        self.spec = ""
        self._episode = False  # inside a "limits are out" pause, user already told

    # ================= commands =================
    def commands(self):
        return {"/build": self.cmd_build, "/progress": lambda t: self.progress_text(), "/stop": self.cmd_stop, "/go": self.cmd_go}

    def cmd_build(self, text):
        parts = text.split(None, 1)
        rest = parts[1].strip() if len(parts) > 1 else ""
        if not rest:
            return ("Use: /build <folder> [spec.md]\nJemon: /build D:\\hackathon\\myproject\n"
                    "Folder khali hole porer likha ta project er idea hishebe nibo: /build D:\\proj weather bot banao. Na hole folder er .md spec file pore. "
                    "Space thakle folder ta \"quote\" e dao.")
        if os.path.isdir(os.path.expanduser(rest.strip("\"'"))):
            folder, spec = rest, ""
        elif rest[0] in "\"'":
            end = rest.find(rest[0], 1)
            folder, spec = rest[1:end if end > 0 else None], rest[end + 1:].strip() if end > 0 else ""
        else:
            folder, _, spec = rest.partition(" ")
        return self.start(folder, spec.strip().strip("\"'"))

    def cmd_stop(self, text):
        if not self.running():
            return "Kono project cholche na."
        self.stop = True
        return "⏸ Stop korchi. Cholte thaka file ta shesh hole (ba limit wait theke) thambo. Abar chalate: /go"

    def cmd_go(self, text):
        if self.running():
            self.stop = False
            return "Already cholche."
        if self.root and (self.root / STATE).is_file():
            return self.start(str(self.root))
        last = self._last()
        return self.start(last) if last else "Kono project nai. /build <folder> diye shuru koro."

    def running(self):
        return bool(self.task and not self.task.done())

    def start(self, folder, spec_name="", spec_text=""):
        """Used by Telegram and the web UI. Returns a message for the user."""
        if self.running():
            return f"Ekhon already build cholche: {self.state['name'] if self.state else ''}. Age /stop dao."
        root, err = check_folder(folder)
        if err:
            return "❌ " + err
        self.stop = False
        self.task = asyncio.create_task(self._guarded(root, spec_name, spec_text))
        return f"🏗 Build shuru: {root}\nProgress: {root / PROGRESS} (ba /progress)"

    def needs_idea(self, folder):
        """True when there is nothing to build from yet: no saved plan, no .md in the folder, nothing sent on Telegram."""
        root, err = check_folder(folder)
        if err or (root / STATE).is_file() and self._load(root):
            return False
        if root.is_dir() and gather_spec(root)[0]:
            return False
        inc = Path(self.incoming)
        return not (inc.is_dir() and any(f.suffix.lower() in SPEC_EXT for f in inc.iterdir()))

    def _last(self):
        try:
            return json.load(open(self.last_file, encoding="utf-8")).get("path")
        except (OSError, ValueError):
            return None

    def resume_last(self):
        """Called at startup: pick up a project that was building / waiting for limits when the program stopped."""
        last = self._last()
        if not last:
            return None
        try:
            st = json.load(open(Path(last) / STATE, encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if st.get("status") in ("building", "waiting_limits") and st.get("items"):
            return self.start(last)
        return None

    def progress_text(self):
        st = self.state
        if not st:
            last = self._last()
            return "Kono project cholche na." + (f"\nShesh project: {last} (/go diye chalu)" if last else "")
        done = sum(i["status"] == "done" for i in st["items"])
        cur = next((i for i in st["items"] if i["status"] == "doing"), None)
        lines = [f"📁 {st['name']}: {done}/{len(st['items'])} file done, status: {st['status']}"]
        if cur:
            lines.append(f"▶️ Ekhon: {cur['files'][0]}")
        if st.get("waiting_until"):
            lines.append(f"⏳ Limit er jonno wait, ~{dt.datetime.fromtimestamp(st['waiting_until']):%H:%M} e abar try")
        blocked = [i for i in st["items"] if i["status"] == "blocked"]
        if blocked:
            lines.append("⛔ Atke ache: " + ", ".join(i["files"][0] for i in blocked[:6]))
        return "\n".join(lines)

    # ================= state + PROGRESS.md =================
    def save(self, note=None):
        st = self.state
        st["updated"] = dt.datetime.now().isoformat(timespec="seconds")
        if note:
            st["log"] = (st.get("log", []) + [f"{now_s()} {note}"])[-30:]
            self.bus.emit("feed", who="build-lead", text=note)
        tmp = self.root / (STATE + ".tmp")
        tmp.write_text(json.dumps(st, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.root / STATE)
        (self.root / PROGRESS).write_text(self.render(), encoding="utf-8")
        self.emit_project()

    def render(self):
        st = self.state
        items = st["items"]
        done = sum(i["status"] == "done" for i in items)
        label = {"planning": "Planning", "building": "Building", "waiting_limits": "Paused: free API limits are used up",
                 "verifying": "Testing it", "stopped": "Stopped by you (send /go to continue)", "done": "Completed", "failed": "Failed"}.get(st["status"], st["status"])
        out = [f"# {st['name']}: progress", "",
               f"_Kept up to date by the agent team. Last update {dt.datetime.now():%Y-%m-%d %H:%M}._", "",
               f"**Status:** {label}  ", f"**Files:** {done} of {len(items)} done"]
        if st.get("waiting_until"):
            out.append(f"  \n**Next try:** about {dt.datetime.fromtimestamp(st['waiting_until']):%H:%M} (limits reset)")
        out += ["", "## What we are building", "", st.get("summary", ""), "", "## Folder structure", ""]
        out += [f"- `{d}/`" for d in st.get("dirs", [])] or ["- (project root only)"]
        out += ["", "## Checklist", ""]
        for i in items:
            box = {"done": "[x]", "blocked": "[!]"}.get(i["status"], "[ ]")
            line = f"- {box} {i['id']}. " + ", ".join(f"`{f}`" for f in i["files"]) + f": {i['title']}"
            if i["status"] == "doing":
                line += "  (in progress)"
            if i["status"] == "blocked":
                line += f"  (BLOCKED: {i.get('note', '')[:140]})"
            elif i["status"] == "done" and i.get("note"):
                line += f"  ({i['note'][:100]})"
            out.append(line)
        v = st.get("verify")
        if v:
            out += ["", "## Verification", "",
                    f"**Result:** {ver_label(v)}  ", "**Commands:** " + (", ".join(f"`{c}`" for c in v.get("commands", [])) or "none")]
            if v.get("last") and v["status"] != "passed":
                out += ["", "Last failure:", "", "```", v["last"][:900], "```"]
        out += ["", "## Log", ""] + [f"- {x}" for x in reversed(st.get("log", []))]
        return "\n".join(out) + "\n"

    def emit_project(self):
        st = self.state
        if not st:
            return
        self.bus.emit("project", project={
            "name": st["name"], "folder": str(self.root), "status": st["status"], "waiting_until": st.get("waiting_until"),
            "done": sum(i["status"] == "done" for i in st["items"]), "total": len(st["items"]),
            "verify": ver_label(st["verify"]) if st.get("verify") else None,
            "items": [{"id": i["id"], "path": i["files"][0], "n": len(i["files"]), "status": i["status"]} for i in st["items"]]})

    # ================= agents on the office floor =================
    def desk(self, who, status, say=""):
        self.bus.agent(who, status, say)

    def all_desks(self, status, say=""):
        for w in ("build-lead", "build-1", "build-2"):
            self.desk(w, status, say)

    # ================= running =================
    async def _guarded(self, root, spec_name, spec_text):
        self.root = root
        try:
            await self.run_project(root, spec_name, spec_text)
        except _Stopped:
            self.state["status"] = "stopped"
            self.state.pop("waiting_until", None)
            self.save("Stopped by you")
            self.all_desks("idle")
            await self.chan.send(f"⏸ Stopped. {self.progress_text()}\nAbar chalate: /go")
        except NoKeys as e:
            await self._fail(f"Shob API key reject hoise ({e}). Key gulo thik koro, tarpor /go dao.")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            await self._fail(f"{type(e).__name__}: {clip(str(e), 300)}")

    async def _fail(self, why):
        if self.state:
            self.state["status"] = "failed"
            self.state.pop("waiting_until", None)
            self.save(f"Failed: {why[:120]}")
        self.all_desks("error", "Stopped")
        await self.chan.send(f"❌ Build atke gese: {why}\nProgress save kora ache. Thik kore /go dao.")

    async def run_project(self, root, spec_name, spec_text):
        root.mkdir(parents=True, exist_ok=True)
        self.ws = Workspace(root, self.bc.get("sandbox_docker_image", ""), timeout=int(self.bc.get("command_timeout", 300)), protected=(STATE, PROGRESS))
        self.state = self._load(root)
        json.dump({"path": str(root)}, open(self.last_file, "w", encoding="utf-8"))
        if self.state and self.state["status"] == "done" and not spec_text:
            await self.chan.send(f"✅ {self.state['name']} aage-i complete. Notun kore korte {STATE} muche /build dao.")
            return
        if self.state:
            for i in self.state["items"]:
                if i["status"] in ("doing", "blocked"):
                    i["status"], i["attempts"] = "todo", 0
            self.state["status"] = "building"
            if self.state.get("verify", {}).get("status") in ("failed", "running"):
                self.state["verify"].update(status="pending", round=0)
            self.spec = gather_spec(root)[0]
            self.save("Resumed")
            await self.chan.send(f"▶️ Resume: {self.progress_text()}")
        else:
            self.state = {"name": root.name, "status": "planning", "summary": "", "dirs": [], "items": [], "log": []}
            self.save("Planning")
            await self.plan(root, spec_name, spec_text)
        await self.build_all()

    def _load(self, root):
        try:
            st = json.load(open(root / STATE, encoding="utf-8"))
            return st if isinstance(st.get("items"), list) and st["items"] else None
        except (OSError, ValueError):
            return None

    # ---------- planning ----------
    async def plan(self, root, spec_name, spec_text):
        self.all_desks("idle")
        self.desk("build-lead", "thinking", "Reading the spec")
        sd = root / "spec"
        idea = spec_text.strip()
        if spec_name:  # a spec file path, or (on Telegram) the idea written right after the folder
            sp = Path(os.path.expanduser(spec_name))
            if not sp.is_absolute() and (root / spec_name).is_file():
                sp = root / spec_name
            if sp.is_file():
                if sp.parent != root and sp.parent != sd:
                    sd.mkdir(exist_ok=True)
                    (sd / sp.name).write_text(sp.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
            else:
                idea = (idea + "\n" + spec_name).strip()
        if os.path.isdir(self.incoming):  # files you sent the bot on Telegram
            for f in sorted(Path(self.incoming).iterdir()):
                if f.is_file() and f.suffix.lower() in SPEC_EXT:
                    sd.mkdir(exist_ok=True)
                    os.replace(f, sd / f.name)
        self.spec, names = gather_spec(root)
        if not self.spec and not idea:
            idea = (await self.chan.ask("Folder e kono .md spec file nai. Ki banabo ta likho (ek-dui line holeo cholbe), ami nijei SPEC.md "
                                        "likhe nibo. Ba Telegram e .md file pathao, tarpor ekta reply dao.")).strip()
            if len(idea) <= 10:
                gathered, _ = gather_spec(root)
                if not gathered:
                    raise ValueError("no project description given, put a .md file in the folder or describe the project, then /build again")
                idea = ""
        sd.mkdir(exist_ok=True)
        if idea and not self.spec:
            self.desk("build-lead", "working", "Writing SPEC.md")
            try:
                md = await self.llm("manager", [{"role": "system", "content": SPEC_SYSTEM}, {"role": "user", "content": idea[:6000]}],
                                    "build-lead", "Writing SPEC.md from your idea")
                md = re.sub(r"^```(?:markdown|md)?\s*|\s*```$", "", md.strip())
            except NoKeys:
                raise
            except Exception:
                md = ""
            (sd / "SPEC.md").write_text(f"# {root.name}: project spec\n\n> Owner's idea: {idea[:1500]}\n\n{md}\n" if md else idea + "\n", encoding="utf-8")
            await self.chan.send(f"📝 SPEC.md likhe felechi ({sd / 'SPEC.md'}). Chaile edit koro, ami eta theke plan korchi.")
        elif idea:
            (sd / "IDEA.md").write_text(idea + "\n", encoding="utf-8")
        self.spec, names = gather_spec(root)
        if not self.spec:
            raise ValueError("no spec found; put a .md file in the folder or describe the project, then run /build again")
        max_items = int(self.bc.get("max_items", 40))
        msgs = [{"role": "system", "content": PLAN_SYSTEM.replace("{max_items}", str(max_items))},
                {"role": "user", "content": f"PROJECT FOLDER NAME: {root.name}\n\nSPEC FILES: {', '.join(names)}\n\n{clip(self.spec, 20000)}"}]
        plan = None
        for attempt in range(3):
            out = await self.llm("manager", msgs, "build-lead", "Planning the folder structure")
            try:
                plan = self.valid_plan(extract_json(out), max_items)
                break
            except (ValueError, KeyError, TypeError) as e:
                msgs += [{"role": "assistant", "content": out},
                         {"role": "user", "content": f"That plan is not usable ({e}). Reply with the corrected JSON object only."}]
        if not plan:
            raise ValueError("the planner did not return a usable plan after 3 tries")
        dirs = []
        for d in plan["dirs"]:
            try:
                self.ws._safe(d)
                (root / d).mkdir(parents=True, exist_ok=True)
                dirs.append(d)
            except Exception:
                continue
        self.state = {"version": 1, "name": root.name, "status": "building", "summary": plan["summary"], "dirs": dirs,
                      "items": plan["items"], "spec_files": names,
                      "verify": {"status": "pending", "commands": plan.get("verify", []), "round": 0, "last": "", "deps_ok": None}, "started": dt.datetime.now().isoformat(timespec="seconds"), "log": []}
        self.save(f"Plan ready: {len(plan['items'])} items, {len(dirs)} folders")
        self.desk("build-lead", "working", "Plan ready")
        await self.chan.send(f"📋 Plan ready: {root.name}\n{plan['summary']}\n{sum(len(i['files']) for i in plan['items'])} file, "
                             f"{len(dirs)} folder. Ekhon ekta ekta kore likhchi. Progress: {root / PROGRESS}")

    def valid_plan(self, p, max_items):
        if not isinstance(p.get("items"), list) or not p["items"]:
            raise ValueError("no items")
        seen, items = set(), []
        for it in p["items"][:max_items]:
            files = []
            for f in it.get("files") or ([it["path"]] if it.get("path") else []):
                f = norm(f)
                try:
                    self.ws._safe(f, write=True)
                except Exception:
                    continue
                if f and f not in seen:
                    seen.add(f)
                    files.append(f)
            if files:
                items.append({"id": len(items) + 1, "files": files[:3], "title": str(it.get("title") or files[0])[:90],
                              "purpose": str(it.get("purpose", ""))[:700],
                              "depends_on": [d for d in it.get("depends_on", []) if isinstance(d, int) and d < len(items) + 1],
                              "status": "todo", "attempts": 0, "note": ""})
        if not items:
            raise ValueError("no valid file paths")
        dirs = [str(d).strip().replace("\\", "/").strip("/") for d in p.get("dirs", []) if isinstance(d, str)]
        verify = []
        for c in p.get("verify", []) if isinstance(p.get("verify"), list) else []:
            try:
                self.ws._check_cmd(shlex.split(str(c)))
                verify.append(str(c).strip())
            except Exception:
                continue
        return {"summary": str(p.get("summary", ""))[:600], "dirs": [d for d in dirs if d], "items": items, "verify": verify[:3]}

    # ---------- the main loop ----------
    async def build_all(self):
        st = self.state
        total = len(st["items"])
        marks = {25, 50, 75}
        for it in st["items"]:
            if it["status"] != "todo":
                continue
            self.check_stop()
            await self.do_item(it)
            done = sum(i["status"] == "done" for i in st["items"])
            pct = done * 100 // total
            hit = [m for m in sorted(marks) if pct >= m]
            if hit:
                marks -= set(hit)
                await self.chan.send(f"📈 {done}/{total} file done ({pct}%)")
            await asyncio.sleep(float(self.bc.get("between_items_sec", 2)))
        if self.bc.get("verify", True):
            await self.verify_project()
        problems = await self.final_check()
        blocked = [i for i in st["items"] if i["status"] == "blocked"]
        done = sum(i["status"] == "done" for i in st["items"])
        st["status"] = "done"
        st.pop("waiting_until", None)
        self.save(f"Finished: {done}/{total} done, {len(blocked)} blocked")
        self.all_desks("done", "Project finished")
        msg = f"✅ Task completed: {st['name']}\n{done}/{total} file likha hoyeche. Folder: {self.root}"
        v = st.get("verify")
        if v and v["status"] == "passed":
            msg += "\n🧪 Test: PASSED (" + ", ".join(v["commands"]) + ")"
        elif v and v["status"] == "failed":
            msg += f"\n🧪 Test: FAIL hoyeche {v['round']} bar fix korar por-o. Details PROGRESS.md te. Tumi nijei ekbar chalaye dekho.\n" + clip(v.get("last", ""), 300)
        elif v and v["status"] == "skipped":
            msg += "\n🧪 Test chalano hoyni: " + (v.get("last") or "")
        if blocked:
            msg += "\n⛔ Atke ache (/go dile abar chesta korbe): " + ", ".join(i["files"][0] for i in blocked[:8])
        if problems:
            msg += "\n⚠️ Syntax shomossha: " + ", ".join(problems[:8])
        await self.chan.send(msg)
        try:
            await self.chan.send_file(str(self.root / PROGRESS))
        except Exception:
            pass

    # ================= really running it: install, test, fix, repeat =================
    def venv_py(self):
        return ".venv/bin/python" if (os.name != "nt" or self.bc.get("sandbox_docker_image")) else ".venv/Scripts/python.exe"

    def translate(self, cmd):
        """python / pytest / pip -> the project's own .venv once it exists."""
        argv = shlex.split(cmd)
        vp = self.venv_py()
        if argv and (self.root / vp).is_file():
            if argv[0] in ("python", "python3"):
                argv[0] = vp
            elif argv[0] == "pytest":
                argv = [vp, "-m", "pytest"] + argv[1:]
            elif argv[0] in ("pip", "pip3"):
                argv = [vp, "-m", "pip"] + argv[1:]
        return shlex.join(argv)

    def packages(self):
        f = self.root / "requirements.txt"
        if not f.is_file():
            return []
        names = []
        for ln in f.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.split("#")[0].strip()
            if ln and not ln.startswith("-"):
                names.append(re.split(r"[<>=!~\[; ]", ln)[0])
        return names

    async def approve_deps(self, names):
        mode = str(self.bc.get("install_deps", "ask")).lower()
        if mode == "auto":
            return True
        if mode == "off":
            return False
        ans = await self.chan.ask("🧪 Test chalate ei package gulo install korte hobe, shudhu project er .venv e (tomar baki Python e kichu hobe na): "
                                  + ", ".join(names[:25]) + ".\nPackage er nam model likhse, tai nam gulo chine nio, vul/fake nam thakle malware hote pare. "
                                  "Install korbo? (yes / no)")
        return ans.strip().lower().startswith(("y", "h"))  # yes / ha / haa

    async def setup_steps(self, v):
        steps = []
        names = self.packages()
        if names:
            if v.get("deps_ok") is None:
                v["deps_ok"] = await self.approve_deps(names)
                self.save("Package install " + ("approved" if v["deps_ok"] else "declined"))
            if v["deps_ok"]:
                if not (self.root / self.venv_py()).is_file():
                    steps.append("python -m venv .venv")
                h = hashlib.md5((self.root / "requirements.txt").read_bytes()).hexdigest()
                if v.get("installed") != h:
                    steps.append((f"{self.venv_py()} -m pip install -r requirements.txt", h))
        elif (self.root / "package.json").is_file() and v.get("deps_ok") is not False and not (self.root / "node_modules").is_dir():
            if v.get("deps_ok") is None:
                v["deps_ok"] = await self.approve_deps(["(npm packages from package.json)"])
            if v["deps_ok"]:
                steps.append("npm install --ignore-scripts")
        return steps

    async def run_checks(self, v):
        """-> (ok, command, output). Setup first (venv, install), then the test commands."""
        steps = await self.setup_steps(v)
        if v.get("deps_ok") is False and (self.packages() or (self.root / "package.json").is_file()):
            return True, "", "declined"
        for step in steps + v["commands"]:
            cmd, tag = (step if isinstance(step, tuple) else (step, None))
            self.desk("build-2", "working", f"Running {cmd[:34]}")
            try:
                code, out = await self.ws.run(cmd if step in steps else self.translate(cmd))
            except Exception as e:
                code, out = 1, str(e)
            if code != 0:
                return False, cmd, out
            if tag:
                v["installed"] = tag
        return True, "", ""

    async def verify_project(self):
        st = self.state
        v = st.setdefault("verify", {"status": "pending", "commands": [], "round": 0, "last": "", "deps_ok": None})
        if v["status"] in ("passed", "skipped"):
            return
        if not v["commands"]:  # the plan named no command: guess one if there are tests
            has_tests = any(self.root.glob("test*.py")) or any((self.root / "tests").glob("test*.py"))
            if has_tests:
                v["commands"] = ["python -m pytest -q" if "pytest" in [n.lower() for n in self.packages()] else "python -m unittest discover"]
        if not v["commands"]:
            v.update(status="skipped", last="the plan has no test command and there are no test files")
            self.save("No automatic test available, skipped")
            return
        st["status"], v["status"] = "verifying", "running"
        self.save("Testing the project")
        self.desk("build-lead", "working", "Waiting for the test run")
        rounds = int(self.bc.get("verify_rounds", 3))
        for rnd in range(rounds + 1):
            self.check_stop()
            v["round"] = rnd
            self.desk("build-2", "working", "Running the tests")
            ok, cmd, out = await self.run_checks(v)
            if ok and out == "declined":
                v.update(status="skipped", last="package install was not approved, so the tests were not run")
                self.save("Tests skipped (install declined)")
                return
            if ok:
                v.update(status="passed", last="")
                self.save("Tests passed")
                self.desk("build-2", "done", "Tests passed")
                return
            v["last"] = f"$ {cmd}\n{clip(out, 900)}"
            self.save(f"Check failed: {cmd[:60]} (fix round {rnd + 1}/{rounds})" if rnd < rounds else f"Check still failing: {cmd[:60]}")
            self.desk("build-2", "error", "Found a failure")
            if rnd >= rounds:
                break
            self.bus.emit("handoff", frm="build-2", to="build-1", label="Fix")
            await self.fix(cmd, out)
        v["status"] = "failed"
        self.save("Tests still failing after the fix rounds")

    def files_in(self, text, limit=4):
        found = []
        for m in re.finditer(r'([A-Za-z0-9_./\\-]+\.(?:py|js|ts|json|html|css|txt|md))', text):
            rel = m.group(1).replace("\\", "/")
            try:  # tracebacks print absolute paths
                rel_in_root = Path(rel).resolve().relative_to(self.root.resolve()).as_posix() if rel.startswith("/") or ":" in rel[:3] else rel
            except ValueError:
                rel_in_root = rel
            for cand in (rel_in_root, rel.split("/work/")[-1], rel.lstrip("./")):
                p = self.root / cand
                try:
                    p.resolve().relative_to(self.root.resolve())
                except ValueError:
                    continue
                if p.is_file() and ".venv" not in p.parts and cand not in found:
                    found.append(cand)
                    break
            if len(found) >= limit:
                break
        return found

    async def fix(self, cmd, out):
        st = self.state
        names = self.files_in(cmd + "\n" + out)
        for it in st["items"]:  # always show the files of the plan too, small
            if len(names) >= 4:
                break
            for f in it["files"]:
                if f not in names and f.endswith((".py", ".js")) and f in cmd:
                    names.append(f)
        shown = "\n\n".join(f"--- {f} ---\n{clip((self.root / f).read_text(encoding='utf-8', errors='replace'), 3500)}" for f in names)
        user = (f"PROJECT SPEC (excerpt):\n{clip(self.spec, 5000)}\n\nPLAN: {st['summary']}\nFILES: " +
                ", ".join(f for i in st["items"] for f in i["files"]) +
                f"\n\nFAILED COMMAND: {cmd}\nOUTPUT:\n{clip(out, 3000)}\n\nFILES INVOLVED:\n{shown or '(none found in the output, use @@ls and @@read)'}")
        msgs = [{"role": "system", "content": FIX_SYSTEM}, {"role": "user", "content": user}]
        self.desk("build-1", "thinking", "Reading the failure")
        for _ in range(3):
            self.check_stop()
            reply = await self.llm("coder", msgs, "build-1", "Fixing: " + cmd[:30])
            results, wrote = [], False
            for name, arg, body in parse_actions(reply):
                if name == "done":
                    break
                r = await self.ws.execute(name, arg, body, self.search)
                wrote = wrote or (name == "write" and not r.startswith("ERROR"))
                if name == "write":
                    self.desk("build-1", "working", f"Fixed {arg.strip()[:36]}")
                results.append(r)
            if wrote:
                self.save("Applied a fix")
                return
            msgs += [{"role": "assistant", "content": reply}, {"role": "user", "content": "\n\n".join(results) or "Write the fixed files with @@write."}]

    def check_stop(self):
        if self.stop:
            raise _Stopped()

    async def do_item(self, it):
        st, root = self.state, self.root
        it["status"] = "doing"
        it["attempts"] += 1
        first = it["files"][0]
        self.save(f"Started #{it['id']} {first}")
        self.desk("build-lead", "working", f"Assigning {first}")
        self.bus.emit("handoff", frm="build-lead", to="build-1", label=first.split("/")[-1])
        try:
            note = await self.write_files(it)
            it["status"], it["note"] = "done", note[:120]
            self.save(f"Done #{it['id']} {first}")
            self.desk("build-1", "done", "Delivered")
            self.bus.emit("handoff", frm="build-1", to="build-lead", label="Done")
        except (_Stopped, NoKeys, asyncio.CancelledError):
            it["status"] = "todo"
            it["attempts"] -= 1
            self.save()
            raise
        except Exception as e:
            it["note"] = str(e)[:200]
            it["status"] = "todo" if it["attempts"] < int(self.bc.get("max_attempts", 3)) else "blocked"
            self.save(f"#{it['id']} {first} failed ({it['status']}): {clip(str(e), 100)}")
            self.desk("build-1", "error", "Could not finish this file")
            if it["status"] == "todo":
                await self.do_item(it)

    def item_prompt(self, it):
        st, root = self.state, self.root
        by_id = {i["id"]: i for i in st["items"]}
        plan_lines = []
        for i in st["items"]:
            mark = "OK " if i["status"] == "done" else "-- "
            plan_lines.append(f"{mark}{', '.join(i['files'])}: {i['title']}")
        parts = [f"PROJECT SPEC (excerpt):\n{clip(self.spec, int(self.bc.get('spec_chars', 9000)))}",
                 f"PLAN: {st['summary']}", "FILES IN THE PLAN (OK = already written):\n" + "\n".join(plan_lines)]
        deps, used = [], 0
        for d in it["depends_on"]:
            for f in by_id.get(d, {}).get("files", []):
                p = root / f
                if p.is_file() and used < 12000:
                    t = clip(p.read_text(encoding="utf-8", errors="replace"), 3500)
                    used += len(t)
                    deps.append(f"--- {f} ---\n{t}")
        if deps:
            parts.append("CODE YOU DEPEND ON (already written, use it exactly as is):\n" + "\n\n".join(deps))
        dig = []
        for i in st["items"]:
            if i["status"] == "done" and i["id"] not in it["depends_on"]:
                for f in i["files"]:
                    p = root / f
                    if p.is_file():
                        dig.append(f"--- {f} ---\n{digest(f, p.read_text(encoding='utf-8', errors='replace'))}")
        if dig:
            parts.append("OTHER WRITTEN FILES (interfaces only):\n" + clip("\n".join(dig), 6000))
        parts.append(f"YOUR TASK: item #{it['id']} {it['title']}\nWrite exactly these files: {', '.join(it['files'])}\nWhat they must do: {it['purpose']}")
        if it.get("note") and it["attempts"] > 1:
            parts.append(f"A previous attempt failed: {it['note']}")
        return "\n\n".join(parts)

    async def write_files(self, it):
        ws, root = self.ws, self.root
        msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": self.item_prompt(it)}]
        written, summary = set(), None
        for step in range(int(self.bc.get("steps", 8))):
            self.check_stop()
            out = await self.llm("coder", msgs, "build-1", f"Writing {it['files'][0]}")
            acts = parse_actions(out)
            if not acts:
                msgs += [{"role": "assistant", "content": out},
                         {"role": "user", "content": "No @@ commands found. Write the files with @@write blocks, then @@done."}]
                continue
            results = []
            for name, arg, body in acts:
                if name == "done":
                    summary = arg or "done"
                    break
                r = await ws.execute(name, arg, body, self.search)
                if name == "write" and not r.startswith("ERROR"):
                    written.add(norm(arg))
                    self.desk("build-1", "working", f"Wrote {arg.strip()[:40]}")
                results.append(r)
            missing = [f for f in it["files"] if f not in written and not (summary and (root / f).is_file())]
            if not missing:
                self.desk("build-2", "working", "Checking syntax")
                self.bus.emit("handoff", frm="build-1", to="build-2", label="Check")
                errs = self.syntax_errors(it["files"])
                if not errs:
                    self.desk("build-2", "done", "Looks fine")
                    return summary or f"wrote {', '.join(it['files'])}"
                self.desk("build-2", "error", "Found an error")
                results.append("SYNTAX CHECK FAILED, fix these files and write them again completely:\n" + "\n".join(errs))
                summary = None
            elif summary is not None:
                results.append(f"You said @@done but these files are not written: {', '.join(missing)}. Write them now.")
                summary = None
            else:
                results.append(f"Still to write: {', '.join(missing)}")
            msgs += [{"role": "assistant", "content": out}, {"role": "user", "content": "\n\n".join(results)}]
            if len(msgs) > 12:
                msgs = msgs[:2] + msgs[-8:]
        raise RuntimeError(f"step limit reached, not finished: {', '.join(it['files'])}")

    def syntax_errors(self, files):
        errs = []
        for f in files:
            p = self.root / f
            try:
                src = p.read_text(encoding="utf-8", errors="replace")
                if f.endswith(".py"):
                    compile(src, f, "exec")  # parses only, never runs the code
                elif f.endswith(".json"):
                    json.loads(src)
            except SyntaxError as e:
                errs.append(f"{f} line {e.lineno}: {e.msg}")
            except ValueError as e:
                errs.append(f"{f}: invalid JSON ({e})")
            except OSError:
                errs.append(f"{f}: file missing")
        return errs

    async def final_check(self):
        self.desk("build-2", "working", "Final check of every file")
        bad = []
        for it in self.state["items"]:
            if it["status"] == "done":
                bad += self.syntax_errors(it["files"])
        return bad

    # ================= one LLM call that survives rate limits =================
    async def llm(self, prefer, msgs, who, doing):
        order = [prefer] + [r for r in self.bc.get("roles", ["coder", "writer", "research", "manager", "reviewer"])
                            if r != prefer and r in self.cfg["roles"]]
        while True:
            self.desk(who, "thinking", doing)
            waits, dead = [], 0
            for role in order:
                try:
                    out = await self.router.complete(role, msgs, max_wait=0)
                except LimitsHit as e:
                    waits.append(e.wait if e.wait is not None else 60)
                    continue
                except NoKeys:
                    dead += 1
                    continue
                if self._episode:
                    self._episode = False
                    self.state["status"] = "building"
                    self.state.pop("waiting_until", None)
                    self.save("Limits are back, continuing")
                    await self.chan.send("▶️ Limit ferot ashche, kaj abar cholche.")
                return out
            if dead == len(order):
                raise NoKeys("all keys rejected")
            await self.wait_for_limits(min(waits) if waits else 60)

    async def wait_for_limits(self, wait):
        wait = max(float(self.bc.get("min_sleep_sec", 15)), min(wait + 5, float(self.bc.get("max_sleep_min", 120)) * 60))
        st = self.state
        st["status"], st["waiting_until"] = "waiting_limits", time.time() + wait
        done = sum(i["status"] == "done" for i in st["items"])
        self.save(f"Free limits used up. Next try about {dt.datetime.fromtimestamp(st['waiting_until']):%H:%M}")
        self.all_desks("waiting", f"Limits out, back ~{dt.datetime.fromtimestamp(st['waiting_until']):%H:%M}")
        if not self._episode:
            self._episode = True
            await self.chan.send(f"⏳ Shob free key er limit shesh. {done}/{len(st['items'])} file done, kaj save kora ache ({PROGRESS}). "
                                 f"~{dt.datetime.fromtimestamp(st['waiting_until']):%H:%M} e abar try korbo, limit reset hoile nijei cholbe. "
                                 "PC ta on rakho (off hole /build dile ba main.py abar chalale ekhan theke-i chalu hobe).")
        end = time.time() + wait
        while time.time() < end:
            self.check_stop()
            await asyncio.sleep(min(5, max(0.05, end - time.time())))
