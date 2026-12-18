#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TELEGRAM BOT HOSTING PANEL
--------------------------
* Users apni Python bots (.py / .zip) upload karke 24/7 chala sakte hain
* Subscription system (plans, redeem codes, admin grant, expiry watchdog)
* Admin panel (sirf ADMIN_IDS ko "Admin Panel" button dikhta hai)
* Crash hone par auto-restart, host restart par saari bots wapas start

Run:  python bot.py
"""
import asyncio
import html
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sqlite3
import string
import sys
import time
import zipfile
from datetime import datetime
from pathlib import Path

if sys.version_info < (3, 9):
    sys.exit("❌ Python 3.9+ chahiye. Abhi: " + sys.version.split()[0])
try:
    from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
                          ReplyKeyboardMarkup, ReplyKeyboardRemove, Update)
    from telegram.constants import ParseMode
    from telegram.error import BadRequest, Conflict, InvalidToken, NetworkError, TelegramError
    from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                              ContextTypes, MessageHandler, filters)
except ImportError:
    sys.exit('❌ python-telegram-bot install nahi hai ya purana hai.\n'
             'Ye chalao:   pip install -U "python-telegram-bot>=21"')


try:
    import psutil
except Exception:  # optional
    psutil = None

EMOJIS: dict = {}          # slot -> premium (custom) emoji id   (admin panel se set hota hai)
ORIG_TEXT: dict = {}       # (stripped_text, data) -> original text (fallback ke liye)


def Btn(text, data, slot=False):
    """Inline button. slot=True ho aur admin ne premium emoji set kiya ho to emoji lagta hai."""
    if slot and EMOJIS and get("emoji_on") == "1":
        eid = EMOJIS.get(data)
        if eid:
            plain = re.sub(r"^[^\w\s]+\s*", "", text) or text
            ORIG_TEXT[(plain, data)] = text
            try:
                return InlineKeyboardButton(plain, callback_data=data, api_kwargs={"icon_custom_emoji_id": eid})
            except Exception:
                pass
    return InlineKeyboardButton(text, callback_data=data)


def SB(text, data):
    return Btn(text, data, slot=True)


def Markup(rows_):
    return InlineKeyboardMarkup(rows_)


def has_emoji(markup):
    if not isinstance(markup, InlineKeyboardMarkup):
        return False
    return any(getattr(b, "api_kwargs", None) and "icon_custom_emoji_id" in b.api_kwargs
               for r in markup.inline_keyboard for b in r)


def plainify(markup):
    """Premium emoji hata ke normal buttons (agar Telegram emoji reject kare)."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(ORIG_TEXT.get((b.text, b.callback_data), b.text), callback_data=b.callback_data)
        for b in r] for r in markup.inline_keyboard])


# ═══════════════════════════ CONFIG ═══════════════════════════
BOT_TOKEN = os.getenv("BOT_TOKEN", "9248734235:AAFqFdXtTOt-Ue394H1yOg-UOhnVlcy3vmk").strip()
# Ek ya zyada admin IDs, comma se alag:  ADMIN_IDS="123456789,987654321"
ADMIN_IDS = {int(x) for x in re.findall(r"\d+", os.getenv("ADMIN_IDS", "8669105804"))}

MAX_BACKOFF = 120             # crash par restart ka max wait (sec). Bot kabhi give-up nahi karti
PER_PAGE = 8
# ══════════════════════════════════════════════════════════════

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
HOSTED = DATA / "hosted"
DB_PATH = DATA / "host.db"
DATA.mkdir(parents=True, exist_ok=True)
HOSTED.mkdir(parents=True, exist_ok=True)

logging.basicConfig(format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("host")

STARTED_AT = time.time()
PROCS: dict = {}          # bot_id -> asyncio subprocess
TASKS: set = set()        # background tasks (GC se bachane ke liye)
SHUTDOWN = False
LAUNCHING: set = set()    # jo bots abhi start+verify ho rahi hain
EXITS: dict = {}          # bot_id -> last exit code
STARTING: set = set()     # jo bots abhi spawn ho rahi hain (double-start rokne ke liye)
BACKOFF_UNTIL: dict = {}  # bot_id -> time jab tak restart wait chal raha hai
MEM_KILLS: dict = {}      # bot_id -> kitni baar RAM limit se restart hui
LAG_MS = 0.0              # event-loop lag (ms)
APP = None

# ═══════════════════════════ DATABASE ═══════════════════════════
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA synchronous=NORMAL")
db.executescript("""
CREATE TABLE IF NOT EXISTS users(
  user_id INTEGER PRIMARY KEY, username TEXT DEFAULT '', name TEXT DEFAULT '',
  joined INTEGER DEFAULT 0, banned INTEGER DEFAULT 0,
  sub_plan TEXT DEFAULT '', sub_until INTEGER DEFAULT 0, sub_slots INTEGER DEFAULT 0,
  warned INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS bots(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, name TEXT, entry TEXT DEFAULT '',
  created INTEGER, want_run INTEGER DEFAULT 0, pid INTEGER DEFAULT 0,
  started INTEGER DEFAULT 0, crashes INTEGER DEFAULT 0, approved INTEGER DEFAULT 1, runtime TEXT DEFAULT 'python');
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS plans(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, days INTEGER, slots INTEGER, price TEXT);
CREATE TABLE IF NOT EXISTS codes(
  code TEXT PRIMARY KEY, plan TEXT, days INTEGER, slots INTEGER,
  used_by INTEGER DEFAULT 0, used_at INTEGER DEFAULT 0, created INTEGER);
""")
db.commit()
for _col in ("approved INTEGER DEFAULT 1", "runtime TEXT DEFAULT 'python'"):   # purane database ke liye migration
    try:
        db.execute(f"ALTER TABLE bots ADD COLUMN {_col}")
        db.commit()
    except sqlite3.OperationalError:
        pass

DEFAULTS = {
    "free_slots": "1",
    "locked": "0",
    "payment_info": "Payment ke liye admin se contact karo.",
    "max_file_mb": "10",
    "mem_mb": "512",
    "auto_approve": "0",
    "max_running": "0",
    "emoji_on": "1",
    "allow_pip": "1",
}


def run(sql, *a):
    cur = db.execute(sql, a)
    db.commit()
    return cur


def one(sql, *a):
    return db.execute(sql, a).fetchone()


def rows(sql, *a):
    return db.execute(sql, a).fetchall()


_SET: dict = {}


def get(key):
    v = _SET.get(key)
    if v is None:
        r = one("SELECT value FROM settings WHERE key=?", key)
        v = r["value"] if r else DEFAULTS[key]
        _SET[key] = v
    return v


def put(key, val):
    run("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        key, str(val))
    _SET[key] = str(val)


if not one("SELECT 1 FROM plans"):
    for n, d, s, p in [("Basic", 30, 3, "Set price in admin"),
                       ("Pro", 30, 10, "Set price in admin"),
                       ("Ultra", 30, 25, "Set price in admin")]:
        run("INSERT INTO plans(name,days,slots,price) VALUES(?,?,?,?)", n, d, s, p)
run("UPDATE bots SET pid=0")
for _r in rows("SELECT key,value FROM settings WHERE key LIKE 'emo:%'"):
    EMOJIS[_r["key"][4:]] = _r["value"]

# ═══════════════════════════ HELPERS ═══════════════════════════


def is_admin(uid):
    return uid in ADMIN_IDS


def esc(s):
    return html.escape(str(s))


def fmt_ts(ts):
    return datetime.fromtimestamp(ts).strftime("%d %b %Y, %H:%M") if ts else "—"


def fmt_dur(s):
    s = int(s)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, _ = divmod(s, 60)
    return (f"{d}d " if d else "") + (f"{h}h " if h else "") + f"{m}m"


def uname(u):
    if u["username"]:
        return "@" + u["username"]
    return (u["name"] or str(u["user_id"]))[:20]


def spawn(coro):
    t = asyncio.create_task(coro)
    TASKS.add(t)
    t.add_done_callback(TASKS.discard)
    return t


def ensure_user(uid):
    run("INSERT OR IGNORE INTO users(user_id, joined) VALUES(?,?)", uid, int(time.time()))


_USER_SEEN: dict = {}


def touch_user(tg_user):
    sig = (tg_user.username or "", tg_user.full_name or "")
    if _USER_SEEN.get(tg_user.id) != sig:          # DB write sirf tab jab kuchh badla ho (speed)
        run("""INSERT INTO users(user_id,username,name,joined) VALUES(?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, name=excluded.name""",
            tg_user.id, sig[0], sig[1], int(time.time()))
        _USER_SEEN[tg_user.id] = sig
    return one("SELECT * FROM users WHERE user_id=?", tg_user.id)


def sub_active(u):
    return bool(u) and u["sub_until"] > time.time()


def slots_of(uid):
    if is_admin(uid):
        return 10 ** 6
    u = one("SELECT * FROM users WHERE user_id=?", uid)
    free = int(get("free_slots"))
    if sub_active(u):
        return max(free, u["sub_slots"])
    return free


def grant(uid, plan, days, slots):
    ensure_user(uid)
    now = int(time.time())
    u = one("SELECT * FROM users WHERE user_id=?", uid)
    active = u["sub_until"] > now
    base = u["sub_until"] if active else now
    until = base + days * 86400
    new_slots = max(slots, u["sub_slots"]) if active else slots
    run("UPDATE users SET sub_plan=?, sub_until=?, sub_slots=?, warned=0 WHERE user_id=?",
        plan, until, new_slots, uid)
    return until


def status_text(uid):
    if is_admin(uid):
        return "👑 Admin (unlimited bots)"
    u = one("SELECT * FROM users WHERE user_id=?", uid)
    if sub_active(u):
        left = (u["sub_until"] - time.time()) / 86400
        return (f"💎 {esc(u['sub_plan'])} · {max(slots_of(uid), 0)} bots · "
                f"{fmt_ts(u['sub_until'])} tak ({left:.1f} din baaki)")
    return f"🆓 Free · {get('free_slots')} bot"


def is_running(bid):
    p = PROCS.get(bid)
    return bool(p and p.returncode is None)


def bot_dir(b):
    return HOSTED / str(b["user_id"]) / str(b["id"])


def tail(path, n=3000):
    if not path.exists():
        return "(log abhi khaali hai)"
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - n))
        data = f.read().decode(errors="replace")
    return data.strip() or "(log abhi khaali hai)"


def proc_mem(pid):
    if not psutil or not pid:
        return None
    try:
        p = psutil.Process(pid)
        return sum(x.memory_info().rss for x in [p] + p.children(recursive=True)) / 1048576
    except Exception:
        return None


def can_run(b):
    uid = b["user_id"]
    if is_admin(uid):
        return True, ""
    u = one("SELECT * FROM users WHERE user_id=?", uid)
    if u and u["banned"]:
        return False, "Account banned hai."
    running = sum(1 for x in rows("SELECT id FROM bots WHERE user_id=?", uid) if is_running(x["id"]))
    if running >= slots_of(uid):
        return False, "Aapke plan ke saare slots full hain. Subscription lo ya koi bot stop karo."
    return True, ""


async def notify(app, uid, text, kb=None):
    try:
        await app.bot.send_message(uid, text, parse_mode=ParseMode.HTML,
                                   reply_markup=Markup(kb) if kb else None)
    except TelegramError as e:
        log.warning("notify %s failed: %s", uid, e)


async def show(update: Update, text, kb=None):
    markup = Markup(kb) if kb else None
    q = update.callback_query
    broken = None
    for attempt in (0, 1):
        try:
            if q:
                await q.edit_message_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
            else:
                await update.effective_message.reply_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
            if broken:
                spawn(emoji_broken(broken))
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
            if attempt == 0 and has_emoji(markup):       # premium emoji reject hua -> plain buttons
                broken = str(e)
                markup = plainify(markup)
                continue
            raise


async def emoji_broken(err):
    """Telegram ne premium emoji accept nahi kiye -> emoji OFF + admin ko batao."""
    if get("emoji_on") != "1":
        return
    put("emoji_on", "0")
    log.warning("Premium emoji reject hue: %s", err)
    if APP:
        for aid in ADMIN_IDS:
            await notify(APP, aid, "⚠️ Telegram ne premium emoji buttons accept nahi kiye, isliye emoji abhi <b>OFF</b> hain "
                                   f"(bot chalti rahegi).\n<i>{esc(err)[:200]}</i>\n\n"
                                   "Premium emoji ke liye <b>bot owner ke account par Telegram Premium</b> chahiye. "
                                   "Theek hone par Admin Panel → ✨ Button Emojis → ON.")


def pager(total, page, prefix):
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    nav = []
    if page > 0:
        nav.append(Btn("⬅️", f"{prefix}:{page - 1}"))
    nav.append(Btn(f"{page + 1}/{pages}", "noop"))
    if page < pages - 1:
        nav.append(Btn("➡️", f"{prefix}:{page + 1}"))
    return nav


# ═══════════════════════════ PROCESS MANAGER ═══════════════════════════


