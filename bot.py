import asyncio
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime

REQUIRED_IMPORTS = {
    "telegram": "python-telegram-bot",
    "aiohttp": "aiohttp",
    "flask": "flask",
}


def ensure_dependencies():
    missing = [
        pkg for mod, pkg in REQUIRED_IMPORTS.items() if importlib.util.find_spec(mod) is None
    ]
    if not missing:
        return

    print(f"[setup] Installing missing packages: {', '.join(missing)}")
    cmd = [sys.executable, "-m", "pip", "install", "--quiet", *missing]
    try:
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError:
        subprocess.run([*cmd, "--break-system-packages"], check=True)


def acquire_termux_wakelock():
    if shutil.which("termux-wake-lock"):
        subprocess.run(
            ["termux-wake-lock"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


ensure_dependencies()
acquire_termux_wakelock()

import aiohttp  # noqa: E402
from flask import Flask, jsonify, redirect, request, url_for  # noqa: E402
from telegram import Update  # noqa: E402
from telegram.ext import Application, CommandHandler, ContextTypes  # noqa: E402

TOKEN = os.getenv("TG_BOT_TOKEN", "8477204231:AAHVk7vvpV5gGP24wiW5yl3qff9g8MefiGo")
WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.getenv("WEB_PORT", "8080"))
INTERVAL_SECONDS = 600  # 10 minutes
STATE_FILE = "ping_state.json"

STATE = {
    "chat_id": None,
    "url": None,
    "active": False,
    "last_status": None,
    "last_checked": None,
    "logs": [],
}
PING_TASK = None
BOT_APP = None
MAIN_LOOP = None


def valid_url(url: str) -> bool:
    return bool(re.match(r"^https?://[^\s/$.?#].[^\s]*$", url.strip()))


def save_state():
    data = {
        "chat_id": STATE["chat_id"],
        "url": STATE["url"],
        "active": STATE["active"],
        "last_status": STATE["last_status"],
        "last_checked": STATE["last_checked"],
        "logs": STATE["logs"][-30:],
    }
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_state():
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        for k in ("chat_id", "url", "active", "last_status", "last_checked", "logs"):
            if k in data:
                STATE[k] = data[k]
    except Exception:
        pass


def append_log(time_str: str, url: str, status: str):
    STATE["logs"].append({"time": time_str, "url": url, "status": status})
    STATE["logs"] = STATE["logs"][-30:]
    save_state()


async def ping_once(url: str) -> tuple[str, str]:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        timeout = aiohttp.ClientTimeout(total=25)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                status = f"{resp.status} {resp.reason}"
    except Exception as exc:
        status = f"ERROR: {exc}"

    STATE["last_status"] = status
    STATE["last_checked"] = now
    append_log(now, url, status)
    return now, status


async def ping_loop(app: Application):
    while STATE["active"] and STATE["url"]:
        url = STATE["url"]
        now, status = await ping_once(url)

        if STATE["chat_id"]:
            try:
                await app.bot.send_message(
                    chat_id=STATE["chat_id"],
                    text=f"[{now}] Pinged: {url}\nResult: {status}",
                )
            except Exception:
                pass

        await asyncio.sleep(INTERVAL_SECONDS)


def schedule_ping_loop(app: Application, loop: asyncio.AbstractEventLoop):
    global PING_TASK
    if PING_TASK and not PING_TASK.done():
        PING_TASK.cancel()
    PING_TASK = asyncio.run_coroutine_threadsafe(ping_loop(app), loop)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    STATE["chat_id"] = update.effective_chat.id

    if context.args:
        url = context.args[0].strip()
        if not valid_url(url):
            await update.message.reply_text(
                "সঠিক http/https লিংক দিন। উদাহরণ:\n/start https://example.onrender.com/health"
            )
            return

        STATE["url"] = url
        STATE["active"] = True
        save_state()

        if PING_TASK and not PING_TASK.done():
            PING_TASK.cancel()
        asyncio.create_task(ping_loop(context.application))

        await update.message.reply_text(
            f"শুরু হয়েছে!\nURL: {url}\nInterval: প্রতি ১০ মিনিট"
        )
    else:
        await update.message.reply_text(
            "ব্যবহার:\n"
            "/start <url> — লিংক সেট করে ১০ মিনিট পরপর পিং শুরু\n"
            "/status — সর্বশেষ স্ট্যাটাস দেখুন\n"
            "/stop — পিং বন্ধ করুন"
        )


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"Active: {STATE['active']}\n"
        f"URL: {STATE['url'] or 'None'}\n"
        f"Last Status: {STATE['last_status'] or 'None'}\n"
        f"Last Checked: {STATE['last_checked'] or 'None'}"
    )


