"""Offline test of the project builder: plan, folders, PROGRESS.md, limits pause + resume, restart resume, completion message."""
import asyncio, json, os, shutil, tempfile
from pathlib import Path
import yaml
from builder import Builder, STATE, PROGRESS
from router import LimitsHit, NoKeys

PLAN = {"summary": "A tiny CLI todo app in Python.", "dirs": ["todo", "tests", "../evil"],
        "items": [{"id": 1, "files": ["todo/__init__.py", "todo/store.py"], "title": "storage", "purpose": "json store", "depends_on": []},
                  {"id": 2, "files": ["todo/cli.py"], "title": "cli", "purpose": "argparse cli using store.Store", "depends_on": [1]},
                  {"id": 3, "files": ["tests/test_store.py"], "title": "tests", "purpose": "tests", "depends_on": [1]},
                  {"id": 4, "files": ["../escape.py", "PROGRESS.md"], "title": "bad paths", "purpose": "x", "depends_on": []},
                  {"id": 5, "files": ["README.md"], "title": "readme", "purpose": "docs", "depends_on": [2, 3]}]}

class FakeRouter:
    def __init__(self): self.calls, self.limit_left, self.flaky_syntax, self.fired = 0, 0, True, False
    async def complete(self, role, msgs, temperature=0.3, max_wait=None):
        assert max_wait == 0
        if self.calls == 2 and not self.fired: self.fired, self.limit_left = True, 8
        if self.limit_left > 0:
            self.limit_left -= 1; raise LimitsHit("limits", 0.05)
        self.calls += 1
        sysm, user = msgs[0]["content"], msgs[-1]["content"]
        if "product manager and tech lead" in sysm: return "```markdown\n## Goal\nWeather bot.\n```"
        if "fix a project that fails" in sysm:
            first = msgs[1]["content"]
            assert "FAILED COMMAND: python3 -m unittest discover" in first and "test_calc.py" in first and "AssertionError" in first, first[:900]
            self.fixes = getattr(self, "fixes", 0) + 1
            return "@@write calc.py\ndef add(a, b):\n    return a + b\n@@end\n@@done fixed" if self.fixes >= self.need_fixes else "@@read calc.py"
        if getattr(self, "plan2", False) and "software architect" in sysm: return json.dumps(PLAN2)
        if getattr(self, "plan2", False) and "Write exactly these files: calc.py" in msgs[1]["content"]:
            return "@@write calc.py\ndef add(a, b):\n    return a - b\n@@end\n@@done ok"
        if getattr(self, "plan2", False) and "Write exactly these files: test_calc.py" in msgs[1]["content"]:
            return "@@write test_calc.py\nimport unittest, calc\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n@@end\n@@done ok"
        if "software architect" in sysm: return "```json\n" + json.dumps(PLAN) + "\n```"
        files = msgs[1]["content"].split("Write exactly these files: ")[1].split("\n")[0].split(", ") if "Write exactly these files" in msgs[1]["content"] else []
        if "SYNTAX CHECK FAILED" in user:
            files = [f for f in user.splitlines() if f.strip().endswith(".py") or ".py line" in f]
            files = ["todo/store.py"]
        out = ""
        for f in files:
            body = "def broken(:\n" if (f == "todo/store.py" and self.flaky_syntax and "SYNTAX CHECK FAILED" not in user) else f"# {f}\nVALUE = 1\n"
            out += f"@@write {f}\n{body}@@end\n"
        return out + "@@done ok"

PLAN2 = {"summary": "calc", "dirs": [], "verify": ["python3 -m unittest discover", "rm -rf /"],
         "items": [{"id": 1, "files": ["calc.py"], "title": "calc", "purpose": "add(a,b)", "depends_on": []},
                   {"id": 2, "files": ["test_calc.py"], "title": "tests", "purpose": "test add", "depends_on": [1]}]}
class Chan:
    def __init__(self): self.sent, self.files = [], []
    async def send(self, t): self.sent.append(t)
    async def send_file(self, p): self.files.append(p)
    async def ask(self, q): return ""