# Runtime: (label, binary, install-hint)
RUNTIMES = {
    "python": ("Python", None, ""),
    "node": ("Node.js", "node", "sudo apt install -y nodejs npm"),
    "npm": ("Node.js (npm start)", "npm", "sudo apt install -y nodejs npm"),
    "bash": ("Shell", "bash", "sudo apt install -y bash"),
    "php": ("PHP", "php", "sudo apt install -y php-cli"),
    "ruby": ("Ruby", "ruby", "sudo apt install -y ruby"),
    "java": ("Java", "java", "sudo apt install -y default-jre-headless"),
    "go": ("Go", "go", "sudo apt install -y golang"),
}
EXT_RUNTIME = {".py": "python", ".js": "node", ".mjs": "node", ".cjs": "node", ".sh": "bash",
               ".php": "php", ".rb": "ruby", ".jar": "java", ".go": "go"}
UPLOAD_EXTS = tuple(EXT_RUNTIME) + (".zip",)
FORMATS_TEXT = "Python (.py) · Node.js (.js) · PHP · Ruby · Shell (.sh) · Java (.jar) · Go · ya .zip project"
PY_CANDS = ["main.py", "bot.py", "app.py", "run.py", "start.py", "index.py", "__main__.py"]
NODE_CANDS = ["index.js", "bot.js", "main.js", "app.js", "server.js", "start.js", "index.mjs", "main.mjs", "bot.mjs"]
OTHER_CANDS = [("php", ["index.php", "bot.php", "main.php", "app.php"]),
               ("ruby", ["main.rb", "bot.rb", "app.rb", "index.rb"]),
               ("bash", ["start.sh", "run.sh", "main.sh", "bot.sh"])]
NPM_RE = re.compile(r"^(@[a-z0-9][\w.\-]*/)?[a-z0-9][\w.\-]*$", re.I)


def rt_label(rt):
    return RUNTIMES.get(rt or "python", RUNTIMES["python"])[0]


def runtime_missing(rt):
    label, binname, hint = RUNTIMES[rt]
    if binname and not shutil.which(binname):
        return f"Is server par {label} install nahi hai. Admin ko ye chalana hoga: {hint}"
    return None


def build_cmd(rt, entry):
    return {"python": [sys.executable, "-u", entry], "node": ["node", entry], "npm": ["npm", "start"],
            "bash": ["bash", entry], "php": ["php", entry], "ruby": ["ruby", entry],
            "java": ["java", "-jar", entry], "go": ["go", "run", entry]}[rt]


def entry_ok(d: Path, rt, entry):
    if rt == "npm":
        return (d / "package.json").is_file()
    if rt == "go" and entry == ".":
        return (d / "go.mod").is_file() or any(d.glob("*.go"))
    return (d / entry).is_file()


def detect_project(d: Path):
    """Folder dekh kar (runtime, entry) batao; kuchh samajh na aaye to None."""
    pj = d / "package.json"
    if pj.is_file():
        try:
            pkg = json.loads(pj.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            pkg = {}
        if isinstance(pkg, dict):
            sc = pkg.get("scripts")
            if isinstance(sc, dict) and sc.get("start"):
                return "npm", "npm start"
            m = pkg.get("main")
            if isinstance(m, str) and ".." not in m and (d / m).is_file():
                return "node", m
        for c in NODE_CANDS:
            if (d / c).is_file():
                return "node", c
    if (d / "go.mod").is_file():
        return "go", "."
    for c in PY_CANDS:
        if (d / c).is_file():
            return "python", c
    for rt, cands in OTHER_CANDS:
        for c in cands:
            if (d / c).is_file():
                return rt, c
    for ext, rt in ((".py", "python"), (".js", "node"), (".mjs", "node"), (".php", "php"),
                    (".rb", "ruby"), (".sh", "bash"), (".jar", "java"), (".go", "go")):
        fs = sorted(p.name for p in d.glob(f"*{ext}"))
        if fs:
            return rt, fs[0]
    return None


def _limits():
    """Child process: kam priority + OOM hone par pehle yahi bot marti hai (panel nahi)."""
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_FSIZE, (1 << 30, 1 << 30))
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(8192, hard), hard))
        os.nice(5)
    except Exception:
        pass
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("500")
    except Exception:
        pass


def _child_env(d: Path):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(d),
        "PYTHONUNBUFFERED": "1",
        "PYTHONPATH": os.pathsep.join([str(d / ".libs"), str(d)]),
        "LANG": "C.UTF-8",
        "TZ": os.environ.get("TZ", "UTC"),
    }
    for k in ("SYSTEMROOT", "TEMP", "TMP", "VIRTUAL_ENV"):
        if k in os.environ:
            env[k] = os.environ[k]
    return env  # NOTE: host ka BOT_TOKEN / ADMIN_IDS child ko nahi milta


def _tool_env(d: Path):
    env = _child_env(d)
    env.pop("PYTHONPATH", None)
    env["PIP_CACHE_DIR"] = str(DATA / "pip-cache")
    env["npm_config_cache"] = str(DATA / "npm-cache")
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    return env


def ram_ok():
    try:
        return (not psutil) or psutil.virtual_memory().percent < 95
    except Exception:
        return True


def running_count():
    return sum(1 for p in PROCS.values() if p.returncode is None)


async def kill_proc(proc):
    if proc.returncode is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except ProcessLookupError:
        return
    except Exception:
        pass
    try:
        await asyncio.wait_for(proc.wait(), 5)
    except asyncio.TimeoutError:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), 3)
        except Exception:
            pass


def kill_stale(b):
    """Host crash ke baad bachi purani process (Linux) saaf karo."""
    pid = b["pid"]
    if not pid or not os.path.isdir("/proc"):
        return
    try:
        if os.path.realpath(f"/proc/{pid}/cwd") == str(bot_dir(b).resolve()):
            os.killpg(pid, signal.SIGKILL)
    except Exception:
        pass


async def start_bot(app, bid, manual=False, force=False):
    """force=True: boot / auto-restart / auto-heal (capacity check skip, bot ko off nahi hone dena)."""
    if bid in STARTING:
        return True, "Already starting."
    STARTING.add(bid)
    try:
        return await _start_bot(app, bid, manual, force)
    finally:
        STARTING.discard(bid)


async def _start_bot(app, bid, manual, force):
    b = one("SELECT * FROM bots WHERE id=?", bid)
    if not b:
        return False, "Bot nahi mila."
    if is_running(bid):
        return True, "Already running."
    if not b["approved"]:
        return False, "Admin approval pending hai."
    rt = b["runtime"] if b["runtime"] in RUNTIMES else "python"
    miss = runtime_missing(rt)
    if miss:
        return False, miss
    d = bot_dir(b)
    if not entry_ok(d, rt, b["entry"]):
        return False, f"Entry '{b['entry']}' nahi mili."
    if not force:
        cap = int(get("max_running"))
        if cap and running_count() >= cap:
            return False, "Server capacity full hai. Admin se baat karo."
        if not ram_ok():
            return False, "Server RAM full hai, thodi der baad try karo."
    log_path = d / "bot.log"
    if log_path.exists() and log_path.stat().st_size > 5_000_000:
        log_path.write_bytes(b"")
    logf = open(log_path, "ab")
    logf.write(f"\n===== START {fmt_ts(time.time())} =====\n".encode())
    logf.flush()
    kw = {}
    if os.name == "posix":
        kw["start_new_session"] = True
        kw["preexec_fn"] = _limits
    try:
        proc = await asyncio.create_subprocess_exec(
            *build_cmd(rt, b["entry"]), cwd=str(d), env=_child_env(d),
            stdout=logf, stderr=asyncio.subprocess.STDOUT,
            stdin=asyncio.subprocess.DEVNULL, **kw)
    except Exception as e:
        logf.close()
        return False, f"Start nahi hui: {e}"
    logf.close()
    PROCS[bid] = proc
    if manual:
        run("UPDATE bots SET crashes=0 WHERE id=?", bid)
        MEM_KILLS.pop(bid, None)
    BACKOFF_UNTIL.pop(bid, None)
    run("UPDATE bots SET want_run=1, pid=?, started=? WHERE id=?", proc.pid, int(time.time()), bid)
    spawn(_watch(app, bid, proc))
    return True, "Started."


async def stop_bot(bid):
    proc = PROCS.pop(bid, None)
    run("UPDATE bots SET want_run=0, pid=0 WHERE id=?", bid)
    BACKOFF_UNTIL.pop(bid, None)
    if proc:
        await kill_proc(proc)


async def _watch(app, bid, proc):
    """Bot band ho jaye to backoff ke saath hamesha wapas chalao (kabhi give-up nahi)."""
    code = await proc.wait()
    if SHUTDOWN or PROCS.get(bid) is not proc:
        return                      # manual stop / restart / shutdown
    PROCS.pop(bid, None)
    EXITS[bid] = code
    if bid in LAUNCHING:
        return                      # launch() khud handle karega
    b = one("SELECT * FROM bots WHERE id=?", bid)
    if not b:
        return
    run("UPDATE bots SET pid=0 WHERE id=?", bid)
    if not b["want_run"]:
        return
    ran = time.time() - b["started"]
    crashes = 0 if ran > 120 else b["crashes"] + 1
    run("UPDATE bots SET crashes=? WHERE id=?", crashes, bid)
    if crashes == 3 or (crashes >= 3 and crashes % 25 == 0):
        await notify(app, b["user_id"],
                     f"⚠️ <b>{esc(b['name'])}</b> baar baar band ho rahi hai (exit code {code}), main phir bhi "
                     f"restart karta rahunga.\n<pre>{esc(last_run_log(bot_dir(b) / 'bot.log')[-700:])}</pre>")
    delay = min(2 * (2 ** max(crashes - 1, 0)), MAX_BACKOFF)
    BACKOFF_UNTIL[bid] = time.time() + delay
    await asyncio.sleep(delay)
    b = one("SELECT * FROM bots WHERE id=?", bid)
    if b and b["want_run"] and not is_running(bid) and not SHUTDOWN:
        await start_bot(app, bid, force=True)


async def run_tool(cmd, cwd, timeout=300, env=None):
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(cwd), env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except FileNotFoundError:
        return 127, f"{cmd[0]} nahi mila."
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, "Timeout — install bahut slow tha."
    return proc.returncode, out.decode(errors="replace")[-1500:]


async def pip_install(d: Path, args, timeout=300):
    (d / ".libs").mkdir(exist_ok=True)
    code, out = await run_tool([sys.executable, "-m", "pip", "install", "--no-input", "--target",
                                str(d / ".libs"), *args], d, timeout, _tool_env(d))
    return code == 0, out[-1200:]


async def npm_install(d: Path, args, timeout=300):
    code, out = await run_tool(["npm", "install", "--no-audit", "--no-fund", "--no-progress",
                                "--loglevel=error", *args], d, timeout, _tool_env(d))
    return code == 0, out[-1200:]


PIP_ALIAS = {
    "cv2": "opencv-python-headless", "PIL": "pillow", "bs4": "beautifulsoup4", "telebot": "pyTelegramBotAPI",
    "yaml": "pyyaml", "dotenv": "python-dotenv", "sklearn": "scikit-learn", "Crypto": "pycryptodome",
    "telegram": "python-telegram-bot", "git": "GitPython", "dateutil": "python-dateutil", "jwt": "PyJWT",
    "serial": "pyserial", "magic": "python-magic", "attr": "attrs", "OpenSSL": "pyOpenSSL",
    "socks": "PySocks", "fitz": "PyMuPDF", "docx": "python-docx", "speech_recognition": "SpeechRecognition",
    "tgcrypto": "TgCrypto", "googletrans": "googletrans==4.0.0rc1", "pyrogram": "pyrogram",
}


def last_run_log(path: Path, n=2500):
    txt = tail(path, 20000)
    return txt.split("===== START")[-1].split("\n", 1)[-1][-n:].strip() or "(koi output nahi)"


def missing_dep(rt, log_text, d: Path):
    """Log dekh kar pata lagao kaun sa module/package missing hai. Return (kind, name) ya None."""
    if rt == "python":
        m = re.findall(r"No module named '([\w\.\-]+)'", log_text)
        if m:
            mod = m[-1].split(".")[0]
            if not ((d / f"{mod}.py").exists() or (d / mod).is_dir()):     # local module nahi
                return "pip", mod
        return None
    if rt in ("node", "npm"):
        if "Cannot use import statement outside a module" in log_text and not (d / "package.json").exists():
            return "esm", ""
        m = re.findall(r"Cannot find (?:module|package) '([^']+)'", log_text)
        if m:
            name = m[-1]
            if name.startswith((".", "/", "node:")):
                return None
            parts = name.split("/")
            pkg = "/".join(parts[:2]) if name.startswith("@") else parts[0]
            if NPM_RE.match(pkg) and not (d / "node_modules" / pkg).exists():
                return "npm", pkg
    return None


