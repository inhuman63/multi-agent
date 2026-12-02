# Agent Team

You (Telegram) -> Manager -> Departments (research / coding / writing / review) -> Workers

## Setup
    pip install -r requirements.txt
    cp .env.example .env        # fill keys + telegram token
    python main.py --chat-id    # after messaging your bot once; paste id into .env
    python main.py

No TELEGRAM_TOKEN = chat in the terminal instead (good for first test).

## How limits are handled
- Each provider has a list of keys (one per account). Calls rotate round-robin over them.
- 429 -> that key cools down (retry-after / backoff / 1h if "daily"), next key or next model in the role list takes over.
- 401/403 -> key marked dead, you get a Telegram message.
- Everything exhausted -> manager tells you and waits for the soonest key to recover.
- Telegram /status shows live / cooling / dead keys per provider.

## Web search (Tavily)
- Departments with `search: true` in config.yaml (research by default) can search the web: the agent replies `SEARCH: <query>`, gets results, then answers with source URLs.
- TAVILY_KEYS in .env, comma-separated, rotated like the LLM keys. Dead/limited keys are skipped; if all fail the agent answers and marks facts as unverified.
- Same query in one run is cached (no double credit). Budget: max_searches per worker x workers per research task.
- /status shows Tavily key health too.

## Autopilot (daily autonomous worker)
You give instructions on Telegram; the agent works through them during work hours and opens one PR per item.

Setup:
1. Make a DEDICATED clone for it (the agent may `git reset --hard` / `git clean` its own `agent/*` branch there):
   `git clone https://github.com/<you>/<repo> ~/agent-work/<repo>`; make sure `git push` works there without a prompt (credential helper / SSH key). Optional: install `gh` and run `gh auth login` so PRs are opened automatically; otherwise you get a compare link.
2. In config.yaml: `autopilot.enabled: true`, fix `projects.<name>.path`, set `work_hours`, `max_items_per_day`.
3. Strongly recommended: `sandbox_docker_image: "python:3.12-slim"` so agent commands run in a throwaway container.

Telegram commands:
- `/work [project] <instruction>`: planner splits it into small backlog items (code / research / docs)
- `/backlog`, `/today`, `/status`, `/pause`, `/resume`, `/skip <id>`, `/retry <id>`

Per item: new `agent/<date>-<id>-<slug>` branch -> code loop (read/write/run/search) -> pytest if tests exist -> reviewer -> secret scan -> commit -> push -> PR. Reviewer/test problems = draft PR.

Enforced in code: only `agent/*` branches are pushed (never main); refuses to commit `.env`/keys or any text matching your real API keys; file tools cannot leave the folder, touch `.git`, or delete; commands are allowlisted, run without a shell, with API keys removed from their environment. Not a true sandbox without Docker: a Python script the agent writes can still do what your OS user can do.

## Checks (offline, no real API needed)
`python check_flow.py`, `python check_search.py`, `python check_autopilot.py`

## Where to edit
- config.yaml: providers, model ids per role, departments, number of workers.
- Add a department = add a block under `departments` (+ a role under `roles`).
- Results are saved in outputs/<time>/result.md and sent to you on Telegram.

## Known limits
- Jobs run one at a time; new Telegram messages queue up.
- Parallel workers may each ask you a question separately.
- A crash mid-job does not resume (finished tasks are logged in agent_team.db).

## Office UI (web)
A browser view of the team: departments are glass-walled rooms, every agent has a desk, you write memos from the Founder's office, and sticky notes fly between desks as work is delegated. Tasks, progress, deliverables and key health show on the side.

1. `pip install aiohttp`
2. In `config.yaml` set `web: {enabled: true}`
3. Run `python main.py`, then open http://localhost:8787

- Works alongside Telegram. Tasks, asks ("which key do I use?") and results go to both; the first reply wins.
- Safety: binds to 127.0.0.1 only, per-start random token, Host-header check against DNS rebinding. Do not change `host` to 0.0.0.0 or add `allowed_hosts` unless you trust the network.
- `web/index.html` also runs on its own as a demo (open the file, no server needed).
- Checks: `python check_web.py`.

### Per-department API keys
In the Office UI every room (and the Front office) has an **Add key** button, and the top bar has **API keys** for all of them. Give a key a name (e.g. "Aria's Gemini key"), pick the provider and the department. That department uses its own keys first and falls back to the shared `.env` pool when they run out.
- Keys are saved only on your computer in `keys.local.json` (git-ignored, owner-only file permissions).
- The browser only ever receives the first 3 and last 3 characters (`AIz***xyz`). The full key is never sent back.
- Keys from `.env` show as "from .env" and can only be removed by editing `.env`.
