"""Custom providers (OpenAI- and Claude-compatible), keys, and per-department model priority."""
import asyncio, json, os, tempfile
from aiohttp import web
from router import Router

async def main():
    seen = []
    async def chat(req):
        b = await req.json(); seen.append(("openai", req.headers.get("Authorization"), b["model"]))
        return web.json_response({"choices": [{"message": {"content": "hello from openai-compatible"}}]})
    async def msgs(req):
        b = await req.json(); seen.append(("anthropic", req.headers.get("x-api-key"), b["model"], b.get("system"), b["messages"][0]["role"], b["max_tokens"]))
        return web.json_response({"content": [{"type": "text", "text": "hello from claude-compatible"}]})
    app = web.Application(); app.add_routes([web.post("/v1/chat/completions", chat), web.post("/anth/v1/messages", msgs)])
    run = web.AppRunner(app); await run.setup(); site = web.TCPSite(run, "127.0.0.1", 0); await site.start()
    port = site._server.sockets[0].getsockname()[1]
    tmp = tempfile.mkdtemp()
    cfg = {"providers": {"gemini": {"base_url": "https://x.example/v1", "keys_env": "NOPE_KEYS"}},
           "roles": {"coder": ["gemini/gemini-2.5-flash"], "writer": ["gemini/gemini-2.5-flash"]},
           "key_store": f"{tmp}/k.json", "models_store": f"{tmp}/m.json", "max_parallel": 2}
    r = Router(cfg)
    SECRET = "sk-deepseek-SECRET-123456789"
    # bad input is refused and changes nothing
    bad = [dict(new={"name": "evil", "base_url": "http://evil.example.com", "type": "openai"}, model="m", key=SECRET),
           dict(new={"name": "evil", "base_url": "https://user:pw@evil.example.com", "type": "openai"}, model="m", key=SECRET),
           dict(new={"name": "Bad Name", "base_url": "https://a.example", "type": "openai"}, model="m", key=SECRET),
           dict(new={"name": "gemini", "base_url": "https://a.example", "type": "openai"}, model="m", key=SECRET),
           dict(new={"name": "ok1", "base_url": "https://a.example", "type": "openai"}, model="m"),                     # new provider without key
           dict(provider="gemini", model="bad model!"), dict(provider="gemini"), dict(provider="nope", model="m")]
    for b in bad:
        ok, msg = r.add_source("coder", **b); assert not ok and SECRET not in msg, (b, msg)
    assert set(r.cfg["providers"]) == {"gemini"} and r.cfg["roles"]["coder"] == ["gemini/gemini-2.5-flash"]
    # OpenAI-compatible provider, first priority for coder
    ok, msg = r.add_source("coder", None, "deepseek-chat", SECRET, "My DeepSeek", False, "first",
                           new={"name": "deepseek", "base_url": f"http://127.0.0.1:{port}/v1", "type": "openai"}); assert ok, msg
    assert r.cfg["roles"]["coder"] == ["deepseek/deepseek-chat", "gemini/gemini-2.5-flash"]
    assert await r.complete("coder", [{"role": "user", "content": "hi"}], max_wait=0) == "hello from openai-compatible"
    assert seen[-1] == ("openai", f"Bearer {SECRET}", "deepseek-chat"), seen[-1]
    # the key belongs to coder only: writer can not use it
    assert not r._available("deepseek", "writer") and r._available("deepseek", "coder")
    # Claude-compatible provider, last priority for writer, shared key
    ok, msg = r.add_source("writer", None, "glm-5", "glm-KEY-987654321", "GLM", True, "last",
                           new={"name": "glm", "base_url": f"http://127.0.0.1:{port}/anth", "type": "anthropic"}); assert ok, msg
    assert r.cfg["roles"]["writer"] == ["gemini/gemini-2.5-flash", "glm/glm-5"]
    r.keys["gemini"].clear()  # no gemini key at all -> falls through to glm
    out = await r.complete("writer", [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}], max_wait=0)
    assert out == "hello from claude-compatible" and seen[-1] == ("anthropic", "glm-KEY-987654321", "glm-5", "be brief", "user", 8192), seen[-1]
    # reorder / drop
    assert r.set_order("coder", ["gemini/gemini-2.5-flash", "deepseek/deepseek-chat"])[0] and r.cfg["roles"]["coder"][0].startswith("gemini")
    assert not r.set_order("coder", [])[0] and not r.set_order("coder", ["ghost/x"])[0]
    # everything is saved; a new Router (restart) gets it back, and the secret never appears in the models file
    assert SECRET not in open(cfg["models_store"]).read()
    cfg2 = {"providers": {"gemini": {"base_url": "https://x.example/v1", "keys_env": "NOPE_KEYS"}}, "roles": {"coder": ["gemini/gemini-2.5-flash"], "writer": ["gemini/gemini-2.5-flash"]},
            "key_store": cfg["key_store"], "models_store": cfg["models_store"]}
    r2 = Router(cfg2)
    assert cfg2["providers"]["glm"]["type"] == "anthropic" and cfg2["roles"]["coder"] == ["gemini/gemini-2.5-flash", "deepseek/deepseek-chat"]
    assert [k.value for k in r2.keys["deepseek"]] == [SECRET] and r2.keys["deepseek"][0].role == "coder"
    assert json.dumps(r2.models_view()).count(SECRET) == 0 and json.dumps(r2.list_keys()).count(SECRET) == 0
    # removing a provider
    assert not r2.remove_provider("gemini")[0]
    assert r2.remove_provider("deepseek")[0] and "deepseek" not in cfg2["providers"] and all("deepseek" not in x for x in cfg2["roles"]["coder"])
    assert SECRET not in open(cfg["key_store"]).read()
    await run.cleanup(); print("OK")
asyncio.run(main())