async def launch(app, bid, manual=False, wait=5):
    """Bot start karo aur kuchh second dekho. Missing module/package ho to khud install karke dobara chalao.
    Return: (ok, message, error_log)"""
    LAUNCHING.add(bid)
    tried = set()
    logt = ""
    try:
        for _ in range(5):
            ok, msg = await start_bot(app, bid, manual=manual)
            if not ok:
                return False, msg, ""
            await asyncio.sleep(wait)
            if is_running(bid):
                return True, "Running", ""
            b = one("SELECT * FROM bots WHERE id=?", bid)
            if not b:
                return False, "Bot delete ho gayi.", ""
            d = bot_dir(b)
            rt = b["runtime"] if b["runtime"] in RUNTIMES else "python"
            logt = last_run_log(d / "bot.log")
            code = EXITS.get(bid)
            dep = missing_dep(rt, logt, d) if get("allow_pip") == "1" else None
            if dep and dep not in tried:
                tried.add(dep)
                kind, name = dep
                if kind == "esm":                       # import syntax -> ES module mode
                    (d / "package.json").write_text('{"type": "module"}\n')
                    continue
                if kind == "pip":
                    ok2, out = await pip_install(d, [PIP_ALIAS.get(name, name)], timeout=240)
                else:
                    ok2, out = await npm_install(d, [name], timeout=240)
                if ok2:
                    continue                            # module aa gaya -> dobara start
                run("UPDATE bots SET want_run=0 WHERE id=?", bid)
                return False, f"Module '{name}' install nahi ho paya.", out[-700:]
            run("UPDATE bots SET want_run=0 WHERE id=?", bid)
            if code == 0:
                return False, "Script poori run hoke exit ho gayi (code 0). Bot ko chalte rehne ke liye polling/loop chahiye.", logt
            return False, f"Script me error aaya (exit code {code}).", logt
        run("UPDATE bots SET want_run=0 WHERE id=?", bid)
        return False, "Bahut saare modules missing hain.", logt
    finally:
        LAUNCHING.discard(bid)


# ═══════════════════════════ FILE HANDLING ═══════════════════════════


def safe_extract(zpath: Path, dest: Path):
    with zipfile.ZipFile(zpath) as z:
        infos = z.infolist()
        if len(infos) > 1000:
            raise ValueError("Zip me 1000 se zyada files hain.")
        if sum(i.file_size for i in infos) > 100 * 1048576:
            raise ValueError("Zip khulne ke baad 100MB se bada hai.")
        root = dest.resolve()
        for i in infos:
            if not (dest / i.filename).resolve().is_relative_to(root):
                raise ValueError("Zip me unsafe path mila.")
        z.extractall(dest)
    items = [p for p in dest.iterdir() if p.name != "__MACOSX" and p != zpath]
    if len(items) == 1 and items[0].is_dir():          # ek hi folder ke andar sab kuchh
        inner = items[0]
        tmp = dest / ("_flat_" + secrets.token_hex(3))
        inner.rename(tmp)
        for c in tmp.iterdir():
            shutil.move(str(c), str(dest / c.name))
        tmp.rmdir()


def syntax_error(path: Path):
    try:
        compile(path.read_text(encoding="utf-8", errors="replace"), str(path), "exec")
    except SyntaxError as e:
        return f"line {e.lineno}: {e.msg}"
    except Exception as e:
        return str(e)
    return None


async def syntax_check(rt, d: Path, entry):
    """Upload ke time hi error pakdo (python/node/php/bash/ruby). None = theek hai."""
    path = d / entry
    if not path.is_file():
        return None
    if rt == "python":
        return await asyncio.to_thread(syntax_error, path)
    cmds = {"node": ["node", "--check", entry], "php": ["php", "-l", entry],
            "bash": ["bash", "-n", entry], "ruby": ["ruby", "-c", entry]}
    if rt not in cmds or not shutil.which(cmds[rt][0]):
        return None
    code, out = await run_tool(cmds[rt], d, 20, _tool_env(d))
    if code in (0, 124, 127):
        return None
    if rt == "node" and re.search(r"import statement outside|Unexpected token 'export'|Cannot use import", out):
        return None                                     # ES-module syntax, ye error nahi hai
    return out.strip()[-300:]


# ═══════════════════════════ USER SCREENS ═══════════════════════════

HELP_TEXT = (
    "🆘 <b>Help</b>\n\n"
    "1️⃣ <b>UPLOAD FILE</b> dabao aur apni file bhejo — {fmt}.\n"
    "   • Zip me <code>main.py / bot.py / index.js / package.json</code> ho to sab khud detect hota hai.\n"
    "   • <code>requirements.txt</code> / <code>package.json</code> ke packages khud install hote hain.\n"
    "2️⃣ Admin approve karte hi bot <b>automatically start</b> ho jayegi.\n"
    "3️⃣ <b>MY SCRIPTS</b>: ▶️ Start / ⏹ Stop / 🔄 Restart / 📜 Logs.\n"
    "4️⃣ <b>INSTALL MODULE</b>: extra package install "
    "(missing module ho to bot khud bhi install kar leti hai).\n"
    "5️⃣ Bot band ho jaye to khud restart hoti rehti hai — kabhi give-up nahi.\n"
    "6️⃣ Menu chhupana ho to message box ke paas <b>⊞ icon</b> dabao. Wapas laane ke liye wahi icon ya /menu.\n\n"
    "💎 Zyada bots chahiye? <b>BUY PREMIUM</b> dekho."
).format(fmt=FORMATS_TEXT)

MENU_SLOTS = ["UPLOAD FILE", "MY SCRIPTS", "INSTALL MODULE", "STATS", "BUY PREMIUM", "REDEEM CODE",
              "BOT SPEED", "HELP", "ADMIN PANEL"]
ADMIN_SLOTS = [("Stats", "a:stats"), ("Users", "a:users:0"), ("Pending", "a:pend:0"), ("All Bots", "a:bots:0"),
               ("Plans", "a:plans"), ("Grant Sub", "a:grant"), ("Gen Codes", "a:codes"), ("Settings", "a:set"),
               ("Broadcast", "a:bc"), ("Backup DB", "a:backup"), ("Stop All", "a:stopall"),
               ("Start All", "a:startall"), ("Monitor", "a:mon"), ("Button Emojis", "a:emo"),
               ("Lock / Unlock", "a:st:locked:h")]
SLOTS = [("m", lbl, lbl) for lbl in MENU_SLOTS] + [("a", n, d) for n, d in ADMIN_SLOTS]


def _kb_btn(label, style=None, plain=False):
    """Reply-keyboard button; style = primary (blue) / success (green) / danger (red) + premium emoji."""
    kw = {}
    if style:
        kw["style"] = style
    eid = None if plain or get("emoji_on") != "1" else EMOJIS.get(label)
    if eid:
        kw["icon_custom_emoji_id"] = eid
    if kw:
        try:
            return KeyboardButton(label, api_kwargs=kw)
        except Exception:
            pass
    return KeyboardButton(label)


def main_kb(uid, plain=False):
    k = lambda t, st: _kb_btn(t, st, plain)
    r = [[k("UPLOAD FILE", "primary"), k("MY SCRIPTS", "primary")],
         [k("INSTALL MODULE", "primary"), k("STATS", "primary")],
         [k("BUY PREMIUM", "success"), k("REDEEM CODE", "success")],
         [k("BOT SPEED", "primary"), k("HELP", "primary")]]
    if is_admin(uid):                       # sirf admin ID ko ye button dikhta hai
        r.append([k("ADMIN PANEL", "danger")])
    # is_persistent=False -> message box ke paas ⊞ icon se menu minimize / wapas khol sakte ho
    return ReplyKeyboardMarkup(r, resize_keyboard=True, is_persistent=False,
                               input_field_placeholder="Neeche se option chuno 👇")


def home_text(uid, note=""):
    mine = rows("SELECT id FROM bots WHERE user_id=?", uid)
    running = sum(1 for b in mine if is_running(b["id"]))
    pending = one("SELECT COUNT(*) c FROM bots WHERE user_id=? AND approved=0", uid)["c"]
    return (f"{note}🤖 <b>Bot Hosting Panel</b>\n\n"
            f"Apni Python bots yahan 24/7 host karo.\n\n"
            f"👤 Plan: {status_text(uid)}\n"
            f"📂 Scripts: {len(mine)} · 🟢 Running: {running}"
            + (f" · ⏳ Pending: {pending}" if pending else ""))


async def home(update, context, note=""):
    uid = update.effective_user.id
    if update.callback_query:               # inline "Back" button -> sirf text update
        await show(update, home_text(uid, note))
        return
    msg = update.effective_message
    try:
        await msg.reply_text(home_text(uid, note), parse_mode=ParseMode.HTML, reply_markup=main_kb(uid))
    except BadRequest as e:
        if not EMOJIS:
            raise
        await msg.reply_text(home_text(uid, note), parse_mode=ParseMode.HTML, reply_markup=main_kb(uid, plain=True))
        spawn(emoji_broken(str(e)))


async def cmd_hide(update, context):
    await update.effective_message.reply_text("🔽 Menu hide ho gaya. Wapas laane ke liye /menu dabao.",
                                              reply_markup=ReplyKeyboardRemove())


# ── reply-keyboard actions ──
async def m_upload(update, context):
    uid = update.effective_user.id
    auto = is_admin(uid) or get("auto_approve") == "1"
    await update.effective_message.reply_text(
        "📤 <b>UPLOAD FILE</b>\n\nApni bot file ab yahan bhej do:\n"
        f"{FORMATS_TEXT}\n"
        f"Max size: {get('max_file_mb')} MB\n\n"
        + ("✅ Upload hote hi bot start ho jayegi." if auto else
           "⏳ Upload ke baad admin approve karega. Approve hote hi bot <b>automatically start</b> ho jayegi."),
        parse_mode=ParseMode.HTML)


async def m_scripts(update, context):
    await my_bots(update, 0)


async def m_install(update, context):
    uid = update.effective_user.id
    msg = update.effective_message
    if get("allow_pip") != "1" and not is_admin(uid):
        await msg.reply_text("📦 Module install abhi admin ne band kiya hai.")
        return
    mine = rows("SELECT * FROM bots WHERE user_id=? AND approved=1 ORDER BY id DESC LIMIT 20", uid)
    if not mine:
        await msg.reply_text("Pehle <b>UPLOAD FILE</b> se script upload karo (aur approve hone do).", parse_mode=ParseMode.HTML)
        return
    if len(mine) == 1:
        context.user_data["await"] = ("pkgs", mine[0]["id"])
        await msg.reply_text(f"📦 <b>{esc(mine[0]['name'])}</b> ke liye module naam bhejo (space se alag):\n"
                             "<code>requests aiohttp pyrogram</code>\n\nYa <code>requirements.txt</code> file bhej do.",
                             parse_mode=ParseMode.HTML)
        return
    await show(update, "📦 Kis script ke liye module install karna hai?",
               [[Btn(f"📦 {b['name'][:30]}", f"b:{b['id']}:pip")] for b in mine])


async def m_stats(update, context):
    if is_admin(update.effective_user.id):
        await admin_stats(update)
    else:
        await me_page(update)


async def m_buy(update, context):
    await sub_page(update)


async def m_redeem(update, context):
    context.user_data["await"] = ("redeem",)
    await update.effective_message.reply_text("🎟 Apna <b>redeem code</b> bhejo:", parse_mode=ParseMode.HTML)


async def m_speed(update, context):
    t0 = time.perf_counter()
    running = running_count()
    proc_ms = (time.perf_counter() - t0) * 1000           # panel ka apna processing time
    t1 = time.perf_counter()
    m = await update.effective_message.reply_text("⚡ Testing...")
    ping = (time.perf_counter() - t1) * 1000               # Telegram round-trip
    verdict = ("✅ Bahut fast" if ping < 100 else "👍 Theek" if ping < 250 else
               "🐢 Slow — server Telegram se door hai (Europe / Singapore VPS lo)")
    text = (f"⚡ <b>BOT SPEED</b>\n\n🧠 Panel processing: <b>{proc_ms:.1f} ms</b>\n"
            f"🏓 Telegram ping: <b>{ping:.0f} ms</b>  {verdict}\n"
            f"🔄 Event-loop lag: {LAG_MS:.1f} ms\n🟢 Running bots: <b>{running}</b>\n")
    if psutil:
        text += f"🖥 CPU: {psutil.cpu_percent(None)}% · 🧠 RAM: {psutil.virtual_memory().percent}%\n"
    text += f"⏱ Uptime: {fmt_dur(time.time() - STARTED_AT)}"
    await m.edit_text(text, parse_mode=ParseMode.HTML)


async def m_help(update, context):
    await update.effective_message.reply_text(HELP_TEXT, parse_mode=ParseMode.HTML)


async def m_admin(update, context):
    if is_admin(update.effective_user.id):
        await admin_home(update)


MENU_ACTIONS = {
    "UPLOAD FILE": m_upload, "MY SCRIPTS": m_scripts, "INSTALL MODULE": m_install, "STATS": m_stats,
    "BUY PREMIUM": m_buy, "REDEEM CODE": m_redeem, "BOT SPEED": m_speed, "HELP": m_help,
    "ADMIN PANEL": m_admin,
}


def bot_icon(b):
    if not b["approved"]:
        return "⏳"
    return "🟢" if is_running(b["id"]) else "🔴"


async def my_bots(update, page):
    uid = update.effective_user.id
    total = one("SELECT COUNT(*) c FROM bots WHERE user_id=?", uid)["c"]
    rs = rows("SELECT * FROM bots WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?", uid, PER_PAGE, page * PER_PAGE)
    lim = slots_of(uid)
    lim_txt = "∞" if lim > 10 ** 5 else str(lim)
    text = f"📂 <b>My Scripts</b> ({total}/{lim_txt})"
    if not total:
        text += "\n\nAbhi koi script nahi hai. <b>UPLOAD FILE</b> dabao aur <code>.py</code> / <code>.zip</code> bhejo."
    kb = [[Btn(f"{bot_icon(b)} {b['name'][:28]}", f"b:{b['id']}")] for b in rs]
    if total > PER_PAGE:
        kb.append(pager(total, page, "b:list"))
    kb.append([Btn("⬅️ Back", "m:home")])
    await show(update, text, kb)


