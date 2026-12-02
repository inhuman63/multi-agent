"""Autopilot: a backlog the agent works through by itself, one branch + PR per item.

You give instructions on Telegram (/work ...). The agent plans them into small backlog items, and
during work hours picks one at a time:
    new branch -> code loop with tools -> tests -> reviewer -> secret scan -> commit -> push -> PR
Hard rules enforced in code (not by prompting): it only ever pushes `agent/*` branches, never the
default branch; it refuses to commit secret-like files or anything matching your real API keys.
"""
import asyncio
import datetime as dt
import os
import re
import shutil
import sqlite3

from events import NullBus
from manager import extract_json
from router import AllExhausted
from tools import Workspace, clip, parse_actions

SYSTEM = """You are an autonomous software engineer working inside ONE git repository (your current directory).
Talk ONLY in commands. Each command starts with @@ at the beginning of a line; you get the outputs back.

@@ls [dir]               list a folder
@@read <path>            read a file
@@write <path>           replace a whole file; put the content on the next lines, end with a line that is exactly @@end
@@run <command>          run python / pytest / pip / node / npm, or git status|diff|log|show (no shell, no pipes)
@@search <query>         search the web (use sparingly)
@@done <summary>         finish: say what you changed and anything left unfinished

Rules:
- Make the smallest change that fully does the task. Read existing code before editing it.
- Always write COMPLETE files (no "..." placeholders). Then run the code or tests to check it.
- Never put secrets or API keys in files. Do not touch .env or .git. You cannot delete files or push; the system commits and opens the PR.
- If you are blocked, stop with @@done and explain why. Do not loop forever."""

SECRET_RES = [r"AIza[0-9A-Za-z_\-]{30,}", r"tvly-[A-Za-z0-9]{10,}", r"gh[pousr]_[A-Za-z0-9]{30,}",
              r"sk-[A-Za-z0-9_\-]{20,}", r"-----BEGIN [A-Z ]*PRIVATE KEY-----", r"\b\d{8,10}:[A-Za-z0-9_\-]{35}\b"]
KINDS = {"code", "research", "docs"}


class GitError(Exception):
    pass


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "task"


def _hm(s):
    h, m = s.strip().split(":")
    return int(h) * 60 + int(m)


def is_secret_name(path):
    n = os.path.basename(path).lower()
    return ((n.startswith(".env") and not n.endswith((".example", ".sample")))
            or n.endswith((".pem", ".key")) or n.startswith("id_rsa") or ".agent_home" in path)


