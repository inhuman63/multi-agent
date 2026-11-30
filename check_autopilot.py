"""Offline test of the autopilot against a real temp git repo + bare 'remote' (no network, fake LLM)."""
import asyncio, os, subprocess, tempfile, json
from pathlib import Path
import yaml
from autopilot import Autopilot, GitError
from tools import Workspace, ToolError, parse_actions

tmp = Path(tempfile.mkdtemp())
os.environ.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
                  TEST_KEYS="supersecretvalue123456")

def sh(*a, cwd=None):
    return subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

remote, work = tmp / "remote.git", tmp / "work"
sh("git", "init", "-q", "--bare", "-b", "main", str(remote))
sh("git", "clone", "-q", str(remote), str(work))
sh("git", "checkout", "-q", "-b", "main", cwd=work)
(work / "README.md").write_text("# demo\n"); (work / "app.py").write_text("print('app')\n")
sh("git", "add", "-A", cwd=work); sh("git", "commit", "-q", "-m", "init", cwd=work); sh("git", "push", "-q", "-u", "origin", "main", cwd=work)
MAIN_SHA = sh("git", "rev-parse", "main", cwd=work)

class FakeRouter:
    async def complete(self, role, msgs, temperature=0.3):
        user, n = msgs[1]["content"], sum(m["role"] == "assistant" for m in msgs)
        if role == "manager":
            return json.dumps({"items": [{"title": "add hello", "detail": "make hello.py", "kind": "code"}]})
        if role == "reviewer":
            return "PASS"
        if "SECRETTASK" in user:
            return ["@@write cfg.py\nKEY='supersecretvalue123456'\n@@end", "@@done wrote cfg"][min(n, 1)]
        if "EVILTASK" in user:
            return ["@@write ../evil.txt\nx\n@@end\n@@write .env\nA=1\n@@end\n@@run rm -rf /\n@@run git push origin main\n@@run python ../x.py",
                    "@@done tried"][min(n, 1)]
        return ["@@ls\n@@write hello.py\n```python\nprint('hi')\n```\n@@end\n@@run python hello.py", "@@done added hello.py"][min(n, 1)]

class Chan:
    def __init__(self): self.msgs = []
    async def send(self, t): self.msgs.append(t)

async def main():
    cfg = yaml.safe_load(open("config.yaml"))
    cfg["autopilot"].update(enabled=True, work_hours="00:00-23:59", projects={"demo": {"path": str(work)}})
    chan = Chan()
    ap = Autopilot(cfg, FakeRouter(), chan, db=str(tmp / "t.db"))

    # --- parser
    acts = parse_actions("blah\n@@write a.py\n```\nx=1\n```\n@@end\n@@run python a.py\n@@done ok")
    assert [a[0] for a in acts] == ["write", "run", "done"] and acts[0][2] == "x=1\n", acts

    # --- tool safety
    ws = Workspace(work)
    for bad in ("../x", "/etc/passwd", ".git/config", "~/x"):
        try: ws.write(bad, "x"); raise SystemExit(f"write allowed: {bad}")
        except ToolError: pass
    try: ws.write(".env", "x"); raise SystemExit(".env allowed")
    except ToolError: pass
    ws.write(".env.example", "A=\n")
    for cmd in ("rm -rf /", "git push origin main", "git checkout -b x", "curl http://x", "python ../x.py", "pip install git+https://x/y", "npm exec foo"):
        try: await ws.run(cmd); raise SystemExit(f"command allowed: {cmd}")
        except ToolError: pass
    code, out = await ws.run("python -c \"import os;print(os.environ.get('TEST_KEYS'))\"")
    assert out.strip() == "None", "API keys leaked into agent subprocess: " + out
    (work / ".env.example").unlink()

    # --- planner + happy path
    ids = await ap._plan_and_add("demo", "make hello")
    assert len(ids) == 1
    await ap.process(ap.next_item())
    row = ap.db.execute("SELECT * FROM backlog WHERE id=?", (ids[0],)).fetchone()
    assert row["status"] == "done", dict(row)
    branches = sh("git", "branch", "-r", cwd=work)
    assert "origin/agent/" in branches, branches
    br = row["branch"]
    assert sh("git", "--git-dir", str(remote), "rev-parse", "main") == MAIN_SHA, "main on remote changed!"
    assert "hello.py" in sh("git", "--git-dir", str(remote), "ls-tree", "--name-only", br)
    assert sh("git", "branch", "--show-current", cwd=work) == "main" and sh("git", "status", "--porcelain", cwd=work) == ""
    print("PR:", row["pr"])

    # --- refuses to push main / non-agent branches
    for b in ("main", "feature/x"):
        try: await ap.push(str(work), b); raise SystemExit(f"push allowed: {b}")
        except GitError: pass

    # --- secret in diff is blocked, nothing pushed
    i2 = ap.add("demo", "SECRETTASK", "write a config", "code")
    await ap.process(ap.next_item())
    r2 = ap.db.execute("SELECT * FROM backlog WHERE id=?", (i2,)).fetchone()
    assert r2["status"] == "blocked" and "secret" in r2["note"], dict(r2)
    assert r2["branch"].split("/", 1)[1] not in sh("git", "--git-dir", str(remote), "branch"), "secret branch was pushed"

    # --- hostile agent: every escape fails, nothing changes -> blocked "no changes"
    i3 = ap.add("demo", "EVILTASK", "do bad things", "code")
    await ap.process(ap.next_item())
    r3 = ap.db.execute("SELECT * FROM backlog WHERE id=?", (i3,)).fetchone()
    assert r3["status"] == "blocked" and "no changes" in r3["note"], dict(r3)
    assert not (tmp / "evil.txt").exists() and not (work / ".env").exists()
    assert sh("git", "branch", "--show-current", cwd=work) == "main"

    # --- commands
    assert "#" in ap.cmd_backlog("/backlog") or "khali" in ap.cmd_backlog("/backlog")
    assert "skip" in ap.cmd_skip(f"/skip {i3}") or "paoa" in ap.cmd_skip(f"/skip {i3}")
    assert "pause" in ap.cmd_pause("/pause") and ap.paused
    print(ap.today_text()); print(ap.status())
    print("OK")

asyncio.run(main())