async def bot_page(update, b, viewer, note=""):
    bid = b["id"]
    running = is_running(bid)
    pending = not b["approved"]
    status = "⏳ Admin approval pending" if pending else ("🟢 Running" if running else "🔴 Stopped")
    lines = [f"{note}🤖 <b>{esc(b['name'])}</b>", f"Status: {status}", f"Entry: <code>{esc(b['entry'])}</code>",
             f"Type: {rt_label(b['runtime'])}"]
    if running:
        lines.append(f"Uptime: {fmt_dur(time.time() - b['started'])}")
        m = proc_mem(b["pid"])
        if m is not None:
            lines.append(f"RAM: {m:.0f} MB")
    if b["crashes"]:
        lines.append(f"Auto-restarts (lagatar): {b['crashes']}")
    if is_admin(viewer) and b["user_id"] != viewer:
        o = one("SELECT * FROM users WHERE user_id=?", b["user_id"])
        lines.append(f"Owner: {esc(uname(o)) if o else ''} (<code>{b['user_id']}</code>)")
    back = "b:list:0" if b["user_id"] == viewer else ("a:pend:0" if pending else "a:bots:0")
    if pending:
        kb = []
        if is_admin(viewer):
            kb.append([Btn("✅ Approve & Start", f"b:{bid}:approve"), Btn("❌ Reject", f"b:{bid}:reject")])
        else:
            lines.append("\nAdmin approve karte hi bot khud start ho jayegi.")
        kb.append([Btn("🗑 Delete", f"b:{bid}:del"), Btn("⬅️ Back", back)])
    else:
        kb = [[Btn("⏹ Stop", f"b:{bid}:stop") if running else Btn("▶️ Start", f"b:{bid}:start"),
               Btn("🔄 Restart", f"b:{bid}:re")],
              [Btn("📜 Logs", f"b:{bid}:log"), Btn("📦 Packages", f"b:{bid}:pip")],
              [Btn("🗑 Delete", f"b:{bid}:del"), Btn("⬅️ Back", back)]]
    await show(update, "\n".join(lines), kb)


async def sub_page(update):
    uid = update.effective_user.id
    plans = rows("SELECT * FROM plans ORDER BY days, slots")
    text = f"💎 <b>Subscription</b>\n\nAapka plan: {status_text(uid)}\n\n<b>Plans:</b>\n"
    for p in plans:
        text += f"• <b>{esc(p['name'])}</b> — {p['days']} din · {p['slots']} bots · {esc(p['price'])}\n"
    text += f"\n{esc(get('payment_info'))}"
    kb = [[Btn(f"🛒 {p['name']} ({p['price']})"[:60], f"u:buy:{p['id']}")] for p in plans]
    kb.append([Btn("🎟 Redeem Code", "m:redeem")])
    kb.append([Btn("⬅️ Back", "m:home")])
    await show(update, text, kb)


async def me_page(update):
    u = update.effective_user
    row = one("SELECT * FROM users WHERE user_id=?", u.id)
    mine = rows("SELECT id FROM bots WHERE user_id=?", u.id)
    running = sum(1 for b in mine if is_running(b["id"]))
    lim = slots_of(u.id)
    text = (f"📊 <b>My Status</b>\n\n🆔 ID: <code>{u.id}</code>\n👤 Plan: {status_text(u.id)}\n"
            f"📂 Bots: {len(mine)}/{'∞' if lim > 10 ** 5 else lim}\n🟢 Running: {running}\n"
            f"📅 Joined: {fmt_ts(row['joined'])}")
    await show(update, text, [[Btn("⬅️ Back", "m:home")]])


async def edit_any(update, text, kb=None):
    """Text ya document-caption, jo bhi message ho use edit karo."""
    q = update.callback_query
    markup = Markup(kb) if kb else None
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except BadRequest as e:
        if "not modified" in str(e).lower():
            return
        try:
            await q.edit_message_caption(caption=text[:1000], parse_mode=ParseMode.HTML, reply_markup=markup)
        except BadRequest as e2:
            if "not modified" not in str(e2).lower():
                await q.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def install_requirements(bid):
    """requirements.txt / package.json ke packages (sirf approve ke baad, taaki unapproved code kuchh run na kare)."""
    b = one("SELECT * FROM bots WHERE id=?", bid)
    if not b or get("allow_pip") != "1":
        return ""
    d = bot_dir(b)
    if b["runtime"] == "python" and (d / "requirements.txt").is_file():
        ok, out = await pip_install(d, ["-r", "requirements.txt"])
    elif b["runtime"] in ("node", "npm") and (d / "package.json").is_file():
        ok, out = await npm_install(d, [])
    else:
        return ""
    return "\n📦 Packages: ✅" if ok else f"\n📦 Packages: ❌ fail\n<pre>{esc(out[-500:])}</pre>"


async def approve_bot(app, bid):
    """Admin approve -> bot automatically start. User ko result notify hota hai."""
    b = one("SELECT * FROM bots WHERE id=?", bid)
    if not b:
        return False, "Script nahi mili (delete ho gayi).", ""
    run("UPDATE bots SET approved=1 WHERE id=?", bid)
    allowed, why = can_run(b)
    if allowed:
        await install_requirements(bid)
        ok, msg, logt = await launch(app, bid, manual=True)
    else:
        ok, msg, logt = False, why, ""
    if ok:
        text = f"🎉 <b>{esc(b['name'])}</b> approve ho gayi aur 🟢 <b>start</b> ho chuki hai!"
    else:
        text = (f"✅ <b>{esc(b['name'])}</b> approve ho gayi, lekin start nahi hui:\n{esc(msg)}"
                + (f"\n<pre>{esc(logt[-700:])}</pre>" if logt else "")
                + "\nScript theek karke dobara upload karo.")
    await notify(app, b["user_id"], text, [[Btn("🤖 Script page", f"b:{bid}")]])
    return ok, msg, logt


async def reject_bot(app, bid, reason="Admin ne reject kar di."):
    b = one("SELECT * FROM bots WHERE id=?", bid)
    if not b:
        return False
    await stop_bot(bid)
    await asyncio.to_thread(shutil.rmtree, bot_dir(b), True)
    run("DELETE FROM bots WHERE id=?", bid)
    await notify(app, b["user_id"], f"❌ <b>{esc(b['name'])}</b> reject ho gayi. {esc(reason)}")
    return True


async def notify_admins_upload(app, user, bid, name, entry, file_id, size):
    cap = (f"📥 <b>New script upload</b>\n👤 {esc(user.full_name)} (@{esc(user.username or '-')}) · <code>{user.id}</code>\n"
           f"📄 <b>{esc(name)}</b> ({rt_label(one('SELECT runtime FROM bots WHERE id=?', bid)['runtime'])}) · entry <code>{esc(entry)}</code> · {size / 1024:.0f} KB\n\n"
           f"Approve karte hi bot automatically start ho jayegi.")
    kb = Markup([[Btn("✅ Approve & Start", f"a:ap:{bid}"), Btn("❌ Reject", f"a:rj:{bid}")],
                 [Btn("🤖 Script page", f"b:{bid}")]])
    for aid in ADMIN_IDS:
        try:
            await app.bot.send_document(aid, file_id, caption=cap, parse_mode=ParseMode.HTML, reply_markup=kb)
        except TelegramError as e:
            log.warning("admin %s ko upload notice nahi gaya (/start dabaya?): %s", aid, e)
            await notify(app, aid, cap, [[Btn("✅ Approve & Start", f"a:ap:{bid}"), Btn("❌ Reject", f"a:rj:{bid}")]])


async def pending_page(update, page):
    total = one("SELECT COUNT(*) c FROM bots WHERE approved=0")["c"]
    rs = rows("SELECT * FROM bots WHERE approved=0 ORDER BY id LIMIT ? OFFSET ?", PER_PAGE, page * PER_PAGE)
    kb = []
    for b in rs:
        o = one("SELECT * FROM users WHERE user_id=?", b["user_id"])
        kb.append([Btn(f"⏳ {b['name'][:18]} · {uname(o) if o else b['user_id']}"[:60], f"b:{b['id']}")])
    kb.append(pager(total, page, "a:pend"))
    kb.append([Btn("⬅️ Back", "a:home")])
    await show(update, f"⏳ <b>Pending approvals</b> ({total})", kb)


# ═══════════════════════════ ADMIN SCREENS ═══════════════════════════


async def admin_home(update):
    locked = get("locked") == "1"
    text = ("👑 <b>Admin Panel</b>\n\nYahan se poora system control karo."
            + ("\n\n🔒 <b>Bot LOCKED hai</b> (sirf admin use kar sakte hain)" if locked else ""))
    pend = one("SELECT COUNT(*) c FROM bots WHERE approved=0")["c"]
    kb = [[SB("📊 Stats", "a:stats"), SB("👥 Users", "a:users:0")],
          [SB(f"⏳ Pending ({pend})", "a:pend:0"), SB("🤖 All Bots", "a:bots:0")],
          [SB("💎 Plans", "a:plans"), SB("🎁 Grant Sub", "a:grant")],
          [SB("🎟 Gen Codes", "a:codes"), SB("⚙️ Settings", "a:set")],
          [SB("📢 Broadcast", "a:bc"), SB("💾 Backup DB", "a:backup")],
          [SB("🛑 Stop All", "a:stopall"), SB("▶️ Start All", "a:startall")],
          [SB("📈 Monitor", "a:mon"), SB("✨ Button Emojis", "a:emo")],
          [SB("🔓 Unlock" if locked else "🔒 Lock", "a:st:locked:h")],
          [Btn("⬅️ Back", "m:home")]]
    await show(update, text, kb)


async def admin_stats(update):
    users = one("SELECT COUNT(*) c FROM users")["c"]
    prem = one("SELECT COUNT(*) c FROM users WHERE sub_until>?", int(time.time()))["c"]
    banned = one("SELECT COUNT(*) c FROM users WHERE banned=1")["c"]
    bots = one("SELECT COUNT(*) c FROM bots")["c"]
    du = shutil.disk_usage(DATA)
    text = (f"📊 <b>Stats</b>\n\n👥 Users: {users} (💎 {prem} · 🚫 {banned})\n"
            f"🤖 Bots: {bots} (🟢 {running_count()} running)\n"
            f"💾 Disk free: {du.free / 1e9:.1f} GB / {du.total / 1e9:.1f} GB\n")
    if psutil:
        text += f"🖥 CPU: {psutil.cpu_percent(None)}% · RAM: {psutil.virtual_memory().percent}%\n"
    text += f"⏱ Panel uptime: {fmt_dur(time.time() - STARTED_AT)}"
    await show(update, text, [[Btn("🔄 Refresh", "a:stats"), Btn("⬅️ Back", "a:home")]])


async def admin_monitor(update):
    snap = [(bid, p.pid) for bid, p in PROCS.items() if p.returncode is None]
    usage = await asyncio.to_thread(lambda: [(bid, proc_mem(pid)) for bid, pid in snap])
    usage = sorted([(bid, m) for bid, m in usage if m is not None], key=lambda x: -x[1])
    total_mb = sum(m for _, m in usage)
    text = f"📈 <b>Server Monitor</b>\n\n🟢 Running: <b>{len(snap)}</b> · bots RAM: <b>{total_mb:.0f} MB</b>\n"
    if psutil:
        vm = psutil.virtual_memory()
        text += (f"🖥 CPU {psutil.cpu_percent(None)}% · RAM {vm.percent}% "
                 f"({vm.used / 1e9:.1f}/{vm.total / 1e9:.1f} GB)\n")
    text += f"🔄 Loop lag {LAG_MS:.1f} ms · cap: {get('max_running') or '0'} (0 = unlimited)\n\n<b>Top RAM bots:</b>\n"
    for bid, m in usage[:12]:
        b = one("SELECT * FROM bots WHERE id=?", bid)
        if b:
            o = one("SELECT * FROM users WHERE user_id=?", b["user_id"])
            text += f"• {esc(b['name'][:18])} ({esc(uname(o)) if o else b['user_id']}) — {m:.0f} MB\n"
    await show(update, text, [[Btn("🔄 Refresh", "a:mon"), Btn("⬅️ Back", "a:home")]])


# ── Premium emoji editor ──
def extract_emoji_id(msg):
    for e in (getattr(msg, "entities", None) or ()):
        if e.type == "custom_emoji" and getattr(e, "custom_emoji_id", None):
            return e.custom_emoji_id
    stk = getattr(msg, "sticker", None)
    cid = getattr(stk, "custom_emoji_id", None) if stk else None
    if cid:
        return cid
    t = (getattr(msg, "text", None) or "").strip()
    if t.lower() in ("0", "remove", "hatao", "clear"):
        return "0"
    if t.isdigit() and len(t) >= 10:
        return t
    return None


async def emoji_valid(msg, eid):
    """Test-button bhej ke dekho Telegram is emoji ko accept karta hai ya nahi."""
    try:
        m = await msg.reply_text("✨ test", reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("Test", callback_data="noop", api_kwargs={"icon_custom_emoji_id": eid})]]))
    except BadRequest as e:
        return False, str(e)
    try:
        await m.delete()
    except TelegramError:
        pass
    return True, ""


