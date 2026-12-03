"""Workspace tools for the autopilot coder.

The agent talks in a tiny line protocol (much more reliable than JSON for code on free models):

    @@ls [dir]
    @@read <path>
    @@write <path>        content on the following lines, ended by a line that is exactly @@end
    @@run <command>
    @@search <query>
    @@done <summary>

SAFETY MODEL (read this): file tools cannot leave the project folder, cannot touch .git or
secret-like files, and cannot delete. `@@run` only allows a short list of programs, runs without
a shell, with a scrubbed environment (no API keys) and a fake HOME. That is NOT a real sandbox:
a Python script the agent writes can still do anything your OS user can do. For real isolation
set `autopilot.sandbox_docker_image` so every command runs inside a throwaway container.
"""
import asyncio
import os
import shlex
from pathlib import Path


class ToolError(Exception):
    pass


ALLOWED_EXE = {"python", "python3", "pytest", "pip", "pip3", "node", "npm"}
GIT_READONLY = {"status", "diff", "log", "show"}
NPM_OK = {"install", "ci", "test", "run"}
PIP_BAD = {"--index-url", "-i", "--extra-index-url", "--trusted-host", "-e", "--editable",
           "--target", "-t", "--prefix", "--root"}
HIDE = {".git", ".agent_home", "__pycache__", "node_modules", ".venv", "venv"}
MAX_FILE = 200_000


def clip(text, n=4000):
    return text if len(text) <= n else text[:n] + f"\n...[clipped {len(text) - n} chars]"


def parse_actions(text):
    """-> list of (name, arg, body). Stops being picky: unknown text between commands is ignored."""
    lines, acts, i = text.splitlines(), [], 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("@@"):
            name, _, arg = ln[2:].strip().partition(" ")
            name = name.lower()
            if name == "write":
                body = []
                i += 1
                while i < len(lines) and lines[i].strip() != "@@end":
                    body.append(lines[i])
                    i += 1
                if body and body[0].lstrip().startswith("```"):  # models love code fences
                    body = body[1:]
                if body and body[-1].strip() == "```":
                    body = body[:-1]
                acts.append(("write", arg.strip(), "\n".join(body) + "\n"))
            elif name != "end":
                acts.append((name, arg.strip(), ""))
        i += 1
    return acts


class Workspace:
    def __init__(self, root, docker_image="", docker_network="bridge", timeout=120, protected=()):
        self.root = Path(root).resolve()
        self.protected = {x.lower() for x in protected}  # files only the system may write (progress tracker, state)
        self.docker_image, self.docker_network, self.timeout = docker_image, docker_network, timeout

    # ---------- paths ----------
    def _safe(self, rel, write=False):
        rel = (rel or "").strip().strip("'\"")
        if not rel or rel.startswith("~"):
            raise ToolError("bad path")
        p = (self.root / rel).resolve()
        try:
            parts = p.relative_to(self.root).parts
        except ValueError:
            raise ToolError("path is outside the project folder")
        if ".git" in parts or ".agent_home" in parts:
            raise ToolError("that path is not allowed")
        n = p.name.lower()
        if write and "/".join(parts).lower() in self.protected:
            raise ToolError(f"{rel} is managed by the system, do not write it")
        if write and ((n.startswith(".env") and not n.endswith((".example", ".sample")))
                      or n.endswith((".pem", ".key")) or n.startswith("id_rsa")):
            raise ToolError("refusing to write a secret-like file")
        return p

    def ls(self, rel="."):
        p = self.root if rel in ("", ".") else self._safe(rel)
        if not p.is_dir():
            raise ToolError("not a directory")
        out = []
        for c in sorted(p.iterdir()):
            if c.name in HIDE:
                continue
            out.append(c.name + ("/" if c.is_dir() else ""))
            if len(out) >= 200:
                out.append("...")
                break
        return "\n".join(out) or "(empty)"

    def read(self, rel):
        p = self._safe(rel)
        if not p.is_file():
            raise ToolError("file not found")
        return clip(p.read_text(encoding="utf-8", errors="replace"), 8000)

    def write(self, rel, content):
        if len(content) > MAX_FILE:
            raise ToolError("file too large")
        p = self._safe(rel, write=True)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"wrote {rel} ({len(content)} chars)"

    # ---------- commands ----------
    def _check_cmd(self, argv):
        if not argv:
            raise ToolError("empty command")
        exe = os.path.basename(argv[0].replace("\\", "/")).lower()
        if exe.endswith(".exe"):
            exe = exe[:-4]
        if any(c in argv[0] for c in "/\\") and (argv[0].startswith(("/", "~")) or ".." in argv[0] or ":" in argv[0][:3]):
            raise ToolError("the program path must be inside the project")
        if exe == "git":
            if len(argv) < 2 or argv[1] not in GIT_READONLY:
                raise ToolError("git is read-only here (status/diff/log/show); the system commits and pushes")
        elif exe not in ALLOWED_EXE:
            raise ToolError(f"'{exe}' is not allowed. Allowed: {', '.join(sorted(ALLOWED_EXE))}, git status/diff/log/show")
        if exe == "npm" and (len(argv) < 2 or argv[1] not in NPM_OK):
            raise ToolError("npm: only install/ci/test/run")
        if exe in ("pip", "pip3") and any(a in PIP_BAD or "://" in a or a.startswith("git+") for a in argv[1:]):
            raise ToolError("pip: custom indexes, URLs and editable installs are not allowed")
        for a in argv[1:]:
            if a.startswith(("/", "~")) or ".." in a.replace("...", ""):
                raise ToolError(f"argument '{a}' points outside the project")

    def _env(self):
        home = self.root / ".agent_home"
        home.mkdir(exist_ok=True)
        # deliberately NOT inheriting the environment: it holds your API keys
        return {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "USERPROFILE": str(home),
                "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}

    async def run(self, cmd):
        """-> (exit_code, output). exit_code 127 = program missing, 124 = timeout."""
        try:
            argv = shlex.split(cmd)
        except ValueError as e:
            raise ToolError(f"cannot parse command: {e}")
        self._check_cmd(argv)
        if self.docker_image:
            argv = ["docker", "run", "--rm", "--network", self.docker_network, "-v", f"{self.root}:/work",
                    "-w", "/work", self.docker_image] + argv
            env = None
        else:
            env = self._env()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, cwd=str(self.root), env=env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        except FileNotFoundError:
            return 127, f"{argv[0]}: command not found"
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), self.timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return 124, f"timed out after {self.timeout}s"
        return proc.returncode, clip(out.decode(errors="replace"), 3000)

    # ---------- dispatcher ----------
    async def execute(self, name, arg, body, search=None):
        try:
            if name == "ls":
                return f"$ ls {arg or '.'}\n{self.ls(arg or '.')}"
            if name == "read":
                return f"$ read {arg}\n{self.read(arg)}"
            if name == "write":
                return self.write(arg, body)
            if name == "run":
                code, out = await self.run(arg)
                return f"$ {arg}\n[exit {code}]\n{out}"
            if name == "search":
                if not search:
                    return "ERROR: web search is not available"
                return f"$ search {arg}\n{clip(await search.query(arg), 3000)}"
            return f"ERROR: unknown command @@{name}"
        except ToolError as e:
            return f"ERROR: {e}"