async def main():
    tmp = Path(tempfile.mkdtemp()); root = tmp / "hack"; root.mkdir()
    (root / "SPEC.md").write_text("# Todo app\nBuild a CLI todo app in Python with JSON storage and tests.\n")
    cfg = {"roles": {r: [] for r in ("manager", "coder", "writer", "research", "reviewer")},
           "builder": {"verify": False, "between_items_sec": 0, "min_sleep_sec": 0.05, "steps": 4}}
    chan, router = Chan(), FakeRouter()
    b = Builder(cfg, router, chan, incoming=str(tmp / "inc"), last_file=str(tmp / "last.json"))

    # 1) first run: limits hit in the middle (3 calls fail), build still finishes by itself
    router.limit_left = 0
    msg = b.start(str(root)); assert "Build shuru" in msg, msg
    await asyncio.wait_for(b.task, 30)
    st = json.load(open(root / STATE))
    assert st["status"] == "done", st["status"]
    got = {i["files"][0]: i["status"] for i in st["items"]}
    assert all(v == "done" for v in got.values()), (got, [i["note"] for i in st["items"]])
    assert (root / "todo").is_dir() and (root / "tests").is_dir() and not (tmp / "evil").exists() and not (tmp / "escape.py").exists()
    assert "VALUE" in (root / "todo/store.py").read_text(), "syntax-error file was not fixed"
    assert (root / "README.md").exists() and (root / "PROGRESS.md").exists()
    prog = (root / PROGRESS).read_text()
    assert "- [x] 1." in prog and "Completed" in prog and "bad paths" not in prog, prog
    allmsgs = "\n".join(chan.sent)
    assert "Plan ready" in allmsgs and "Shob free key er limit shesh" in allmsgs and "Limit ferot" in allmsgs, allmsgs
    assert allmsgs.count("Shob free key er limit shesh") == 1, "limit notice spammed"
    assert chan.sent[-1].startswith("✅ Task completed"), chan.sent[-1]
    assert chan.files, "PROGRESS.md was not sent"
    print("run 1 ok: calls", router.calls, "| messages", len(chan.sent))

    # 2) restart in the middle: state on disk says 2 done -> resumes, does not re-plan or rewrite finished files
    st["status"] = "building"
    for i in st["items"][2:]: i["status"] = "todo"
    json.dump(st, open(root / STATE, "w"))
    before = (root / "todo/store.py").read_text(); calls0 = router.calls; router.limit_left = 0; router.fired = True
    chan.sent.clear(); b2 = Builder(cfg, router, chan, incoming=str(tmp / "inc"), last_file=str(tmp / "last.json"))
    assert b2.resume_last() and True
    await asyncio.wait_for(b2.task, 30)
    assert router.calls - calls0 == len(st["items"][2:]), (router.calls - calls0)
    assert (root / "todo/store.py").read_text() == before
    assert chan.sent[-1].startswith("✅ Task completed")

    # 3) every key rejected -> clear failure message, state kept
    shutil.rmtree(root); root.mkdir(); (root / "SPEC.md").write_text("# x\nbuild something small in python please\n")
    class Dead(FakeRouter):
        async def complete(self, *a, **k): raise NoKeys("dead")
    chan.sent.clear(); b3 = Builder(cfg, Dead(), chan, incoming=str(tmp / "inc"), last_file=str(tmp / "last.json"))
    b3.start(str(root)); await asyncio.wait_for(b3.task, 10)
    assert "reject" in chan.sent[-1] and "/go" in chan.sent[-1], chan.sent[-1]

    # 3b) empty folder + a short idea -> the team writes SPEC.md itself, then builds
    shutil.rmtree(root); root.mkdir()
    chan.sent.clear(); b4 = Builder(cfg, FakeRouter(), chan, incoming=str(tmp / "inc"), last_file=str(tmp / "last.json"))
    assert "Build shuru" in b4.start(str(root), "", "telegram weather bot banao"); await asyncio.wait_for(b4.task, 30)
    spec = (root / "spec" / "SPEC.md").read_text()
    assert "weather bot banao" in spec and "## Goal" in spec and "```" not in spec, spec
    assert json.load(open(root / STATE))["status"] == "done"
    # same idea given on Telegram right after the folder
    shutil.rmtree(root); root.mkdir()
    b4b = Builder(cfg, FakeRouter(), chan, incoming=str(tmp / "inc"), last_file=str(tmp / "last.json"))
    assert "Build shuru" in b4b.cmd_build(f"/build {root} weather app in python"); await asyncio.wait_for(b4b.task, 30)
    assert "weather app in python" in (root / "spec" / "SPEC.md").read_text()

    cfg["builder"]["verify"] = True
    # 3c) the project really gets tested: a bug the model wrote is found by running the tests, fixed, and the tests pass
    shutil.rmtree(root); root.mkdir(); (root / "SPEC.md").write_text("# calc\nA tiny calculator module with add and unit tests.\n")
    fr = FakeRouter(); fr.plan2, fr.need_fixes, fr.flaky_syntax = True, 2, False
    chan.sent.clear(); b6 = Builder(cfg, fr, chan, incoming=str(tmp / "inc"), last_file=str(tmp / "last.json")); b6.start(str(root))
    await asyncio.wait_for(b6.task, 60)
    st6 = json.load(open(root / STATE))
    assert st6["verify"]["commands"] == ["python3 -m unittest discover"], st6["verify"]   # 'rm -rf /' was dropped
    assert st6["verify"]["status"] == "passed" and (root / "calc.py").read_text().count("a + b") == 1, st6["verify"]
    assert "PASSED" in (root / PROGRESS).read_text() and "Test: PASSED" in chan.sent[-1], chan.sent[-1]
    # and when it can not be fixed, it says so honestly
    shutil.rmtree(root); root.mkdir(); (root / "SPEC.md").write_text("# calc\nA tiny calculator module with add and unit tests.\n")
    fr = FakeRouter(); fr.plan2, fr.need_fixes, fr.flaky_syntax = True, 99, False
    cfg["builder"]["verify_rounds"] = 2; chan.sent.clear()
    b7 = Builder(cfg, fr, chan, incoming=str(tmp / "inc"), last_file=str(tmp / "last.json")); b7.start(str(root)); await asyncio.wait_for(b7.task, 60)
    assert json.load(open(root / STATE))["verify"]["status"] == "failed" and "FAIL hoyeche" in chan.sent[-1], chan.sent[-1]
    cfg["builder"].pop("verify_rounds")
    # requirements.txt + the user says no -> nothing is installed, tests are skipped
    shutil.rmtree(root); root.mkdir(); (root / "SPEC.md").write_text("# calc\nA tiny calculator module with add and unit tests.\n")
    fr = FakeRouter(); fr.plan2, fr.need_fixes, fr.flaky_syntax = True, 1, False
    asked = []
    class AskChan(Chan):
        async def ask(self, q): asked.append(q); return "no"
    b8 = Builder(cfg, fr, AskChan(), incoming=str(tmp / "inc"), last_file=str(tmp / "last.json"))
    (root / "requirements.txt").write_text("requests\nflask>=2\n"); b8.start(str(root)); await asyncio.wait_for(b8.task, 60)
    assert asked and "requests" in asked[0] and "flask" in asked[0], asked
    assert json.load(open(root / STATE))["verify"]["status"] == "skipped" and not (root / ".venv").exists()

    cfg["builder"]["verify"] = False
    # 4) refuses dangerous folders
    for bad in ("/", str(Path.home()), "/etc/x"):
        assert b.start(bad).startswith("❌"), bad
    # 5) /stop works during a limit pause
    shutil.rmtree(root); root.mkdir(); (root / "SPEC.md").write_text("# x\nbuild something small in python please\n")
    r = FakeRouter(); r.limit_left = 10**6; cfg["builder"]["min_sleep_sec"] = 0.2
    b5 = Builder(cfg, r, chan, incoming=str(tmp / "inc"), last_file=str(tmp / "last.json")); b5.start(str(root))
    await asyncio.sleep(1.0); assert "stop" in b5.cmd_stop("/stop").lower()
    await asyncio.wait_for(b5.task, 5)
    assert json.load(open(root / STATE)).get("status", "stopped") in ("stopped",) or not (root / STATE).exists()
    print("OK")
asyncio.run(main())