async def emoji_page(update, note=""):
    on = get("emoji_on") == "1"
    text = (f"{note}✨ <b>Button Emojis</b>\n\nButtons par premium (custom) emoji lagao.\n\n"
            f"Status: {'🟢 ON' if on else '🔴 OFF'} · Set: <b>{len(EMOJIS)}</b>\n\n"
            "⚠️ Premium emoji tabhi dikhte hain jab <b>bot owner ke account par Telegram Premium</b> ho.")
    kb = [[Btn("📱 Menu buttons", "a:emo:g:m"), Btn("🛠 Admin buttons", "a:emo:g:a")],
          [Btn("🔴 OFF karo" if on else "🟢 ON karo", "a:st:emoji_on:e")],
          [Btn("🔄 Sabke menu refresh", "a:emo:push"), Btn("🗑 Sab hatao", "a:emo:clr")],
          [Btn("⬅️ Back", "a:home")]]
    await show(update, text, kb)


async def emoji_group(update, grp, note=""):
    kb = [[Btn(f"{'✅' if s[2] in EMOJIS else '➕'} {s[1]}", f"a:emo:s:{i}")] for i, s in enumerate(SLOTS) if s[0] == grp]
    kb.append([Btn("⬅️ Back", "a:emo")])
    await show(update, f"{note}Kis button par emoji lagana hai?\n✅ = emoji set hai", kb)


async def emoji_input(update, context, st):
    msg = update.effective_message
    idx = st[1]
    grp, label, key = SLOTS[idx]
    eid = extract_emoji_id(msg)
    if eid is None:
        context.user_data["await"] = st
        await msg.reply_text("❌ Premium emoji nahi mila. Koi <b>premium (custom) emoji</b> bhejo ya uska numeric ID. "
                             "Hatane ke liye <code>0</code> bhejo.", parse_mode=ParseMode.HTML)
        return
    if eid == "0":
        run("DELETE FROM settings WHERE key=?", f"emo:{key}")
        EMOJIS.pop(key, None)
        note = f"🗑 <b>{esc(label)}</b> se emoji hata diya.\n\n"
    else:
        ok, err = await emoji_valid(msg, eid)
        if not ok:
            await msg.reply_text(f"❌ Telegram ne ye emoji accept nahi kiya:\n<i>{esc(err)[:200]}</i>\n\n"
                                 "Check karo: bot owner ke account par Telegram Premium hai aur emoji sahi hai.",
                                 parse_mode=ParseMode.HTML)
            return
        put(f"emo:{key}", eid)
        EMOJIS[key] = eid
        note = f"✅ <b>{esc(label)}</b> par emoji lag gaya.\n\n"
    if grp == "m":
        try:
            await msg.reply_text("🔄 Neeche naya menu dekho 👇", reply_markup=main_kb(update.effective_user.id))
        except BadRequest as e:
            run("DELETE FROM settings WHERE key=?", f"emo:{key}")
            EMOJIS.pop(key, None)
            await msg.reply_text(f"❌ Menu me ye emoji reject hua: {esc(str(e))[:150]}. Hata diya.",
                                 parse_mode=ParseMode.HTML)
            return
    await emoji_group(update, grp, note)


async def push_menu(app, admin_id):
    users = rows("SELECT user_id FROM users WHERE banned=0")
    ok = fail = 0
    for r in users:
        try:
            await app.bot.send_message(r["user_id"], "🔄 Menu update ho gaya.", reply_markup=main_kb(r["user_id"]),
                                       disable_notification=True)
            ok += 1
        except TelegramError:
            fail += 1
        await asyncio.sleep(0.05)
    await notify(app, admin_id, f"🔄 Menu refresh complete: ✅ {ok} · ❌ {fail}")


async def users_page(update, page):
    total = one("SELECT COUNT(*) c FROM users")["c"]
    rs = rows("SELECT * FROM users ORDER BY joined DESC LIMIT ? OFFSET ?", PER_PAGE, page * PER_PAGE)
    kb = []
    for r in rs:
        icon = "🚫" if r["banned"] else ("💎" if sub_active(r) else "👤")
        kb.append([Btn(f"{icon} {uname(r)} · {r['user_id']}"[:60], f"a:uv:{r['user_id']}")])
    kb.append(pager(total, page, "a:users"))
    kb.append([Btn("🔍 Find User", "a:find"), Btn("⬅️ Back", "a:home")])
    await show(update, f"👥 <b>Users</b> ({total})", kb)


async def user_view(update, uid, note=""):
    u = one("SELECT * FROM users WHERE user_id=?", uid)
    if not u:
        await show(update, "❌ User nahi mila.", [[Btn("⬅️ Back", "a:users:0")]])
        return
    bots = rows("SELECT id FROM bots WHERE user_id=?", uid)
    running = sum(1 for b in bots if is_running(b["id"]))
    if sub_active(u):
        sub = f"💎 {esc(u['sub_plan'])} · {u['sub_slots']} bots · till {fmt_ts(u['sub_until'])}"
    else:
        sub = "🆓 Free"
    text = (f"{note}👤 <b>{esc(uname(u))}</b>\n🆔 <code>{uid}</code>\n"
            f"📛 {esc(u['name'])}\n📅 Joined: {fmt_ts(u['joined'])}\n"
            f"Plan: {sub}\n🤖 Bots: {len(bots)} (🟢 {running})\n"
            f"Status: {'🚫 BANNED' if u['banned'] else '✅ Active'}")
    kb = [[Btn("🎁 Grant Sub", f"a:gu:{uid}"), Btn("❌ Revoke Sub", f"a:revoke:{uid}")],
          [Btn("✅ Unban" if u["banned"] else "🚫 Ban", f"a:{'unban' if u['banned'] else 'ban'}:{uid}"),
           Btn("🤖 Bots", f"a:ub:{uid}:0")],
          [Btn("💬 Message", f"a:msg:{uid}")],
          [Btn("⬅️ Back", "a:users:0")]]
    await show(update, text, kb)


async def bots_list(update, page, uid=None):
    if uid is None:
        total = one("SELECT COUNT(*) c FROM bots")["c"]
        rs = rows("SELECT * FROM bots ORDER BY id DESC LIMIT ? OFFSET ?", PER_PAGE, page * PER_PAGE)
        prefix, title, back = "a:bots", "🤖 <b>All Bots</b>", "a:home"
    else:
        total = one("SELECT COUNT(*) c FROM bots WHERE user_id=?", uid)["c"]
        rs = rows("SELECT * FROM bots WHERE user_id=? ORDER BY id DESC LIMIT ? OFFSET ?", uid, PER_PAGE, page * PER_PAGE)
        prefix, title, back = f"a:ub:{uid}", f"🤖 <b>Bots of {uid}</b>", f"a:uv:{uid}"
    kb = []
    for b in rs:
        o = one("SELECT * FROM users WHERE user_id=?", b["user_id"])
        kb.append([Btn(f"{'🟢' if is_running(b['id']) else '🔴'} {b['name'][:18]} · {uname(o) if o else b['user_id']}"[:60],
                       f"b:{b['id']}")])
    kb.append(pager(total, page, prefix))
    kb.append([Btn("⬅️ Back", back)])
    await show(update, f"{title} ({total})", kb)


async def grant_choose(update, uid):
    plans = rows("SELECT * FROM plans ORDER BY days, slots")
    kb = [[Btn(f"{p['name']} · {p['days']}d · {p['slots']} bots", f"a:gp:{uid}:{p['id']}")] for p in plans]
    kb.append([Btn("⬅️ Back", f"a:uv:{uid}")])
    await show(update, f"🎁 <b>Grant subscription</b> → <code>{uid}</code>\n\nPlan chuno:\n"
                       f"<i>Custom ke liye: /grant {uid} DAYS SLOTS</i>", kb)


async def plans_page(update):
    plans = rows("SELECT * FROM plans ORDER BY days, slots")
    text = "💎 <b>Plans</b>\n\n" + ("\n".join(
        f"• <b>{esc(p['name'])}</b> — {p['days']}d · {p['slots']} bots · {esc(p['price'])}" for p in plans) or "Koi plan nahi.")
    kb = [[Btn(f"🗑 {p['name']}", f"a:pdel:{p['id']}")] for p in plans]
    kb.append([Btn("➕ Add Plan", "a:padd")])
    kb.append([Btn("⬅️ Back", "a:home")])
    await show(update, text, kb)


async def settings_page(update, note=""):
    cap = get("max_running")
    text = (f"{note}⚙️ <b>Settings</b>\n\n"
            f"🆓 Free bots/user: <b>{get('free_slots')}</b>\n"
            f"📁 Max upload: <b>{get('max_file_mb')} MB</b> (Telegram limit 20)\n"
            f"🧠 RAM limit/bot: <b>{get('mem_mb')} MB</b> (0 = unlimited)\n"
            f"🚦 Max running bots (server): <b>{cap if cap != '0' else 'unlimited'}</b>\n"
            f"📦 Pip/npm install: <b>{'ON' if get('allow_pip') == '1' else 'OFF'}</b>\n"
            f"✅ Auto-approve uploads: <b>{'ON' if get('auto_approve') == '1' else 'OFF'}</b>\n"
            f"🔒 Locked: <b>{'YES' if get('locked') == '1' else 'NO'}</b>\n\n"
            f"💳 Payment info:\n<i>{esc(get('payment_info'))}</i>")
    kb = [[Btn("✏️ Free bots", "a:se:free_slots"), Btn("✏️ Max MB", "a:se:max_file_mb")],
          [Btn("✏️ RAM MB", "a:se:mem_mb"), Btn("✏️ Max running", "a:se:max_running")],
          [Btn("✏️ Payment info", "a:se:payment_info")],
          [Btn(f"📦 Pip: {'ON' if get('allow_pip') == '1' else 'OFF'}", "a:st:allow_pip"),
           Btn(f"🔒 Lock: {'ON' if get('locked') == '1' else 'OFF'}", "a:st:locked")],
          [Btn(f"✅ Auto-approve: {'ON' if get('auto_approve') == '1' else 'OFF'}", "a:st:auto_approve")],
          [Btn("⬅️ Back", "a:home")]]
    await show(update, text, kb)


# ═══════════════════════════ CALLBACK ROUTERS ═══════════════════════════


async def menu_cb(update, context, parts):
    a = parts[1]
    if a == "home":
        await home(update, context)
    elif a == "up":
        await show(update, "📤 <b>Upload Bot</b>\n\nAb seedha apni <code>.py</code> ya <code>.zip</code> file is chat me bhejo.\n\n"
                           f"Max size: {get('max_file_mb')} MB", [[Btn("⬅️ Back", "m:home")]])
    elif a == "sub":
        await sub_page(update)
    elif a == "me":
        await me_page(update)
    elif a == "help":
        await show(update, HELP_TEXT, [[Btn("⬅️ Back", "m:home")]])
    elif a == "redeem":
        context.user_data["await"] = ("redeem",)
        await show(update, "🎟 Apna <b>redeem code</b> bhejo:", [[Btn("❌ Cancel", "m:home")]])


async def user_cb(update, context, parts):
    """u:buy:<plan_id> — user plan request"""
    if parts[1] != "buy":
        return
    u = update.effective_user
    p = one("SELECT * FROM plans WHERE id=?", int(parts[2]))
    if not p:
        await show(update, "❌ Plan nahi mila.", [[Btn("⬅️ Back", "m:sub")]])
        return
    last = context.user_data.get("last_req", 0)
    if time.time() - last < 300:
        await show(update, "⏳ Request pehle hi bhej chuke ho. Thoda wait karo.", [[Btn("⬅️ Back", "m:sub")]])
        return
    context.user_data["last_req"] = time.time()
    for aid in ADMIN_IDS:
        await notify(context.application, aid,
                     f"🛒 <b>Plan request</b>\n👤 {esc(u.full_name)} (@{esc(u.username or '-')}) · <code>{u.id}</code>\n"
                     f"💎 {esc(p['name'])} · {p['days']}d · {p['slots']} bots · {esc(p['price'])}",
                     [[Btn("✅ Approve", f"a:rq:ok:{u.id}:{p['id']}"), Btn("❌ Reject", f"a:rq:no:{u.id}:{p['id']}")]])
    await show(update, f"✅ <b>{esc(p['name'])}</b> ki request admin ko bhej di.\n\n"
                       f"{esc(get('payment_info'))}\n\nPayment confirm hote hi plan activate ho jayega.",
               [[Btn("⬅️ Back", "m:home")]])


