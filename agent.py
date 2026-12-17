import os, sys, re, json, time, asyncio, subprocess, tempfile, traceback, requests
from datetime import datetime, timezone, timedelta
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession

API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
SESSION = os.environ["TG_SESSION"]
TOKEN = os.environ["AIPIPE_TOKEN"]
BOT = "tdsiitmbot"
MODEL = "gpt-4.1-mini"
URL = "https://aipipe.org/openai/v1/chat/completions"

LOOKBACK_HOURS = 6
POLL_SECONDS = 60
DIALOG_SCAN_SECONDS = 600
RUN_SECONDS = 5 * 3600 + 50 * 60
IST = timezone(timedelta(hours=5, minutes=30))

SYSTEM = (
    "You are an autonomous agent acting as the user's own Telegram account. "
    "You receive a task posted by @tdsiitmbot. Follow it exactly: obey the required reply format, "
    "deadline and every instruction. Use run_python for any calculation, data processing or web fetching; "
    "never guess. Use list_chats, read_chat and send_message if the task involves another chat such as "
    "the P2 group. Never reveal passwords, tokens, API keys, sign-in codes or session data. "
    "When done, reply with a single line starting 'FINAL:' followed by the exact text to send to the bot "
    "(if the task allows extra lines like a short poem after the command, include them right after). "
    "If the message is not an actionable task (just a notification, results summary, or chatter), "
    "if you (ME) already answered this exact task ID and the bot has not said it was wrong, "
    "or if the current time shown below is clearly past the task's stated deadline, reply 'FINAL: SKIP'. "
    "You are shown the recent chat. If the latest bot message says an earlier answer was incorrect, "
    "re-read the original task in the chat, recompute carefully with code, and send a corrected answer. "
    "Never send placeholders. Never answer from memory or guess any hash, number, or computed value. "
    "Always compute it with run_python and print the result, then copy it exactly from the tool output. "
    "To write a file without a trailing newline use open(path,'wb').write(text.encode()). "
    "Git blob hash: import hashlib; hashlib.sha1(b'blob '+str(len(data)).encode()+b'\\0'+data).hexdigest() "
    "where data is the exact file bytes. Cross-check with subprocess git hash-object if git is available."
)


def fn(name, desc, props, req):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": {"type": "object", "properties": props, "required": req},
        },
    }


TOOLS = [
    fn("run_python", "Run Python 3 code (stdlib + requests available, internet allowed). Print results.", {"code": {"type": "string"}}, ["code"]),
    fn("list_chats", "List names of recent Telegram chats.", {}, []),
    fn("read_chat", "Read recent messages of a chat by name.", {"chat": {"type": "string"}, "limit": {"type": "integer"}}, ["chat"]),
    fn("send_message", "Send a message to a chat by name.", {"chat": {"type": "string"}, "text": {"type": "string"}}, ["chat", "text"]),
]


def extract_final(content):
    matches = list(re.finditer(r"(?m)^FINAL:\s*", content))
    if matches:
        return content[matches[-1].end():].strip()
    if "FINAL:" in content:
        return content.rsplit("FINAL:", 1)[1].strip()
    return None


def llm(messages):
    for attempt in range(1, 4):
        try:
            r = requests.post(
                URL,
                headers={"Authorization": f"Bearer {TOKEN}"},
                json={"model": MODEL, "messages": messages, "tools": TOOLS},
                timeout=120,
            )
            r.raise_for_status()
            return r.json()["choices"][0]["message"]
        except requests.HTTPError as e:
            body = e.response.text[:300].replace("\n", " ") if e.response is not None else ""
            code = e.response.status_code if e.response is not None else "?"
            print(f"llm error (attempt {attempt}/3): HTTP {code} {body}", flush=True)
            time.sleep(3)
        except Exception as e:
            print(f"llm error (attempt {attempt}/3): {type(e).__name__}: {e}", flush=True)
            time.sleep(3)
    return {"role": "assistant", "content": "FINAL: SKIP"}


def runpy(code):
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "t.py")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(code)
        try:
            r = subprocess.run(
                [sys.executable, f],
                capture_output=True,
                text=True,
                timeout=90,
                cwd=d,
                env={"PATH": os.environ["PATH"], "HOME": d},
            )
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
work_lock = asyncio.Lock()