class Autopilot:
    def __init__(self, cfg, router, chan, search=None, db="agent_team.db", bus=None):
        self.cfg, self.router, self.chan, self.search = cfg, router, chan, search
        self.bus = bus or NullBus()
        self.ap = cfg["autopilot"]
        self.projects = {n: {**p, "path": os.path.abspath(os.path.expanduser(p["path"]))}
                         for n, p in self.ap["projects"].items()}
        self.db = sqlite3.connect(db)
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS backlog(
            id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT, title TEXT, detail TEXT, kind TEXT,
            status TEXT DEFAULT 'todo', branch TEXT, pr TEXT, note TEXT, attempts INTEGER DEFAULT 0,
            created TEXT, finished_day TEXT)""")
        self.paused, self.current, self.last_summary = False, None, None
        self.wake = asyncio.Event()

    # ================= Telegram commands =================
    def commands(self):
        return {"/work": self.cmd_work, "/backlog": self.cmd_backlog, "/today": lambda t: self.today_text(),
                "/pause": self.cmd_pause, "/resume": self.cmd_resume, "/skip": self.cmd_skip,
                "/retry": self.cmd_retry}

    def cmd_work(self, text):
        parts = text.split(None, 1)
        rest = parts[1].strip() if len(parts) > 1 else ""
        names = ", ".join(self.projects)
        if not rest:
            return f"Use: /work [project] <instruction>\nProjects: {names}"
        first, _, after = rest.partition(" ")
        if first in self.projects:
            project, instr = first, after.strip()
        elif len(self.projects) == 1:
            project, instr = next(iter(self.projects)), rest
        else:
            return f"Kon project? {names}\n/work <project> <instruction>"
        if not instr:
            return "Instruction ta likho."
        asyncio.create_task(self._plan_and_add(project, instr))
        return "⏳ Task gulo backlog er jonno bhag korchi..."

    def cmd_backlog(self, text):
        rows = self.db.execute("SELECT * FROM backlog WHERE status IN ('todo','doing','blocked') ORDER BY id LIMIT 15").fetchall()
        if not rows:
            return "Backlog khali. /work diye kaj dao."
        icon = {"todo": "⏳", "doing": "▶️", "blocked": "⛔"}
        return "\n".join(f"{icon[r['status']]} #{r['id']} [{r['project']}] {r['title']}"
                         + (f"  ({r['note']})" if r["status"] == "blocked" and r["note"] else "") for r in rows)

    def cmd_pause(self, text):
        self.paused = True
        return "⏸ Autopilot pause. Cholte thaka kaj ta shesh hobe, notun kaj nibe na. /resume diye chalu koro."

    def cmd_resume(self, text):
        self.paused = False
        self.wake.set()
        return "▶️ Autopilot chalu."

    def cmd_skip(self, text):
        return self._set_status(text, "skipped", "⏭ #{} skip kora holo.")

    def cmd_retry(self, text):
        msg = self._set_status(text, "todo", "🔁 #{} abar queue e.")
        self.wake.set()
        return msg

    def _set_status(self, text, status, fmt):
        m = re.search(r"\d+", text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else "")
        if not m:
            return "Id dao, jemon: " + text.split()[0] + " 3"
        i = int(m.group())
        cur = self.db.execute("UPDATE backlog SET status=?, attempts=0 WHERE id=? AND status IN ('todo','blocked','skipped')",
                              (status, i))
        self.db.commit()
        return fmt.format(i) if cur.rowcount else f"#{i} paoa jay nai ba ekhon cholche."

    # ================= backlog =================
    def add(self, project, title, detail, kind="code"):
        cur = self.db.execute("INSERT INTO backlog(project,title,detail,kind,created) VALUES(?,?,?,?,?)",
                              (project, title, detail, kind, dt.datetime.now().isoformat(timespec="seconds")))
        self.db.commit()
        return cur.lastrowid

    def _set(self, i, **f):
        cols = ", ".join(f"{k}=?" for k in f)
        self.db.execute(f"UPDATE backlog SET {cols} WHERE id=?", (*f.values(), i))
        self.db.commit()

    def next_item(self):
        return self.db.execute("SELECT * FROM backlog WHERE status='todo' ORDER BY id LIMIT 1").fetchone()

    def done_today(self):
        return self.db.execute("SELECT COUNT(*) FROM backlog WHERE status='done' AND finished_day=?",
                               (str(dt.date.today()),)).fetchone()[0]

    async def _plan_and_add(self, project, instruction):
        system = ("You plan work for an autonomous coding agent. Turn the instruction into 1-5 SMALL, "
                  "independent backlog items; each should fit one pull request. Reply ONLY JSON: "
                  '{"items":[{"title":"short","detail":"self-contained brief with acceptance criteria",'
                  '"kind":"code|research|docs"}]}. One item is fine if the instruction is small.')
        try:
            data = extract_json(await self.router.complete(self.cfg.get("manager_role", "manager"), [
                {"role": "system", "content": system}, {"role": "user", "content": instruction}]))
            items = [{"title": str(i["title"])[:120], "detail": str(i.get("detail", ""))[:1500],
                      "kind": i.get("kind") if i.get("kind") in KINDS else "code"} for i in data["items"][:5]]
            if not items:
                raise ValueError("no items")
        except Exception:
            items = [{"title": instruction[:80], "detail": instruction, "kind": "code"}]
        ids = [self.add(project, **it) for it in items]
        lines = "\n".join(f"#{i} [{it['kind']}] {it['title']}" for i, it in zip(ids, items))
        when = "" if self.in_work_hours() else f"\n(Ekhon work hours er baire, kaj shuru hobe {self.ap.get('work_hours', '09:00-23:00').split('-')[0]} e.)"
        await self._say(f"📥 Backlog e add holo ({project}):\n{lines}{when}")
        self.wake.set()
        return ids

    # ================= time / loop =================
    def in_work_hours(self):
        a, b = self.ap.get("work_hours", "09:00-23:00").split("-")
        n = dt.datetime.now()
        return _hm(a) <= n.hour * 60 + n.minute < _hm(b)

    async def _say(self, text):
        try:
            await self.chan.send(text)
        except Exception:
            pass

    async def _idle(self, sec):
        self.wake.clear()
        try:
            await asyncio.wait_for(self.wake.wait(), sec)
        except asyncio.TimeoutError:
            pass

    async def run_forever(self):
        idle = self.ap.get("idle_poll_sec", 30)
        while True:
            try:
                await self._maybe_summary()
                if (self.paused or not self.in_work_hours()
                        or self.done_today() >= self.ap.get("max_items_per_day", 6)):
                    await self._idle(idle)
                    continue
                it = self.next_item()
                if not it:
                    await self._idle(idle)
                    continue
                await self.process(it)
                await asyncio.sleep(self.ap.get("between_items_sec", 180))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                await self._say(f"⚠️ autopilot error: {e}")
                await asyncio.sleep(60)

    async def _maybe_summary(self):
        t = self.ap.get("summary_time")
        n = dt.datetime.now()
        if t and self.last_summary != str(n.date()) and n.hour * 60 + n.minute >= _hm(t):
            self.last_summary = str(n.date())
            await self._say(self.today_text())

    def today_text(self):
        day = str(dt.date.today())
        done = self.db.execute("SELECT * FROM backlog WHERE status='done' AND finished_day=?", (day,)).fetchall()
        blocked = self.db.execute("SELECT * FROM backlog WHERE status='blocked' AND finished_day=?", (day,)).fetchall()
        todo = self.db.execute("SELECT COUNT(*) FROM backlog WHERE status='todo'").fetchone()[0]
        out = [f"📊 Aj ({day}): {len(done)} done, {len(blocked)} blocked, {todo} baki"]
        out += [f"✅ #{r['id']} {r['title']}\n   {r['pr'] or ''}" for r in done]
        out += [f"⛔ #{r['id']} {r['title']} ({r['note']})" for r in blocked]
        return "\n".join(out)

    def status(self):
        c = {r[0]: r[1] for r in self.db.execute("SELECT status, COUNT(*) FROM backlog GROUP BY status")}
        s = (f"autopilot: {'PAUSED' if self.paused else 'on'}, hours {self.ap.get('work_hours', '09:00-23:00')}, "
             f"todo {c.get('todo', 0)}, blocked {c.get('blocked', 0)}, done today "
             f"{self.done_today()}/{self.ap.get('max_items_per_day', 6)}")
        return s + (f"\nnow: {self.current}" if self.current else "")

    # ================= git =================
    async def _git(self, root, *args, check=True, timeout=120):
        proc = await asyncio.create_subprocess_exec(
            "git", *args, cwd=root, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise GitError(f"git {' '.join(args)} timed out")
        text = out.decode(errors="replace")
        if check and proc.returncode:
            raise GitError(f"git {' '.join(args)} failed: {clip(text, 500)}")
        return text

    async def prepare_branch(self, root, branch):
        default = self.ap.get("default_branch", "main")
        if (await self._git(root, "status", "--porcelain")).strip():
            raise GitError("project folder has uncommitted changes; the agent needs its own dedicated clone")
        await self._git(root, "fetch", "origin", timeout=300)
        await self._git(root, "checkout", default)
        await self._git(root, "merge", "--ff-only", f"origin/{default}")
        await self._git(root, "checkout", "-b", branch)
        excl = os.path.join(root, ".git", "info", "exclude")
        if os.path.isdir(os.path.dirname(excl)):
            have = open(excl).read() if os.path.exists(excl) else ""
            with open(excl, "a") as f:
                for pat in (".agent_home/", "__pycache__/", ".env"):
                    if pat not in have:
                        f.write(pat + "\n")

    def _known_secrets(self):
        vals = set()
        for k, v in os.environ.items():
            if k.endswith("_KEYS") or k in ("TELEGRAM_TOKEN", "GITHUB_TOKEN"):
                vals.update(x.strip() for x in v.split(",") if len(x.strip()) >= 8)
        return vals

    def scan_secrets(self, diff):
        added = "\n".join(l for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++"))
        for pat in SECRET_RES:
            if re.search(pat, added):
                return pat
        if any(v in added for v in self._known_secrets()):
            return "one of your real API keys"
        return None

    async def stage_and_check(self, root):
        await self._git(root, "add", "-A")
        names = [n for n in (await self._git(root, "diff", "--cached", "--name-only")).splitlines() if n]
        bad = [n for n in names if is_secret_name(n)]
        if bad:
            raise GitError(f"refusing to commit secret-like files: {bad}")
        diff = await self._git(root, "diff", "--cached")
        hit = self.scan_secrets(diff)
        if hit:
            raise GitError(f"possible secret in the diff ({hit}); nothing was committed")
        return diff

    async def push(self, root, branch):
        default, prefix = self.ap.get("default_branch", "main"), self.ap.get("branch_prefix", "agent/")
        if branch == default or not branch.startswith(prefix):
            raise GitError(f"refusing to push '{branch}': the agent only pushes {prefix}* branches, never {default}")
        await self._git(root, "push", "-u", "origin", f"{branch}:{branch}", timeout=300)

    async def open_pr(self, root, branch, title, body, draft):
        default = self.ap.get("default_branch", "main")
        if shutil.which("gh"):
            args = ["gh", "pr", "create", "--base", default, "--head", branch, "--title", title, "--body", body]
            proc = await asyncio.create_subprocess_exec(
                *(args + (["--draft"] if draft else [])), cwd=root, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await proc.communicate()
            if proc.returncode == 0 and out.strip():
                return out.decode().strip().splitlines()[-1]
        remote = (await self._git(root, "remote", "get-url", "origin", check=False)).strip()
        m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", remote)
        if m:
            return f"https://github.com/{m[1]}/{m[2]}/compare/{default}...{branch}?expand=1"
        return f"(branch {branch} pushed)"

    async def restore(self, root):
        prefix, default = self.ap.get("branch_prefix", "agent/"), self.ap.get("default_branch", "main")
        try:
            cur = (await self._git(root, "rev-parse", "--abbrev-ref", "HEAD")).strip()
            if cur.startswith(prefix):  # only ever reset the agent's own branch
                await self._git(root, "reset", "--hard")
                await self._git(root, "clean", "-fd")
            await self._git(root, "checkout", default)
        except GitError:
            pass

    def _ui(self, i, title, status, progress, say, agent=None):
        self.bus.emit("task", run="autopilot", id=i, dept="autopilot", title=title, status=status, progress=progress)
        self.bus.agent("autopilot", agent or "working", say)

    # ================= one backlog item =================
    async def process(self, it):
        i, title = it["id"], it["title"]
        proj = self.projects.get(it["project"])
        if not proj:
            self._set(i, status="blocked", note="unknown project", finished_day=str(dt.date.today()))
            return
        if it["attempts"] >= 3:
            self._set(i, status="blocked", note="failed 3 times", finished_day=str(dt.date.today()))
            return
        root = proj["path"]
        branch = f"{self.ap.get('branch_prefix', 'agent/')}{dt.date.today():%Y%m%d}-{i}-{slug(title)}"
        self._set(i, status="doing", branch=branch, attempts=it["attempts"] + 1)
        self.current = f"#{i} {title}"
        await self._say(f"▶️ #{i} [{it['project']}] {title}\nbranch: {branch}")
        self._ui(i, title, "running", 0.05, "Opening a new branch")
        self.bus.emit("feed", who="autopilot", text=f"Started #{i}: {title}")
        ws = Workspace(root, self.ap.get("sandbox_docker_image", ""), self.ap.get("docker_network", "bridge"))
        try:
            await self.prepare_branch(root, branch)
            summary = await self.code_loop(ws, it)

            self._ui(i, title, "running", 0.7, "Running tests")
            tests, out = await self.run_tests(ws)
            if tests == "failed":
                await self.code_loop(ws, it, feedback=f"The tests FAIL. Fix the code:\n{out}",
                                     prior=summary, steps=10)
                tests, out = await self.run_tests(ws)
                tests = "failed" if tests == "failed" else f"{tests} after fix"

            diff = await self.stage_and_check(root)
            if not diff.strip():
                raise GitError("the agent made no changes")
            self._ui(i, title, "running", 0.8, "Reviewer is checking the diff")
            verdict = await self.review(it, diff)
            if not verdict.upper().startswith("PASS"):
                await self.code_loop(ws, it, feedback=f"Reviewer found problems. Fix them:\n{verdict}",
                                     prior=summary, steps=10)
                diff = await self.stage_and_check(root)
                verdict = await self.review(it, diff)
            ok = verdict.upper().startswith("PASS") and tests != "failed"

            self._ui(i, title, "running", 0.92, "Committing and pushing the branch")
            await self._git(root, "commit", "-q", "-m", f"agent: {title}\n\n{clip(summary, 800)}")
            await self.push(root, branch)
            body = f"{summary}\n\nTests: {tests}\nReview: {clip(verdict, 600)}\n\n_Made by the autopilot agent._"
            pr = await self.open_pr(root, branch, f"agent: {title}", body, draft=not ok)
            self._set(i, status="done", pr=pr, note=f"review: {verdict[:80]}", finished_day=str(dt.date.today()))
            self._ui(i, title, "done", 1, "PR opened" if ok else "Draft PR (needs a look)", agent="done")
            self.bus.emit("feed", who="autopilot", text=f"Finished #{i}: {title}")
            flag = "✅" if ok else "⚠️ (draft, review/test e shomossha)"
            await self._say(f"{flag} #{i} {title}\n{clip(summary, 500)}\nTests: {tests} | Review: {clip(verdict, 200)}\n{pr}")
        except AllExhausted as e:
            self._set(i, status="todo", note=f"limits: {e}")
            self._ui(i, title, "queued", 0, "Waiting for free limits", agent="waiting")
            await self._say(f"⏳ Free limit shesh, #{i} pore abar korbo ({self.ap.get('limit_backoff_sec', 1800) // 60} min wait).")
            await self.restore(root)
            await asyncio.sleep(self.ap.get("limit_backoff_sec", 1800))
        except Exception as e:
            self._set(i, status="blocked", note=str(e)[:200], finished_day=str(dt.date.today()))
            self._ui(i, title, "failed", 1, str(e)[:80], agent="error")
            await self._say(f"⛔ #{i} {title} atke gese: {clip(str(e), 400)}\n(/retry {i} dile abar chesta korbe)")
        finally:
            self.current = None
            await self.restore(root)

    async def code_loop(self, ws, it, feedback="", prior="", steps=None):
        steps = steps or self.ap.get("max_steps", 25)
        readme = ""
        for n in ("README.md", "readme.md"):
            p = ws.root / n
            if p.is_file():
                readme = p.read_text(encoding="utf-8", errors="replace")[:1500]
                break
        user = (f"Task kind: {it['kind']}\nTask: {it['title']}\nDetails: {it['detail']}\n\n"
                f"Project files:\n{ws.ls('.')}\n\nREADME:\n{readme}")
        if it["kind"] == "research":
            user += "\n\nThis is a research task: use @@search, then write a markdown note under notes/ with source URLs."
        if prior:
            user += f"\n\nYour earlier work: {prior}"
        if feedback:
            user += f"\n\nFEEDBACK TO ADDRESS (edit the existing files):\n{feedback}"
        msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]
        searches = 0
        for step in range(steps):
            self.bus.agent("autopilot", "thinking", "Planning the next step")
            out = await self.router.complete("coder", msgs)
            acts = parse_actions(out)
            if not acts:
                msgs += [{"role": "assistant", "content": out},
                         {"role": "user", "content": "No @@ commands found. Use the command protocol, or @@done <summary>."}]
            else:
                results, summary = [], None
                self.bus.agent("autopilot", "working", f"{acts[0][0]} {acts[0][1][:44]}")
                self.bus.emit("task", run="autopilot", id=it["id"], status="running",
                              progress=round(0.1 + 0.55 * step / steps, 2))
                for name, arg, body in acts:
                    if name == "done":
                        summary = arg or "done"
                        break
                    if name == "search":
                        searches += 1
                        if searches > self.ap.get("max_searches_per_item", 4):
                            results.append("ERROR: search limit reached for this task")
                            continue
                    results.append(await ws.execute(name, arg, body, self.search))
                if summary is not None:
                    return summary
                msgs += [{"role": "assistant", "content": out}, {"role": "user", "content": "\n\n".join(results)}]
            if len(msgs) > 22:  # keep context small for free models
                msgs = msgs[:2] + msgs[-14:]
        return "(step limit reached; work may be unfinished)"

    async def run_tests(self, ws):
        r = ws.root
        if not (any(r.glob("test_*.py")) or (r / "tests").is_dir()):
            return "no tests", ""
        code, out = await ws.run("pytest -q -x")
        if code == 127 or "No module named pytest" in out:
            return "skipped (pytest not installed)", ""
        if code in (0, 5):  # 5 = nothing collected
            return "passed", ""
        return "failed", out

    async def review(self, it, diff):
        out = await self.router.complete("reviewer", [
            {"role": "system", "content": "You are a strict code reviewer. Find real bugs, missing pieces and unsafe code. Do not nitpick style."},
            {"role": "user", "content": f"Task: {it['title']}\n{it['detail']}\n\nDiff:\n{clip(diff, 14000)}\n\n"
                                        "Reply `PASS` or `FAIL: <specific problems>`. Text marked [clipped] is only a display limit."}])
        return out.strip()