async def bot_cb(update, context, parts):
    uid = update.effective_user.id
    app = context.application
    if parts[1] == "list":
        await my_bots(update, int(parts[2]))
        return
    bid = int(parts[1])
    act = parts[2] if len(parts) > 2 else "view"
    b = one("SELECT * FROM bots WHERE id=?", bid)
    if not b or (b["user_id"] != uid and not is_admin(uid)):
        await show(update, "❌ Bot nahi mila.", [[Btn("⬅️ Back", "b:list:0")]])
        return

    if act == "view":
        await bot_page(update, b, uid)
    elif act in ("start", "re"):
        if not b["approved"]:
            await bot_page(update, b, uid, note="⏳ Pehle admin approval chahiye.\n\n")
            return
        if act == "re":
            await stop_bot(bid)
        ok, msg, logt = (True, "", "")
        if not is_admin(uid):
            ok, msg = can_run(b)
        if ok:
            await show(update, "⏳ Start ho rahi hai... (5-30 sec)")
            ok, msg, logt = await launch(app, bid, manual=True)
        note = ("✅ Bot chal rahi hai.\n\n" if ok else
                f"❌ {esc(msg)}\n" + (f"<pre>{esc(logt[-800:])}</pre>\n" if logt else "\n"))
        await bot_page(update, one("SELECT * FROM bots WHERE id=?", bid), uid, note=note)
    elif act == "stop":
        await stop_bot(bid)
        await bot_page(update, one("SELECT * FROM bots WHERE id=?", bid), uid, note="⏹ Stopped.\n\n")
    elif act == "approve" and is_admin(uid):
        if b["approved"]:
            await bot_page(update, b, uid, note="ℹ️ Pehle hi approved hai.\n\n")
            return
        await show(update, "⏳ Approve karke start kar raha hoon...")
        ok, msg, logt = await approve_bot(app, bid)
        await bot_page(update, one("SELECT * FROM bots WHERE id=?", bid), uid,
                       note=("✅ Approved & started.\n\n" if ok else f"⚠️ Approved, start fail: {esc(msg)}\n\n"))
    elif act == "reject" and is_admin(uid):
        await reject_bot(app, bid)
        await show(update, "❌ Reject ho gayi aur delete kar di.", [[Btn("⏳ Pending", "a:pend:0")]])
    elif act == "log":
        text = tail(bot_dir(b) / "bot.log", 3000)
        text = text[-3200:]
        await show(update, f"📜 <b>Logs — {esc(b['name'])}</b>\n<pre>{esc(text)}</pre>",
                   [[Btn("🔄 Refresh", f"b:{bid}:log"), Btn("📥 Full log", f"b:{bid}:dl")],
                    [Btn("⬅️ Back", f"b:{bid}")]])
    elif act == "dl":
        p = bot_dir(b) / "bot.log"
        if p.exists() and p.stat().st_size:
            with open(p, "rb") as f:
                await update.effective_message.reply_document(f, filename=f"{b['name']}_log.txt")
        else:
            await update.effective_message.reply_text("Log khaali hai.")
    elif act == "pip":
        if not b["approved"]:
            await bot_page(update, b, uid, note="⏳ Pehle admin approval chahiye.\n\n")
            return
        if get("allow_pip") != "1" and not is_admin(uid):
            await show(update, "📦 Package install admin ne band kiya hai.", [[Btn("⬅️ Back", f"b:{bid}")]])
            return
        if b["runtime"] not in ("python", "node", "npm"):
            await show(update, "📦 Is type ki bot ke liye module install supported nahi hai.", [[Btn("⬅️ Back", f"b:{bid}")]])
            return
        context.user_data["await"] = ("pkgs", bid)
        if b["runtime"] == "python":
            prompt = ("📦 <b>Install packages</b>\n\nPackage naam bhejo (space se alag), jaise:\n"
                      "<code>requests aiohttp pyrogram==2.0.106</code>\n\nYa <code>requirements.txt</code> file bhej do.")
        else:
            prompt = ("📦 <b>npm packages</b>\n\nPackage naam bhejo (space se alag), jaise:\n"
                      "<code>telegraf axios dotenv</code>")
        await show(update, prompt, [[Btn("❌ Cancel", f"b:{bid}")]])
    elif act == "del":
        await show(update, f"🗑 <b>{esc(b['name'])}</b> delete kare? Files aur logs hamesha ke liye hat jayenge.",
                   [[Btn("✅ Haan, delete", f"b:{bid}:delok"), Btn("❌ Nahi", f"b:{bid}")]])
    elif act == "delok":
        await stop_bot(bid)
        await asyncio.to_thread(shutil.rmtree, bot_dir(b), True)
        run("DELETE FROM bots WHERE id=?", bid)
        await show(update, "🗑 Bot delete ho gaya.", [[Btn("📂 My Bots", "b:list:0")]])


async def admin_cb(update, context, parts):
    a = parts[1]
    app = context.application
    ud = context.user_data
    if a == "home":
        await admin_home(update)
    elif a == "stats":
        await admin_stats(update)
    elif a == "users":
        await users_page(update, int(parts[2]) if len(parts) > 2 else 0)
    elif a == "uv":
        await user_view(update, int(parts[2]))
    elif a == "find":
        ud["await"] = ("find",)
        await show(update, "🔍 User <b>ID</b> ya <b>@username / naam</b> bhejo:", [[Btn("❌ Cancel", "a:users:0")]])
    elif a == "bots":
        await bots_list(update, int(parts[2]) if len(parts) > 2 else 0)
    elif a == "ub":
        await bots_list(update, int(parts[3]), uid=int(parts[2]))
    elif a == "grant":
        ud["await"] = ("grant_uid",)
        await show(update, "🎁 Jis user ko subscription dena hai uski <b>User ID</b> bhejo:", [[Btn("❌ Cancel", "a:home")]])
    elif a == "gu":
        await grant_choose(update, int(parts[2]))
    elif a == "gp":
        uid, pid = int(parts[2]), int(parts[3])
        p = one("SELECT * FROM plans WHERE id=?", pid)
        if not p:
            await show(update, "❌ Plan nahi mila.", [[Btn("⬅️ Back", "a:home")]])
            return
        until = grant(uid, p["name"], p["days"], p["slots"])
        await notify(app, uid, f"🎉 Aapko <b>{esc(p['name'])}</b> plan mil gaya!\n{p['slots']} bots · {fmt_ts(until)} tak.")
        await user_view(update, uid, note=f"✅ {esc(p['name'])} grant ho gaya.\n\n")
    elif a == "revoke":
        uid = int(parts[2])
        run("UPDATE users SET sub_plan='', sub_until=0, sub_slots=0 WHERE user_id=?", uid)
        await notify(app, uid, "ℹ️ Aapka subscription admin ne hata diya hai.")
        await user_view(update, uid, note="✅ Subscription revoke ho gaya.\n\n")
    elif a in ("ban", "unban"):
        uid = int(parts[2])
        if is_admin(uid):
            await user_view(update, uid, note="⚠️ Admin ko ban nahi kar sakte.\n\n")
            return
        run("UPDATE users SET banned=? WHERE user_id=?", 1 if a == "ban" else 0, uid)
        if a == "ban":
            for b in rows("SELECT id FROM bots WHERE user_id=?", uid):
                await stop_bot(b["id"])
            await notify(app, uid, "🚫 Aapko is service se ban kar diya gaya hai.")
        else:
            await notify(app, uid, "✅ Aapka ban hata diya gaya hai.")
        await user_view(update, uid, note=f"✅ {'Banned' if a == 'ban' else 'Unbanned'}.\n\n")
    elif a == "msg":
        ud["await"] = ("msg", int(parts[2]))
        await show(update, f"💬 <code>{parts[2]}</code> ko bhejne wala message likho:", [[Btn("❌ Cancel", f"a:uv:{parts[2]}")]])
    elif a == "plans":
        await plans_page(update)
    elif a == "padd":
        ud["await"] = ("padd",)
        await show(update, "➕ Format bhejo:\n<code>NAME DAYS SLOTS PRICE</code>\n\nExample:\n<code>Gold 30 15 ₹299</code>",
                   [[Btn("❌ Cancel", "a:plans")]])
    elif a == "pdel":
        run("DELETE FROM plans WHERE id=?", int(parts[2]))
        await plans_page(update)
    elif a == "codes":
        plans = rows("SELECT * FROM plans ORDER BY days, slots")
        kb = [[Btn(f"{p['name']} · {p['days']}d · {p['slots']} bots", f"a:gc:{p['id']}")] for p in plans]
        kb.append([Btn("📋 Unused codes", "a:cl"), Btn("⬅️ Back", "a:home")])
        await show(update, "🎟 <b>Redeem codes</b>\n\nKis plan ka code banana hai?", kb)
    elif a == "gc":
        pid = parts[2]
        await show(update, "Kitne codes banane hain?",
                   [[Btn(str(n), f"a:gn:{pid}:{n}") for n in (1, 5, 10, 20)], [Btn("⬅️ Back", "a:codes")]])
    elif a == "gn":
        p = one("SELECT * FROM plans WHERE id=?", int(parts[2]))
        if not p:
            await show(update, "❌ Plan nahi mila.", [[Btn("⬅️ Back", "a:codes")]])
            return
        out = []
        for _ in range(int(parts[3])):
            raw = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(10))
            code = f"{raw[:5]}-{raw[5:]}"
            run("INSERT INTO codes(code,plan,days,slots,created) VALUES(?,?,?,?,?)",
                code, p["name"], p["days"], p["slots"], int(time.time()))
            out.append(f"<code>{code}</code>")
        await show(update, f"🎟 <b>{esc(p['name'])}</b> ({p['days']}d · {p['slots']} bots)\n\n" + "\n".join(out),
                   [[Btn("⬅️ Back", "a:codes")]])
    elif a == "cl":
        cs = rows("SELECT * FROM codes WHERE used_by=0 ORDER BY created DESC LIMIT 30")
        text = "📋 <b>Unused codes</b>\n\n" + ("\n".join(
            f"<code>{c['code']}</code> · {esc(c['plan'])} {c['days']}d" for c in cs) or "Koi nahi.")
        await show(update, text, [[Btn("⬅️ Back", "a:codes")]])
    elif a == "bc":
        ud["await"] = ("bc",)
        await show(update, "📢 Broadcast message likho (HTML allowed). Sab users ko jayega:", [[Btn("❌ Cancel", "a:home")]])
    elif a == "set":
        await settings_page(update)
    elif a == "se":
        key = parts[2]
        ud["await"] = ("set", key)
        await show(update, f"✏️ <b>{key}</b> ki nayi value bhejo:\nAbhi: <code>{esc(get(key))}</code>",
                   [[Btn("❌ Cancel", "a:set")]])
    elif a == "st":
        key = parts[2]
        if key in ("allow_pip", "locked", "auto_approve", "emoji_on"):
            put(key, "0" if get(key) == "1" else "1")
        back = parts[3] if len(parts) > 3 else ""
        await (admin_home(update) if back == "h" else emoji_page(update) if back == "e" else settings_page(update))
    elif a == "mon":
        await admin_monitor(update)
    elif a == "emo":
        sub = parts[2] if len(parts) > 2 else ""
        if sub == "":
            await emoji_page(update)
        elif sub == "g":
            await emoji_group(update, parts[3])
        elif sub == "s":
            idx = int(parts[3])
            ud["await"] = ("emo", idx)
            await show(update, f"✨ <b>{esc(SLOTS[idx][1])}</b> ke liye premium emoji bhejo.\n\n"
                               "• Koi bhi <b>premium (custom) emoji</b> ek message me bhejo\n"
                               "• Ya custom emoji ka numeric ID\n• Hatane ke liye <code>0</code> bhejo",
                       [[Btn("❌ Cancel", f"a:emo:g:{SLOTS[idx][0]}")]])
        elif sub == "clr":
            run("DELETE FROM settings WHERE key LIKE 'emo:%'")
            EMOJIS.clear()
            await emoji_page(update, note="🗑 Saare emoji hata diye.\n\n")
        elif sub == "push":
            spawn(push_menu(app, update.effective_user.id))
            await emoji_page(update, note="🔄 Sabko naya menu bheja ja raha hai...\n\n")
    elif a == "pend":
        await pending_page(update, int(parts[2]) if len(parts) > 2 else 0)
    elif a in ("ap", "rj"):
        bid = int(parts[2])
        b = one("SELECT * FROM bots WHERE id=?", bid)
        if not b:
            await edit_any(update, "ℹ️ Ye script pehle hi handle ho chuki hai (delete/reject).")
            return
        if a == "ap":
            if b["approved"]:
                await edit_any(update, f"ℹ️ <b>{esc(b['name'])}</b> pehle hi approved hai.", [[Btn("🤖 Script", f"b:{bid}")]])
                return
            await edit_any(update, f"⏳ <b>{esc(b['name'])}</b> approve karke start kar raha hoon...")
            ok, msg, logt = await approve_bot(app, bid)
            await edit_any(update, (f"✅ <b>{esc(b['name'])}</b> approved & 🟢 started." if ok else
                                    f"✅ <b>{esc(b['name'])}</b> approved, par start fail: {esc(msg)}"),
                           [[Btn("🤖 Script", f"b:{bid}")]])
        else:
            await reject_bot(app, bid)
            await edit_any(update, f"❌ <b>{esc(b['name'])}</b> reject ho gayi.")
    elif a == "stopall":
        n = 0
        for b in rows("SELECT id FROM bots"):
            if is_running(b["id"]) or one("SELECT want_run FROM bots WHERE id=?", b["id"])["want_run"]:
                await stop_bot(b["id"])
                n += 1
        await show(update, f"🛑 {n} bots stop ho gayi.", [[Btn("⬅️ Back", "a:home")]])
    elif a == "startall":
        n = bad = 0
        for b in rows("SELECT * FROM bots"):
            if is_running(b["id"]):
                continue
            ok, _ = can_run(b)
            if ok:
                ok, _ = await start_bot(app, b["id"], manual=True)
            n += ok
            bad += (not ok)
            await asyncio.sleep(0.2)
        await show(update, f"▶️ {n} bots start hui · {bad} skip/fail.", [[Btn("⬅️ Back", "a:home")]])
    elif a == "backup":
        tmp = DATA / "backup.db"
        dst = sqlite3.connect(tmp)
        db.backup(dst)
        dst.close()
        with open(tmp, "rb") as f:
            await update.effective_message.reply_document(f, filename=f"host_backup_{int(time.time())}.db")
        tmp.unlink(missing_ok=True)
    elif a == "rq":                                     # plan request approve / reject
        action, uid, pid = parts[2], int(parts[3]), int(parts[4])
        p = one("SELECT * FROM plans WHERE id=?", pid)
        if action == "ok" and p:
            until = grant(uid, p["name"], p["days"], p["slots"])
            await notify(app, uid, f"🎉 <b>{esc(p['name'])}</b> plan activate ho gaya!\n{p['slots']} bots · {fmt_ts(until)} tak.")
            await show(update, f"✅ Approved: {uid} → {esc(p['name'])}")
        else:
            await notify(app, uid, "❌ Aapki plan request reject hui. Admin se baat karo.")
            await show(update, f"❌ Rejected: {uid}")