async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    STATE["active"] = False
    save_state()
    if PING_TASK and not PING_TASK.done():
        PING_TASK.cancel()
    await update.message.reply_text("Ping লুপ বন্ধ করা হয়েছে।")


# --- Flask Web Panel ---
web_app = Flask(__name__)

HTML_PAGE = """<!doctype html>
<html lang="bn">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Render Keep-Alive Control</title>
  <style>
    body { font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 24px; }
    .card { max-width: 720px; margin: 0 auto; background: #1e293b; border-radius: 12px; padding: 20px; box-shadow: 0 10px 30px rgba(0,0,0,.35); }
    h1 { margin-top: 0; font-size: 20px; }
    form { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 16px; }
    input { flex: 1; min-width: 240px; padding: 10px 12px; border-radius: 8px; border: 1px solid #334155; background: #0f172a; color: #fff; }
    button { padding: 10px 14px; border-radius: 8px; border: 0; cursor: pointer; font-weight: 600; }
    .btn-start { background: #22c55e; color: #052e16; }
    .btn-stop { background: #ef4444; color: #fff; }
    .btn-now { background: #38bdf8; color: #082f49; }
    .meta { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 10px; margin-bottom: 16px; }
    .box { background: #0f172a; padding: 12px; border-radius: 8px; font-size: 13px; }
    .logs { background: #0f172a; padding: 12px; border-radius: 8px; max-height: 280px; overflow: auto; font-family: monospace; font-size: 12px; }
    .row { padding: 4px 0; border-bottom: 1px solid #1e293b; }
  </style>
</head>
<body>
  <div class="card">
    <h1>Render Keep-Alive Bot & Panel</h1>
    <form method="post" action="/set">
      <input type="url" name="url" placeholder="https://your-app.onrender.com/health" value="{{ url }}" required />
      <button class="btn-start" type="submit">Start (10m)</button>
    </form>
    <form method="post" action="/action">
      <button class="btn-now" name="cmd" value="ping_now" type="submit">Ping Now</button>
      <button class="btn-stop" name="cmd" value="stop" type="submit">Stop</button>
    </form>
    <div class="meta">
      <div class="box"><strong>Active:</strong> {{ active }}</div>
      <div class="box"><strong>Last Status:</strong> {{ last_status }}</div>
      <div class="box"><strong>Last Checked:</strong> {{ last_checked }}</div>
    </div>
    <div class="logs">
      {% for item in logs|reverse %}
        <div class="row">[{{ item.time }}] {{ item.url }} → {{ item.status }}</div>
      {% else %}
        <div class="row">কোনো লগ নেই।</div>
      {% endfor %}
    </div>
  </div>
</body>
</html>
"""


@web_app.get("/")
def index():
    from flask import render_template_string

    return render_template_string(
        HTML_PAGE,
        url=STATE["url"] or "",
        active=STATE["active"],
        last_status=STATE["last_status"] or "None",
        last_checked=STATE["last_checked"] or "None",
        logs=STATE["logs"],
    )


@web_app.post("/set")
def set_url():
    url = (request.form.get("url") or "").strip()
    if valid_url(url):
        STATE["url"] = url
        STATE["active"] = True
        save_state()
        if BOT_APP and MAIN_LOOP:
            schedule_ping_loop(BOT_APP, MAIN_LOOP)
    return redirect(url_for("index"))


@web_app.post("/action")
def action():
    cmd = request.form.get("cmd")
    if cmd == "stop":
        STATE["active"] = False
        save_state()
    elif cmd == "ping_now" and STATE["url"] and MAIN_LOOP:
        fut = asyncio.run_coroutine_threadsafe(ping_once(STATE["url"]), MAIN_LOOP)
        try:
            fut.result(timeout=30)
        except Exception:
            pass
    return redirect(url_for("index"))


@web_app.get("/api/status")
def api_status():
    return jsonify(
        {
            "active": STATE["active"],
            "url": STATE["url"],
            "last_status": STATE["last_status"],
            "last_checked": STATE["last_checked"],
            "logs": STATE["logs"][-10:],
        }
    )


def run_web():
    web_app.run(host=WEB_HOST, port=WEB_PORT, debug=False, use_reloader=False)


async def post_init(app: Application):
    global BOT_APP, MAIN_LOOP
    BOT_APP = app
    MAIN_LOOP = asyncio.get_running_loop()
    if STATE["active"] and STATE["url"]:
        asyncio.create_task(ping_loop(app))


def main():
    if not TOKEN or TOKEN == "YOUR_BOT_TOKEN_HERE":
        raise RuntimeError("TG_BOT_TOKEN সেট করুন বা ফাইলে টোকেন বসান।")

    load_state()
    threading.Thread(target=run_web, daemon=True).start()

    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.run_polling()


if __name__ == "__main__":
    main()