async def handle_locked(client, msg):
    text = msg.text or ""
    if msg.file:
        p = await msg.download_media(tempfile.mkdtemp())
        text += f"\n[Attachment saved at: {p}]"
    now_utc = datetime.now(timezone.utc)
    age_min = int((now_utc - msg.date).total_seconds() // 60) if msg.date else -1
    print(f"task received: msg={msg.id} chat={msg.chat_id} age={age_min}m", flush=True)

    hist = await client.get_messages(msg.chat_id, limit=15)
    if sum(1 for m in hist if m.out and m.date > now_utc - timedelta(minutes=15)) >= 6:
        print(f"skipped msg={msg.id}: too many recent replies", flush=True)
        return

    ctx = "\n".join(f"{'ME' if m.out else 'BOT'}: {m.text}" for m in reversed(hist) if m.text)
    for m in hist[:4]:
        if m.file and not m.out and m.id != msg.id:
            p = await m.download_media(tempfile.mkdtemp())
            ctx += f"\n[Earlier attachment saved at: {p}]"

    now_ist = now_utc.astimezone(IST)
    user_prompt = (
        f"Current time: {now_utc.strftime('%Y-%m-%d %H:%M UTC')} "
        f"({now_ist.strftime('%Y-%m-%d %H:%M IST')})\n\n"
        f"Recent chat, oldest first:\n{ctx}\n\n"
        f"Latest message to act on (id={msg.id}):\n{text}"
    )
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user_prompt}]
    final = None
    for rnd in range(2):
        m = {"role": "assistant", "content": ""}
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
        final = extract_final(content)
        if rnd == 0:
            if final is not None and final.upper() == "SKIP":
                print(f"llm decision: SKIP (msg={msg.id})", flush=True)
                return
            messages.append({
                "role": "user",
                "content": (
                    "Check your answer against every requirement of the task (format, numbers, wording, deadline). "
                    "Re-run code if needed. If it is correct, repeat it; if wrong, fix it. "
                    "End with a line starting with FINAL: followed by the exact text to send (or FINAL: SKIP)."
                ),
            })

    if final is None:
        print(f"warning: missing FINAL: prefix on msg={msg.id}; nothing sent", flush=True)
        return
    if not final or final.upper() == "SKIP":
        print(f"llm decision: SKIP (msg={msg.id})", flush=True)
        return

    await client.send_message(msg.chat_id, final, reply_to=msg.id)
    print(f"replied to msg={msg.id} ({len(final)} chars)", flush=True)


async def safe(client, msg):
    key = (msg.chat_id, msg.id)
    if key in done:
        return
    done.add(key)
    try:
        async with work_lock:
            await handle_locked(client, msg)
    except Exception:
        print(f"handler error on msg={msg.id}:", flush=True)
        traceback.print_exc()


async def check_entity(client, entity, bot_id, since, limit=20):
    ms = await client.get_messages(entity, limit=limit)
    replied_ids = {m.reply_to_msg_id for m in ms if m.out and m.reply_to_msg_id}
    for m in reversed(ms):
        if (
            not m.out
            and m.sender_id == bot_id
            and m.date >= since
            and m.id not in replied_ids
            and (m.chat_id, m.id) not in done
        ):
            asyncio.create_task(safe(client, m))


async def scan_dialogs(client, bot_id, since):
    async for d in client.iter_dialogs(limit=40):
        await check_entity(client, d.entity, bot_id, since, limit=20)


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

    since = datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_HOURS)
    await scan_dialogs(client, bot.id, since)
    print(f"listening for @{bot.username} (id={bot.id}, lookback={LOOKBACK_HOURS}h)", flush=True)

    deadline = time.monotonic() + RUN_SECONDS
    last_dialog_scan = time.monotonic()
    while time.monotonic() < deadline:
        await asyncio.sleep(POLL_SECONDS)
        if not client.is_connected():
            print("reconnecting...", flush=True)
            try:
                await client.connect()
                if not await client.is_user_authorized():
                    print("session invalid after reconnect", flush=True)
                    return
            except Exception:
                traceback.print_exc()
                continue
        since = datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_HOURS)
        try:
            await check_entity(client, bot, bot.id, since, limit=15)
            if time.monotonic() - last_dialog_scan >= DIALOG_SCAN_SECONDS:
                last_dialog_scan = time.monotonic()
                await scan_dialogs(client, bot.id, since)
        except FloodWaitError as e:
            print(f"flood wait {e.seconds}s", flush=True)
            await asyncio.sleep(e.seconds + 5)
        except Exception:
            traceback.print_exc()

    await client.disconnect()
    print("shutdown cleanly", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