async def on_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    u = q.from_user
    await q.answer()
    if q.data == "noop":
        return
    row = touch_user(u)
    context.user_data.pop("await", None)
    if not is_admin(u.id):
        if row["banned"]:
            await q.message.reply_text("🚫 Aap banned hain.")
            return
        if get("locked") == "1":
            await q.message.reply_text("🔧 Bot maintenance me hai. Thodi der baad try karo.")
            return
    parts = q.data.split(":")
    try:
        if parts[0] == "m":
            await menu_cb(update, context, parts)
        elif parts[0] == "b":
            await bot_cb(update, context, parts)
        elif parts[0] == "u":
            await user_cb(update, context, parts)
        elif parts[0] == "a":
            if not is_admin(u.id):
                await q.message.reply_text("⛔ Sirf admin ke liye.")
                return
            await admin_cb(update, context, parts)
    except Exception as e:
        log.exception("callback error: %s", q.data)
        await report_error(context.application, f"callback {q.data}", e)
        await q.message.reply_text("⚠️ Kuchh gadbad hui, dobara try karo. /start")


# ═══════════════════════════ MESSAGE HANDLERS ═══════════════════════════


async def guard(update, row):
    uid = update.effective_user.id
    if is_admin(uid):
        return True
    if row["banned"]:
        await update.effective_message.reply_text("🚫 Aap banned hain.")
        return False
    if get("locked") == "1":
        await update.effective_message.reply_text("🔧 Bot maintenance me hai. Thodi der baad try karo.")
        return False
    return True


PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-\[\],=<>!~]*$")


NPM_ARG_RE = re.compile(r"^(@[\w.\-]+/)?[\w.\-]+(@[\w.\-^~<>=]+)?$")


async def do_pip(update, context, bid, args):
    b = one("SELECT * FROM bots WHERE id=?", bid)
    if not b:
        return
    status = await update.effective_message.reply_text("⏳ Installing... (1-5 min lag sakta hai)")
    if b["runtime"] == "python":
        ok, out = await pip_install(bot_dir(b), args)
    elif b["runtime"] in ("node", "npm"):
        ok, out = await npm_install(bot_dir(b), args)
    else:
        await status.edit_text("📦 Is type ki bot ke liye module install supported nahi hai.")
        return
    msg = ("✅ Install ho gaya. Bot ko 🔄 Restart karo." if ok else "❌ Install fail hua.") + f"\n<pre>{esc(out[-900:])}</pre>"
    await status.edit_text(msg, parse_mode=ParseMode.HTML,
                           reply_markup=Markup([[Btn("🤖 Bot page", f"b:{bid}")]]))


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    row = touch_user(update.effective_user)
    if not await guard(update, row):
        return
    uid = update.effective_user.id
    doc = msg.document
    name = doc.file_name or "file"
    lower = name.lower()
    ext = Path(lower).suffix
    st = context.user_data.get("await")
    H = ParseMode.HTML

    # requirements.txt  (Packages flow, sirf Python bots)
    if lower.endswith(".txt") and st and st[0] == "pkgs":
        b = one("SELECT * FROM bots WHERE id=?", st[1])
        if not b or not b["approved"] or (b["user_id"] != uid and not is_admin(uid)):
            return
        if b["runtime"] != "python":
            await msg.reply_text("ℹ️ Ye Python bot nahi hai. Package naam text me bhejo.")
            return
        context.user_data.pop("await", None)
        await (await doc.get_file()).download_to_drive(bot_dir(b) / "requirements.txt")
        await do_pip(update, context, b["id"], ["-r", "requirements.txt"])
        return

    if ext not in UPLOAD_EXTS:
        await msg.reply_text(f"❌ Ye file format supported nahi hai.\n✅ Supported: {FORMATS_TEXT}", parse_mode=H)
        return
    max_mb = min(int(get("max_file_mb")), 20)
    if doc.file_size and doc.file_size > max_mb * 1048576:
        await msg.reply_text(f"❌ File {max_mb} MB se badi hai.")
        return
    total = one("SELECT COUNT(*) c FROM bots WHERE user_id=?", uid)["c"]
    if total >= slots_of(uid):
        await msg.reply_text("❌ Bot limit full! Subscription lo ya koi purani bot delete karo.",
                             reply_markup=Markup([[Btn("💎 Subscription", "m:sub"), Btn("📂 My Bots", "b:list:0")]]))
        return

    status = await msg.reply_text("⏳ Upload process ho raha hai...")
    stem = re.sub(r"[^\w\-]", "_", Path(name).stem)[:40] or "bot"
    cur = run("INSERT INTO bots(user_id,name,entry,created,approved) VALUES(?,?,?,?,0)", uid, stem, "", int(time.time()))
    bid = cur.lastrowid
    d = HOSTED / str(uid) / str(bid)
    d.mkdir(parents=True, exist_ok=True)

    def fail(reason):
        shutil.rmtree(d, ignore_errors=True)
        run("DELETE FROM bots WHERE id=?", bid)
        return status.edit_text(f"❌ {reason}", parse_mode=H)

    try:
        tg_file = await doc.get_file()
        if ext == ".zip":
            zpath = d / "upload.zip"
            await tg_file.download_to_drive(zpath)
            try:
                await asyncio.to_thread(safe_extract, zpath, d)
            except (ValueError, zipfile.BadZipFile) as e:
                await fail(f"Zip error: {esc(e)}")
                return
            zpath.unlink(missing_ok=True)
            det = detect_project(d)
            if not det:
                await fail("Zip me chalne wali file nahi mili. Chahiye: Python (main.py/bot.py), Node (index.js / package.json), "
                           "PHP, Ruby, Shell, Java (.jar) ya Go.")
                return
            rt, entry = det
        else:
            rt = EXT_RUNTIME[ext]
            entry = re.sub(r"[^\w.\-]", "_", name)
            await tg_file.download_to_drive(d / entry)
        miss = runtime_missing(rt)
        if miss:
            await fail(esc(miss))
            return
        err = await syntax_check(rt, d, entry)
        if err:
            await fail(f"<code>{esc(entry)}</code> me error mila:\n<pre>{esc(err)}</pre>\nPehle script theek karke dobara bhejo.")
            return
    except Exception as e:
        log.exception("upload failed")
        await fail(f"Upload fail: {esc(e)}")
        return

    run("UPDATE bots SET entry=?, runtime=? WHERE id=?", entry, rt, bid)
    app = context.application
    if not (is_admin(uid) or get("auto_approve") == "1"):
        # user upload -> admin approval -> approve hote hi auto-start
        await status.edit_text(
            f"✅ <b>{esc(stem)}</b> upload ho gayi! ({rt_label(rt)})\nEntry: <code>{esc(entry)}</code>\n\n"
            f"⏳ Ab admin approve karega. Approve hote hi bot <b>automatically start</b> ho jayegi 🚀\n"
            f"Aapko notification aa jayega.",
            parse_mode=H, reply_markup=Markup([[Btn("📂 My Scripts", "b:list:0")]]))
        await notify_admins_upload(app, update.effective_user, bid, stem, entry, doc.file_id, doc.file_size or 0)
        return
    run("UPDATE bots SET approved=1 WHERE id=?", bid)
    await status.edit_text(f"✅ <b>{esc(stem)}</b> upload ho gayi. ⏳ Setup aur start ho raha hai...", parse_mode=H)
    note = await install_requirements(bid)
    ok, m, logt = await launch(app, bid, manual=True)
    if ok:
        text = f"✅ <b>{esc(stem)}</b> upload hui aur 🟢 chal rahi hai! ({rt_label(rt)}){note}"
    else:
        text = (f"✅ <b>{esc(stem)}</b> upload hui, lekin start nahi hui:\n{esc(m)}{note}"
                + (f"\n<pre>{esc(logt[-700:])}</pre>" if logt else ""))
    await status.edit_text(text, parse_mode=H, reply_markup=Markup([[Btn("🤖 Script page", f"b:{bid}")]]))


