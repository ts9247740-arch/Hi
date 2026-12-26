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
from flask import Flask, jsonify, redirect, render_template_string, request, url_for  # noqa: E402
from telegram import Update  # noqa: E402
from telegram.ext import Application, CommandHandler, ContextTypes  # noqa: E402

TOKEN = os.getenv("TG_BOT_TOKEN", "8477204231:AAHVk7vvpV5gGP24wiW5yl3qff9g8MefiGo")
WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.getenv("WEB_PORT", "8080"))
INTERVAL_SECONDS = 600  # 10 minutes
STATE_FILE = "ping_state.json"

STATE = {
    "chat_id": None,
    "active": False,
    "urls": [],  # [{"url": "...", "last_status": None, "last_checked": None, "enabled": True}]
    "logs": [],
}
LOCK = threading.Lock()
PING_TASK = None
BOT_APP = None
MAIN_LOOP = None


def valid_url(url: str) -> bool:
    return bool(re.match(r"^https?://[^\s/$.?#].[^\s]*$", url.strip()))


def save_state():
    with LOCK:
        data = {
            "chat_id": STATE["chat_id"],
            "active": STATE["active"],
            "urls": STATE["urls"],
            "logs": STATE["logs"][-60:],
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
        with LOCK:
            STATE["chat_id"] = data.get("chat_id")
            STATE["active"] = bool(data.get("active", False))
            STATE["logs"] = data.get("logs", [])[-60:]
            raw_urls = data.get("urls")
            if isinstance(raw_urls, list):
                cleaned = []
                for item in raw_urls:
                    if isinstance(item, str) and valid_url(item):
                        cleaned.append({
                            "url": item.strip(),
                            "last_status": None,
                            "last_checked": None,
                            "enabled": True,
                        })
                    elif isinstance(item, dict) and valid_url(item.get("url", "")):
                        cleaned.append({
                            "url": item["url"].strip(),
                            "last_status": item.get("last_status"),
                            "last_checked": item.get("last_checked"),
                            "enabled": bool(item.get("enabled", True)),
                        })
                STATE["urls"] = cleaned
    except Exception:
        pass


def add_url_entry(url: str) -> tuple[bool, str]:
    url = url.strip()
    if not valid_url(url):
        return False, "সঠিক http/https লিংক দিন।"
    with LOCK:
        for entry in STATE["urls"]:
            if entry["url"] == url:
                entry["enabled"] = True
                STATE["active"] = True
                save_state()
                return True, "লিংকটি আগে থেকেই ছিল, আবার চালু করা হয়েছে।"
        STATE["urls"].append({
            "url": url,
            "last_status": None,
            "last_checked": None,
            "enabled": True,
        })
        STATE["active"] = True
    save_state()
    return True, "নতুন লিংক যুক্ত হয়েছে।"


def remove_url_entry(url: str) -> bool:
    url = url.strip()
    with LOCK:
        before = len(STATE["urls"])
        STATE["urls"] = [e for e in STATE["urls"] if e["url"] != url]
        changed = len(STATE["urls"]) != before
    if changed:
        save_state()
    return changed


def toggle_url_entry(url: str) -> bool:
    url = url.strip()
    with LOCK:
        for e in STATE["urls"]:
            if e["url"] == url:
                e["enabled"] = not e.get("enabled", True)
                save_state()
                return True
    return False


def append_log(time_str: str, url: str, status: str):
    with LOCK:
        STATE["logs"].append({"time": time_str, "url": url, "status": status})
        STATE["logs"] = STATE["logs"][-60:]
    save_state()


async def ping_single_url(session: aiohttp.ClientSession, entry: dict) -> tuple[str, str]:
    url = entry["url"]
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        async with session.get(url) as resp:
            status = f"{resp.status} {resp.reason}"
    except Exception as exc:
        status = f"ERROR: {exc}"

    with LOCK:
        entry["last_status"] = status
        entry["last_checked"] = now
    append_log(now, url, status)
    return now, status


async def ping_all_enabled(app: Application | None = None, notify: bool = True):
    with LOCK:
        targets = [e for e in STATE["urls"] if e.get("enabled", True)]
        chat_id = STATE["chat_id"]

    if not targets:
        return []

    timeout = aiohttp.ClientTimeout(total=25)
    results = []
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for entry in targets:
            now, status = await ping_single_url(session, entry)
            results.append((entry["url"], now, status))

    if notify and app and chat_id and results:
        lines = [f"Ping Report ({len(results)} URLs):"]
        for url, now, status in results:
            lines.append(f"• {url}\n  [{now}] → {status}")
        try:
            await app.bot.send_message(chat_id=chat_id, text="\n".join(lines)[:4000])
        except Exception:
            pass
    return results


async def ping_loop(app: Application):
    while True:
        with LOCK:
            active = STATE["active"]
            has_urls = any(e.get("enabled", True) for e in STATE["urls"])
        if not active or not has_urls:
            break

        await ping_all_enabled(app=app, notify=True)
        await asyncio.sleep(INTERVAL_SECONDS)


def schedule_ping_loop(app: Application, loop: asyncio.AbstractEventLoop):
    global PING_TASK
    if PING_TASK and not PING_TASK.done():
        PING_TASK.cancel()
    PING_TASK = asyncio.run_coroutine_threadsafe(ping_loop(app), loop)


# --- Telegram Bot Commands ---
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with LOCK:
        STATE["chat_id"] = update.effective_chat.id
    save_state()

    if context.args:
        url = context.args[0].strip()
        ok, msg = add_url_entry(url)
        if not ok:
            await update.message.reply_text(
                f"{msg}\nউদাহরণ: /start https://example.onrender.com/health"
            )
            return
        if MAIN_LOOP:
            schedule_ping_loop(context.application, MAIN_LOOP)
        await update.message.reply_text(f"{msg}\nURL: {url}\nInterval: প্রতি ১০ মিনিট")
    else:
        await update.message.reply_text(
            "ব্যবহার:\n"
            "/add <url> — নতুন লিংক যুক্ত করুন\n"
            "/remove <url> — লিংক মুছে ফেলুন\n"
            "/list — সব লিংক ও স্ট্যাটাস দেখুন\n"
            "/pingnow — এখনই সব লিংক পিং করুন\n"
            "/status — সারসংক্ষেপ দেখুন\n"
            "/stop — অটো-পিং বন্ধ করুন"
        )


async def add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with LOCK:
        STATE["chat_id"] = update.effective_chat.id
    if not context.args:
        await update.message.reply_text("ব্যবহার: /add https://example.onrender.com/health")
        return

    added = []
    for raw in context.args:
        ok, msg = add_url_entry(raw)
        added.append(f"{raw}: {msg}")

    if MAIN_LOOP:
        schedule_ping_loop(context.application, MAIN_LOOP)
    await update.message.reply_text("\n".join(added))


async def remove_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("ব্যবহার: /remove https://example.onrender.com/health")
        return
    url = context.args[0].strip()
    removed = remove_url_entry(url)
    await update.message.reply_text("লিংক রিমুভ করা হয়েছে।" if removed else "লিংকটি তালিকায় পাওয়া যায়নি।")


async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with LOCK:
        urls = list(STATE["urls"])
    if not urls:
        await update.message.reply_text("কোনো লিংক যুক্ত করা নেই।")
        return
    lines = []
    for i, e in enumerate(urls, 1):
        flag = "ON" if e.get("enabled", True) else "OFF"
        lines.append(
            f"{i}. [{flag}] {e['url']}\n   Status: {e.get('last_status') or 'None'} | {e.get('last_checked') or '-'}"
        )
    await update.message.reply_text("\n".join(lines)[:4000])


async def pingnow_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("সব সক্রিয় লিংকে পিং পাঠানো হচ্ছে...")
    results = await ping_all_enabled(app=context.application, notify=False)
    if not results:
        await update.message.reply_text("সক্রিয় কোনো লিংক নেই।")
        return
    lines = [f"• {u}\n  [{t}] → {s}" for u, t, s in results]
    await update.message.reply_text("\n".join(lines)[:4000])


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with LOCK:
        active = STATE["active"]
        total = len(STATE["urls"])
        enabled = sum(1 for e in STATE["urls"] if e.get("enabled", True))
    await update.message.reply_text(
        f"Active: {active}\nTotal URLs: {total} (Enabled: {enabled})\nInterval: প্রতি ১০ মিনিট"
    )


async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with LOCK:
        STATE["active"] = False
    save_state()
    if PING_TASK and not PING_TASK.done():
        PING_TASK.cancel()
    await update.message.reply_text("অটো-পিং লুপ বন্ধ করা হয়েছে।")


# --- Flask Web Panel ---
web_app = Flask(__name__)

HTML_PAGE = """<!doctype html>
<html lang="bn">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Multi-URL Keep-Alive Control</title>
  <style>
    body { font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 20px; }
    .card { max-width: 820px; margin: 0 auto; background: #1e293b; border-radius: 12px; padding: 20px; box-shadow: 0 10px 30px rgba(0,0,0,.35); }
    h1 { margin: 0 0 14px; font-size: 20px; }
    .row-form { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 14px; }
    input[type="url"] { flex: 1; min-width: 260px; padding: 10px 12px; border-radius: 8px; border: 1px solid #334155; background: #0f172a; color: #fff; }
    button { padding: 8px 12px; border-radius: 8px; border: 0; cursor: pointer; font-weight: 600; font-size: 13px; }
    .btn-add { background: #22c55e; color: #052e16; }
    .btn-now { background: #38bdf8; color: #082f49; }
    .btn-stop { background: #ef4444; color: #fff; }
    .btn-muted { background: #475569; color: #f8fafc; }
    .url-list { display: flex; flex-direction: column; gap: 8px; margin-bottom: 16px; }
    .url-item { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; background: #0f172a; padding: 10px 12px; border-radius: 8px; }
    .url-main { word-break: break-all; }
    .meta { font-size: 12px; color: #94a3b8; margin-top: 3px; }
    .badge { font-size: 11px; padding: 2px 7px; border-radius: 999px; font-weight: 700; margin-right: 6px; }
    .on { background: #14532d; color: #86efac; }
    .off { background: #450a0a; color: #fca5a5; }
    .actions { display: flex; gap: 6px; }
    .logs { background: #0f172a; padding: 12px; border-radius: 8px; max-height: 280px; overflow: auto; font-family: monospace; font-size: 12px; }
    .log-row { padding: 4px 0; border-bottom: 1px solid #1e293b; }
  </style>
</head>
<body>
  <div class="card">
    <h1>Multi-URL Keep-Alive Bot & Panel</h1>
    <div class="row-form">
      <form method="post" action="/add" style="display:flex;gap:8px;flex:1;flex-wrap:wrap;">
        <input type="url" name="url" placeholder="https://your-app.onrender.com/health" required />
        <button class="btn-add" type="submit">+ Add URL</button>
      </form>
      <form method="post" action="/action" style="display:flex;gap:8px;">
        <button class="btn-now" name="cmd" value="ping_all" type="submit">Ping All Now</button>
        <button class="btn-stop" name="cmd" value="stop" type="submit">Stop Loop</button>
      </form>
    </div>

    <div class="meta" style="margin-bottom:12px;">
      Loop Status: <strong>{{ "ACTIVE" if active else "STOPPED" }}</strong> | Total URLs: <strong>{{ urls|length }}</strong> | Interval: 10 min
    </div>

    <div class="url-list">
      {% for item in urls %}
        <div class="url-item">
          <div class="url-main">
            <span class="badge {{ 'on' if item.enabled else 'off' }}">{{ 'ON' if item.enabled else 'OFF' }}</span>
            <span>{{ item.url }}</span>
            <div class="meta">Last: {{ item.last_status or 'None' }} ({{ item.last_checked or '-' }})</div>
          </div>
          <div class="actions">
            <form method="post" action="/toggle">
              <input type="hidden" name="url" value="{{ item.url }}" />
              <button class="btn-muted" type="submit">{{ 'Disable' if item.enabled else 'Enable' }}</button>
            </form>
            <form method="post" action="/remove">
              <input type="hidden" name="url" value="{{ item.url }}" />
              <button class="btn-stop" type="submit">Remove</button>
            </form>
          </div>
        </div>
      {% else %}
        <div class="url-item">কোনো লিংক যুক্ত করা নেই।</div>
      {% endfor %}
    </div>

    <div class="logs">
      {% for item in logs|reverse %}
        <div class="log-row">[{{ item.time }}] {{ item.url }} → {{ item.status }}</div>
      {% else %}
        <div class="log-row">কোনো লগ নেই।</div>
      {% endfor %}
    </div>
  </div>
</body>
</html>
"""


@web_app.get("/")
def index():
    with LOCK:
        urls = list(STATE["urls"])
        logs = list(STATE["logs"])
        active = STATE["active"]
    return render_template_string(HTML_PAGE, urls=urls, logs=logs, active=active)


@web_app.post("/add")
def web_add():
    url = (request.form.get("url") or "").strip()
    ok, _ = add_url_entry(url)
    if ok and BOT_APP and MAIN_LOOP:
        schedule_ping_loop(BOT_APP, MAIN_LOOP)
    return redirect(url_for("index"))


@web_app.post("/remove")
def web_remove():
    url = (request.form.get("url") or "").strip()
    remove_url_entry(url)
    return redirect(url_for("index"))


@web_app.post("/toggle")
def web_toggle():
    url = (request.form.get("url") or "").strip()
    toggle_url_entry(url)
    return redirect(url_for("index"))


@web_app.post("/action")
def web_action():
    cmd = request.form.get("cmd")
    if cmd == "stop":
        with LOCK:
            STATE["active"] = False
        save_state()
    elif cmd == "ping_all" and MAIN_LOOP:
        fut = asyncio.run_coroutine_threadsafe(
            ping_all_enabled(app=BOT_APP, notify=False), MAIN_LOOP
        )
        try:
            fut.result(timeout=60)
        except Exception:
            pass
    return redirect(url_for("index"))


@web_app.get("/api/status")
def api_status():
    with LOCK:
        return jsonify({
            "active": STATE["active"],
            "urls": STATE["urls"],
            "logs": STATE["logs"][-20:],
        })


def run_web():
    web_app.run(host=WEB_HOST, port=WEB_PORT, debug=False, use_reloader=False)


async def post_init(app: Application):
    global BOT_APP, MAIN_LOOP
    BOT_APP = app
    MAIN_LOOP = asyncio.get_running_loop()
    with LOCK:
        should_run = STATE["active"] and any(e.get("enabled", True) for e in STATE["urls"])
    if should_run:
        schedule_ping_loop(app, MAIN_LOOP)


def main():
    if not TOKEN or TOKEN == "YOUR_BOT_TOKEN_HERE":
        raise RuntimeError("TG_BOT_TOKEN সেট করুন বা ফাইলে টোকেন বসান।")

    load_state()
    threading.Thread(target=run_web, daemon=True).start()

    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("add", add_cmd))
    app.add_handler(CommandHandler("remove", remove_cmd))
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(CommandHandler("pingnow", pingnow_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.run_polling()


if __name__ == "__main__":
    main()
