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

## Where to edit
- config.yaml: providers, model ids per role, departments, number of workers.
- Add a department = add a block under `departments` (+ a role under `roles`).
- Results are saved in outputs/<time>/result.md and sent to you on Telegram.

## Known limits
- Jobs run one at a time; new Telegram messages queue up.
- Parallel workers may each ask you a question separately.
- A crash mid-job does not resume (finished tasks are logged in agent_team.db).