async def on_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin premium emoji ko custom-emoji sticker ki tarah bheje to bhi ID mil jati hai."""
    u = update.effective_user
    touch_user(u)
    st = context.user_data.get("await")
    if st and st[0] == "emo" and is_admin(u.id):
        context.user_data.pop("await", None)
        await emoji_input(update, context, st)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    u = update.effective_user
    row = touch_user(u)
    label = (msg.text or "").strip().upper()
    if label in MENU_ACTIONS:                       # reply-keyboard button dabaya
        context.user_data.pop("await", None)
        if await guard(update, row):
            await MENU_ACTIONS[label](update, context)
        return
    st = context.user_data.pop("await", None)
    if not st:
        if await guard(update, row):
            await home(update, context)             # menu keyboard wapas dikha do
        return
    if not await guard(update, row):
        return
    text = (msg.text or "").strip()
    kind = st[0]
    app = context.application
    H = ParseMode.HTML

    if kind == "redeem":
        await do_redeem(update, context, text)
    elif kind == "pkgs":
        b = one("SELECT * FROM bots WHERE id=?", st[1])
        if not b or not b["approved"] or (b["user_id"] != u.id and not is_admin(u.id)):
            return
        pk = text.split()
        rx = NPM_ARG_RE if b["runtime"] in ("node", "npm") else PKG_RE
        if not pk or len(pk) > 15 or not all(rx.match(x) for x in pk):
            context.user_data["await"] = st
            await msg.reply_text("❌ Package naam galat hai. Sirf naam (aur ==version) bhejo, jaise: requests aiohttp")
            return
        await do_pip(update, context, b["id"], pk)
    elif not is_admin(u.id):
        return
    elif kind == "emo":
        await emoji_input(update, context, st)
    elif kind == "find":
        if text.lstrip("-").isdigit():
            rs = rows("SELECT * FROM users WHERE user_id=?", int(text))
        else:
            like = f"%{text.lstrip('@')}%"
            rs = rows("SELECT * FROM users WHERE username LIKE ? OR name LIKE ? LIMIT 10", like, like)
        if not rs:
            await msg.reply_text("❌ Koi user nahi mila.", reply_markup=Markup([[Btn("⬅️ Back", "a:users:0")]]))
        else:
            kb = [[Btn(f"{uname(r)} · {r['user_id']}"[:60], f"a:uv:{r['user_id']}")] for r in rs]
            kb.append([Btn("⬅️ Back", "a:users:0")])
            await msg.reply_text("🔍 Results:", reply_markup=Markup(kb))
    elif kind == "grant_uid":
        if not text.lstrip("-").isdigit():
            context.user_data["await"] = st
            await msg.reply_text("❌ Sirf numeric User ID bhejo.")
            return
        uid = int(text)
        ensure_user(uid)
        plans = rows("SELECT * FROM plans ORDER BY days, slots")
        kb = [[Btn(f"{p['name']} · {p['days']}d · {p['slots']} bots", f"a:gp:{uid}:{p['id']}")] for p in plans]
        kb.append([Btn("❌ Cancel", "a:home")])
        await msg.reply_text(f"🎁 <code>{uid}</code> ko kaunsa plan dena hai?", parse_mode=H, reply_markup=Markup(kb))
    elif kind == "padd":
        p = text.split(None, 3)
        try:
            run("INSERT INTO plans(name,days,slots,price) VALUES(?,?,?,?)",
                p[0], int(p[1]), int(p[2]), p[3] if len(p) > 3 else "—")
            await msg.reply_text("✅ Plan add ho gaya.", reply_markup=Markup([[Btn("💎 Plans", "a:plans")]]))
        except (IndexError, ValueError, sqlite3.IntegrityError):
            context.user_data["await"] = st
            await msg.reply_text("❌ Format galat ya naam already hai.\nExample: <code>Gold 30 15 ₹299</code>", parse_mode=H)
    elif kind == "set":
        key = st[1]
        if key != "payment_info":
            if not text.isdigit():
                context.user_data["await"] = st
                await msg.reply_text("❌ Sirf number bhejo.")
                return
            val = int(text)
            if key == "max_file_mb":
                val = max(1, min(val, 20))
            text = str(val)
        put(key, text)
        await msg.reply_text("✅ Saved.", reply_markup=Markup([[Btn("⚙️ Settings", "a:set")]]))
    elif kind == "msg":
        await notify(app, st[1], f"📩 <b>Admin message:</b>\n\n{text}")
        await msg.reply_text("✅ Bhej diya.", reply_markup=Markup([[Btn("⬅️ Back", f"a:uv:{st[1]}")]]))
    elif kind == "bc":
        users = rows("SELECT user_id FROM users WHERE banned=0")
        status = await msg.reply_text(f"📢 Sending to {len(users)} users...")
        ok = fail = 0
        for r in users:
            try:
                await app.bot.send_message(r["user_id"], text, parse_mode=H)
                ok += 1
            except TelegramError:
                fail += 1
            await asyncio.sleep(0.05)
        await status.edit_text(f"📢 Done. ✅ {ok} · ❌ {fail}")


async def do_redeem(update, context, code):
    uid = update.effective_user.id
    c = one("SELECT * FROM codes WHERE code=?", code.strip().upper())
    msg = update.effective_message
    if not c:
        await msg.reply_text("❌ Invalid code.")
        return
    if c["used_by"]:
        await msg.reply_text("❌ Ye code pehle hi use ho chuka hai.")
        return
    run("UPDATE codes SET used_by=?, used_at=? WHERE code=?", uid, int(time.time()), c["code"])
    until = grant(uid, c["plan"], c["days"], c["slots"])
    await msg.reply_text(f"🎉 <b>{esc(c['plan'])}</b> activate!\n{c['slots']} bots · {fmt_ts(until)} tak.",
                         parse_mode=ParseMode.HTML, reply_markup=Markup([[Btn("🏠 Menu", "m:home")]]))
    for aid in ADMIN_IDS:
        await notify(context.application, aid,
                     f"🎟 Code <code>{c['code']}</code> use hua: <code>{uid}</code> ({esc(update.effective_user.full_name)})")


# ═══════════════════════════ COMMANDS ═══════════════════════════


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    row = touch_user(update.effective_user)
    context.user_data.pop("await", None)
    if await guard(update, row):
        await home(update, context)


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(f"🆔 Your ID: <code>{update.effective_user.id}</code>", parse_mode=ParseMode.HTML)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(HELP_TEXT, parse_mode=ParseMode.HTML)


async def cmd_redeem(update: Update, context: ContextTypes.DEFAULT_TYPE):
    row = touch_user(update.effective_user)
    if not await guard(update, row):
        return
    if not context.args:
        context.user_data["await"] = ("redeem",)
        await update.effective_message.reply_text("🎟 Apna code bhejo:")
        return
    await do_redeem(update, context, context.args[0])


def admin_only(fn):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not is_admin(update.effective_user.id):
            return
        try:
            await fn(update, context)
        except (IndexError, ValueError):
            await update.effective_message.reply_text("❌ Format galat. /grant UID DAYS [SLOTS] · /revoke UID · /ban UID · /unban UID")
    return wrapper


@admin_only
async def cmd_grant(update, context):
    uid, days = int(context.args[0]), int(context.args[1])
    slots = int(context.args[2]) if len(context.args) > 2 else 3
    until = grant(uid, "Custom", days, slots)
    await notify(context.application, uid, f"🎉 Aapko <b>{days} din</b> ka plan mila ({slots} bots)!\nValid till {fmt_ts(until)}.")
    await update.effective_message.reply_text(f"✅ {uid} → {days}d · {slots} bots")


@admin_only
async def cmd_revoke(update, context):
    uid = int(context.args[0])
    run("UPDATE users SET sub_plan='', sub_until=0, sub_slots=0 WHERE user_id=?", uid)
    await update.effective_message.reply_text("✅ Revoked.")


@admin_only
async def cmd_ban(update, context):
    uid = int(context.args[0])
    if is_admin(uid):
        return
    ensure_user(uid)
    run("UPDATE users SET banned=1 WHERE user_id=?", uid)
    for b in rows("SELECT id FROM bots WHERE user_id=?", uid):
        await stop_bot(b["id"])
    await update.effective_message.reply_text("🚫 Banned.")


@admin_only
async def cmd_unban(update, context):
    run("UPDATE users SET banned=0 WHERE user_id=?", int(context.args[0]))
    await update.effective_message.reply_text("✅ Unbanned.")


# ═══════════════════════════ BACKGROUND ═══════════════════════════


async def plan_check(app):
    """Subscription expiry, slot limit aur ban enforce."""
    now = int(time.time())
    for u in rows("SELECT * FROM users WHERE sub_until>0"):
        left = u["sub_until"] - now
        if left <= 0 and u["warned"] < 2:
            run("UPDATE users SET warned=2 WHERE user_id=?", u["user_id"])
            await notify(app, u["user_id"], "⌛ Aapka subscription <b>expire</b> ho gaya. Renew karne ke liye BUY PREMIUM dabao.")
        elif 0 < left < 86400 and u["warned"] < 1:
            run("UPDATE users SET warned=1 WHERE user_id=?", u["user_id"])
            await notify(app, u["user_id"], "⏰ Aapka subscription <b>24 ghante</b> me expire hone wala hai.")
    for r in rows("SELECT DISTINCT user_id FROM bots WHERE want_run=1"):
        uid = r["user_id"]
        if is_admin(uid):
            continue
        u = one("SELECT * FROM users WHERE user_id=?", uid)
        lim = 0 if (u and u["banned"]) else slots_of(uid)
        active = [x["id"] for x in rows("SELECT id FROM bots WHERE user_id=? AND want_run=1 ORDER BY id", uid)]
        extra = active[lim:]
        for bid in extra:
            await stop_bot(bid)
        if extra and not (u and u["banned"]):
            await notify(app, uid, f"⚠️ Plan limit ki wajah se {len(extra)} bot(s) stop kar di gayi. Subscription renew karo.")


async def heal_once(app):
    """Jo bot chalni chahiye (want_run=1) par band hai use wapas chalao — bot off nahi rehni chahiye."""
    now = time.time()
    for r in rows("SELECT id FROM bots WHERE want_run=1 AND approved=1"):
        bid = r["id"]
        if is_running(bid) or bid in LAUNCHING or bid in STARTING or BACKOFF_UNTIL.get(bid, 0) > now:
            continue
        ok, msg = await start_bot(app, bid, force=True)
        log.info("auto-heal bot %s: %s", bid, msg)
        await asyncio.sleep(0.2)


async def mem_check_once(app):
    """Jo bot RAM limit cross kare use restart karo, taaki baaki 50+ bots safe rahein."""
    cap = int(get("mem_mb"))
    if cap <= 0 or not psutil:
        return
    snap = [(bid, p) for bid, p in PROCS.items() if p.returncode is None]
    if not snap:
        return
    usage = await asyncio.to_thread(lambda: {bid: proc_mem(p.pid) for bid, p in snap})
    for bid, p in snap:
        mb = usage.get(bid)
        if mb is None or mb <= cap or PROCS.get(bid) is not p:
            continue
        b = one("SELECT * FROM bots WHERE id=?", bid)
        MEM_KILLS[bid] = MEM_KILLS.get(bid, 0) + 1
        PROCS.pop(bid, None)
        await kill_proc(p)
        if not b:
            continue
        if MEM_KILLS[bid] >= 4:
            run("UPDATE bots SET want_run=0, pid=0 WHERE id=?", bid)
            await notify(app, b["user_id"], f"⛔ <b>{esc(b['name'])}</b> baar baar RAM limit ({cap} MB) se zyada use kar rahi hai, "
                                            f"isliye band kar di. Script me memory leak check karo.")
        else:
            await start_bot(app, bid, force=True)
            await notify(app, b["user_id"], f"♻️ <b>{esc(b['name'])}</b> {mb:.0f} MB RAM use kar rahi thi (limit {cap} MB), "
                                            f"isliye restart ki gayi.")


def _rotate(path: Path):
    try:
        if path.stat().st_size > 5 * 1048576:
            with open(path, "rb") as f:
                f.seek(-200_000, 2)
                keep = f.read()
            with open(path, "r+b") as f:
                f.truncate(0)
            with open(path, "ab") as f:
                f.write(b"\n[... purana log trim hua ...]\n" + keep)
    except OSError:
        pass


async def rotate_logs(app):
    paths = []
    for bid in list(PROCS):
        b = one("SELECT user_id,id FROM bots WHERE id=?", bid)
        if b:
            paths.append(bot_dir(b) / "bot.log")
    if paths:
        await asyncio.to_thread(lambda: [_rotate(p) for p in paths])


async def watchdog(app):
    """Har 30 sec: auto-heal + RAM check + log trim. Har 60 sec: subscription/plan check."""
    tick = 0
    while not SHUTDOWN:
        await asyncio.sleep(30)
        tick += 1
        jobs = [heal_once, mem_check_once, rotate_logs] + ([plan_check] if tick % 2 == 0 else [])
        for job in jobs:
            try:
                await job(app)
            except Exception:
                log.exception("watchdog job %s failed", job.__name__)


async def lag_monitor():
    global LAG_MS
    while not SHUTDOWN:
        t = time.perf_counter()
        await asyncio.sleep(1)
        LAG_MS = max(0.0, (time.perf_counter() - t - 1) * 1000) * 0.5 + LAG_MS * 0.5


async def boot_all(app):
    """Panel restart par saari bots dheere-dheere (staggered) wapas chalu — panel turant respond karta hai."""
    bots = rows("SELECT * FROM bots WHERE want_run=1 AND approved=1")
    for b in bots:
        kill_stale(b)
    n = 0
    for b in bots:
        ok, msg = await start_bot(app, b["id"], force=True)
        n += bool(ok)
        log.info("boot-start bot %s (%s): %s", b["id"], b["name"], msg)
        await asyncio.sleep(0.15)
    log.info("♻️ %d/%d bots wapas chalu", n, len(bots))
    if bots:
        for aid in ADMIN_IDS:
            await notify(app, aid, f"♻️ {n}/{len(bots)} hosted bots wapas chalu ho gayi.")


async def post_init(app: Application):
    global APP
    APP = app
    if psutil:
        psutil.cpu_percent(None)          # baseline (non-blocking readings ke liye)
    spawn(lag_monitor())
    spawn(watchdog(app))
    spawn(boot_all(app))                  # background me — panel ko block nahi karta
    me = await app.bot.get_me()
    log.info("✅ Panel start ho gaya: @%s | Admins: %s", me.username, sorted(ADMIN_IDS))
    for aid in ADMIN_IDS:
        await notify(app, aid, f"🟢 <b>Hosting panel online</b> (@{esc(me.username)})\n/start dabao.")


async def post_shutdown(app: Application):
    global SHUTDOWN
    SHUTDOWN = True
    for proc in list(PROCS.values()):      # DB me want_run same rehta hai -> restart par wapas start
        await kill_proc(proc)


_last_err_report = 0.0


async def report_error(app, where, exc):
    """Admin ko error ka notice (1 minute me max 1)."""
    global _last_err_report
    if time.time() - _last_err_report < 60:
        return
    _last_err_report = time.time()
    for aid in ADMIN_IDS:
        await notify(app, aid, f"🐞 <b>Panel error</b> ({esc(where)})\n<pre>{esc(repr(exc))[:600]}</pre>")


async def on_error(update, context):
    err = context.error
    if isinstance(err, Conflict):
        log.error("❌ Is token par koi aur bot instance chal raha hai (Conflict). Sirf ek hi chalao.")
        return
    if isinstance(err, NetworkError):               # TimedOut etc. — khud theek ho jata hai
        log.warning("Network issue: %s", err)
        return
    log.error("Unhandled error", exc_info=err)
    await report_error(context.application, "handler", err)


def main():
    if BOT_TOKEN.startswith("PASTE") or ":" not in BOT_TOKEN:
        sys.exit("❌ bot.py me BOT_TOKEN daalo (@BotFather wala token) ya BOT_TOKEN env variable set karo.")
    if ADMIN_IDS == {123456789}:
        log.warning("⚠️ ADMIN_IDS abhi default hai! Apni Telegram ID daalo warna Admin Panel nahi dikhega. (/id se ID milti hai)")
    app = (Application.builder().token(BOT_TOKEN).concurrent_updates(True)
           .connection_pool_size(256).get_updates_connection_pool_size(4)
           .pool_timeout(10).connect_timeout(10).read_timeout(20).write_timeout(20)
           .post_init(post_init).post_shutdown(post_shutdown).build())
    pv = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler(["start", "menu"], cmd_start, filters=pv))
    app.add_handler(CommandHandler("hide", cmd_hide, filters=pv))
    app.add_handler(CommandHandler("help", cmd_help, filters=pv))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("redeem", cmd_redeem, filters=pv))
    app.add_handler(CommandHandler("grant", cmd_grant, filters=pv))
    app.add_handler(CommandHandler("revoke", cmd_revoke, filters=pv))
    app.add_handler(CommandHandler("ban", cmd_ban, filters=pv))
    app.add_handler(CommandHandler("unban", cmd_unban, filters=pv))
    app.add_handler(CallbackQueryHandler(on_cb))
    app.add_handler(MessageHandler(filters.Document.ALL & pv, on_document))
    app.add_handler(MessageHandler(filters.Sticker.ALL & pv, on_sticker))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & pv, on_text))
    app.add_error_handler(on_error)
    try:
        app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True, bootstrap_retries=-1)
    except InvalidToken:
        sys.exit("❌ BOT_TOKEN galat hai. @BotFather se sahi token lekar daalo.")


if __name__ == "__main__":
    main()
