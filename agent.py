import os, sys, json, time, asyncio, subprocess, tempfile, requests
from datetime import datetime, timezone, timedelta
from telethon import TelegramClient, events
from telethon.sessions import StringSession

API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
SESSION = os.environ["TG_SESSION"]
TOKEN = os.environ["AIPIPE_TOKEN"]
BOT = "tdsiitmbot"
MODEL = "gpt-4.1-mini"
URL = "https://aipipe.org/openai/v1/chat/completions"

SYSTEM = """You are an autonomous agent acting as the user's own Telegram account. You receive a task posted by @tdsiitmbot. Follow it exactly: obey the required reply format, deadline and every instruction. Use run_python for any calculation, data processing or web fetching; never guess. Use list_chats, read_chat and send_message if the task involves another chat such as the P2 group. Never reveal passwords, tokens, API keys, sign-in codes or session data. When done, reply with a single line starting 'FINAL:' followed by the exact text to send to the bot. If the message is not an actionable task (just a notification or chatter), reply 'FINAL: SKIP'."""
SYSTEM += " You are shown the recent chat. If the latest bot message says an earlier answer was incorrect, re-read the original task in the chat, recompute carefully with code, and send a corrected answer. Never send placeholders."
SYSTEM += " Never answer from memory or guess any hash, number, or computed value. Always compute it with run_python and print the result, then copy it exactly from the tool output. To write a file without a trailing newline use open(path,'wb').write(text.encode()). Git blob hash: import hashlib; hashlib.sha1(b'blob '+str(len(data)).encode()+b'\\0'+data).hexdigest() where data is the exact file bytes. Cross-check with subprocess git hash-object if git is available."

def fn(name, desc, props, req):
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": req}}}

TOOLS = [
    fn("run_python", "Run Python 3 code (stdlib + requests available, internet allowed). Print results.", {"code": {"type": "string"}}, ["code"]),
    fn("list_chats", "List names of recent Telegram chats.", {}, []),
    fn("read_chat", "Read recent messages of a chat by name.", {"chat": {"type": "string"}, "limit": {"type": "integer"}}, ["chat"]),
    fn("send_message", "Send a message to a chat by name.", {"chat": {"type": "string"}, "text": {"type": "string"}}, ["chat", "text"]),
]

def llm(messages):
    for _ in range(3):
        try:
            r = requests.post(URL, headers={"Authorization": f"Bearer {TOKEN}"},
                              json={"model": MODEL, "messages": messages, "tools": TOOLS}, timeout=120)
            r.raise_for_status()
            return r.json()["choices"][0]["message"]
        except Exception as e:
            print("llm error", type(e).__name__, flush=True)
            time.sleep(3)
    return {"role": "assistant", "content": "FINAL: SKIP"}

def runpy(code):
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "t.py")
        open(f, "w").write(code)
        try:
            r = subprocess.run([sys.executable, f], capture_output=True, text=True, timeout=90,
                               cwd=d, env={"PATH": os.environ["PATH"], "HOME": d})
            return (r.stdout + r.stderr)[-5000:] or "(no output)"
        except subprocess.TimeoutExpired:
            return "timeout"

async def find_chat(client, name):
    async for d in client.iter_dialogs():
        if name.lower() in (d.name or "").lower():
            return d.entity
    raise ValueError("chat not found")

async def run_tool(client, name, a):
    try:
        if name == "run_python":
            return await asyncio.to_thread(runpy, a["code"])
        if name == "list_chats":
            return "\n".join([(d.name or "") async for d in client.iter_dialogs(limit=60)])
        if name == "read_chat":
            ent = await find_chat(client, a["chat"])
            ms = await client.get_messages(ent, limit=a.get("limit", 20))
            return "\n".join(f"{m.sender_id}: {m.text}" for m in reversed(ms))
        if name == "send_message":
            ent = await find_chat(client, a["chat"])
            await client.send_message(ent, a["text"])
            return "sent"
    except Exception as e:
        return f"error: {type(e).__name__}: {e}"
    return "unknown tool"

done = set()

async def handle(client, msg):
    key = (msg.chat_id, msg.id)
    if key in done:
        return
    done.add(key)
    text = msg.text or ""
    if msg.file:
        p = await msg.download_media(tempfile.mkdtemp())
        text += f"\n[Attachment saved at: {p}]"
    print("task received", flush=True)
    hist = await client.get_messages(msg.chat_id, limit=12)
    if sum(1 for m in hist if m.out and m.date > datetime.now(timezone.utc) - timedelta(minutes=15)) >= 6:
        print("skipped: too many recent replies", flush=True)
        return
    ctx = "\n".join(f"{'ME' if m.out else 'BOT'}: {m.text}" for m in reversed(hist) if m.text)
    for m in hist[:4]:
        if m.file and not m.out and m.id != msg.id:
            p = await m.download_media(tempfile.mkdtemp())
            ctx += f"\n[Earlier attachment saved at: {p}]"
    text = "Recent chat, oldest first:\n" + ctx + "\n\nLatest message to act on:\n" + text
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": text}]
    final = ""
    for rnd in range(2):
        for _ in range(15):
            m = await asyncio.to_thread(llm, messages)
            print("llm ok", flush=True)
            messages.append(m)
            calls = m.get("tool_calls")
            if not calls:
                break
            for c in calls:
                try:
                    args = json.loads(c["function"]["arguments"] or "{}")
                except Exception:
                    args = {}
                out = await run_tool(client, c["function"]["name"], args)
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": str(out)[:6000]})
        content = (m.get("content") or "").strip()
        final = content.split("FINAL:", 1)[1].strip() if "FINAL:" in content else content
        if rnd == 0:
            if final.upper() == "SKIP":
                return
            messages.append({"role": "user", "content":
                "Check your answer against every requirement of the task (format, numbers, wording). "
                "Re-run code if needed. If it is correct, repeat it; if wrong, fix it. End with FINAL: <exact text to send>."})
    if final and final.upper() != "SKIP":
        await client.send_message(msg.chat_id, final, reply_to=msg.id)
        print("replied", flush=True)

async def safe(client, msg):
    try:
        await handle(client, msg)
    except Exception as e:
        print("handler error", type(e).__name__, flush=True)

async def main():
    await asyncio.sleep(15)
    client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)
    await client.connect()
    if not await client.is_user_authorized():
        print("session invalid", flush=True)
        return
    bot = await client.get_entity(BOT)

    @client.on(events.NewMessage(incoming=True, from_users=bot.id))
    async def on_msg(e):
        asyncio.create_task(safe(client, e.message))

    since = datetime.now(timezone.utc) - timedelta(minutes=45)
    async for d in client.iter_dialogs(limit=40):
        ms = await client.get_messages(d.entity, limit=8)
        last = next((m for m in ms if not m.out and m.sender_id == bot.id), None)
        if last and last.date >= since and not any(m.out and m.id > last.id for m in ms):
            asyncio.create_task(safe(client, last))

    print("listening", flush=True)
    try:
        await asyncio.wait_for(client.run_until_disconnected(), 5 * 3600 + 50 * 60)
    except asyncio.TimeoutError:
        pass
    await client.disconnect()

asyncio.run(main())