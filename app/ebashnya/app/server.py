#!/usr/bin/env python3
"""Emberspire server: serves the game, keeps the leaderboard, chat raids, friend invites and rest reminders,
and runs the Telegram bot.

Python 3.8+ standard library. Pillow (apt install python3-pil) is optional: it turns the challenge card into
the JPEG Telegram needs for the "send to a chat" card; without it the game shares a plain link instead.

Settings come from environment variables (see emberspire.env.example):
  BOT_TOKEN   token from @BotFather (required)
  WEBAPP_URL  public https address of the game, e.g. https://ebashnya.win/
  APP_NAME    short name of the Mini App made with /newapp in @BotFather, default "game"
  PORT        local port, default 8080 (Caddy forwards https traffic here)
  DB_PATH     sqlite file, default ./emberspire.db
"""
import re
import html as _html
import random
import base64, decimal, hashlib, hmac, io, json, os, sqlite3, threading, time, urllib.parse, urllib.request, urllib.error, mimetypes, logging

from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
WEBAPP_URL = os.environ.get("WEBAPP_URL", "").strip()
# where players write about the game and payments (a channel post); shown on /terms, /paysupport and the terms page
SUPPORT_URL = os.environ.get("SUPPORT_URL", "").strip()
def terms_url():
    return (WEBAPP_URL.rstrip("/") + "/terms") if WEBAPP_URL else ""
if WEBAPP_URL and not WEBAPP_URL.endswith("/"):
    WEBAPP_URL += "/"
APP_NAME = os.environ.get("APP_NAME", "game").strip() or "game"
PORT = int(os.environ.get("PORT", "8080"))
HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(HERE, "emberspire.db"))
PUBLIC = os.path.join(HERE, "public")
CARDS = os.path.join(HERE, "cards")
os.makedirs(CARDS, exist_ok=True)

# v451: a Mini App keeps the sign-in it was launched with for as long as its page lives, and a reload inside Telegram
# cannot ask for a new one (the sign-in only comes with a fresh launch). So the old one-day limit killed the whole
# game — the fight permit, the cloud save, the stars all answered «not signed in» — for anyone who left the game open
# (or folded it away) for a day. A month covers any ordinary session; a leaked sign-in still goes stale on its own.
INIT_MAX_AGE = 30 * 24 * 3600
ROOM_SECONDS = 12             # a fair player needs at least the 15 s cooldown plus the fight per room; 12 s leaves slack
ROOM_SLACK = 3                # rooms allowed on top of the time budget (network hiccups, retries)
TOP_N = 10

# raid: one boss per group chat per week, everyone hits whenever they like (must match the game)
RAID_NAME = "Король Пепла"
# chat bosses: name, accusative for "призывает …", words /boss understands
RAID_BOSSES = {"raidboss": ("Король Пепла", "Короля Пепла", ("король", "пепел", "king", "ash")),
               "deruv": ("Павол Дерув", "Павола Дерува", ("павол", "дерув", "pavol", "deruv", "durov", "дуров")),
               "ohevich": ("Андре Охевич", "Андре Охевича", ("андре", "охевич", "andre", "ohevich", "ohuenko")),
               "idea": ("Идейный @ideaAnimator", "Идейного @ideaAnimator", ("идейн", "idea", "аниматор", "animator", "ideaanimator")),
               "over": ("@overslept_everything", "@overslept_everything", ("овер", "over", "чайник", "overslept_everything", "overslept")),
               "ayanami": ("@ayanamirei_club", "@ayanamirei_club", ("аянами", "ayanami", "ayanamirei_club", "ayanamirei", "рей", "rei", "ева", "eva", "робот"))}
RAID_NEW_W = 2967             # Идейный joins the weekly rotation from Monday 9.11.2026, so this week's boss doesn't change (must match the game)
RAID_NEW_W2 = 2972            # v364: Овер joins from Monday 14.12.2026
RAID_NEW_W3 = 2973            # v416: Аянами joins from Monday 21.12.2026
def raid_boss_of(ci, week):
    """An event keeps the boss its admin called; a plain chat raid changes boss every week (and differs between chats)."""
    if week == -1:
        r = db.execute("SELECT boss FROM raid_events WHERE ci=?", (ci,)).fetchone()
        if r and r[0] in RAID_BOSSES:
            return r[0]
    keys = list(RAID_BOSSES)
    if week < RAID_NEW_W:
        keys = keys[:3]
    elif week < RAID_NEW_W2:
        keys = keys[:4]
    elif week < RAID_NEW_W3:
        keys = keys[:5]
    return keys[(int(hashlib.md5(str(ci).encode()).hexdigest()[:6], 16) + max(0, week)) % len(keys)]
RAID_TRIES = 3                # hits per player per chat per day (v244: Moscow day, was UTC — reset at 03:00 MSK confused players)
RAID_MIN_GAP = 30             # seconds between two hits of one player: a raid fight lasts 40 s
RAID_SHARE = 8                # each new raider adds this many typical hits to the boss's health

# friends: what the inviter gets when a friend reaches these rooms, and the newcomer's gift (must match the game)
# v288: a reward at every stage of the friend's climb, not only up to 60: (room, rest skips, cores, gold, dust) for the inviter.
# 10, 30, 60, 100, 150, 200, 300, then every 100 floors up to 1000, then every 250. Stars are never given, only bought.
def _ref_steps():
    # v466: rest skips cut to 2–4–6–8–10–10 for the first six stages, then 10 for every next 100 floors, without end
    # (v354 gave 5–10–15–20–25–30). Cores, gold and dust per stage are unchanged.
    out = [(10, 2, 1, 2000, 50), (30, 4, 2, 5000, 150), (60, 6, 3, 10000, 300), (100, 8, 3, 20000, 500),
           (150, 10, 4, 35000, 800), (200, 10, 4, 50000, 1200), (300, 10, 5, 80000, 1800)]
    for r in range(400, 1001, 100):
        out.append((r, 10, 5, 60000 + r * 80, 1500 + r * 2))
    for r in range(1100, 20001, 100):
        out.append((r, 10, 2, 60000 + r * 12, 1200 + r * 2 // 5))
    return out

def _ref_skips_old(n):
    """the skips a stage gave before v466: 5–10–15–20–25–30, then 30 for every later stage."""
    base = [5, 10, 15, 20, 25, 30, 30]
    return [base[i] if i < len(base) else 30 for i in range(n)]

def _ref_steps_v289():
    """the old stages — only to move friends past floor 1000 to the new count once (see _mig354)"""
    out = [(10,), (30,), (60,), (100,), (150,), (200,), (300,)] + [(r,) for r in range(400, 1001, 100)]
    return out + [(r,) for r in range(1250, 20001, 250)]
REF_STEPS = _ref_steps()
# v466: a friend who had already reached stages before the update keeps the old skips for those stages (see _mig_ref466);
# only what he climbs later, and everything a friend who came after the update earns, pays the new (lower) amount.
REF_SKIPS_OLD = _ref_skips_old(len(REF_STEPS))
WELCOME = {"skips": 5, "cores": 1}                     # the newcomer's gift: rest skips land on the server balance at once

ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "678418106").replace(" ", "").split(",") if x}
REMIND_EVERY = float(os.environ.get("REMIND_GAP_H", "8")) * 3600      # at most one rest reminder per player in this many seconds
REMIND_AWAY = float(os.environ.get("REMIND_AWAY_MIN", "30")) * 60     # ...and only after the player has been away this long

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("emberspire")

# ---------------------------------------------------------------- storage
db_lock = threading.Lock()

def tx_end():
    """v391: end this thread's open database transaction (PostgreSQL adapter only; SQLite shares one connection, nothing to do)."""
    f = getattr(db, "end_request", None)
    if f:
        try:
            f()
        except Exception:
            pass
try:   # v389: the container's soft limit of 1024 open files is far too low for a busy server; take what the hard limit allows
    import resource
    _sl, _hl = resource.getrlimit(resource.RLIMIT_NOFILE)
    _want = 65536 if _hl == resource.RLIM_INFINITY else min(_hl, 65536)
    if _sl != resource.RLIM_INFINITY and _sl < _want:
        resource.setrlimit(resource.RLIMIT_NOFILE, (_want, _hl))
except Exception:
    pass
db = sqlite3.connect(DB_PATH, check_same_thread=False)
# v232: WAL — a commit no longer waits for the disk (fsync only at checkpoints), readers don't block the writer
try:
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
except sqlite3.Error as e:
    logging.getLogger("emberspire").warning("WAL not enabled: %s", e)
db.execute("""CREATE TABLE IF NOT EXISTS players(
  id INTEGER PRIMARY KEY, name TEXT, username TEXT, cls TEXT, room INTEGER DEFAULT 0, level INTEGER DEFAULT 1,
  kills INTEGER DEFAULT 0, bosses INTEGER DEFAULT 0, wins INTEGER DEFAULT 0,
  first_seen REAL, updated REAL, reached REAL, flagged INTEGER DEFAULT 0)""")
# columns added after the first release: added in place, existing players keep their records
_cols = {r[1] for r in db.execute("PRAGMA table_info(players)")}
for col, decl in [("ref_by", "INTEGER"), ("welcomed", "INTEGER DEFAULT 0"), ("ref_paid", "INTEGER DEFAULT 0"),
                  ("ref_old", "INTEGER DEFAULT 0"),
                  ("notify", "INTEGER DEFAULT 0"), ("rest_at", "REAL DEFAULT 0"), ("reminded", "REAL DEFAULT 0"),
                  ("seen", "REAL DEFAULT 0"), ("notify_off", "INTEGER DEFAULT 0"), ("can_pm", "INTEGER DEFAULT 0"),
                  ("wipe_at", "REAL DEFAULT 0")]:
    if col not in _cols:
        db.execute(f"ALTER TABLE players ADD COLUMN {col} {decl}")
db.execute("CREATE INDEX IF NOT EXISTS by_room ON players(flagged, room DESC, reached ASC)")
db.execute("CREATE INDEX IF NOT EXISTS by_ref ON players(ref_by)")
db.execute("CREATE INDEX IF NOT EXISTS by_rest ON players(rest_at)")
# ---- balance statistics (v193): who played on which day, and every fight on a floor the hero had not cleared yet
AC_TZ_S = float(os.environ.get("AC_TZ", "3")) * 3600
db.execute("CREATE TABLE IF NOT EXISTS act(day INTEGER, uid INTEGER, PRIMARY KEY(day, uid))")
db.execute("""CREATE TABLE IF NOT EXISTS fight_log(uid INTEGER, ts REAL, room INTEGER, kind TEXT, win INTEGER, tries INTEGER,
  dur INTEGER, cls TEXT, level INTEGER, hp INTEGER, atk INTEGER, df INTEGER, q INTEGER, auto INTEGER)""")
db.execute("CREATE INDEX IF NOT EXISTS fl_ts ON fight_log(ts)")
db.execute("CREATE TABLE IF NOT EXISTS ref_hits(inviter INTEGER, visitor INTEGER, day INTEGER, PRIMARY KEY(inviter, visitor, day))")
# v238 partner program: given by the owners to bloggers/streamers only. A partner's referrals are new players who came by his
# link (startapp=p_<code>) or typed his code in their first days; he earns pct % of every Stars payment they make, forever.
# Amounts in hundredths of a star (INTEGER). Times are INTEGER unix seconds; column names avoid the PostgreSQL adapter's
# timestamp names (seen, updated, created, last, ends, ...) on purpose.
db.execute("""CREATE TABLE IF NOT EXISTS partners(uid BIGINT PRIMARY KEY, code TEXT, pct INTEGER DEFAULT 0, active INTEGER DEFAULT 1,
  gave INTEGER DEFAULT 0, earned_c INTEGER DEFAULT 0, paid_c INTEGER DEFAULT 0)""")
db.execute("""CREATE TABLE IF NOT EXISTS partner_refs(ref BIGINT PRIMARY KEY, partner BIGINT, joined INTEGER DEFAULT 0,
  spent INTEGER DEFAULT 0, earned_c INTEGER DEFAULT 0)""")
db.execute("""CREATE TABLE IF NOT EXISTS partner_pays(id INTEGER PRIMARY KEY AUTOINCREMENT, uid BIGINT, amount_c INTEGER DEFAULT 0,
  at_t INTEGER DEFAULT 0, by_uid BIGINT)""")
db.execute("CREATE INDEX IF NOT EXISTS by_partner ON partner_refs(partner)")
_pcols = {r[1] for r in db.execute("PRAGMA table_info(partners)")}
for col, decl in [("special", "INTEGER DEFAULT 0"), ("g_skips", "INTEGER DEFAULT 0"), ("g_gold", "INTEGER DEFAULT 0"),
                  ("g_dust", "INTEGER DEFAULT 0"), ("note", "TEXT DEFAULT ''")]:      # v415: special partners
    if col not in _pcols:
        db.execute(f"ALTER TABLE partners ADD COLUMN {col} {decl}")
db.commit()
# PostgreSQL: a Telegram id does not fit a 32-bit INTEGER (SQLite's INTEGER holds 64 bits, so only PostgreSQL is hit).
# These three are the only tables created here and not by a TS migration, so older copies still declare INTEGER.
for _t, _c in (("partners", "uid"), ("partner_refs", "ref"), ("partner_refs", "partner"),
               ("partner_pays", "uid"), ("partner_pays", "by_uid")):
    try:
        db.execute(f"ALTER TABLE {_t} ALTER COLUMN {_c} TYPE BIGINT")
    except Exception:
        pass    # SQLite has no ALTER COLUMN / the column is already BIGINT — nothing to do
db.execute("""CREATE TABLE IF NOT EXISTS raids(ci TEXT, week INTEGER, max INTEGER, hp INTEGER, killed REAL,
  PRIMARY KEY(ci, week))""")
db.execute("""CREATE TABLE IF NOT EXISTS raid_hits(ci TEXT, week INTEGER, uid INTEGER, dmg INTEGER DEFAULT 0,
  claimed INTEGER DEFAULT 0, PRIMARY KEY(ci, week, uid))""")
db.execute("""CREATE TABLE IF NOT EXISTS saves(uid INTEGER PRIMARY KEY, data TEXT, score REAL, ts REAL)""")
# chat events made by a group admin with /boss: the boss lives in raids/raid_hits under ci 'g<chat id>' and week -1
db.execute("""CREATE TABLE IF NOT EXISTS raid_events(ci TEXT PRIMARY KEY, chat_id INTEGER, by_uid INTEGER, ends REAL,
  lvl INTEGER DEFAULT 1, closed INTEGER DEFAULT 0)""")
if "title" not in {r[1] for r in db.execute("PRAGMA table_info(raid_events)")}:
    db.execute("ALTER TABLE raid_events ADD COLUMN title TEXT")
if "boss" not in {r[1] for r in db.execute("PRAGMA table_info(raid_events)")}:
    db.execute("ALTER TABLE raid_events ADD COLUMN boss TEXT")
if "pin_mid" not in {r[1] for r in db.execute("PRAGMA table_info(raid_events)")}:
    db.execute("ALTER TABLE raid_events ADD COLUMN pin_mid INTEGER")
db.execute("""CREATE TABLE IF NOT EXISTS raid_tries_c(uid INTEGER, ci TEXT, day INTEGER, n INTEGER DEFAULT 0, last REAL DEFAULT 0,
  PRIMARY KEY(uid, ci, day))""")
db.execute("""CREATE TABLE IF NOT EXISTS raid_stats(uid INTEGER, ci TEXT, dmg INTEGER DEFAULT 0, best INTEGER DEFAULT 0, hits INTEGER DEFAULT 0,
  PRIMARY KEY(uid, ci))""")
db.execute("CREATE TABLE IF NOT EXISTS raid_chats(ci TEXT PRIMARY KEY)")
# v270: PostgreSQL's INTEGER ends at 2 147 483 647. Strong heroes hit the chat boss for billions now: such a hit failed
# with «integer out of range» and was lost (the game still showed its own number). Damage gets 64 bits, as in SQLite.
for _t, _c in (("raid_hits", "dmg"), ("raid_stats", "dmg"), ("raid_stats", "best")):
    try:
        db.execute(f"ALTER TABLE {_t} ALTER COLUMN {_c} TYPE BIGINT")
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
db.execute("CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT)")
_rcols = {r[1] for r in db.execute("PRAGMA table_info(raids)")}
if "lvl" not in _rcols:
    db.execute("ALTER TABLE raids ADD COLUMN lvl INTEGER DEFAULT 1")
db.execute("""CREATE TABLE IF NOT EXISTS raid_tries(uid INTEGER, day INTEGER, n INTEGER DEFAULT 0, last REAL DEFAULT 0,
  PRIMARY KEY(uid, day))""")
db.commit()

# ---------------------------------------------------------------- telegram sign-in check
def check_init_data(init_data):
    """Validate Telegram Mini App initData. Returns (user, fields) or (None, None)."""
    if not init_data or not BOT_TOKEN:
        return None, None
    data = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
    got = data.pop("hash", None)
    if not got:
        return None, None
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    want = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, got):
        return None, None
    try:
        if time.time() - int(data.get("auth_date", "0")) > INIT_MAX_AGE:
            return None, None
        user = json.loads(data.get("user", "null"))
    except (ValueError, TypeError):
        return None, None
    if not (isinstance(user, dict) and "id" in user):
        return None, None
    return user, data

def display_name(u):
    name = (u.get("first_name", "") + " " + u.get("last_name", "")).strip()
    return (name or u.get("username") or "Игрок")[:40]

def as_int(v, lo=0, hi=10**9):
    try:
        return max(lo, min(hi, int(v)))
    except (ValueError, TypeError, OverflowError):
        return lo

def day_id(now=None):
    return int((now or time.time()) // 86400)

def week_id(now=None):
    """Weeks start on Monday 00:00 UTC, the same count the game uses."""
    return int(((now or time.time()) / 86400 + 3) // 7)

def week_end_ms(week):
    return ((week + 1) * 7 - 3) * 86400 * 1000

# ---------------------------------------------------------------- players and leaderboard
def ensure_player(user):
    """First contact registers the player, so the time budget for rooms starts counting from then.
    Returns True when the player is new."""
    now = time.time()
    with db_lock:
        cur = db.execute("INSERT OR IGNORE INTO players(id, name, username, room, first_seen, updated, seen) VALUES(?,?,?,0,?,?,?)",
                         (user["id"], display_name(user), user.get("username"), now, now, now))
        db.execute("UPDATE players SET seen=? WHERE id=?", (now, user["id"]))
        db.execute("INSERT OR IGNORE INTO act(day, uid) VALUES(?,?)", (int((now + AC_TZ_S) // 86400), user["id"]))
        if user.get("allows_write_to_pm"):
            # reminders are on by default for everyone the bot may write to, unless they switched them off
            db.execute("UPDATE players SET can_pm=1, notify=CASE WHEN notify_off=1 THEN notify ELSE 1 END WHERE id=?", (user["id"],))
        db.commit()
        return cur.rowcount == 1

def _ref_ping(inviter, friend, need, sk, co, gold=0, dust=0, hold=False):
    """«Твой друг прошёл 10 этажей»: a bot message with a button straight to the reward."""
    with db_lock:
        pm = db.execute("SELECT can_pm FROM players WHERE id=?", (inviter,)).fetchone()
    log.info("ref step: %s passed %s for inviter %s", friend, need, inviter)
    if not (pm and pm[0]):
        return
    txt = (f"🎉 <b>Твой друг прошёл {need} этажей!</b>\n\n{_E(friend)} растёт — и ты вместе с ним.\n\n"
           f"🎁 Награда: <b>{sk} пропусков отдыха, {co} {'ядро' if co == 1 else 'ядра'}"
           + (f", {gold:,} золота и {dust:,} пыли".replace(",", " ") if gold else "") + "</b>\n\n"
           + ("⏳ Пока награда за этого друга ждёт проверки анти-чита — заберёшь её в «Мир → Я → Друзья», как только проверка закончится."
              if hold else "Забери её: «Мир → Я → Друзья»."))   # v397: the message no longer promises what the claim will not give
    def go():
        try:
            tg("sendMessage", chat_id=inviter, text=txt, parse_mode="HTML",
               reply_markup={"inline_keyboard": [[{"text": "🎁 Забрать награду", "url": app_link("friends")}]]})
        except Exception as e:
            log.info("ref pm to %s: %s", inviter, e)
    threading.Thread(target=go, daemon=True).start()

def submit_score(user, body):
    """Old clients still POST before autosave. Only save_put can advance a record."""
    with db_lock:
        row = db.execute("SELECT room FROM players WHERE id=?", (user["id"],)).fetchone()
    return 200, {"ok": True, "room": (row[0] or 0) if row else 0}

def _publish_progress(user, sv):
    """Publish the validated save and clan XP in the same transaction. Caller holds db_lock.
    Return referral arguments for delivery only after the commit and outside the lock."""
    uid, now = user["id"], time.time()
    cls = CLS_RU.get(sv.get("cls"))
    if not cls:
        return
    row = db.execute("SELECT room, first_seen, level, wins, kills, bosses, ref_by, cls, ref_old FROM players WHERE id=?", (uid,)).fetchone()
    if not row:
        return
    prev, first_seen, lvl, wins, kills, bosses, inviter, old_cls, ref_old = row
    prev = prev or 0
    st, room = sv["st"], sv["maxCleared"]
    if room > st["wins"] + 1 or st.get("bosses", 0) < room // 50:
        return
    # Keep the independent leaderboard speed limit. A later save can publish a delayed record.
    if room > prev and room > ROOM_SLACK + (now - (_epoch(first_seen) or now)) / ROOM_SECONDS:
        room = prev
    best = max(room, prev)
    values = (best, max(sv["level"], lvl or 1), max(st["wins"], wins or 0),
              max(st.get("kills", 0), kills or 0), max(st.get("bosses", 0), bosses or 0))
    if values == (prev, lvl, wins, kills, bosses) and cls == old_cls:
        return
    db.execute("""UPDATE players SET name=?, username=?, cls=?, room=?, level=?, wins=?, kills=?, bosses=?, updated=?,
                  reached=COALESCE(?, reached) WHERE id=?""",
               (display_name(user), user.get("username"), cls, *values, now, now if best > prev else None, uid))
    if best <= prev:
        return
    if prev and best - prev <= 200 and best // 50 > prev // 50:
        cid = _clan_of(uid)
        if cid:
            nb = sum(range(prev // 50 + 1, best // 50 + 1))
            db.execute("UPDATE clans SET xp=COALESCE(xp,0)+? WHERE id=?", (nb, cid))
    steps = [(i, st) for i, st in enumerate(REF_STEPS) if inviter and prev < st[0] <= best]
    if steps:
        sk = sum(REF_SKIPS_OLD[i] if i < (ref_old or 0) else st[1] for i, st in steps)
        return (inviter, display_name(user), steps[-1][1][0], sk, *(sum(st[j] for _i, st in steps) for j in (2, 3, 4)),
                not _ref_trusted(uid))

def _cls_aliases(key):
    """players.cls holds what the game sent: the class key or its Russian name (older versions). All spellings of one class."""
    a = {key}
    if key in CLS_RU:
        a.add(CLS_RU[key])
    if key == "duelist":
        a.add("Гамблер")
    return sorted(a)

def _cls_key(c):
    c = (c or "").strip()
    if c in CLS_RU:
        return c
    for k, v in CLS_RU.items():
        if v.lower() == c.lower():
            return k
    return "duelist" if c.lower() == "гамблер" else ""

_look_cache = {}
_LB_CACHE = {}       # v384: class key -> (when, rows, counts): the podium and the class counts are the same for everyone for a few seconds

def leaderboard(user, cls=""):
    """The tower's top, or (v195) the top of one class; with the list of classes that have players on the board."""
    key = _cls_key(cls)
    al = _cls_aliases(key) if key else []
    ph = ",".join("?" * len(al))
    now = time.time()
    with db_lock:
        c = _LB_CACHE.get(key)
        if not c or now - c[0] > 5:
            if key:
                top = db.execute(f"""SELECT id, name, cls, room, level FROM players WHERE flagged=0 AND room>0 AND cls IN ({ph})
                                     ORDER BY room DESC, reached ASC LIMIT ?""", (*al, TOP_N)).fetchall()
            else:
                top = db.execute("""SELECT id, name, cls, room, level FROM players WHERE flagged=0 AND room>0
                                    ORDER BY room DESC, reached ASC LIMIT ?""", (TOP_N,)).fetchall()
            base = []
            for i, (pid, n, cl, r, lv) in enumerate(top):
                lk = _look_cache.get(pid)  # what the hero wears, for the portraits on the podium (v232: kept 20 s, a save is 20+ KB to read)
                if not lk or now - lk[0] > 20:
                    sv = _save_of(pid)
                    lk = _look_cache[pid] = (now, _look(sv) if sv else None)
                base.append((pid, {"rank": i + 1, "name": n, "cls": CLS_RU.get(cl, cl), "room": r, "level": lv or 0, "tag": _tag(pid), "look": lk[1]}))
            counts = {}
            for cl, n in db.execute("SELECT cls, COUNT(*) FROM players WHERE flagged=0 AND room>0 GROUP BY cls").fetchall():
                k = _cls_key(cl)
                if k:
                    counts[k] = counts.get(k, 0) + n
            c = _LB_CACHE[key] = (now, base, counts)
        me = db.execute("SELECT room, reached, cls FROM players WHERE id=?", (user["id"],)).fetchone()
        my_key = _cls_key(me[2]) if me else ""
        rank = None
        if me and me[0] > 0 and (not key or key == my_key):
            if key:
                rank = 1 + db.execute(f"""SELECT COUNT(*) FROM players WHERE flagged=0 AND cls IN ({ph}) AND (room>? OR (room=? AND reached<?))""",
                                      (*al, me[0], me[0], me[1])).fetchone()[0]
            else:
                rank = 1 + db.execute("""SELECT COUNT(*) FROM players WHERE flagged=0 AND (room>? OR (room=? AND reached<?))""",
                                      (me[0], me[0], me[1])).fetchone()[0]
        db.commit()
    rows = [dict(r, me=pid == user["id"]) for pid, r in c[1]]
    classes = [{"key": k, "ru": CLS_RU.get(k, k), "n": n} for k, n in sorted(c[2].items(), key=lambda x: -x[1])]
    return 200, {"top": rows, "me": {"rank": rank, "room": me[0]} if rank else None, "cls": key, "my_cls": my_key, "classes": classes}

# ---------------------------------------------------------------- friends
def hello(user, fields, is_new, body):
    """A newcomer who opened an invite link (start param ref_<id>) gets a gift once, and the inviter is remembered."""
    start = str(fields.get("start_param") or body.get("start") or "")
    admin = user["id"] in ADMIN_IDS
    with db_lock:
        _qbase_all(user["id"])
        db.commit()
    if start.startswith("p_"):
        pj = partner_attach(user["id"], code=start[2:], is_new=is_new)
        with db_lock:     # v239: a partner's link counts for his «кто-то зашёл по твоей ссылке» too
            pr = db.execute("SELECT uid FROM partners WHERE code=?", (_pcode(start[2:]),)).fetchone()
            if pr and pr[0] != user["id"]:
                db.execute("INSERT OR IGNORE INTO ref_hits(inviter, visitor, day) VALUES(?,?,?)", (pr[0], user["id"], q_day()))
                db.commit()
        return 200, {"ok": True, "admin": admin, "partner_joined": pj.get("name") if pj.get("ok") else None,
                     "partner_gift": pj.get("gift") if pj.get("ok") else None}
    if not (start.startswith("ref_") or start.startswith("rr_") or start.startswith("duel_")):
        ad_hit(user["id"], start, is_new)          # v405: an ad link opened the game
        return 200, {"ok": True, "admin": admin}
    with db_lock:
        if start.startswith("duel_"):
            # a duel link thrown into a chat invites too: the one who threw it is the inviter
            d = db.execute("SELECT from_uid FROM duels WHERE id=?", (start[5:21],)).fetchone()
            inviter = d[0] if d else 0
        else:
            inviter = as_int(start.split("_", 1)[1], 0, 10**15)   # v268: Telegram ids are past 10⁹ now — the old cap turned every such inviter into nobody
        # the daily «someone came by your link»: any player but the link's owner, once a day each. v239: a duel challenge
        # thrown into a chat counts too — the quest's hint tells players to send one, and before it silently didn't count
        if inviter and inviter != user["id"]:
            db.execute("INSERT OR IGNORE INTO ref_hits(inviter, visitor, day) VALUES(?,?,?)", (inviter, user["id"], q_day()))
            db.commit()
        # «new» is not only the very first request: the game loads the cloud save before it says hello, and a friend may
        # have pressed /start in the bot first. A newcomer is anyone without an inviter yet, seen for the first time within
        # two days and still below floor 10 — an old player can't be claimed by someone's link.
        me = db.execute("SELECT ref_by, welcomed, room, first_seen FROM players WHERE id=?", (user["id"],)).fetchone()
        fresh = is_new or (me and me[0] is None and not me[1] and (me[2] or 0) < 10 and time.time() - (me[3] or 0) < 2 * 86400)
        if not fresh:
            return 200, {"ok": True, "admin": admin}
        ok = inviter and inviter != user["id"] and db.execute("SELECT 1 FROM players WHERE id=?", (inviter,)).fetchone()
        if not ok:
            return 200, {"ok": True}
        cur = db.execute("UPDATE players SET ref_by=?, welcomed=1 WHERE id=? AND ref_by IS NULL", (inviter, user["id"]))
        if cur.rowcount == 1:
            db.execute("UPDATE players SET skips=skips+? WHERE id=?", (WELCOME["skips"], user["id"]))
            db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (user["id"], 0, "ref-welcome-skips", WELCOME["skips"], time.time()))
            _ecr_add(user["id"], c=WELCOME["cores"], i=1)
        db.commit()
    if cur.rowcount != 1:
        return 200, {"ok": True, "admin": admin}
    log.info("player %s joined by invite from %s", user["id"], inviter)
    return 200, {"ok": True, "welcome": WELCOME}

# ---------------------------------------------------------------- v405: advertising links (only the owner makes them)
# t.me/<bot>?start=<tag> (opens the bot chat) or t.me/<bot>/<app>?startapp=<tag> (opens the game): who came by each ad,
# how many of them are new players, how far those got and what they paid — like a referral, but nobody gets a reward.
db.execute("CREATE TABLE IF NOT EXISTS ad_links(tag TEXT PRIMARY KEY, note TEXT DEFAULT '', created REAL DEFAULT 0)")
db.execute("CREATE TABLE IF NOT EXISTS ad_hits(tag TEXT, uid BIGINT, ts REAL DEFAULT 0, fresh INTEGER DEFAULT 0, PRIMARY KEY(tag, uid))")
db.commit()
AD_TAG_RE = re.compile(r"^[A-Za-z0-9_-]{2,40}$")
AD_RESERVED = ("ref_", "rr_", "rg_", "duel_", "p_", "mb", "cl_", "gr_", "wb", "cw", "raid", "boss", "gf_", "nft")
_ad_tags = {"t": 0, "s": set()}

def ad_tags():
    if time.time() - _ad_tags["t"] > 30:
        with db_lock:
            _ad_tags["s"] = {r[0] for r in db.execute("SELECT tag FROM ad_links").fetchall()}
        _ad_tags["t"] = time.time()
    return _ad_tags["s"]

def ad_hit(uid, tag, is_new):
    """Somebody opened an ad link. «New» is the same test as for a friend: first seen within two days, below floor 10."""
    if not tag or tag not in ad_tags():
        return False
    with db_lock:
        me = db.execute("SELECT room, first_seen FROM players WHERE id=?", (uid,)).fetchone()
        fresh = 1 if is_new or (me and (me[0] or 0) < 10 and time.time() - (me[1] or 0) < 2 * 86400) else 0
        cur = db.execute("INSERT OR IGNORE INTO ad_hits(tag, uid, ts, fresh) VALUES(?,?,?,?)", (tag, uid, time.time(), fresh))
        db.commit()
    if cur.rowcount == 1:
        log.info("ad %s: player %s came (new=%s)", tag, uid, fresh)
    return True

def ad_link_pair(tag):
    return {"bot": f"https://t.me/{BOT_USERNAME}?start={tag}" if BOT_USERNAME else "", "app": app_link(tag) if BOT_USERNAME else ""}

def admin_slice(user):
    """v413: the owner's «срез»: money per player, payers, funnel, retention and where players came from.
    Counted only when the owner asks (one pass over the tables, nothing kept)."""
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    now = time.time()
    today = int((now + AC_TZ_S) // 86400)
    with db_lock:
        P = {r[0]: {"fs": r[1] or 0, "seen": r[2] or 0, "room": r[3] or 0, "ref": r[4]}
             for r in db.execute("SELECT id, first_seen, seen, room, ref_by FROM players").fetchall() if r[0] not in ADMIN_IDS and r[0] > 0}
        pays = db.execute("SELECT uid, delta, what, ts FROM star_ledger WHERE what IN ('topup','refund')").fetchall()
        act = set(db.execute("SELECT day, uid FROM act WHERE day>=?", (today - 70,)).fetchall())
        part = {r[0]: r[1] for r in db.execute("SELECT ref, partner FROM partner_refs").fetchall()}
        ads = {}
        for tag, uid, ts in db.execute("SELECT tag, uid, ts FROM ad_hits WHERE fresh=1 ORDER BY ts").fetchall():
            ads.setdefault(uid, tag)
    rev, rev7, rev30, buys, spent = 0, 0, 0, 0, {}
    for uid, d, what, ts in pays:
        if uid not in P:
            continue
        d = int(d or 0)
        rev += d
        rev7 += d if now - (ts or 0) < 7 * 86400 else 0
        rev30 += d if now - (ts or 0) < 30 * 86400 else 0
        if what == "topup":
            buys += 1
        spent[uid] = spent.get(uid, 0) + d
    payers = [u for u, v in spent.items() if v > 0]
    n = len(P)
    started = [u for u, x in P.items() if x["room"] > 0]
    r2 = lambda a, b: round(a / b, 2) if b else 0
    money = {"rev": rev, "rev7": rev7, "rev30": rev30, "payers": len(payers), "buys": buys,
             "arpu": r2(rev, n), "arpu_started": r2(rev, len(started)), "arppu": r2(rev, len(payers)), "check": r2(rev, buys),
             "buys_per_payer": r2(buys, len(payers)), "pay_share": r2(100 * len(payers), n), "pay_share_started": r2(100 * len(payers), len(started)),
             "top": sorted(spent.values(), reverse=True)[:5]}
    funnel = {"all": n, "r1": len(started), "r10": sum(1 for x in P.values() if x["room"] >= 10),
              "r50": sum(1 for x in P.values() if x["room"] >= 50), "r100": sum(1 for x in P.values() if x["room"] >= 100),
              "r300": sum(1 for x in P.values() if x["room"] >= 300), "paid": len(payers)}
    act_days = {}
    for d, u in act:
        act_days.setdefault(u, set()).add(d)
    ret = {}
    for k in (1, 7, 30):
        coh = [u for u, x in P.items() if x["fs"] and int((x["fs"] + AC_TZ_S) // 86400) + k <= today and int((x["fs"] + AC_TZ_S) // 86400) >= today - 70]
        back = sum(1 for u in coh if int((P[u]["fs"] + AC_TZ_S) // 86400) + k in act_days.get(u, ()))
        ret[f"d{k}"] = {"n": len(coh), "back": back, "pct": r2(100 * back, len(coh))}
    dau = sum(1 for d, u in act if d == today and u in P)
    wau = len({u for d, u in act if d > today - 7 and u in P})
    mau = len({u for d, u in act if d > today - 30 and u in P})
    new1 = sum(1 for x in P.values() if now - x["fs"] < 86400)
    new7 = sum(1 for x in P.values() if now - x["fs"] < 7 * 86400)
    src = {}
    for u, x in P.items():
        k = ("ad:" + ads[u]) if u in ads else "partner" if u in part else "friend" if x["ref"] else "self"
        s_ = src.setdefault(k, {"n": 0, "r1": 0, "r10": 0, "payers": 0, "stars": 0, "new7": 0})
        s_["n"] += 1
        s_["r1"] += 1 if x["room"] > 0 else 0
        s_["r10"] += 1 if x["room"] >= 10 else 0
        s_["new7"] += 1 if now - x["fs"] < 7 * 86400 else 0
        if spent.get(u, 0) > 0:
            s_["payers"] += 1
            s_["stars"] += spent[u]
    days = []
    for i in range(13, -1, -1):
        d = today - i
        t0 = d * 86400 - AC_TZ_S
        days.append({"d": time.strftime("%d.%m", time.gmtime(t0 + AC_TZ_S)),
                     "new": sum(1 for x in P.values() if t0 <= x["fs"] < t0 + 86400),
                     "dau": sum(1 for dd, u in act if dd == d and u in P),
                     "stars": sum(int(dl or 0) for u, dl, w, ts in pays if u in P and t0 <= (ts or 0) < t0 + 86400)})
    return 200, {"ok": True, "at": now, "money": money, "funnel": funnel, "ret": ret,
                 "active": {"dau": dau, "wau": wau, "mau": mau, "new1": new1, "new7": new7, "online": online_now(120)},
                 "src": src, "days": days}

def admin_ads(user):
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    out = []
    with db_lock:
        for tag, note, created in db.execute("SELECT tag, note, created FROM ad_links ORDER BY created DESC").fetchall():
            hits = db.execute("SELECT COUNT(*), COALESCE(SUM(fresh),0) FROM ad_hits WHERE tag=?", (tag,)).fetchone()
            rooms = [r[0] or 0 for r in db.execute("SELECT p.room FROM ad_hits h JOIN players p ON p.id=h.uid WHERE h.tag=? AND h.fresh=1", (tag,)).fetchall()]
            paid = db.execute("SELECT COUNT(DISTINCT l.uid), COALESCE(SUM(l.delta),0) FROM star_ledger l JOIN ad_hits h ON h.uid=l.uid "
                              "WHERE h.tag=? AND h.fresh=1 AND l.what='topup' AND l.ts>=h.ts", (tag,)).fetchone()
            d1 = db.execute("SELECT COUNT(*) FROM ad_hits WHERE tag=? AND ts>=?", (tag, time.time() - 86400)).fetchone()[0]
            out.append({"tag": tag, "note": note or "", "created": created, "links": ad_link_pair(tag),
                        "hits": hits[0], "fresh": int(hits[1] or 0), "day": d1,
                        "r10": sum(1 for x in rooms if x >= 10), "r30": sum(1 for x in rooms if x >= 30),
                        "r100": sum(1 for x in rooms if x >= 100), "payers": paid[0] or 0, "stars": int(paid[1] or 0)})
    return 200, {"ok": True, "ads": out}

def admin_ads_set(user, body):
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    tag = str(body.get("tag") or "").strip()
    if body.get("act") == "del":
        with db_lock:
            db.execute("DELETE FROM ad_links WHERE tag=?", (tag,))
            db.commit()
        _ad_tags["t"] = 0
        return admin_ads(user)
    if not AD_TAG_RE.match(tag):
        return 400, {"ok": False, "reason": "Метка: 2–40 знаков, латиница, цифры, _ и -"}
    if tag.lower().startswith(AD_RESERVED):
        return 400, {"ok": False, "reason": "Такое начало занято игрой — выбери другую метку"}
    with db_lock:
        db.execute("INSERT OR IGNORE INTO ad_links(tag, note, created) VALUES(?,?,?)", (tag, str(body.get("note") or "")[:80], time.time()))
        db.commit()
    _ad_tags["t"] = 0
    return admin_ads(user)

def _ref_trusted(fid):
    """Caller holds db_lock. v257: a friend brings the inviter rewards only for floors climbed honestly: the server never
    refused one of his saves, and the anti-cheat neither holds him under suspicion nor has him hidden (the owner's
    «Оправдать» makes him count again)."""
    if _kv_get(f"refused:{fid}", ""):
        return False
    r = db.execute("SELECT status FROM ac_flags WHERE uid=?", (fid,)).fetchone()
    return not r or r[0] == "cleared"

def ref_state(uid):
    rows = db.execute("SELECT id, name, room, ref_paid, ref_old FROM players WHERE ref_by=? ORDER BY room DESC LIMIT 100", (uid,)).fetchall()
    friends, skips, cores, gold, dust = [], 0, 0, 0, 0
    for fid, name, room, paid, oldn in rows:
        ok = _ref_trusted(fid)
        friends.append((fid, name, room, paid, ok))
        if not ok:
            continue
        for i, (need, k_, c, g, d) in enumerate(REF_STEPS):
            if need > (room or 0):
                break
            if i >= (paid or 0):
                skips += REF_SKIPS_OLD[i] if i < (oldn or 0) else k_
                cores += c
                gold += g
                dust += d
    return friends, skips, cores, gold, dust

def ref_info(user):
    with db_lock:
        friends, skips, cores, gold, dust = ref_state(user["id"])
    def nxt(room):
        for st in REF_STEPS:
            if st[0] > (room or 0):
                return st[0]
        return 0
    return 200, {"friends": [{"name": n, "room": r, "hold": 0 if ok else 1, "done": sum(1 for st in REF_STEPS if st[0] <= (r or 0)),
                              "next": nxt(r)} for _f, n, r, _p, ok in friends],
                 "claimable": {"skips": skips, "cores": cores, "gold": gold, "dust": dust},
                 "steps": [list(st) for st in REF_STEPS[:12]]}

def ref_claim(user):
    with db_lock:
        friends, skips, cores, gold, dust = ref_state(user["id"])
        for fid, _n, room, paid, ok in friends:
            if not ok:
                continue
            reached = sum(1 for st in REF_STEPS if (room or 0) >= st[0])
            if reached > (paid or 0):
                db.execute("UPDATE players SET ref_paid=? WHERE id=?", (reached, fid))
        db.commit()
        if skips:
            db.execute("UPDATE players SET skips=skips+? WHERE id=?", (skips, user["id"]))
            db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (user["id"], 0, "ref-skips", skips, time.time()))
        if cores or gold or dust:
            _ecr_add(user["id"], g=gold, c=cores, d=dust)
        db.commit()
    return 200, {"skips": skips, "cores": cores, "gold": gold, "dust": dust}

# ---------------------------------------------------------------- chat raid
# Two kinds: the weekly boss of a group chat (key = chat_instance) and an admin's event (key 'g<chat id>', week -1, /boss).
# try_dmg(room) is what an average hero of that floor deals in one 40-second try (measured in the game's balance sim).
# The boss starts at 3 tries of the host's floor and each new fighter adds 2 tries of their own floor, so a chat of N players
# needs about two thirds of one day's tries. The fight in the game starts with the boss's real HP and ends when it dies.
def _curve(n, a, b, piv=70):
    if n <= piv:
        return 1 + a * n + b * n * n
    v = 1 + a * piv + b * piv * piv
    k = (a + 2 * b * piv) * piv / v
    return v * (n / piv) ** k

def try_dmg(room):
    r = max(1, room)
    return int(_curve(r - 1, 0.24, 0.006) * (500 + 4 * r))

def raid_key(fields, given):
    """An admin's event ('g<chat id>') when it exists; otherwise the group the game was opened from (signed by Telegram)."""
    given = str(given or "")
    if given.startswith("g"):
        ev = db.execute("SELECT ends, closed FROM raid_events WHERE ci=?", (given,)).fetchone()
        # only a running event: once it is over the bot has posted the results and the chat's own raid is back
        if ev and not ev[1] and ev[0] > time.time():
            gi = fields.get("chat_instance") if fields.get("chat_type") in ("group", "supergroup") else None
            if gi:
                db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", ("ev:" + gi, given))
            return given, -1
    inst = fields.get("chat_instance") if fields.get("chat_type") in ("group", "supergroup") else None
    if inst:
        # a group that has an admin's event: opened from that group, the game goes straight to its event
        m = db.execute("SELECT v FROM kv WHERE k=?", ("ev:" + inst,)).fetchone()
        if m:
            ev = db.execute("SELECT ends, closed FROM raid_events WHERE ci=?", (m[0],)).fetchone()
            if ev and not ev[1] and ev[0] > time.time():
                return m[0], -1
        # a group without an admin's /boss has no boss at all: only chat admins call one
        return None, "noboss"
    return None, None

def chat_label(ci, uid=None):
    """Telegram does not tell a Mini App the group's name; events know their chat, plain raids get a stable number."""
    ev = db.execute("SELECT title FROM raid_events WHERE ci=?", (ci,)).fetchone()
    if ev and ev[0]:
        return ev[0]
    n = db.execute("SELECT rowid FROM raid_chats WHERE ci=?", (ci,)).fetchone()
    if not n:
        db.execute("INSERT OR IGNORE INTO raid_chats(ci) VALUES(?)", (ci,))
        n = db.execute("SELECT rowid FROM raid_chats WHERE ci=?", (ci,)).fetchone()
    return f"Чат №{n[0]}"

def raid_view(ci, week, uid):
    """The Ash King is immortal: the view is the damage race of this chat."""
    ev = db.execute("SELECT ends, closed, lvl FROM raid_events WHERE ci=?", (ci,)).fetchone() if week == -1 else None
    top = db.execute("""SELECT h.uid, p.name, h.dmg FROM raid_hits h LEFT JOIN players p ON p.id=h.uid
                        WHERE h.ci=? AND h.week=? AND h.dmg>0 ORDER BY h.dmg DESC LIMIT 10""", (ci, week)).fetchall()
    me = db.execute("SELECT dmg FROM raid_hits WHERE ci=? AND week=? AND uid=?", (ci, week, uid)).fetchone()
    my = me[0] if me else 0
    rank = None
    if my > 0:
        rank = 1 + db.execute("SELECT COUNT(*) FROM raid_hits WHERE ci=? AND week=? AND dmg>?", (ci, week, my)).fetchone()[0]
    tot = db.execute("SELECT COALESCE(SUM(dmg),0) FROM raid_hits WHERE ci=? AND week=?", (ci, week)).fetchone()[0]
    t = db.execute("SELECT n FROM raid_tries_c WHERE uid=? AND ci=? AND day=?", (uid, ci, q_day())).fetchone()
    boss = raid_boss_of(ci, week)
    return {"name": RAID_BOSSES[boss][0], "boss": boss, "event": 1 if ev else 0, "immortal": 1, "total": tot, "chat": chat_label(ci),
            "me": {"dmg": my, "rank": rank, "tries": t[0] if t else 0},
            "top": [{"name": n or "Игрок", "dmg": d, "me": u == uid} for u, n, d in top],
            "over": bool(ev) and (ev[1] or ev[0] < time.time()),
            "endsAt": int(ev[0] * 1000) if ev else week_end_ms(week)}

def _player_room(uid):
    return (db.execute("SELECT room FROM players WHERE id=?", (uid,)).fetchone() or (0,))[0]

def raid_get(user, fields, given):
    with db_lock:
        ci, week = raid_key(fields, given)
        if not ci:
            if week == "noboss":
                return 200, {"noboss": 1}
            return 400, {"ok": False, "reason": "open the game from a group chat"}
        v = raid_view(ci, week, user["id"])
        db.commit()
        return 200, v

def raid_join(user, fields, body):
    with db_lock:
        ci, week = raid_key(fields, body.get("ci"))
        if not ci:
            if week == "noboss":
                return 200, {"noboss": 1}
            return 400, {"ok": False, "reason": "open the game from a group chat"}
        chat_label(ci)
        db.execute("INSERT OR IGNORE INTO raid_hits(ci, week, uid, dmg) VALUES(?,?,?,0)", (ci, week, user["id"]))
        db.commit()
        return 200, raid_view(ci, week, user["id"])

def raid_reward(dmg, room, event):
    """Paid right after every try, growing with damage compared to an average hero of that floor."""
    q = min(2.0, dmg / max(1, try_dmg(room)))
    gold = int((120 + room * 18) * q * (1.3 if event else 1))
    return {"gold": gold, "cores": (1 if q >= 0.6 else 0) + (1 if q >= 1.2 else 0)}

RAID_SIM_X = 1.8

def _raid_cap(uid, boss, room):
    """Caller holds db_lock. The most one try of this hero can do to this boss (simulated, cached for the day), or None."""
    global AC_SAVE
    if uid in ADMIN_IDS or not NODE or not boss:
        return None
    sv = _save_of(uid)
    if not sv:
        return 0
    key = f"rcap:{uid}:{q_day()}:{boss}:{room}:{as_int(sv.get('level'), 1, 10**6)}"
    got = _kv_get(key, "")
    if got:
        return as_int(got, 0, 10**15)
    if AC_SAVE is None:
        AC_SAVE = _ACWorker()
    r = AC_SAVE.call({"op": "raidtry", "save": sv, "room": room, "boss": boss}, timeout=5)
    if not r or "dmg" not in r:
        return None
    cap = int(as_int(r["dmg"], 0, 10**15) * RAID_SIM_X) + 1000
    _kv_set(key, str(cap))
    return cap

def raid_hit(user, fields, body):
    now, day = time.time(), q_day()
    with db_lock:
        ci, week = raid_key(fields, body.get("ci"))
        if not ci:
            if week == "noboss":
                return 200, {"noboss": 1}
            return 400, {"ok": False, "reason": "open the game from a group chat"}
        v = raid_view(ci, week, user["id"])
        if v["over"]:
            return 200, dict(v, counted=0, why="over")
        # three tries a day in every chat separately
        t = db.execute("SELECT n, last FROM raid_tries_c WHERE uid=? AND ci=? AND day=?", (user["id"], ci, day)).fetchone()
        n, last = t if t else (0, 0)
        if n >= RAID_TRIES:
            return 200, dict(v, counted=0, why="tries")
        if now - last < RAID_MIN_GAP:
            return 429, {"ok": False, "reason": "too soon"}
        db.execute("INSERT OR REPLACE INTO raid_tries_c(uid, ci, day, n, last) VALUES(?,?,?,?,?)", (user["id"], ci, day, n + 1, now))
        room = max(_player_room(user["id"]), 1)
        # one 40 s try can't do more than ~3 average tries of the player's floor: forged numbers are cut
        # strong heroes do many times the average of their floor; only absurd numbers are cut
        dmg = min(as_int(body.get("dmg"), 0, 10**15), 15 * try_dmg(min(max(as_int(body.get("room"), 0, 100000), 1), room + 20)))
        # v430: and never above what the hero the server holds does in one try (the game's engine, ×RAID_SIM_X slack)
        cap = _raid_cap(user["id"], v.get("boss"), min(max(as_int(body.get("room"), 0, 100000), 1), room))
        if cap is not None and dmg > cap:
            log.warning("raid dmg cut for %s: %s -> %s", user["id"], dmg, cap)
            dmg = cap
        why = None
        if is_flagged(user["id"]):
            dmg, why = 0, "review"
        # In PostgreSQL a bare column name in ON CONFLICT DO UPDATE SET is ambiguous
        # (it exists both in the target table and in "excluded"), so the existing row
        # must be referenced by table name: raid_hits.dmg. SQLite accepts the same form.
        db.execute("""INSERT INTO raid_hits(ci, week, uid, dmg) VALUES(?,?,?,?)
                      ON CONFLICT(ci, week, uid) DO UPDATE SET dmg=raid_hits.dmg+excluded.dmg""", (ci, week, user["id"], dmg))
        db.execute("""INSERT INTO raid_stats(uid, ci, dmg, best, hits) VALUES(?,?,?,?,1)
                      ON CONFLICT(uid, ci) DO UPDATE SET dmg=raid_stats.dmg+excluded.dmg, best=MAX(raid_stats.best, excluded.best), hits=raid_stats.hits+1""",
                   (user["id"], ci, dmg, dmg))
        chat_label(ci)
        db.commit()
        v = raid_view(ci, week, user["id"])
    v["reward"] = raid_reward(dmg, room, week == -1)
    v["counted"] = dmg
    if why:
        v["why"] = why
    with db_lock:
        _ecr_add(user["id"], g=v["reward"]["gold"], c=v["reward"]["cores"])
        db.commit()
    return 200, v

def raid_stats(user, given, fields):
    """Every chat this player has fought in: their damage there this week/event and their place."""
    with db_lock:
        here, _w = raid_key(fields, given)
        rows = db.execute("SELECT ci, dmg, best, hits FROM raid_stats WHERE uid=? ORDER BY dmg DESC LIMIT 20", (user["id"],)).fetchall()
        chats, total, best, hits = [], 0, 0, 0
        for ci, dmg, b, h in rows:
            total += dmg; best = max(best, b); hits += h
            wk = -1 if ci.startswith("g") else week_id()
            my = (db.execute("SELECT dmg FROM raid_hits WHERE ci=? AND week=? AND uid=?", (ci, wk, user["id"])).fetchone() or (0,))[0]
            rank = 1 + db.execute("SELECT COUNT(*) FROM raid_hits WHERE ci=? AND week=? AND dmg>?", (ci, wk, my)).fetchone()[0] if my else "—"
            chats.append({"name": chat_label(ci), "dmg": my, "all": dmg, "rank": rank, "here": ci == here})
        db.commit()
    return 200, {"total": total, "best": best, "hits": hits, "chats": chats}

def raid_claim(user, fields, body):
    return 200, {"ok": True}

def html_esc(t):
    return str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def mention(uid, name, username):
    """@username tags the player; without one, a link on the name still notifies them."""
    if username:
        return "@" + html_esc(username)
    return f'<a href="tg://user?id={int(uid)}">{html_esc(name or "Игрок")}</a>'

# ---- the results of a chat boss as a picture: the boss, the chat's total, a podium with the three best (v208)
# public/bot/res_<boss>.png is the background drawn from the game's art (240×168, the pedestals and the crown);
# the names and numbers are written here in the game's own pixel font (public/bot/ember_400.ttf, ember_700.ttf), then ×3.
def _fmt(n):
    return f"{int(n):,}".replace(",", " ")

def results_card(bkey, bname, tot, top, fighters):
    """Returns the URL of the picture, or None (no Pillow, no template): the caption then carries everything."""
    try:
        from PIL import Image, ImageDraw, ImageFont
        base = os.path.join(PUBLIC, "bot")
        im = Image.open(os.path.join(base, f"res_{bkey}.png")).convert("RGB")
        F = lambda w, z: ImageFont.truetype(os.path.join(base, f"ember_{w}.ttf"), z)
        d = ImageDraw.Draw(im)
        d.fontmode = "1"                       # no smoothing: pixels stay pixels when the picture is enlarged
        # the font is drawn at its own pixel size (10 for both weights; 9 breaks the thin one's letters) — big text is the same text doubled
        def text(x, y, t, w, z, col, center=False, maxw=None, big=False):
            f = F(w, z)
            k = 2 if big and d.textlength(t, font=f) * 2 <= (maxw or 999) else 1
            if maxw and d.textlength(t, font=f) * k > maxw:
                while t and d.textlength(t + "…", font=f) > maxw:
                    t = t[:-1]
                t += "…"
            tw = d.textlength(t, font=f)
            if center:
                x -= tw * k / 2
            if k == 1:
                d.text((round(x), y), t, font=f, fill=col)
                return
            lay = Image.new("RGBA", (int(tw) + 2, z + 4), (0, 0, 0, 0))
            ld = ImageDraw.Draw(lay)
            ld.fontmode = "1"
            ld.text((0, 0), t, font=f, fill=col)
            lay = lay.resize((lay.width * 2, lay.height * 2), Image.NEAREST)
            im.paste(lay, (round(x), y), lay)
        text(54, 7, "ИТОГИ БИТВЫ", 700, 10, "#ff9a2e")
        text(54, 19, bname, 700, 10, "#ffffff", maxw=180, big=True)
        text(54, 42, f"Чат нанёс {_fmt(tot)} урона", 400, 10, "#ffd27a", maxw=180)
        text(54, 54, f"Бойцов: {fighters}", 400, 10, "#d8ccff")
        spots = ((120, 98, "#fff3c0", 1), (48, 112, "#ffffff", 2), (192, 120, "#ffe0c0", 3))
        for cx, top_y, col, place in spots:
            row = top[place - 1] if len(top) >= place else None
            name, dmg = (row[1] or (("@" + row[2]) if row[2] else "Игрок"), row[3]) if row else ("—", None)
            text(cx, top_y - 13, name, 700, 10, "#ffffff" if place == 1 else "#e8e0ff", center=True, maxw=100 if place == 1 else 70)
            if dmg is not None:
                dm = _fmt(dmg)
                if d.textlength(dm, font=F(700, 10)) > 58:          # 12 345 678 does not fit a pedestal: 12,3 млн
                    dm = (f"{dmg / 1e9:.1f} млрд" if dmg >= 1e9 else f"{dmg / 1e6:.1f} млн").replace(".", ",")
                text(cx, top_y + 24, dm, 700, 10, col, center=True, maxw=58)
        im = im.resize((im.width * 5, im.height * 5), Image.NEAREST)
        name = "res_" + hashlib.sha256(f"{bkey}{tot}{top}{time.time()}".encode()).hexdigest()[:20] + ".jpg"
        im.save(os.path.join(CARDS, name), "JPEG", quality=95, subsampling=0)
        return WEBAPP_URL + "cards/" + name
    except Exception as e:
        log.info("results card: %s", e)
        return None

def close_event(ci):
    with db_lock:
        ev = db.execute("SELECT chat_id, closed, pin_mid FROM raid_events WHERE ci=?", (ci,)).fetchone()
        if not ev or ev[1]:
            return
        bkey = raid_boss_of(ci, -1)
        bname = RAID_BOSSES[bkey][0]
        db.execute("UPDATE raid_events SET closed=1 WHERE ci=?", (ci,))
        top = db.execute("""SELECT h.uid, p.name, p.username, h.dmg FROM raid_hits h LEFT JOIN players p ON p.id=h.uid
                            WHERE h.ci=? AND h.week=-1 AND h.dmg>0 ORDER BY h.dmg DESC LIMIT 10""", (ci,)).fetchall()
        tot = db.execute("SELECT COALESCE(SUM(dmg),0) FROM raid_hits WHERE ci=? AND week=-1", (ci,)).fetchone()[0]
        fighters = db.execute("SELECT COUNT(*) FROM raid_hits WHERE ci=? AND week=-1 AND dmg>0", (ci,)).fetchone()[0]
        db.commit()
    medal = ("🥇", "🥈", "🥉")
    lines = "\n".join((f"{medal[i]} <b>{mention(u, n, un)}</b> — <b>{d:,}</b>" if i < 3 else f"{i + 1}. {mention(u, n, un)} — {d:,}").replace(",", " ")
                      for i, (u, n, un, d) in enumerate(top)) or "—"
    if ev[2]:
        tg_try("unpinChatMessage", chat_id=ev[0], message_id=ev[2])
    if top:
        u, n, un, d = top[0]
        cap = (f"🏆 <b>Итоги битвы: {html_esc(bname)} уходит!</b>\n\n"
               f"Чемпион чата — {mention(u, n, un)}: <b>{_fmt(d)}</b> урона 👑\n"
               f"Весь чат нанёс <b>{_fmt(tot)}</b> урона, бойцов: {fighters}.\n\n{lines}\n\n"
               f"Спасибо всем за бой! Нового босса призывает админ — /boss")
    else:
        cap = f"🔥 <b>{html_esc(bname)} уходит.</b> В этот раз его никто не ударил — в следующий раз зовите всех!"
    pic = results_card(bkey, bname, tot, top, fighters) if top else None
    r = tg_try("sendPhoto", chat_id=ev[0], photo=pic or bot_card("end_" + bkey), caption=cap[:1024], parse_mode="HTML")
    if not r.get("ok"):
        tg_try("sendMessage", chat_id=ev[0], parse_mode="HTML", text=cap)

def _is_chat_admin(chat_id, uid):
    try:
        return tg("getChatMember", chat_id=chat_id, user_id=uid)["result"]["status"] in ("creator", "administrator")
    except Exception:
        return False

def _boss_btn(chat_id):
    return [{"text": "⚔️ Бить босса", "url": app_link("rg_" + str(chat_id).replace("-", "m"))}]

# pictures for the bot's messages, drawn from the game's art: public/bot/*.jpg (the ?v= makes Telegram take a new picture after a change)
BOT_CARDS_V = "4"
def bot_card(name):
    return WEBAPP_URL + "bot/" + name + ".jpg?v=" + BOT_CARDS_V

def startgroup_link():
    """Add the bot to a group, asked straight away for the right to pin (the group's admin sees the switch already on)."""
    return f"https://t.me/{BOT_USERNAME}?startgroup=boss&admin=pin_messages"

def _boss_running(ci):
    """Caller holds db_lock. Hours left of the running event, or None."""
    old = db.execute("SELECT ends, closed FROM raid_events WHERE ci=?", (ci,)).fetchone()
    if old and not old[1] and old[0] > time.time():
        return max(1, int((old[0] - time.time()) // 3600))
    return None

BOSS_HOURS = ((6, "6 ч"), (12, "12 ч"), (24, "24 ч"), (72, "3 дня"), (168, "7 дней"))

def _boss_menu(chat_id, ci, owner=None):
    """The panel: who is in the chat now, or whom to call. Returns (picture, caption, keyboard).
    v280: the panel belongs to whoever opened it (owner = {"u", "a", "n"}): an admin's panel is pressed by that admin only,
    a player's panel by that player and the admins; calling the boss is still the admins' alone."""
    with db_lock:
        left = _boss_running(ci)
        key = raid_boss_of(ci, -1) if left else ""
    if left:
        return ("boss_" + key, f"🔥 {RAID_BOSSES[key][0]} уже в чате, осталось ~{left} ч.",
                {"inline_keyboard": [_boss_btn(chat_id), [{"text": "⛔ Закончить сейчас", "callback_data": "bs:stop"}]]})
    k = list(RAID_BOSSES)
    bt = [{"text": RAID_BOSSES[b][0], "callback_data": "bs:b:" + b} for b in k] + [{"text": "🎲 Случайный", "callback_data": "bs:b:rnd"}]
    rows = [bt[i:i + 2] for i in range(0, len(bt), 2)]
    if req_off(chat_id):
        rows.append([{"text": "🔔 Разрешить запросы игроков", "callback_data": "bs:on"}])
    if owner and owner.get("a"):
        who = f"Меню открыл админ {html_esc(owner.get('n') or '')} — выбирает только он."
    elif owner:
        who = (f"Меню открыл {html_esc(owner.get('n') or '')}: выбрать босса может он или админ, призывает — админ чата. "
               "Если ты не админ — нажми на босса, и я позову админов.")
    else:
        who = "Призывает админ чата. Если ты не админ — нажми на босса, и я позову админов."
    return ("menu", "👹 <b>Кого призываем в чат?</b>\n\nБосс бессмертен: весь чат бьёт его наперегонки, у каждого 3 попытки в день. "
                    "В конце бот покажет лучших.\n\n" + who,
            {"inline_keyboard": rows})

def _time_rows(b):
    return [[{"text": t, "callback_data": f"bs:t:{b}:{h}"} for h, t in BOSS_HOURS[:3]],
            [{"text": t, "callback_data": f"bs:t:{b}:{h}"} for h, t in BOSS_HOURS[3:]],
            [{"text": "← Назад", "callback_data": "bs:back"}]]

_panel_mid = {}
def _own_key(chat_id, mid):
    return f"bsown:{chat_id}:{mid}"

def send_panel(chat_id, ci, owner=None):
    card, cap, kb = _boss_menu(chat_id, ci, owner)
    old = _panel_mid.pop(chat_id, None)
    if old:
        tg_try("deleteMessage", chat_id=chat_id, message_id=old)
        _kv(_own_key(chat_id, old), delete=True)
    r = tg_try("sendPhoto", chat_id=chat_id, photo=bot_card(card), caption=cap, parse_mode="HTML", reply_markup=kb)
    if not r.get("ok"):
        r = tg_try("sendMessage", chat_id=chat_id, text=cap, parse_mode="HTML", reply_markup=kb)
    mid = (r.get("result") or {}).get("message_id")
    if mid:
        _panel_mid[chat_id] = mid
        if owner:
            _kv(_own_key(chat_id, mid), owner)

def panel_edit(chat_id, mid, card, cap, kb):
    """Turn the panel into another picture and buttons; an old text-only panel is replaced by a new one.
    The panel's owner moves with it to the new message."""
    r = tg_try("editMessageMedia", chat_id=chat_id, message_id=mid, reply_markup=kb,
               media={"type": "photo", "media": bot_card(card), "caption": cap, "parse_mode": "HTML"})
    if r.get("ok") or "not modified" in str(r.get("description", "")):
        return
    tg_try("deleteMessage", chat_id=chat_id, message_id=mid)
    r = tg_try("sendPhoto", chat_id=chat_id, photo=bot_card(card), caption=cap, parse_mode="HTML", reply_markup=kb)
    if not r.get("ok"):
        r = tg_try("sendMessage", chat_id=chat_id, text=cap, parse_mode="HTML", reply_markup=kb)
    new = (r.get("result") or {}).get("message_id")
    own = _kv(_own_key(chat_id, mid))
    if own:
        _kv(_own_key(chat_id, mid), delete=True)
        if new:
            _kv(_own_key(chat_id, new), own)
    if new and _panel_mid.get(chat_id) == mid:
        _panel_mid[chat_id] = new

def _can_pin(chat_id):
    try:
        m = tg("getChatMember", chat_id=chat_id, user_id=BOT_ID)["result"]
        return m.get("status") == "creator" or (m.get("status") == "administrator" and m.get("can_pin_messages"))
    except Exception:
        return False

PIN_ASK = ("📌 Чтобы все в чате получили уведомление о боссе, сделайте меня админом с правом "
           "<b>«Закреплять сообщения»</b>: настройки чата → Администраторы → еБашня. Больше ничего не нужно.")

def start_event(chat, frm, boss, hours):
    chat_id, ci = chat["id"], "g" + str(chat["id"])
    if boss not in RAID_BOSSES:
        boss = random.choice(list(RAID_BOSSES))
    with db_lock:
        if _boss_running(ci):
            return False
        db.execute("DELETE FROM raid_hits WHERE ci=? AND week=-1", (ci,))
        # (tries are per player, per chat, per day: a new boss does not give them back — calling and ending bosses is no way to farm)
        db.execute("INSERT OR REPLACE INTO raid_events(ci, chat_id, by_uid, ends, lvl, closed, title, boss, pin_mid) VALUES(?,?,?,?,?,0,?,?,NULL)",
                   (ci, chat_id, frm.get("id"), time.time() + hours * 3600, 1, (chat.get("title") or "Ивент чата")[:40], boss))
        db.commit()
    req_clear(chat_id)
    _panel_mid.pop(chat_id, None)
    dur = dict(BOSS_HOURS).get(hours, f"{hours} ч")
    cap = (f"🔥 <b>{html_esc(display_name(frm))} призывает {html_esc(RAID_BOSSES[boss][1])} на {dur}!</b>\n\n"
           f"Он бессмертен: кто набьёт больше урона? У каждого 3 попытки в день по 40 секунд, награда — сразу после каждого боя. "
           f"В конце бот покажет лучших.\n\n👇 Жми «Бить босса» — игра откроется сразу у этого босса.")
    kb = {"inline_keyboard": [_boss_btn(chat_id)]}
    r = tg_try("sendPhoto", chat_id=chat_id, photo=bot_card("boss_" + boss), caption=cap, parse_mode="HTML", reply_markup=kb)
    if not r.get("ok"):
        r = tg_try("sendMessage", chat_id=chat_id, text=cap, parse_mode="HTML", reply_markup=kb)
    mid = (r.get("result") or {}).get("message_id")
    # pinned with a notification: everyone in the chat hears that the boss has come
    if mid:
        p = tg_try("pinChatMessage", chat_id=chat_id, message_id=mid, disable_notification=False)
        if p.get("ok"):
            with db_lock:
                db.execute("UPDATE raid_events SET pin_mid=? WHERE ci=?", (mid, ci))
                db.commit()
        else:
            tg_try("sendMessage", chat_id=chat_id, text=PIN_ASK, parse_mode="HTML")
    return True

# Requests of players who are not admins. Not to turn into spam:
#  - a chat has at most one open request; another player's press only adds them to it (the message is edited, nobody is pinged again);
#  - a new request at most every 3 hours per chat, and one per player per day;
#  - the request disappears when an admin calls a boss, or after 6 hours;
#  - the admins can switch requests off with one button (and on again in the panel).
REQ_LIFE, REQ_GAP, REQ_USER_GAP = 6 * 3600, 3 * 3600, 24 * 3600
def _kv(k, v=None, delete=False):
    with db_lock:
        if delete:
            db.execute("DELETE FROM kv WHERE k=?", (k,)); db.commit(); return None
        if v is None:
            r = db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
            try:
                return json.loads(r[0]) if r else None
            except ValueError:
                return None
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (k, json.dumps(v, ensure_ascii=False))); db.commit()

def req_off(chat_id):
    return bool(_kv(f"bsoff:{chat_id}"))

def req_clear(chat_id):
    """An admin answered (or the request grew old): the request message goes away."""
    q = _kv(f"bsreq:{chat_id}")
    if q:
        if q.get("mid"):
            tg_try("deleteMessage", chat_id=chat_id, message_id=q["mid"])
        _kv(f"bsreq:{chat_id}", delete=True)

def _req_caption(q):
    n = len(q["who"])
    names = ", ".join(html_esc(x) for x in q["names"][:5]) + (f" и ещё {n - 5}" if n > 5 else "")
    bname = RAID_BOSSES[q["boss"]][1] if q["boss"] in RAID_BOSSES else "босса"
    return (f"🙋 <b>Игроки просят призвать в чат {html_esc(bname)}</b>\n"
            f"Хотят: {names}" + (f" ({n})" if n > 1 else "") + "\n\n"
            f"{q.get('ping') or 'Админы'}, выберите, на сколько его позвать — или нажмите «Не просить», чтобы запросы больше не приходили.")

def ask_admins(chat_id, frm, boss):
    """A player who is not an admin pressed a boss. Returns the line for the player's pop-up."""
    if req_off(chat_id):
        return "Админы этого чата отключили запросы. Попроси их призвать босса самих."
    now, uid = time.time(), frm.get("id")
    q = _kv(f"bsreq:{chat_id}")
    if q and now - q.get("ts", 0) > REQ_LIFE:
        req_clear(chat_id); q = None
    if q:
        if uid in q["who"]:
            return "Ты уже в запросе — ждём админов."
        q["who"].append(uid); q["names"].append(display_name(frm))
        _kv(f"bsreq:{chat_id}", q)
        tg_try("editMessageCaption", chat_id=chat_id, message_id=q["mid"], caption=_req_caption(q), parse_mode="HTML",
               reply_markup=_req_kb(q["boss"]))
        return f"Добавил тебя к запросу — уже {len(q['who'])} хотят босса."
    last = _kv(f"bslast:{chat_id}") or {}
    if now - last.get("ts", 0) < REQ_GAP:
        return "Запрос в этом чате уже был недавно. Попробуй позже или попроси админа."
    if now - (last.get("u") or {}).get(str(uid), 0) < REQ_USER_GAP:
        return "Ты уже просил сегодня. Новый запрос — завтра."
    try:
        adm = [m["user"] for m in tg("getChatAdministrators", chat_id=chat_id)["result"] if not m["user"].get("is_bot")][:5]
    except Exception:
        adm = []
    q = {"boss": boss if boss in RAID_BOSSES or boss == "rnd" else "rnd", "who": [uid], "names": [display_name(frm)], "ts": now,
         "ping": " ".join(mention(a["id"], a.get("first_name") or "админ", a.get("username")) for a in adm)}
    card = "boss_" + q["boss"] if q["boss"] in RAID_BOSSES else "menu"
    r = tg_try("sendPhoto", chat_id=chat_id, photo=bot_card(card), caption=_req_caption(q), parse_mode="HTML", reply_markup=_req_kb(q["boss"]))
    if not r.get("ok"):
        r = tg_try("sendMessage", chat_id=chat_id, text=_req_caption(q), parse_mode="HTML", reply_markup=_req_kb(q["boss"]))
    q["mid"] = (r.get("result") or {}).get("message_id")
    _kv(f"bsreq:{chat_id}", q)
    us = {k: v for k, v in (last.get("u") or {}).items() if now - v < REQ_USER_GAP}
    us[str(uid)] = now
    _kv(f"bslast:{chat_id}", {"ts": now, "u": us})
    return "Призывает админ чата — я позвал админов 👇"

def _req_kb(boss):
    rows = _time_rows(boss)[:2]
    return {"inline_keyboard": rows + [[{"text": "🔕 Не просить", "callback_data": "bs:off"}]]}

_panel_at = {}
def boss_command(msg):
    """/boss in a group (or the bot's own /start boss when it is added): the panel with pictures.
    Anyone can open it; the buttons call the boss for an admin, and call the admins for anyone else.
    The old typed form still works for admins: «/boss 12 дерув», «/boss стоп»."""
    chat, frm = msg["chat"], msg.get("from") or {}
    chat_id, ci = chat["id"], "g" + str(chat["id"])
    words = [w.lower() for w in (msg.get("text") or "").split()[1:] if w.lower() not in ("boss", "raid")]
    adm = _is_chat_admin(chat_id, frm.get("id"))
    if words and adm:
        if any(w in ("стоп", "stop", "конец", "end") for w in words):
            with db_lock:
                run = db.execute("SELECT 1 FROM raid_events WHERE ci=? AND closed=0", (ci,)).fetchone()
            if run:
                close_event(ci)
                return
        else:
            hours, boss = 24, None
            for w in words:
                if w.isdigit():
                    hours = max(1, min(168, int(w)))
                else:
                    boss = next((k for k, v in RAID_BOSSES.items() if any(w.startswith(x) for x in v[2])), boss)
            if start_event(chat, frm, boss or "rnd", hours):
                return
    gap = 20 if adm else 600   # anyone may open the panel, but not flood the chat with it
    if time.time() - _panel_at.get(chat_id, 0) < gap:
        return
    _panel_at[chat_id] = time.time()
    send_panel(chat_id, ci, {"u": frm.get("id"), "a": 1 if adm else 0, "n": display_name(frm)[:40]})

def boss_callback(cq):
    """The buttons of the panel: bs:b:<boss> → the time, bs:t:<boss>:<hours> → the boss comes, bs:stop, bs:back."""
    m = cq.get("message") or {}
    chat, frm = m.get("chat") or {}, cq.get("from") or {}
    chat_id, mid, ci = chat.get("id"), m.get("message_id"), "g" + str(chat.get("id"))
    parts = (cq.get("data") or "").split(":")
    adm = _is_chat_admin(chat_id, frm.get("id"))
    own = _kv(_own_key(chat_id, mid)) if chat_id and mid else None
    if own and frm.get("id") != own.get("u") and (own.get("a") or not adm):
        nm = own.get("n") or "другой игрок"
        line = (f"Это меню открыл админ {nm} — выбирает только он. Своё меню: /boss" if own.get("a")
                else f"Это меню открыл {nm}: выбрать босса может он или админ. Своё меню: /boss")
        tg_try("answerCallbackQuery", callback_query_id=cq["id"], text=line[:200], show_alert=True)
        return
    if not adm:
        if parts[1] in ("b", "t"):
            line = ask_admins(chat_id, frm, parts[2] if len(parts) > 2 else "rnd")
        else:
            line = "Эта кнопка — для админов чата."
        tg_try("answerCallbackQuery", callback_query_id=cq["id"], text=line, show_alert=True)
        return
    if parts[1] == "off":
        _kv(f"bsoff:{chat_id}", 1)
        req_clear(chat_id)
        tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Запросы игроков отключены. Включить — в панели /boss.", show_alert=True)
        return
    if parts[1] == "on":
        _kv(f"bsoff:{chat_id}", delete=True)
        tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Игроки снова могут просить босса")
        card, cap, kb = _boss_menu(chat_id, ci, own)
        panel_edit(chat_id, mid, card, cap, kb)
        return
    if parts[1] == "b":
        b = parts[2]
        name = "Случайный босс" if b == "rnd" else RAID_BOSSES.get(b, ("?",))[0]
        tg_try("answerCallbackQuery", callback_query_id=cq["id"])
        panel_edit(chat_id, mid, "menu" if b == "rnd" else "boss_" + b, f"👹 <b>{html_esc(name)}</b>. На сколько призываем?", {"inline_keyboard": _time_rows(b)})
        return
    if parts[1] == "t":
        hours = as_int(parts[3], 1, 168)      # (before v208 this read «at least 24»: 6 and 12 hours became a day)
        ok = start_event(chat, frm, parts[2], hours)
        tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Босс призван!" if ok else "Босс уже в чате")
        tg_try("deleteMessage", chat_id=chat_id, message_id=mid)
        _kv(_own_key(chat_id, mid), delete=True)
        if not ok:
            send_panel(chat_id, ci)
        return
    if parts[1] == "stop":
        tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Босс уходит")
        tg_try("deleteMessage", chat_id=chat_id, message_id=mid)
        _kv(_own_key(chat_id, mid), delete=True)
        close_event(ci)
        return
    tg_try("answerCallbackQuery", callback_query_id=cq["id"])
    card, cap, kb = _boss_menu(chat_id, ci, own)
    panel_edit(chat_id, mid, card, cap, kb)

def bot_joined(msg):
    """The bot was added to a group: hello, the right to pin (so everyone hears about the boss), and the panel straight away."""
    chat_id = msg["chat"]["id"]
    text = ("Привет! Я еБашня 🔥\n\nАдмины чата могут призвать сюда общего босса — весь чат бьёт его наперегонки, "
            "а я покажу лучших. Выбирай босса прямо здесь 👇")
    if not _can_pin(chat_id):
        text += "\n\n" + PIN_ASK
    tg_try("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML")
    _panel_at[chat_id] = time.time()
    send_panel(chat_id, "g" + str(chat_id))

def bot_rights(upd):
    """my_chat_member: the bot was made an admin with the right to pin — say thanks once."""
    ch, new, old = upd.get("chat") or {}, upd.get("new_chat_member") or {}, upd.get("old_chat_member") or {}
    if ch.get("type") not in ("group", "supergroup"):
        return
    could = old.get("status") == "creator" or (old.get("status") == "administrator" and old.get("can_pin_messages"))
    can = new.get("status") == "administrator" and new.get("can_pin_messages")
    if can and not could:
        tg_try("sendMessage", chat_id=ch["id"], text="📌 Спасибо! Теперь буду закреплять босса — весь чат получит уведомление, когда он придёт.")

# ---------------------------------------------------------------- admin notice shown to everyone above the room
REST_DEFAULT = 180            # v233: seconds of rest after a fight until the owner sets another value in the admin panel (v354: 3 min, was 5)
def rest_seconds():
    """Caller may or may not hold db_lock: reads only."""
    r = db.execute("SELECT v FROM kv WHERE k='rest_s'").fetchone()
    try:
        return max(0, min(86400, int(r[0]))) if r else REST_DEFAULT
    except (ValueError, TypeError):
        return REST_DEFAULT

def cls_locked():
    """v317: the owner can shut class changes for everyone (an end-of-season «best of each class» needs fixed classes)"""
    r = db.execute("SELECT v FROM kv WHERE k='cls_lock'").fetchone()
    return bool(r and r[0] == "1")

def cls_lock_set(user, body):
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    on = bool(body.get("on"))
    with db_lock:
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('cls_lock', ?)", ("1" if on else "0",))
        db.commit()
    log.info("class change %s by %s", "LOCKED" if on else "open", user["id"])
    return 200, {"ok": True, "on": on}

# ---------------------------------------------------------------- v354: the owner can shut the game for everyone
# kv gate='1' — the game answers only the owner (ADMIN_IDS) and those he let in: kv gate_ids = {uid: {"n": name, "t": when}}.
# He lets people in by id or hero name in the admin panel, or sends them the pass link (start param gt_<token>): whoever
# opens the game through it is let in. A new token makes old links useless. Opening the gate again lets everyone in;
# the list stays for the next time.
def gate_closed():
    return _kv_get("gate", "0") == "1"

def _gate_ids():
    try:
        d = json.loads(_kv_get("gate_ids", "{}") or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}

def _gate_token():
    t = _kv_get("gate_tok", "")
    if not t:
        t = secrets.token_urlsafe(9).replace("-", "x").replace("_", "y")
        _kv_set("gate_tok", t)
        db.commit()
    return t

# v384: a full ban — the person cannot use the game at all (every request answers 423 «ban»), and he is hidden as with «Скрыть».
# Kept in kv 'bans' = {uid: {"n": name, "t": when, "by": admin, "why": text}} and in memory: checked on every request without a query.
_BANS = None
_GATE_C = [0.0, False]          # the gate's state, read at most once in 3 s (it was a locked query on every request)
_GATE_R = [False]               # v450: a refresh is already in flight — everyone else uses the last known state, never queues

def _bans():
    global _BANS
    if _BANS is None:
        try:
            d = json.loads(_kv_get("bans", "{}") or "{}")
            _BANS = d if isinstance(d, dict) else {}
        except ValueError:
            _BANS = {}
    return _BANS

def is_banned(uid):
    return uid not in ADMIN_IDS and str(uid) in (_BANS if _BANS is not None else {})

def _gate_closed_fast():
    """The gate's state from memory. The writer thread keeps it fresh (v450: the fight permit and every read no longer
    queue on db_lock for it); a request only refreshes it itself when the cache has gone stale — and even then a single
    request does the read while the others keep going with the last known state."""
    now = time.time()
    if now - _GATE_C[0] <= 3 or _GATE_R[0]:
        return _GATE_C[1]
    _GATE_R[0] = True
    try:
        with db_lock:
            _GATE_C[1] = gate_closed()
            _GATE_C[0] = time.time()
    finally:
        _GATE_R[0] = False
    return _GATE_C[1]

def gate_pass(u, fields):
    """True when this user may use the game now. Caller does not hold db_lock."""
    uid = u["id"]
    if uid in ADMIN_IDS:
        return True
    if is_banned(uid):
        return False
    if not _gate_closed_fast():
        return True
    with db_lock:
        if not gate_closed():
            return True
        ids = _gate_ids()
        if str(uid) in ids:
            return True
        sp = str((fields or {}).get("start_param") or "")
        if sp.startswith("gt_") and sp[3:] and sp[3:] == _kv_get("gate_tok", ""):
            ids[str(uid)] = {"n": (u.get("first_name") or u.get("username") or "")[:40], "t": int(time.time()), "via": "link"}
            _kv_set("gate_ids", json.dumps(ids))
            db.commit()
            log.info("gate: %s let in by the pass link", uid)
            return True
    return False

def _gate_list():
    ids = _gate_ids()
    out = []
    for k, v in sorted(ids.items(), key=lambda kv: -int((kv[1] or {}).get("t", 0))):
        r = db.execute("SELECT name, room FROM players WHERE id=?", (as_int(k, 0, 10**15),)).fetchone()
        out.append({"id": k, "name": (r[0] if r and r[0] else (v or {}).get("n", "")), "room": (r[1] if r else 0) or 0, "via": (v or {}).get("via", "")})
    return out

def gate_get(u, fields):
    ok = gate_pass(u, fields)
    with db_lock:
        closed = gate_closed()
        if u["id"] not in ADMIN_IDS:
            if is_banned(u["id"]):
                return 200, {"closed": True, "ok": False, "banned": True, "admin": 0}
            return 200, {"closed": closed, "ok": ok, "admin": 0}
        return 200, {"closed": closed, "ok": True, "admin": 1, "list": _gate_list(), "link": app_link("gt_" + _gate_token()), "bans": ban_list()}

def gate_set(u, body):
    """the owner's switch and his list: {on} | {add: id or hero name} | {del: id} | {newlink: 1}"""
    if u["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    with db_lock:
        ids = _gate_ids()
        if "on" in body:
            _kv_set("gate", "1" if body.get("on") else "0")
            _GATE_C[1], _GATE_C[0] = bool(body.get("on")), time.time()   # v450: the toggle is reflected at once, no request refresh needed
            log.info("gate %s by %s", "CLOSED" if body.get("on") else "opened", u["id"])
        if body.get("add") not in (None, ""):
            a = str(body.get("add")).strip().lstrip("@")
            # v361: @username from Telegram first (as the admin's player search does), then a numeric id, then the hero's name
            f = find_player(a)
            r = (f[0], f[1]) if f else None
            if not r and a.isdigit():
                r = (int(a), "")
            if not r:
                r = db.execute("SELECT id, name FROM players WHERE LOWER(name)=LOWER(?) ORDER BY room DESC LIMIT 1", (a,)).fetchone()
            if not r:
                return 200, {"ok": False, "reason": "не нашёл: этот человек ещё ни разу не открывал игру. Пришли ему пропуск-ссылку — по ней он войдёт сам"}
            ids[str(r[0])] = {"n": r[1] or "", "t": int(time.time()), "via": "admin"}
        if body.get("del") not in (None, ""):
            ids.pop(str(body.get("del")), None)
        if body.get("newlink"):
            _kv_set("gate_tok", secrets.token_urlsafe(9).replace("-", "x").replace("_", "y"))
        _kv_set("gate_ids", json.dumps(ids))
        db.commit()
        out = {"ok": True, "closed": gate_closed(), "list": _gate_list(), "link": app_link("gt_" + _gate_token())}
    return 200, out

def notice_get():
    with db_lock:
        r = db.execute("SELECT v FROM kv WHERE k='notice'").fetchone()
        rest = rest_seconds()
        lock = cls_locked()
        gate = gate_closed()
    try:
        n = json.loads(r[0]) if r else None
    except ValueError:
        n = None
    if not n or n.get("until", 0) < time.time():
        return 200, {"text": "", "rest": rest, "cls_lock": lock, "gate": gate}
    return 200, {"text": n.get("text", ""), "ts": n.get("ts", 0), "rest": rest, "cls_lock": lock, "gate": gate}

def rest_cfg_set(user, body):
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    try:
        sec = int(round(float(body.get("sec"))))
    except (ValueError, TypeError):
        return 400, {"ok": False, "reason": "число"}
    if not 0 <= sec <= 86400:
        return 400, {"ok": False, "reason": "от 0 до 24 ч"}
    with db_lock:
        old = rest_seconds()
        if old != sec:
            _kv_set("rest_prev", json.dumps({"s": old, "t": time.time()}))   # v257: phones not yet reloaded keep the old rest
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('rest_s', ?)", (str(sec),))
        db.commit()
    log.info("rest set by %s: %s s", user["id"], sec)
    return 200, {"ok": True, "sec": sec}

def _mig354():
    """once: rest 5 min → 3 min where the old default stood; friends past floor 1000 counted by the new stages"""
    with db_lock:
        if _kv_get("mig354", ""):
            return
        if _kv_get("rest_s", None) == "300":
            _kv_set("rest_prev", json.dumps({"s": 300, "t": time.time()}))
            _kv_set("rest_s", "180")
        old = _ref_steps_v289()
        for fid, paid in db.execute("SELECT id, ref_paid FROM players WHERE ref_paid>?", (14,)).fetchall():
            room = old[min(paid, len(old)) - 1][0]
            db.execute("UPDATE players SET ref_paid=? WHERE id=?", (sum(1 for st in REF_STEPS if st[0] <= room), fid))
        _kv_set("mig354", "1")
        db.commit()
    log.info("v354 migration done")

def _mig_ref466():
    """once: the referral skips went down, so friends who had already reached stages keep the old amount for them.
    ref_old fixes how many of a friend's stages pay the old skips; whatever he climbs later pays the new ones."""
    with db_lock:
        if _kv_get("ref466", ""):
            return
        for fid, room in db.execute("SELECT id, room FROM players WHERE ref_by IS NOT NULL").fetchall():
            db.execute("UPDATE players SET ref_old=? WHERE id=?", (sum(1 for st in REF_STEPS if st[0] <= (room or 0)), fid))
        _kv_set("ref466", "1")
        db.commit()
    log.info("v466 referral migration done")

def notice_set(user, body):
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    text = str(body.get("text", "")).strip()[:140]
    hours = max(0.1, min(720.0, float(body.get("hours") or 24)))
    with db_lock:
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('notice', ?)",
                   (json.dumps({"text": text, "ts": time.time(), "until": time.time() + hours * 3600}, ensure_ascii=False),))
        db.commit()
    log.info("notice set by %s: %r for %sh", user["id"], text, hours)
    return 200, {"ok": True}


# ---------------------------------------------------------------- season: an end date and prizes the owner announces
# The table is never reset: when the date passes, the three highest players win, the bot names them, and the owner starts the next season.
def _season():
    r = db.execute("SELECT v FROM kv WHERE k='season'").fetchone()
    try:
        return json.loads(r[0]) if r else None
    except ValueError:
        return None

def season_get():
    with db_lock:
        S = _season()
    if not S:
        return 200, {"season": None}
    return 200, {"season": {k: S.get(k) for k in ("n", "ends", "prizes", "note", "done", "winners")}}

SEASON_PLACES = 10

import re as _re
NFT_IMG_RE = _re.compile(r"^[a-z0-9]{2,40}-\d{1,7}$")
NFT_IMG_DIR = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "nftimg")
_nft_lock = threading.Lock()

def nft_img(n):
    """Fragment keeps a picture of every gift at nft.fragment.com/gift/<name>-<number>.webp; we fetch it once."""
    f = os.path.join(NFT_IMG_DIR, n + ".webp")
    try:
        with open(f, "rb") as fh:
            return fh.read()
    except OSError:
        pass
    with _nft_lock:
        try:
            req = urllib.request.Request(f"https://nft.fragment.com/gift/{n}.webp", headers={"User-Agent": "Mozilla/5.0 (compatible; EmberspireBot)"})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = r.read(3_000_000)
            if len(data) < 100 or data[:4] != b"RIFF":
                return None
            os.makedirs(NFT_IMG_DIR, exist_ok=True)
            with open(f + ".tmp", "wb") as fh:
                fh.write(data)
            os.replace(f + ".tmp", f)
            return data
        except Exception as e:
            log.info("nft img %s: %s", n, e)
            return None

def season_set(user, body):
    """Admin: {ends: unix seconds, prizes: [3 texts], note, new: true to start the next season}."""
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    with db_lock:
        S = _season() or {"n": 0}
        if body.get("new") or not S.get("n"):
            S = {"n": int(S.get("n") or 0) + 1}
        ends = float(body.get("ends") or 0)
        if ends < time.time() + 60:
            return 200, {"ok": False, "reason": "date"}
        # up to 10 prize places; a prize is a text, an NFT link (t.me/nft/…) or a picture link — the game shows those as a picture
        prizes = [str(x).strip()[:300] for x in (body.get("prizes") or [])][:SEASON_PLACES]
        while len(prizes) > 3 and not prizes[-1]:
            prizes.pop()
        S.update(ends=ends, prizes=prizes + [""] * (3 - len(prizes)), note=str(body.get("note") or "")[:140], done=False, winners=None)
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('season', ?)", (json.dumps(S, ensure_ascii=False),))
        db.commit()
    log.info("season %s set by %s until %s", S["n"], user["id"], ends)
    return 200, {"ok": True, "season": S}

def season_close():
    """The date has passed: the best take the prizes (three, or as many places as have prizes); the bot tells the groups, the winners and the owner."""
    with db_lock:
        S = _season()
        if not S or S.get("done") or not S.get("ends") or S["ends"] > time.time():
            return
        places = max(3, len(S.get("prizes") or []))
        top = db.execute("""SELECT id, name, username, room FROM players WHERE flagged=0 AND room>0
                            ORDER BY room DESC, reached ASC LIMIT ?""", (places,)).fetchall()
        S["done"] = True
        S["winners"] = [{"name": n, "room": r} for _i, n, _u, r in top]
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('season', ?)", (json.dumps(S, ensure_ascii=False),))
        chats = [r[0] for r in db.execute("SELECT DISTINCT chat_id FROM raid_events WHERE chat_id IS NOT NULL").fetchall()]
        db.commit()
    medals = ["🥇", "🥈", "🥉"] + [f"{i}." for i in range(4, 11)]
    pz = (S.get("prizes") or []) + [""] * 10
    lines = "\n".join(f"{medals[i]} {mention(u, n, un)} — этаж {r}" + (f" · {html_esc(pz[i])}" if pz[i] else "")
                      for i, (u, n, un, r) in enumerate(top)) or "—"
    text = f"🏆 Сезон {S['n']} окончен!\n\nЧемпионы башни:\n{lines}\n\nПоздравляем! Таблица остаётся — следующий сезон скоро."
    for cid in set(chats) | set(ADMIN_IDS) | ({CHANNEL} if CHANNEL else set()):
        try:
            tg("sendMessage", chat_id=cid, text=text, parse_mode="HTML")
        except Exception as e:
            log.info("season post to %s: %s", cid, e)
    for i, (u, n, un, r) in enumerate(top):
        _tell(u, f"🏆 <b>{i + 1} место в сезоне {S['n']}!</b>\n\nТы в тройке лучших Ебашни."
              + (f"\n🎁 Приз: <b>{_E(pz[i])}</b>" if pz[i] else "") + "\n\nОрганизатор свяжется с тобой.", ("Войти в башню", ""))

# ---------------------------------------------------------------- cloud save
# one copy per Telegram user: the copy that has played more wins, ties go to the newer one
# ---------------------------------------------------------------- one device at a time
# Every launch of the game has its own session id. Loading the save claims the account for that launch;
# from then on only it may write the save, and the device that played before gets «the game is open elsewhere».
db.execute("CREATE TABLE IF NOT EXISTS sessions(uid INTEGER PRIMARY KEY, sid TEXT, dev TEXT, ts REAL)")
db.commit()
SESSION_LEGACY = 180    # an old copy of the game (no session id) may still write while nobody has claimed the account this long

def _clean_id(v):
    v = str(v or "")[:40]
    return v if v.replace("-", "").replace("_", "").isalnum() else ""

def _session_ok(uid, sid):
    """Caller holds db_lock. True when this launch may write the save."""
    r = db.execute("SELECT sid, ts FROM sessions WHERE uid=?", (uid,)).fetchone()
    if not sid:
        return not r or time.time() - (r[1] or 0) > SESSION_LEGACY
    return not r or r[0] == sid

def session_ping(user, body):
    sid = _clean_id(body.get("sid"))
    now = time.time()
    with db_lock:
        r = db.execute("SELECT sid, dev, ts FROM sessions WHERE uid=?", (user["id"],)).fetchone()
        if r and sid and r[0] != sid:
            return 200, {"ok": False, "taken": True, "dev": r[1] or ""}   # v395: which device holds it — the same phone is told so
        # v452: this ping runs every 20 s for every player who has the game open, and it used to write and commit every time —
        # hundreds of players kept the global lock (and the database) busy for nothing, which is what made other requests wait.
        # The row only has to say which launch owns the account, so «ts» is refreshed once a minute instead.
        if sid and (not r or r[0] != sid or now - (r[2] or 0) > 60):
            db.execute("INSERT OR REPLACE INTO sessions(uid, sid, dev, ts) VALUES(?,?,?,?)",
                       (user["id"], sid, _clean_id(body.get("dev")), now))
            db.commit()
    return 200, {"ok": True}

def save_get(user, q=None):
    q = q or {}
    sid, dev = _clean_id((q.get("sid") or [""])[0]), _clean_id((q.get("dev") or [""])[0])
    with db_lock:
        if sid:
            # this launch takes the account over: the other device is told at its next save or ping
            db.execute("INSERT OR REPLACE INTO sessions(uid, sid, dev, ts) VALUES(?,?,?,?)", (user["id"], sid, dev, time.time()))
            db.commit()
        r = db.execute("SELECT data, score, ts FROM saves WHERE uid=?", (user["id"],)).fetchone()
        w = _wipe_of(user["id"])
        last_dev = _kv_get(f"sdev:{user['id']}", "") or ""
    out = {"wipe": w} if w else {}
    out["dev"] = last_dev
    out["admin"] = 1 if user["id"] in ADMIN_IDS else 0   # v385: the client trusts the server's flag, not a list in the bundle
    if not r:
        return 200, out
    try:
        return 200, dict(out, save=json.loads(r[0]), score=r[1], ts=r[2])
    except ValueError:
        return 200, out

# ---------------------------------------------------------------- wipes by the owner: one player (/сброс @ник) or everyone (admin panel)
# A wipe is a mark in time (ms). Any save of an older generation is refused and the game on the phone starts over by itself.
# Stars, bought skips and the class change stay: they were paid for.
def _wipe_of(uid):
    """Caller holds db_lock. v256: one player's wipe lives in kv («wipe:<uid>», ms). In PostgreSQL players.wipe_at is a
    TIMESTAMP: the mark in milliseconds became a date tens of thousands of years ahead that can't be read back, so the
    wipe was never seen — the phone sent the old hero again and the server took him. players.wipe_at is still read for
    marks made by the old SQLite server."""
    a = db.execute("SELECT v FROM kv WHERE k='wipe_all'").fetchone()
    k = db.execute("SELECT v FROM kv WHERE k=?", (f"wipe:{uid}",)).fetchone()
    w = max(float(a[0]) if a and a[0] else 0, float(k[0]) if k and k[0] else 0)
    if not k:
        try:
            b = db.execute("SELECT wipe_at FROM players WHERE id=?", (uid,)).fetchone()
            w = max(w, float(b[0] or 0) if b else 0)
        except (TypeError, ValueError):
            pass
    return w


_WIPE_COLS = "room=0, level=1, kills=0, bosses=0, wins=0, reached=NULL, ref_old=0"

# everything the game shows about a player goes with the wipe: raid damage and places in every chat, tries, quests,
# group rewards, duels, ghosts. Kept: stars and what was bought with them, NFT gifts, referrals, the fight log for /stats.
_WIPE_TABLES = [("raid_stats", "uid"), ("raid_hits", "uid"), ("raid_tries", "uid"), ("raid_tries_c", "uid"),
                ("quest_claims", "uid"), ("gr_claims", "uid"), ("ghost_offers", "uid")]

def _wipe_rows(uid):
    """Caller holds db_lock. uid None = everyone."""
    for t, col in _WIPE_TABLES:
        if uid is None:
            db.execute(f"DELETE FROM {t}")
        else:
            db.execute(f"DELETE FROM {t} WHERE {col}=?", (uid,))
    if uid is None:
        db.execute("DELETE FROM duels")
        db.execute("DELETE FROM raids WHERE week>=0")      # weekly chat bosses start again at full health
        db.execute("DELETE FROM kv WHERE k LIKE 'qb:%'")
    else:
        db.execute("DELETE FROM duels WHERE from_uid=? OR to_uid=?", (uid, uid))

def wipe_player(uid):
    ts = time.time() * 1000
    with db_lock:
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (f"wipe:{uid}", str(ts)))
        # v385 W2: the generation floor remembers the wipe in its own key, so it holds even if the wipe mark is later cleaned
        try:
            _prev = float(_kv_get(f"sgen:{uid}", "0") or 0)
        except (TypeError, ValueError):
            _prev = 0
        _kv_set(f"sgen:{uid}", str(int(max(_prev, ts))))
        db.execute(f"UPDATE players SET {_WIPE_COLS} WHERE id=?", (uid,))
        db.execute("DELETE FROM saves WHERE uid=?", (uid,))
        db.execute("DELETE FROM kv WHERE k LIKE ?", (f"qb:{uid}:%",))
        db.execute("DELETE FROM ac_state WHERE uid=?", (uid,))
        _wipe_rows(uid)
        db.commit()
    log.warning("wipe: player %s", uid)

# v309: on the full wipe stars stay, and rest skips stay as far as they were PAID: bought for stars, given by a friend who paid
# for them, won on paid «Удача» spins, or given by the owner by hand. Free ones (quests, referrals, clans, partners, massacre
# prizes) go with the season. Spending is not tracked by source, so the free ones count as spent first:
# what stays = min(balance, everything paid ever).
SKIPS_PAID = ("skips", "gift-skips-in", "luck-skips", "admin-skips")

def _wipe_keep_paid_skips():
    """Caller holds db_lock. Returns (players touched, skips removed)."""
    q = "SELECT uid, COALESCE(SUM(n),0) FROM star_ledger WHERE what IN (%s) GROUP BY uid" % ",".join("?" * len(SKIPS_PAID))
    paid = {int(r[0]): int(r[1] or 0) for r in db.execute(q, SKIPS_PAID)}
    n = gone = 0
    for uid, sk in db.execute("SELECT id, skips FROM players WHERE skips>0").fetchall():
        keep = min(int(sk or 0), paid.get(int(uid), 0))
        if keep < (sk or 0):
            db.execute("UPDATE players SET skips=? WHERE id=?", (keep, uid))
            db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (uid, 0, "wipe-free-skips", (sk or 0) - keep, time.time()))
            n += 1
            gone += (sk or 0) - keep
    return n, gone

# v310: the full wipe takes the whole season with it — clans, lobbies and rewards of the group/world bosses, chat boss
# events, duel limits, referral steps already paid (friends climb again, so they pay again), every per-player counter in kv
# (NFT records so the bosses roll again, economy/pace trackers, luck spins, clan dailies and kicks). It keeps: stars, paid
# skips, class changes, the payment and star history, NFT gifts already won, the owner's NFT prizes and settings, the
# season card, partners and who invited whom, anti-cheat marks, the fight log for /stats, the chats the bot sits in,
# and massacres still running (they were paid for; finished ones go).
_WIPE_ALL_TABLES = ["clans", "clan_members", "clan_apps", "gr_lobby", "gr_claims", "wb_lobby", "wb_claims", "raid_events",
                    "duel_paid", "ref_hits",
                    "clan_wars", "cw_claims"]   # v341: clan wars of the old season, and their unclaimed prizes (else the new hero could take them)
_WIPE_ALL_KV = ["clkick:%", "cld:%", "nftmax:%", "nftlast:%", "nftn:%", "eco:%", "ecr:%", "pace:%", "luck:%",
                "grn:%", "grnc:%", "grmsg:%", "bslast:%", "cwday:%", "cwxp:%"]

def _wipe_season_rest():
    """Caller holds db_lock."""
    for t in _WIPE_ALL_TABLES:
        try:
            db.execute(f"DELETE FROM {t}")
        except Exception as e:              # a table this server never made
            log.info("wipe: %s: %s", t, e)
    for k in _WIPE_ALL_KV:
        db.execute("DELETE FROM kv WHERE k LIKE ?", (k,))
    db.execute("DELETE FROM kv WHERE k IN ('nft:rolls', 'nft:missed')")
    db.execute("DELETE FROM raids")                       # chat events' bosses too (week -1), not only the weekly ones
    try:
        done = [r[0] for r in db.execute("SELECT id FROM mb_games WHERE finished>0").fetchall()]
        for gid in done:
            db.execute("DELETE FROM mb_players WHERE gid=?", (gid,))
            db.execute("DELETE FROM mb_games WHERE id=?", (gid,))
        db.execute("DELETE FROM mb_msgs")
    except Exception as e:
        log.info("wipe: massacres: %s", e)
    db.execute("UPDATE players SET ref_paid=0")

def wipe_all():
    ts = time.time() * 1000
    with db_lock:
        n = db.execute("SELECT COUNT(*) FROM saves").fetchone()[0]
        kn, kg = _wipe_keep_paid_skips()
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('wipe_all', ?)", (str(ts),))
        db.execute(f"UPDATE players SET {_WIPE_COLS}")
        db.execute("DELETE FROM saves")
        db.execute("DELETE FROM kv WHERE k LIKE 'qb:%'")
        db.execute("DELETE FROM ac_state")
        _wipe_rows(None)
        _wipe_season_rest()
        db.commit()
    log.warning("wipe: EVERYONE (%s saves); free skips taken from %s players (%s skips), paid skips and stars kept", n, kn, kg)
    return n

# ---------------------------------------------------------------- v238 partner program
PARTNER_GIFT = {"skips": 5, "cores": 1, "weapon": 2}   # v247: a partner's newcomer: rest skips, cores, a weapon of this rarity (2 = blue)
PARTNER_NEW_DAYS = 3                 # who may become a partner's referral: a player seen for the first time within these days
PARTNER_CODE_ABC = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

def _epoch(v):
    """first_seen is REAL in SQLite and TIMESTAMP behind the PostgreSQL adapter."""
    if v is None:
        return 0
    if hasattr(v, "timestamp"):
        return v.timestamp()
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0

def _pcode(c):
    c = str(c or "").strip().upper().replace(" ", "")
    return c if 3 <= len(c) <= 16 and all(ch.isalnum() or ch == "_" for ch in c) and c.isascii() else ""

def partner_credit(uid, n):
    """Caller holds db_lock. A referral paid n stars (n<0: a refund): his partner gets pct % of it."""
    r = db.execute("SELECT partner FROM partner_refs WHERE ref=?", (uid,)).fetchone()
    if not r:
        return
    p = db.execute("SELECT pct, active FROM partners WHERE uid=?", (r[0],)).fetchone()
    pct = (p[0] or 0) if p and p[1] else 0
    c = int(n) * int(pct)                 # n stars * pct % = hundredths of a star
    db.execute("UPDATE partner_refs SET spent=spent+?, earned_c=earned_c+? WHERE ref=?", (int(n), c, uid))
    if c:
        db.execute("UPDATE partners SET earned_c=earned_c+? WHERE uid=?", (c, r[0]))
    log.info("partner %s: referral %s paid %s, %s%% -> %+.2f", r[0], uid, n, pct, c / 100)

def partner_attach(uid, code, is_new=False):
    """A new player joins a partner by link or code. Once, for good; an old player can't be claimed."""
    code = _pcode(code)
    if not code:
        return {"ok": False, "reason": "Нет такого кода"}
    with db_lock:
        p = db.execute("SELECT uid, active FROM partners WHERE code=?", (code,)).fetchone()
        if not p or not p[1]:
            return {"ok": False, "reason": "Нет такого кода"}
        if p[0] == uid:
            return {"ok": False, "reason": "Это твой собственный код"}
        if db.execute("SELECT 1 FROM partner_refs WHERE ref=?", (uid,)).fetchone():
            return {"ok": False, "reason": "Код уже введён раньше"}
        # v415: any player who has no partner yet may enter a code (the first-days limit is gone)
        db.execute("INSERT OR IGNORE INTO partner_refs(ref, partner, joined, spent, earned_c) VALUES(?,?,?,?,?)", (uid, p[0], int(time.time()), 0, 0))
        sp = db.execute("SELECT special, g_skips, g_gold, g_dust FROM partners WHERE uid=?", (p[0],)).fetchone()
        if sp and sp[0]:
            gift = {"skips": int(sp[1] or 0), "gold": int(sp[2] or 0), "dust": int(sp[3] or 0), "cores": 0, "weapon": -1}
        else:
            gift = dict(PARTNER_GIFT)
        # v247: the newcomer gets a gift once (here: rest skips on the server balance; the rest comes in the game)
        if gift.get("skips"):
            db.execute("UPDATE players SET skips=skips+? WHERE id=?", (gift["skips"], uid))
            db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (uid, 0, "partner-welcome-skips", gift["skips"], time.time()))
        _ecr_add(uid, g=gift.get("gold", 0), c=gift.get("cores", 0), i=1 if gift.get("weapon", 2) != -1 else 0, d=gift.get("dust", 0))
        db.commit()
        nm = db.execute("SELECT name FROM players WHERE id=?", (p[0],)).fetchone()
        sname = db.execute("SELECT note FROM partners WHERE uid=?", (p[0],)).fetchone() if p[0] < 0 else None
    log.info("partner %s: new referral %s (code %s)", p[0], uid, code)
    return {"ok": True, "name": (sname[0] if sname and sname[0] else None) or (nm[0] if nm else "") or "партнёр", "gift": gift}

def partner_attach_api(user, body):
    if not rate_ok(user["id"], "pcode"):
        return SLOW(user["id"], "pcode")
    r = partner_attach(user["id"], body.get("code"))
    return 200, r

def partner_info(user):
    uid = user["id"]
    with db_lock:
        p = db.execute("SELECT code, pct, active, earned_c, paid_c FROM partners WHERE uid=?", (uid,)).fetchone()
        mine = db.execute("SELECT partner FROM partner_refs WHERE ref=?", (uid,)).fetchone()
        me = db.execute("SELECT first_seen FROM players WHERE id=?", (uid,)).fetchone()
        out = {"ok": True, "partner": None, "joined": None,
               "can_enter": not mine and not p and bool(me),
               "days": PARTNER_NEW_DAYS}
        if mine:
            nm = db.execute("SELECT name FROM players WHERE id=?", (mine[0],)).fetchone()
            out["joined"] = (nm[0] if nm else "") or "партнёр"
        if p and p[2]:
            n, spent = db.execute("SELECT COUNT(*), COALESCE(SUM(spent),0) FROM partner_refs WHERE partner=?", (uid,)).fetchone()
            payers = db.execute("SELECT COUNT(*) FROM partner_refs WHERE partner=? AND spent>0", (uid,)).fetchone()[0]
            top = db.execute("""SELECT pl.name, r.spent, r.earned_c, r.joined FROM partner_refs r LEFT JOIN players pl ON pl.id=r.ref
                                WHERE r.partner=? ORDER BY r.spent DESC, r.joined DESC LIMIT 30""", (uid,)).fetchall()
            out["partner"] = {"code": p[0] or "", "link": app_link("p_" + p[0]) if p[0] else "", "pct": p[1] or 0,
                              "refs": n, "payers": payers, "spent": spent, "earned": (p[3] or 0) / 100, "paid": (p[4] or 0) / 100,
                              "due": ((p[3] or 0) - (p[4] or 0)) / 100,
                              "wd": _pwd_get(uid), "wd_min": PARTNER_WD_MIN,
                              "top": [{"name": a or "Игрок", "spent": b or 0, "earned": (c or 0) / 100, "at": (d or 0) * 1000} for a, b, c, d in top]}
    return 200, out

PARTNER_PAGE = 20

def partner_refs(user, qs):
    """v269: every referral of a partner, a page at a time: ?page=0.. &sort=spent|new &q=part of the name.
    An admin may look at any partner's list with ?uid=."""
    uid = user["id"]
    if uid in ADMIN_IDS and (qs.get("uid") or [""])[0]:
        uid = as_int(qs["uid"][0], 0, 10**15)
    page = as_int((qs.get("page") or ["0"])[0], 0, 100000)
    order = "r.joined DESC" if (qs.get("sort") or [""])[0] == "new" else "r.spent DESC, r.joined DESC"
    q = str((qs.get("q") or [""])[0]).strip().lstrip("@").lower()[:32]
    with db_lock:
        p = db.execute("SELECT active FROM partners WHERE uid=?", (uid,)).fetchone()
        if not p or (not p[0] and user["id"] not in ADMIN_IDS):
            return 403, {"ok": False}
        rows = db.execute(f"""SELECT pl.name AS nm, pl.username AS un, pl.room AS rm, r.spent AS sp, r.earned_c AS ec, r.joined AS jn
                              FROM partner_refs r LEFT JOIN players pl ON pl.id=r.ref WHERE r.partner=? ORDER BY {order}""", (uid,)).fetchall()
    if q:     # matched here, not in SQL: SQLite's LOWER() leaves Cyrillic as it is
        rows = [x for x in rows if q in (x[0] or "").lower() or q in (x[1] or "").lower()]
    total = len(rows)
    rows = rows[page * PARTNER_PAGE:(page + 1) * PARTNER_PAGE]
    return 200, {"ok": True, "total": total, "page": page, "per": PARTNER_PAGE,
                 "rows": [{"name": a or (("@" + b) if b else "Игрок"), "room": c or 0, "spent": d or 0, "earned": (e or 0) / 100,
                           "at": (f or 0) * 1000} for a, b, c, d, e, f in rows]}

def partner_code(user):
    """The partner presses «Сгенерировать код»: once; after that his code and link stay the same."""
    with db_lock:
        p = db.execute("SELECT code, active FROM partners WHERE uid=?", (user["id"],)).fetchone()
        if not p or not p[1]:
            return 403, {"ok": False}
        code = p[0]
        if not code:
            for _ in range(50):
                c = "".join(random.choice(PARTNER_CODE_ABC) for _ in range(6))
                if not db.execute("SELECT 1 FROM partners WHERE code=?", (c,)).fetchone():
                    code = c
                    break
            db.execute("UPDATE partners SET code=? WHERE uid=?", (code, user["id"]))
            db.commit()
    return 200, {"ok": True, "code": code, "link": app_link("p_" + code)}

# v248: the partner presses «Вывести»: a request is noted and the owners get a message; they pay by hand and mark it (admin_partner_pay)
PARTNER_WD_MIN = 1          # stars: less than this can't be asked for
PARTNER_WD_AGAIN = 86400    # the same request reminds the owners again only after a day

def _star(c):
    v = round((c or 0) / 100, 2)
    return str(int(v)) if v == int(v) else f"{v:.2f}"

def _pwd_get(uid):
    """Caller holds db_lock. The pending withdrawal request: {"amount": stars, "at": ms} or None."""
    try:
        w = json.loads(_kv_get(f"pwd:{uid}", "") or "null")
        return {"amount": w["c"] / 100, "at": int(w["t"] * 1000)} if w else None
    except (ValueError, KeyError, TypeError):
        return None

def partner_withdraw(user):
    uid = user["id"]
    if not rate_ok(uid, "pwd"):
        return SLOW(uid, "pwd")
    now = time.time()
    with db_lock:
        p = db.execute("SELECT earned_c, paid_c, active, pct FROM partners WHERE uid=?", (uid,)).fetchone()
        if not p or not p[2]:
            return 403, {"ok": False, "reason": "Партнёрка не открыта"}
        due = (p[0] or 0) - (p[1] or 0)
        if due < PARTNER_WD_MIN * 100:
            return 200, {"ok": False, "reason": f"Вывести можно от {PARTNER_WD_MIN} ⭐"}
        try:
            old = json.loads(_kv_get(f"pwd:{uid}", "") or "null")
        except ValueError:
            old = None
        if old and old.get("c") == due and now - old.get("t", 0) < PARTNER_WD_AGAIN:
            return 200, {"ok": True, "wd": _pwd_get(uid), "already": 1}
        _kv_set(f"pwd:{uid}", json.dumps({"c": due, "t": now}))
        pl = db.execute("SELECT name, username FROM players WHERE id=?", (uid,)).fetchone()
        n, spent = db.execute("SELECT COUNT(*), COALESCE(SUM(spent),0) FROM partner_refs WHERE partner=?", (uid,)).fetchone()
        db.commit()
        wd = _pwd_get(uid)
    name, un = (pl[0] if pl else "") or "Партнёр", (pl[1] if pl else "") or ""
    txt = (f"💸 Партнёр {name}{' @' + un if un else ''} (id {uid}) хочет вывести {_star(due)} ⭐\n\n"
           f"Процент: {p[3] or 0}% · рефералов: {n} · они потратили: {spent} ⭐\n"
           f"Заработано: {_star(p[0])} ⭐ · выплачено: {_star(p[1])} ⭐\n\n"
           "После выплаты отметь её: игра → ⚙ Меню → Партнёры → «Отметить выплату».")
    def send():
        for a in ADMIN_IDS:
            try:
                tg("sendMessage", chat_id=a, text=txt)
            except Exception as e:
                log.info("partner withdraw notice: %s", e)
    threading.Thread(target=send, daemon=True).start()
    log.info("partner %s asks to withdraw %s", uid, _star(due))
    return 200, {"ok": True, "wd": wd}

def admin_partners(user):
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    with db_lock:
        rows = db.execute("""SELECT p.uid, pl.name, pl.username, p.code, p.pct, p.active, p.earned_c, p.paid_c, p.gave FROM partners p
                             LEFT JOIN players pl ON pl.id=p.uid WHERE COALESCE(p.special,0)=0 ORDER BY p.active DESC, p.earned_c DESC""").fetchall()
        res = []
        for uid, name, un, code, pct, act, ec, pc, gave in rows:
            n, spent = db.execute("SELECT COUNT(*), COALESCE(SUM(spent),0) FROM partner_refs WHERE partner=?", (uid,)).fetchone()
            res.append({"id": uid, "name": name or "", "username": un or "", "code": code or "", "pct": pct or 0, "active": bool(act),
                        "refs": n, "spent": spent, "earned": (ec or 0) / 100, "paid": (pc or 0) / 100, "due": ((ec or 0) - (pc or 0)) / 100,
                        "gave": (gave or 0) * 1000, "wd": _pwd_get(uid)})
    return 200, {"ok": True, "list": res}

def admin_partner_set(user, body):
    """Grant the partner program to a player, change his percent, his code, or switch it off (active=0)."""
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    with db_lock:
        r = find_player(body.get("who"))
        if not r:
            return 404, {"ok": False, "reason": "Игрок не найден (id или @ник; он должен хоть раз открыть игру)"}
        uid = r[0]
        cur = db.execute("SELECT pct, active, code FROM partners WHERE uid=?", (uid,)).fetchone()
        pct = as_int(body.get("pct"), 0, 100) if body.get("pct") is not None else (cur[0] if cur else 10)
        act = (1 if body.get("active") else 0) if body.get("active") is not None else (cur[1] if cur else 1)
        code = cur[2] if cur else ""
        if body.get("code"):
            c = _pcode(body.get("code"))
            if not c:
                return 400, {"ok": False, "reason": "Код: 3–16 латинских букв/цифр"}
            o = db.execute("SELECT uid FROM partners WHERE code=?", (c,)).fetchone()
            if o and o[0] != uid:
                return 400, {"ok": False, "reason": "Такой код уже у другого партнёра"}
            code = c
        if body.get("code_del"):
            code = ""        # v255: the old link and code stop working; his referrals stay his; he can make a new code
        if cur:
            db.execute("UPDATE partners SET pct=?, active=?, code=? WHERE uid=?", (pct, act, code, uid))
        else:
            db.execute("INSERT INTO partners(uid, code, pct, active, gave, earned_c, paid_c) VALUES(?,?,?,?,?,?,?)",
                       (uid, code, pct, act, int(time.time()), 0, 0))
        db.commit()
    log.info("admin %s: partner %s pct=%s active=%s code=%s", user["id"], uid, pct, act, code)
    return 200, {"ok": True, "id": uid, "pct": pct, "active": bool(act), "code": code}

def admin_partners2(user):
    """v415: «Другие партнёры» — special promo protocols: their own gift for whoever enters the code, the percent may be off."""
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    with db_lock:
        rows = db.execute("""SELECT p.uid, pl.name, pl.username, p.code, p.pct, p.active, p.earned_c, p.paid_c, p.g_skips, p.g_gold, p.g_dust, p.note
                             FROM partners p LEFT JOIN players pl ON pl.id=p.uid WHERE p.special=1 ORDER BY p.active DESC, p.gave DESC""").fetchall()
        res = []
        for uid, name, un, code, pct, act, ec, pc, gs, gg, gd, note in rows:
            n, spent = db.execute("SELECT COUNT(*), COALESCE(SUM(spent),0) FROM partner_refs WHERE partner=?", (uid,)).fetchone()
            payers = db.execute("SELECT COUNT(*) FROM partner_refs WHERE partner=? AND spent>0", (uid,)).fetchone()[0]
            res.append({"id": uid, "owner": (name or "") if uid > 0 else "", "username": un or "", "code": code or "", "pct": pct or 0, "active": bool(act),
                        "skips": gs or 0, "gold": gg or 0, "dust": gd or 0, "note": note or "", "refs": n, "payers": payers, "spent": spent,
                        "earned": (ec or 0) / 100, "due": ((ec or 0) - (pc or 0)) / 100, "link": app_link("p_" + code) if code and BOT_USERNAME else ""})
    return 200, {"ok": True, "list": res}

def admin_partner2_set(user, body):
    """Create or change a special partner. who: a player (gets the percent, if any) or empty — a promo code of the game itself."""
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    code = _pcode(body.get("code"))
    if not code:
        return 400, {"ok": False, "reason": "Код: 3–16 латинских букв/цифр"}
    with db_lock:
        cur = db.execute("SELECT uid FROM partners WHERE code=?", (code,)).fetchone()
        if body.get("del"):
            if cur:
                db.execute("UPDATE partners SET active=0, code='' WHERE uid=?", (cur[0],))
                db.commit()
            return admin_partners2(user)
        if cur:
            uid = cur[0]
        elif str(body.get("who") or "").strip():
            r = find_player(body.get("who"))
            if not r:
                return 404, {"ok": False, "reason": "Игрок не найден (id или @ник; он должен хоть раз открыть игру)"}
            uid = r[0]
            if db.execute("SELECT 1 FROM partners WHERE uid=?", (uid,)).fetchone():
                return 400, {"ok": False, "reason": "У этого игрока уже есть партнёрка — поменяй её во вкладке «Партнёры»"}
        else:
            uid = -int(hashlib.sha256(code.encode()).hexdigest()[:12], 16)     # a promo code with no player behind it
        pct = as_int(body.get("pct"), 0, 100) if body.get("pct") is not None else 0
        vals = (pct, 1 if body.get("active", 1) else 0, code, as_int(body.get("skips"), 0, 100000), as_int(body.get("gold"), 0, 10**9),
                as_int(body.get("dust"), 0, 10**7), str(body.get("note") or "")[:60])
        if db.execute("SELECT 1 FROM partners WHERE uid=?", (uid,)).fetchone():
            db.execute("UPDATE partners SET pct=?, active=?, code=?, g_skips=?, g_gold=?, g_dust=?, note=?, special=1 WHERE uid=?", vals + (uid,))
        else:
            db.execute("INSERT INTO partners(uid, pct, active, code, g_skips, g_gold, g_dust, note, special, gave, earned_c, paid_c) VALUES(?,?,?,?,?,?,?,?,1,?,0,0)",
                       (uid,) + vals + (int(time.time()),))
        db.commit()
    log.info("admin %s: special partner %s code=%s pct=%s gift=%s/%s/%s", user["id"], uid, code, vals[0], vals[3], vals[4], vals[5])
    return admin_partners2(user)

def admin_partner_pay(user, body):
    """Owners paid a partner by hand: note it, the «к выплате» goes down."""
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    try:
        amt = round(float(str(body.get("amount")).replace(",", ".")) * 100)
    except (TypeError, ValueError):
        return 400, {"ok": False, "reason": "Сумма"}
    if not -10**9 < amt < 10**9 or not amt:
        return 400, {"ok": False, "reason": "Сумма"}
    with db_lock:
        r = find_player(body.get("who"))
        if not r or not db.execute("SELECT 1 FROM partners WHERE uid=?", (r[0],)).fetchone():
            return 404, {"ok": False, "reason": "Это не партнёр"}
        db.execute("UPDATE partners SET paid_c=paid_c+? WHERE uid=?", (amt, r[0]))
        db.execute("INSERT INTO partner_pays(uid, amount_c, at_t, by_uid) VALUES(?,?,?,?)", (r[0], amt, int(time.time()), user["id"]))
        db.execute("DELETE FROM kv WHERE k=?", (f"pwd:{r[0]}",))          # v248: a payment answers his withdrawal request
        e = db.execute("SELECT earned_c, paid_c FROM partners WHERE uid=?", (r[0],)).fetchone()
        if amt > 0:
            _tell(r[0], f"💸 <b>Выплата партнёрки: {_star(amt)} ⭐</b>\n\nК выплате осталось: <b>{_star((e[0] or 0) - (e[1] or 0))} ⭐</b>")
        db.commit()
    log.info("admin %s: partner %s paid %+.2f", user["id"], r[0], amt / 100)
    return 200, {"ok": True}

def find_player(q):
    """@username, username or a numeric id. Caller holds db_lock."""
    q = str(q or "").strip().lstrip("@")
    if not q:
        return None
    if q.isdigit():
        r = db.execute("SELECT id, name, username, room, level FROM players WHERE id=?", (int(q),)).fetchone()
        if r:
            return r
    return db.execute("SELECT id, name, username, room, level FROM players WHERE lower(username)=lower(?)", (q,)).fetchone()

def admin_ban(user, body):
    """v384: {who: @username | id, on: 1|0, why} — closes or opens the game for one person. A ban also hides him (as «Скрыть»);
    lifting it leaves him hidden: «Показать» in his card brings him back to the tops."""
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    with db_lock:
        r = find_player(body.get("who"))
        if not r:
            return 404, {"ok": False, "reason": "not found"}
        uid = int(r[0])
        if uid in ADMIN_IDS:
            return 400, {"ok": False, "reason": "admin"}
        bans = dict(_bans())
        if body.get("on"):
            bans[str(uid)] = {"n": (r[1] or r[2] or "")[:40], "t": int(time.time()), "by": user["id"], "why": str(body.get("why") or "")[:200]}
            if not db.execute("SELECT 1 FROM ac_flags WHERE uid=?", (uid,)).fetchone():
                db.execute("INSERT INTO ac_flags(uid, ts, status, reasons, kinds, cleared, notified, info) VALUES(?,?,?,?,?,?,?,?)",
                           (uid, int(time.time()), "banned", json.dumps(["доступ закрыт админом"], ensure_ascii=False),
                            "admin", "", int(time.time()), "{}"))
            db.execute("UPDATE ac_flags SET status='banned' WHERE uid=?", (uid,))
            db.execute("UPDATE players SET flagged=1 WHERE id=?", (uid,))
        else:
            bans.pop(str(uid), None)
        _kv_set("bans", json.dumps(bans, ensure_ascii=False))
        db.commit()
        global _BANS
        _BANS = bans
    log.info("ban %s: %s by %s", "ON" if body.get("on") else "off", uid, user["id"])
    return 200, {"ok": True, "id": uid, "name": r[1], "username": r[2], "ban": bool(body.get("on")), "bans": ban_list()}

def ban_list():
    return [{"id": k, "name": (v or {}).get("n", ""), "t": (v or {}).get("t", 0), "why": (v or {}).get("why", "")}
            for k, v in sorted(_bans().items(), key=lambda kv: -int((kv[1] or {}).get("t", 0)))]

def admin_wipe(user, body):
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    if body.get("all"):
        if str(body.get("confirm") or "").strip().upper() != "СБРОС":
            return 400, {"ok": False, "reason": "confirm"}
        return 200, {"ok": True, "n": wipe_all()}
    with db_lock:
        r = find_player(body.get("who"))
    if not r:
        return 404, {"ok": False, "reason": "not found"}
    wipe_player(r[0])
    return 200, {"ok": True, "name": r[1], "username": r[2], "room": r[3]}

def admin_player(user, qs):
    """v219 admin panel: one player's card by @nick or id."""
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    with db_lock:
        r = find_player((qs.get("who") or [""])[0])
        if not r:
            return 404, {"ok": False, "reason": "not found"}
        uid = r[0]
        x = db.execute("SELECT name, username, cls, room, level, stars, skips, seen, first_seen, flagged FROM players WHERE id=?", (uid,)).fetchone()
        given = db.execute("SELECT COALESCE(SUM(n),0) FROM star_ledger WHERE uid=? AND what='admin-skips'", (uid,)).fetchone()[0]
        bought = db.execute("SELECT COALESCE(SUM(n),0) FROM star_ledger WHERE uid=? AND what='skips'", (uid,)).fetchone()[0]
        # v250: the full picture for the owners: the hero as the server holds him, real payments, where stars went, raids, anti-cheat
        sv = _save_of(uid)
        pays = db.execute("SELECT n, ts, refunded FROM star_pay WHERE uid=?", (uid,)).fetchall()
        # the adapter returns rows as dicts (RealDictCursor) and turns them into tuples by values():
        # without aliases every COALESCE would be named "coalesce" and overwrite the others, leaving fewer columns
        led = db.execute("SELECT what, COALESCE(SUM(delta),0) AS delta_sum, COALESCE(SUM(n),0) AS n_sum, COUNT(*) AS cnt FROM star_ledger WHERE uid=? GROUP BY what", (uid,)).fetchall()
        rd = db.execute("SELECT COALESCE(SUM(dmg),0) AS dmg_sum, COALESCE(MAX(best),0) AS best_max, COALESCE(SUM(hits),0) AS hits_sum, COUNT(*) AS cnt FROM raid_stats WHERE uid=?", (uid,)).fetchone()
        ac = db.execute("SELECT status, reasons FROM ac_flags WHERE uid=?", (uid,)).fetchone()
        pr = db.execute("SELECT pl.name, pl.username FROM partner_refs r LEFT JOIN players pl ON pl.id=r.partner WHERE r.ref=?", (uid,)).fetchone()
        sv_at = db.execute("SELECT ts FROM saves WHERE uid=?", (uid,)).fetchone()
        # v398: the names of the players behind «gift-from:<id>» / «gift-to:<id>», so the history reads «Подарок от Вася»
        gids = {as_int(w.split(":", 1)[1], 0, 10**15) for w, *_r in led if str(w).startswith(("gift-from:", "gift-to:"))}
        lnames = {}
        for gid in list(gids)[:200]:
            r = db.execute("SELECT name, username FROM players WHERE id=?", (gid,)).fetchone()
            if r:
                lnames[str(gid)] = (r[0] or "") + (f" @{r[1]}" if r[1] else "")
    paid = [(as_int(n, 0, 10**9), _epoch(t), bool(rf)) for n, t, rf in pays]
    try:
        acr = json.loads(ac[1]) if ac and ac[1] else []
    except ValueError:
        acr = []
    return 200, {"ok": True, "p": {"id": uid, "name": x[0], "username": x[1], "cls": x[2], "room": x[3], "level": x[4], "stars": x[5] or 0,
                                   "skips": x[6] or 0, "seen": x[7] or 0, "first": x[8] or 0, "flagged": x[9] or 0,
                                   "given": given, "bought": bought,
                                   "save": sv, "save_at": (lambda t: t / 1000 if t > 1e11 else t)(_epoch(sv_at[0])) if sv_at else 0,
                                   "paid": {"stars": sum(n for n, t, rf in paid if not rf), "count": sum(1 for n, t, rf in paid if not rf),
                                            "refunded": sum(n for n, t, rf in paid if rf), "last": max([t for n, t, rf in paid] or [0])},
                                   "ledger": [{"what": w, "delta": as_int(d, -10**12, 10**12), "n": as_int(n, -10**12, 10**12), "times": c} for w, d, n, c in led], "lnames": lnames,
                                   "raid": {"dmg": rd[0] or 0, "best": rd[1] or 0, "hits": rd[2] or 0, "chats": rd[3] or 0},
                                   "ac": {"status": ac[0], "reasons": acr} if ac else None,
                                   "ban": str(uid) in _bans(),
                                   "partner": ((pr[0] or "") + (" @" + pr[1] if pr[1] else "")).strip() if pr else None}}

def admin_skips(user, body):
    """v219 admin panel: give (or take back, n<0) rest skips; the player may be told in the bot."""
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    n = as_int(body.get("n"), -100000, 100000)
    if not n:
        return 400, {"ok": False, "reason": "n"}
    with db_lock:
        r = find_player(body.get("who"))
        if not r:
            return 404, {"ok": False, "reason": "not found"}
        uid = r[0]
        db.execute("UPDATE players SET skips=MAX(0, skips+?) WHERE id=?", (n, uid))
        db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (uid, 0, "admin-skips", n, time.time()))
        db.commit()
        left = db.execute("SELECT skips FROM players WHERE id=?", (uid,)).fetchone()[0]
    log.info("admin %s: skips %+d to %s", user["id"], n, uid)
    if body.get("tell") and n > 0:
        try:
            tg("sendMessage", chat_id=uid, text=f"🎁 <b>+{n} пропусков отдыха</b>\n\nТеперь их <b>{left}</b> — герой может драться без отдыха.", parse_mode="HTML",
               reply_markup={"inline_keyboard": [[{"text": "Войти в башню", "web_app": {"url": WEBAPP_URL}}]]})
        except Exception as e:
            log.info("skips note to %s not sent: %s", uid, e)
    return 200, {"ok": True, "skips": left, "n": n, "name": r[1], "username": r[2]}

def wipe_command(msg):
    """/сброс @ник (or id): the owner sees who it is and confirms with a button."""
    chat = msg["chat"]["id"]
    if (msg.get("from") or {}).get("id") not in ADMIN_IDS:
        return
    arg = (msg.get("text") or "").split(maxsplit=1)
    if len(arg) < 2:
        tg_try("sendMessage", chat_id=chat, text="Напиши так: /сброс @ник или /сброс 123456789 (id игрока).\nСбросить всех — кнопкой в админке игры.")
        return
    with db_lock:
        r = find_player(arg[1])
    if not r:
        tg_try("sendMessage", chat_id=chat, text=f"Игрок {arg[1]} не найден. Ник ищется только у тех, кто хоть раз открывал игру; можно указать id.")
        return
    uid, name, un, room, lvl = r
    tg_try("sendMessage", chat_id=chat, parse_mode="HTML",
           text=f"Сбросить прогресс {mention(uid, name, un)} ({html_esc(name or '')}, id {uid})?\nСейчас: этаж {room}, уровень {lvl}.\n\nГерой, вещи и этажи пропадут, из топа он уйдёт. Звёзды и пропуски останутся.",
           reply_markup={"inline_keyboard": [[{"text": "Сбросить", "callback_data": f"wp:go:{uid}"}, {"text": "Отмена", "callback_data": f"wp:no:{uid}"}]]})

def wipe_callback(cq):
    me = (cq.get("from") or {}).get("id")
    m = cq.get("message") or {}
    chat, mid = m.get("chat", {}).get("id"), m.get("message_id")
    if me not in ADMIN_IDS:
        tg_try("answerCallbackQuery", callback_query_id=cq["id"])
        return
    _, act, uid = (cq.get("data") or "").split(":", 2)
    if act != "go":
        tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Отменено")
        tg_try("editMessageText", chat_id=chat, message_id=mid, text="Сброс отменён.")
        return
    wipe_player(int(uid))
    tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Сброшено")
    tg_try("editMessageText", chat_id=chat, message_id=mid, text=f"Готово: прогресс игрока id {uid} сброшен. При следующем входе (или в течение пары секунд, если он сейчас в игре) он начнёт с первого этажа.")

def _save_gen(d):
    try:
        if isinstance(d, str):
            d = json.loads(d)
        g = float(d.get("gen") or 0)
        return min(g, time.time() * 1000 + 60000)
    except Exception:
        return 0

def _looks_restarted(new, old_raw):
    """v385 W2: a real «Новая игра» returns to the very first floor. A hero behind a newer generation that is NOT back at
    the start is the old progress with a fresh number — exactly the wipe detour this closes."""
    try:
        old = json.loads(old_raw) if isinstance(old_raw, str) else (old_raw or {})
    except ValueError:
        old = {}
    if not old:
        return True
    return as_int(new.get("maxCleared"), 0, 10**7) <= 1

def _w2_on():
    """v385 W2: the two new generation refusals start in shadow — they only write to the log. Once the log shows no
    honest player among them, the owner makes them hard with kv «w2:on» = 1. Until then a wrong guess can never lock
    an honest player out of his save."""
    return _kv_get("w2:on", "0") == "1"

def _w2_backfill():
    """v385 W2: one-time, at start-up. The tower's record (players) and the phone's hero (saves) are written by two
    different endpoints and can drift apart. Before anything starts reading the record, take the maximum of both, so the
    switch can never drop a player's floors. It only ever raises; a kv flag keeps it a single run. Pages of uids keep the
    memory flat on a big base."""
    if _kv_get("w2:backfilled", ""):
        return
    t0, n, last = time.time(), 0, 0
    try:
        while True:
            with db_lock:
                batch = db.execute("SELECT uid, data FROM saves WHERE uid>? ORDER BY uid LIMIT 200", (last,)).fetchall()
                for uid, raw in batch:
                    last = uid
                    try:
                        sv = json.loads(raw) if isinstance(raw, str) else {}
                    except ValueError:
                        continue
                    if not isinstance(sv, dict):
                        continue
                    st = sv.get("st") if isinstance(sv.get("st"), dict) else {}
                    room, lvl = as_int(sv.get("maxCleared"), 0, 10**7), as_int(sv.get("level"), 1, 10000)
                    win, kil, bos = (as_int(st.get("wins"), 0, 10**9), as_int(st.get("kills"), 0, 10**9),
                                     as_int(st.get("bosses"), 0, 10**9))
                    row = db.execute("SELECT room, level, wins, kills, bosses FROM players WHERE id=?", (uid,)).fetchone()
                    if not row:
                        continue
                    nr, nl = max(row[0] or 0, room), max(row[1] or 1, lvl)
                    nw, nk, nb = max(row[2] or 0, win), max(row[3] or 0, kil), max(row[4] or 0, bos)
                    if (nr, nl, nw, nk, nb) != (row[0] or 0, row[1] or 0, row[2] or 0, row[3] or 0, row[4] or 0):
                        db.execute("UPDATE players SET room=?, level=?, wins=?, kills=?, bosses=? WHERE id=?",
                                   (nr, nl, nw, nk, nb, uid))
                        n += 1
                db.commit()
            if not batch:
                break
        with db_lock:
            _kv_set("w2:backfilled", str(int(time.time())))
            db.commit()
        log.info("w2 backfill: %s players raised to their own maximum in %.1fs", n, time.time() - t0)
    except Exception as e:
        log.warning("w2 backfill: %s", e)

def _restart_hero(uid, new, old_raw):
    """A «Новая игра»: the tower records follow the new hero (the leaderboard and the podium drop the old floor),
    and today's quests keep the fights already won today. Caller holds db_lock."""
    st = new.get("st") or {}
    room = as_int(new.get("maxCleared"), 0, 10**7)
    db.execute("""UPDATE players SET room=?, level=?, kills=?, bosses=?, wins=?, cls=?, reached=?, updated=? WHERE id=?""",
               (room, as_int(new.get("level"), 1, 10000), as_int(st.get("kills")), as_int(st.get("bosses")), as_int(st.get("wins")),
                str(new.get("cls") or "")[:20], time.time(), time.time(), uid))
    try:
        old = json.loads(old_raw) if old_raw else {}
    except Exception:
        old = {}
    k = f"qb:{uid}:{q_day()}"
    r = db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    if r:
        done_today = max(0, as_int((old.get("st") or {}).get("wins"), 0, 10**9) - as_int(r[0], -10**9))
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (k, str(as_int(st.get("wins"), 0, 10**9) - done_today)))
    db.execute("DELETE FROM ac_state WHERE uid=?", (uid,))
    log.info("hero restarted by %s: floor %s", uid, room)

# ---- v251 economy check: wealth can't grow faster than it can be earned
# wealth = gold + what the bag would sell for (crafting turns gold into things worth less, selling turns things into the same gold,
# so neither raises it). Between two saves it may grow by: the fights fought (each at most a boss's gold and a legendary item of
# the floor), what the server itself paid (chat bosses, group bosses, duels, quests, the wheel of luck, gifts — counted in
# ecr:<uid>) and a margin per hour for small things the phone pays alone (the daily wheel, chests). Cores likewise.
ECO_SLACK_H = 1         # v431: one luckiest fight's worth per hour on top (was 10): every legal source is a fight or a payout the server books
ECO_HARD_X = 1.25       # v431: a quarter above the running allowance is refused (v429: 2×, before: 6× a fresh allowance at every save)
ECO_HARD_MIN = 25
_RVAL = (1, 2, 4, 8, 16)

def _ecr_add(uid, g=0, c=0, i=0, u=0, x=0, d=0):
    """Caller holds db_lock. Gold, cores, items and «gold units» of the wheel the server handed out, each with its time:
    a check counts what was paid from an hour before the previous save on, so a payment the phone books a save later
    is never missed (counting one twice only makes the check kinder)."""
    try:
        e = json.loads(_kv_get(f"ecr:{uid}", "") or "[]")
    except ValueError:
        e = []
    if not isinstance(e, list):
        e = []
    now = time.time()
    e = [r for r in e if isinstance(r, list) and len(r) in (5, 7) and now - r[0] < 2 * 86400][-400:]
    # v430: + experience and dust the server paid (quests, bosses, clan wars, friends, partners) for their own allowances
    e.append([now, max(0, int(g or 0)), max(0, int(c or 0)), max(0, int(i or 0)), max(0, int(u or 0)), max(0, int(x or 0)), max(0, int(d or 0))])
    _kv_set(f"ecr:{uid}", json.dumps(e))

def _ecr_since(uid, t0):
    try:
        e = json.loads(_kv_get(f"ecr:{uid}", "") or "[]")
    except ValueError:
        e = []
    tot = [0, 0, 0, 0, 0, 0]          # gold, cores, items, wheel gold units, experience, dust
    for x in e if isinstance(e, list) else []:
        if isinstance(x, list) and len(x) in (5, 7) and x[0] >= t0:
            for k in range(len(x) - 1):
                tot[k] += x[k + 1]
    return tot

def _eco_of(sv):
    inv = sv.get("inv") if isinstance(sv.get("inv"), list) else []
    w = 0
    for it in inv:
        if isinstance(it, dict):
            try:
                w += round((3 + float(it.get("ilvl") or 0) * 1.25) * _RVAL[max(0, min(4, int(it.get("rarity") or 0)))])
            except (TypeError, ValueError):
                pass
    mats = sv.get("mats") if isinstance(sv.get("mats"), dict) else {}
    st = sv.get("st") if isinstance(sv.get("st"), dict) else {}
    uids = [as_int(it.get("uid"), 0, 10**12) for it in inv if isinstance(it, dict)]
    return {"w": as_int(sv.get("gold"), -10**15, 10**15) + w, "c": as_int(mats.get("core"), 0, 10**12), "n": len(uids),
            "mu": max(uids or [0]), "f": as_int(st.get("wins"), 0, 10**9) + as_int(st.get("losses"), 0, 10**9),
            "room": as_int(sv.get("maxCleared"), 0, 10**6)}

ECO_CAP_H = 4           # v431: the allowance saved up while away covers at most 4 h (autofarm plays at most 3 h of missed time)
_DUST_RV = (1, 2, 4, 8, 16)
_ITEM_FIXED = ("tid", "slot", "rarity", "demonic", "infernal", "unique", "legendSet")

def _xp_need(lv):
    return round(100 * 1.16 ** (lv - 1) + 25 * (lv - 1)) if lv <= 30 else round(8115 * (lv / 30) ** 2.2)

_XPT = [0, 0]
def _xp_total(sv):
    """All experience a hero of this level and xp ever earned (cumulative table, grown on demand)."""
    lv = as_int(sv.get("level"), 1, 6000)
    while len(_XPT) <= lv:
        _XPT.append(_XPT[-1] + _xp_need(len(_XPT) - 1))
    return _XPT[lv] + as_int(sv.get("xp"), 0, 10**15)

def _items_by_uid(sv):
    out = {}
    for it in sv.get("inv") if isinstance(sv.get("inv"), list) else []:
        if isinstance(it, dict):
            out[as_int(it.get("uid"), 0, 10**12)] = it
    return out

def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0

def _item_diff(old, new):
    """v430: what the items of a save may become from the stored one. Returns (violation | None, unpaid gold, unpaid dust,
    dust from dismantled items). The game changes an item it keeps only by upgrading (up, may also fall back), reforging
    (ilvl up), enchanting (mod/fx); its kind, colour, fusion depth and special flags never change. A fusion makes a NEW item
    one level deeper than the deepest it ate, from at least two items. Stats of an item that was not upgraded or reforged
    cannot grow. Upgrades and reforges cost gold and dust: their price is added to what the save must have paid."""
    A, B = _items_by_uid(old), _items_by_uid(new)
    gold = dust = 0.0
    for uid_, nb in B.items():
        oa = A.get(uid_)
        if not oa:
            continue
        for k in _ITEM_FIXED:
            if (oa.get(k) or 0) != (nb.get(k) or 0):
                return f"вещь {uid_}: изменилось «{k}»", 0, 0, 0
        if as_int(oa.get("fused"), 0, 999) != as_int(nb.get("fused"), 0, 999):
            return f"вещь {uid_}: изменилась глубина слияния", 0, 0, 0
        la, lb = oa.get("lock") or {}, nb.get("lock") or {}
        if not la and isinstance(lb, dict) and nb.get("unique"):
            la = lb      # v439: an old unique item without its eternal property gets one when the game loads (start())
        if not isinstance(la, dict) or not isinstance(lb, dict) or set(la) != set(lb) or \
                any(_num(lb[k]) > _num(la[k]) * 1.001 + 0.1 for k in lb):      # normItem only ever scales it down
            return f"вещь {uid_}: изменилось вечное свойство", 0, 0, 0
        ia, ib = as_int(oa.get("ilvl"), 1, 10**6), as_int(nb.get("ilvl"), 1, 10**6)
        if ib < ia:
            return f"вещь {uid_}: уровень упал", 0, 0, 0
        ua, ub = as_int(oa.get("up"), 0, 999), as_int(nb.get("up"), 0, 999)
        r = max(0, min(4, as_int(nb.get("rarity"), 0, 4)))
        if ib > ia:                       # a reforge: its price (Logic.reforgeCost)
            d, k = ib - ia, 1 + math.log(1 + max(0, ib - 100) / 150)
            dust += d * _DUST_RV[r] * 0.6 * k
            gold += d * 20 * (1 + r) * k
        for n in range(ua, ub):           # the upgrades made since (Logic.upgradeCost)
            dust += 7 * (n + 1) ** 1.5 * (1 + ib / 25) * (1 + r * 0.3)
            gold += 40 * (n + 1) * (1 + ib / 10)
        if ub <= ua and ib == ia and nb.get("upv2") == oa.get("upv2") and nb.get("st0") == oa.get("st0"):
            sa, sb = oa.get("stats") or {}, nb.get("stats") or {}
            for k, v in (sb.items() if isinstance(sb, dict) else []):
                if _num(v) > _num(sa.get(k, 0)) * 1.001 + 1:
                    return f"вещь {uid_}: «{k}» выросло без улучшения ({sa.get(k, 0)} → {v})", 0, 0, 0
        if nb.get("mod") != oa.get("mod"):   # an enchantment (Logic.enchantCost)
            dust += 20 * (1 + ib / 20)
    gone = [it for u_, it in A.items() if u_ not in B]
    fresh = [it for u_, it in B.items() if u_ not in A]
    deep = max([as_int(it.get("fused"), 0, 999) for it in gone] or [0])
    need = sum(1 for it in fresh if as_int(it.get("fused"), 0, 999) > 0)
    # v441: an item that came AND went between two saves (bought or dropped, then fused at once) is in neither save. Every
    # item takes the next number of the save's counter (S.uid), so the numbers used since the stored save and not found in
    # the new one are such items — they count as eaten by the fusion (and a fusion made of them may be one step deeper).
    u_old = max(as_int(old.get("uid"), 0, 10**12), max(A) + 1 if A else 0)
    u_new = as_int(new.get("uid"), 0, 10**12)
    unseen = 0
    if need:
        if any(as_int(it.get("uid"), 0, 10**12) >= u_new for it in fresh if as_int(it.get("fused"), 0, 999) > 0):
            return "номер новой сплавленной вещи больше счётчика вещей", 0, 0, 0   # the game numbers every item below S.uid
        unseen = max(0, min(u_new - u_old, 50) - sum(1 for u_ in B if u_ >= u_old))
        # and a shop item of the stored save that was bought and fused at once: gone from the shop, in neither bag
        def shop_uids(sv):
            sh = sv.get("shop") if isinstance(sv.get("shop"), dict) else {}
            return {as_int(it.get("uid"), 0, 10**12) for it in (sh.get("items") if isinstance(sh.get("items"), list) else []) if isinstance(it, dict)}
        so_, sn_ = shop_uids(old), shop_uids(new)
        unseen += sum(1 for u_ in so_ - sn_ if u_ not in B and u_ < u_old)
    for it in fresh:
        f = as_int(it.get("fused"), 0, 999)
        # v442: several fusions can fall between two accepted saves (fusing a fused item again within 6 s, a lost
        # connection, a refused save) — every one goes one step deeper. The game counts them (st.fuse); that counter is
        # itself held to the items gone (see the counters in _eco_check).
        sa_, sb_ = old.get("st") if isinstance(old.get("st"), dict) else {}, new.get("st") if isinstance(new.get("st"), dict) else {}
        dfuse = max(1, min(20, as_int(sb_.get("fuse"), 0, 10**9) - as_int(sa_.get("fuse"), 0, 10**9),
                           len(gone) + unseen - 1))          # k fusions in a chain eat at least k+1 items
        if f > deep + dfuse + unseen // 2:
            return f"новая вещь со слиянием ×{f}, а глубже ×{deep} в тигле не было", 0, 0, 0
    if need and len(gone) + unseen < 2 * need:
        return f"новых вещей после слияния {need}, а ушло всего {len(gone)}", 0, 0, 0
    salv = 0.0
    for it in gone:                       # what dismantling them could give (Logic.dismantle), ×1.05
        r = max(0, min(4, as_int(it.get("rarity"), 0, 4)))
        salv += _DUST_RV[r] * (1 + as_int(it.get("ilvl"), 1, 10**6) * 0.1) * (1.5 if it.get("unique") else 1) * (1 + as_int(it.get("up"), 0, 999) * 0.15) * 1.05 + 1
    return None, gold, dust, salv

def _eco_check(uid, old, new):
    """Caller holds db_lock. Returns (hard message | None, soft message | None) for one save following another.
    v429: a running allowance (kv eco:<uid> = {t, bw, bc}) — it grows with the fights the save brings, the server's own
    payouts and real time, and the save spends it. Before, every save got «3 luckiest fights» of its own and only ×6 of
    the allowance was refused: a save sent by hand every few seconds added ~380 000 gold each, without end."""
    now = time.time()
    try:
        prev = json.loads(_kv_get(f"eco:{uid}", "") or "null")
    except ValueError:
        prev = None
    a, b = _eco_of(old), _eco_of(new)
    # Legacy stars converted to cores once. The migration never exempts the rest of the save.
    migrated = as_int(old.get("stars"), 0, 10**9) if new.get("starsMig") and not old.get("starsMig") else 0
    if not isinstance(prev, dict):
        prev = {"t": now - 3600}         # the first look at this player: as if his last save were an hour ago
    dt = max(0.0, now - (prev.get("t") or now))
    # v429: the server's payouts since the previous look exactly — they stay in the running allowance until spent, so a payout
    # the phone books a save later is still covered; the old hour of overlap would add the same payout at every save
    dg, dc, di, du, dx, dd = _ecr_since(uid, prev.get("t") or now)
    room = max(a["room"], b["room"]) + 1
    gold_f = (8 + room * 3.2) * 0.65 * 1.15 * 4 * 1.5 * 4 * 2
    item_f = (3 + (room + 5) * 1.25) * 16
    per = gold_f + 2 * item_f
    fights = max(0, b["f"] - a["f"])     # held to real time by the pace check (v428)
    bw0 = prev.get("bw") if isinstance(prev.get("bw"), (int, float)) else per
    bc0 = prev.get("bc") if isinstance(prev.get("bc"), (int, float)) else 0.0
    capw = (ECO_CAP_H * 3600 / 30 + 20) * per          # v431: at most a fight every 30 s for 4 h, banked
    # v431: a fight adds a quarter of the luckiest fight — about twice what the best-geared hero earns on average (measured:
    # the luckiest is ~8× the average on every floor). The bank starts with one luckiest fight and gains one an hour, and an
    # honest player's surplus banks up too, so a lucky drop is always covered; a forged one gets at most double the income.
    allow_w = min(capw, bw0 + fights * per / 4 + dt / 3600 * ECO_SLACK_H * per) + dg + di * item_f * 1.3 + du * gold_f
    bad, ugold, udust, salv = _item_diff(old, new)
    if bad:
        return bad, None
    gained = b["w"] - a["w"] + ugold          # v430: an upgrade or reforge the save did not pay for counts as wealth
    new_items = 0
    if isinstance(new.get("inv"), list):
        new_items = sum(1 for it in new["inv"] if isinstance(it, dict) and as_int(it.get("uid"), 0, 10**12) > a["mu"])
    removed = max(0, a["n"] - (b["n"] - new_items))
    allow_c = min(ECO_CAP_H * 3600 / 30 * 7 + 20, bc0 + fights * 7 + dt / 3600 * 2) + removed * 3 + dc
    gc = b["c"] - a["c"] - migrated
    # v430: dust and experience have running allowances of their own, like gold
    dust_f = (2 + room * 0.12) * 1.15 * 2 * 8 * 2.5
    xp_f = (18 + room * 7 + room * room * 0.05) * 3 * 1.5 * 2 * 1.6 * 1.3 + (18 + room * 7) * 1.2
    bd0 = prev.get("bd") if isinstance(prev.get("bd"), (int, float)) else dust_f
    bx0 = prev.get("bx") if isinstance(prev.get("bx"), (int, float)) else xp_f / 4
    # One starter margin through level five, consumed like other XP.
    if a["room"] <= 40 and old.get("level", 1) == 1 and not prev.get("starter"):
        bx0 += sum(_xp_need(lv) for lv in range(1, 5))
    capf = ECO_CAP_H * 3600 / 30 + 20
    allow_d = min(capf * dust_f, bd0 + fights * dust_f / 4 + dt / 3600 * ECO_SLACK_H * dust_f) + dd + salv
    allow_x = min(capf * xp_f, bx0 + fights * xp_f / 4 + dt / 3600 * ECO_SLACK_H * xp_f / 4) + dx * 1.6
    gd = as_int((new.get("mats") or {}).get("dust") if isinstance(new.get("mats"), dict) else 0, -10**15, 10**15) \
        - as_int((old.get("mats") or {}).get("dust") if isinstance(old.get("mats"), dict) else 0, -10**15, 10**15) + udust
    gx = _xp_total(new) - _xp_total(old)
    # v431: the fortune wheel after a won fight gives «+1 уровень» (2 % of spins) — a whole level with no experience. Those
    # levels draw on credits of their own: 0.05 a fight (2.5× the odds), one to start, at most 5; what the experience
    # allowance does not cover is taken as wheel levels, a level's experience each.
    wins_d = max(0, as_int(((new.get("st") or {}) if isinstance(new.get("st"), dict) else {}).get("wins"), 0, 10**9)
                 - as_int(((old.get("st") or {}) if isinstance(old.get("st"), dict) else {}).get("wins"), 0, 10**9))
    bl0 = prev.get("bl") if isinstance(prev.get("bl"), (int, float)) else 1.0
    bl0 += as_int(_kv_get(f"wlv:{uid}", 0), 0, 10**6)     # v439: wheel levels the server rolled before the first eco look
    allow_l = max(bl0, min(5.0, bl0 + wins_d * 0.05))      # v439: the server's own wheel levels are kept whole
    wheel_lv = 0
    if gx > allow_x * (1.2 if not fights else ECO_HARD_X) and as_int(new.get("level"), 1, 10**6) > as_int(old.get("level"), 1, 10**6):
        lv_n = as_int(new.get("level"), 1, 10**6)
        rest_x = gx - allow_x
        while rest_x > 0 and wheel_lv < int(allow_l) and lv_n - wheel_lv > as_int(old.get("level"), 1, 10**6):
            rest_x -= _xp_need(lv_n - 1 - wheel_lv)
            wheel_lv += 1
        gx = max(0, rest_x) + min(allow_x, gx)
        if rest_x <= 0:
            gx = min(gx, allow_x)
    lvl_down = as_int(new.get("level"), 1, 10**6) < as_int(old.get("level"), 1, 10**6)
    strict = fights == 0          # v431: with no fight in between only the server's payouts and the hour's slack explain a gain
    if (gd > ECO_HARD_X * allow_d or (strict and gd > allow_d * 1.2)) and gd > 50:
        return f"пыли +{int(gd)}, запас {int(allow_d)}", None
    if (gx > ECO_HARD_X * allow_x or (strict and gx > allow_x * 1.2)) and gx > 100 and not lvl_down:
        return f"опыта +{int(gx)} (ур. {old.get('level')} → {new.get('level')}), запас {int(allow_x)}", None
    msg = None
    if gained > allow_w:
        msg = f"богатство +{int(gained)} за {_ac_dur(dt) if dt >= 1 else 'мгновенно'} ({fights} боёв), запас {int(allow_w)}"
        if gained > ECO_HARD_X * allow_w or (fights == 0 and gained > allow_w * 1.2 + 100):
            return msg, None
    if gc > allow_c:
        m2 = f"ядер +{gc}, запас {int(allow_c)}"
        if (gc > ECO_HARD_X * allow_c or (fights == 0 and gc > allow_c * 1.2)) and gc > 3:          # v431: was > 50 — five cores a save went through forever
            return m2, None
        msg = msg or m2
    # v430: the counters the daily quests read can't run ahead of the fights and the gold either
    so, sn = old.get("st") if isinstance(old.get("st"), dict) else {}, new.get("st") if isinstance(new.get("st"), dict) else {}
    def dst(k):
        return as_int(sn.get(k), 0, 10**12) - as_int(so.get(k), 0, 10**12)
    gone_n = max(0, a["n"] - (b["n"] - new_items))
    limits = (("kills", fights * 40 + 50), ("ekills", fights + 3), ("bkills", fights + 3), ("items", fights * 3 + new_items + 10),
              ("fuse", gone_n // 2 + 2), ("upg", 60), ("wheel", fights + 3), ("mb", 3),
              ("goldTotal", max(0, allow_w) * 1.2 + 1000))
    for k, lim in limits:
        if k == "kills" and dst(k) > fights * 40 + (10 if fights else 0) and isinstance(new.get("st"), dict):
            # v436: kills alone is no reason to throw a hero back — the clan war / raid viewers used to add their kills to
            # the hero's own counter. The server keeps only what the fights explain; the save goes through.
            # v440: 40 a fight (+10), and NONE with no fight between two saves — before, +50 a save filled the kill quests
            # without playing. A fight still running at a save loses nothing: its kills come with the next save, the one
            # that brings the fight, and 40 a fight covers them.
            new["st"]["kills"] = as_int(so.get("kills"), 0, 10**12) + int(fights * 40 + (10 if fights else 0))
            continue
        if dst(k) > lim:
            return f"счётчик {k} +{dst(k)}, можно {int(lim)}", None
    # A rejected batch must not mint another allowance on every retry.
    undo = _UNSPENT.setdefault(uid, {})
    for key in (f"eco:{uid}", f"wlv:{uid}"):
        undo[key] = _kv_get(key, "")
    state = {"t": now, "starter": 1, "bw": max(0, allow_w - max(0, gained)), "bc": max(0, allow_c - max(0, gc)),
             "bd": max(0, allow_d - max(0, gd)), "bx": max(0, allow_x - max(0, gx)), "bl": max(0, allow_l - wheel_lv)}
    _kv_set(f"eco:{uid}", json.dumps(state))
    db.execute("DELETE FROM kv WHERE k=?", (f"wlv:{uid}",))
    return None, msg

# ---- v257 pace check: wins, floors and levels can't grow faster than fights can be fought
# A fight is followed by rest (rest_seconds() from level 20, from 60 s below — v247) unless a rest skip is spent, and every
# skip is spent on the server (star_ledger «skip-used»). So between two saves the fights (wins + losses) are at most
# time / rest + skips spent; the wheel's rare «Сброс отдыха» (1 in 100) and clocks are covered by ×1.5 and +10 on top.
# A floor needs a won fight, so floors are held by the same count (the save check keeps the record within wins + 5).
PACE_X, PACE_PLUS = 1.5, 10

def _rest_floor_s(level):   # v371: «level» is the floor now
    """The shortest rest the game could have used lately for a hero of this level (seconds): today's setting, or the one
    before it if the owner changed it within a day — a phone that has not reloaded still uses the old one."""
    cfg = rest_seconds()
    try:
        prev = json.loads(_kv_get("rest_prev", "null") or "null")
        if prev and time.time() - prev.get("t", 0) < 86400:
            cfg = min(cfg, int(prev.get("s", cfg)))
    except (ValueError, TypeError):
        pass
    fl = max(1, level)                # v371: the floor the hero is on (record + 1): no rest on floor 1, full from floor 100
    return cfg * max(0.0, min(1.0, (fl - 1) / 99))

_UNSPENT = {}            # v430: uid → {kv key: state before this save spent it}, put back if a later check refuses the save

def _unspend(uid):
    """Caller holds db_lock."""
    for k, v in (_UNSPENT.pop(uid, None) or {}).items():
        _kv_set(k, v)

_SKID = {"t": 0, "ids": None}
def _skill_ids():
    """The skill ids of the game as it is now (from the anti-cheat worker, refreshed every 10 min). Empty if unknown —
    then a skill taken out of a save is not counted (a renamed skill must never look like a free reset)."""
    global AC_SAVE
    if _SKID["ids"] is None or time.time() - _SKID["t"] > 600:
        _SKID["t"] = time.time()
        try:
            if AC_SAVE is None and NODE:
                AC_SAVE = _ACWorker()
            r = AC_SAVE.call({"op": "ids"}, timeout=5) if AC_SAVE else None
            if r and isinstance(r.get("skills"), list):
                _SKID["ids"] = set(r["skills"])
        except Exception:
            pass
    return _SKID["ids"] or set()

def _paid_bypass(uid, old, new):
    """Caller holds db_lock. v430: a class change, a path change and a skill reset are bought with stars on the server
    (star_ledger «class» / «path» / «reset»). A save that does one of them with no such purchase in the last day is refused —
    before, a save edited by hand did them for free. The first class and the first path are free in the game too."""
    if uid in ADMIN_IDS:
        return None
    t0 = time.time() - 86400
    def bought(what):
        return db.execute("SELECT 1 FROM star_ledger WHERE uid=? AND what=? AND ts>?", (uid, what, t0)).fetchone() is not None
    oc, nc = str(old.get("cls") or ""), str(new.get("cls") or "")
    if oc and nc != oc and not bought("class"):
        return f"класс {oc} → {nc} без покупки"
    op, np_ = str(old.get("path") or ""), str(new.get("path") or "")
    if op and np_ != op and nc == oc and not bought("path") and not bought("reset"):
        return f"путь {op} → {np_} без покупки"
    if nc == oc:
        sa = old.get("skills") if isinstance(old.get("skills"), dict) else {}
        sb = new.get("skills") if isinstance(new.get("skills"), dict) else {}
        drop = 0
        # v437: the game gives every hero ONE free mastery reset (it marks the save «mNew289»). The server remembers that it
        # has seen it (kv mnf:<uid>), so taking the mark out and putting it back does not make a second free reset.
        m_free = False
        if new.get("mNew289") and not old.get("mNew289") and not _kv_get(f"mnf:{uid}", ""):
            m_free = True
            _UNSPENT.setdefault(uid, {})[f"mnf:{uid}"] = ""
            _kv_set(f"mnf:{uid}", str(int(time.time())))
        for k, v in sa.items():
            if str(k).startswith("m_") and (m_free or as_int(new.get("level"), 1, 10**6) < 35):
                continue                       # v381: mastery below level 35 is taken back by the game itself
            if k in sb:
                drop += max(0, as_int(v, 0, 10**6) - as_int(sb.get(k), 0, 10**6))
            elif k in _skill_ids():            # taken out entirely, though the game still has it
                drop += as_int(v, 0, 10**6)
        if drop > 2 and not bought("reset") and not bought("path"):
            return f"очки навыков сняты ({drop}) без сброса"
    return None

# ---- v432 fight permits: the rest between fights is kept by the SERVER. Before a tower fight the game asks /api/fight/go;
# the server answers yes only when the hero's rest is over (its own clock: rest by floor, clan perk, ×0.9), right after a
# rest skip was spent (stars_skip clears it), or from a small credit for the wheel's «Сброс отдыха» (1 % of spins: credit
# 0.03 a fight, one to start, at most 3). Each yes is a permit; a save uses new permits, any carried from an unfinished fight,
# and a bounded allowance for lost replies. A phone whose rest was zeroed by hand (F12) gets «wait N s» and its fights are not counted.
FTK_GRACE_H = 48         # players who have never asked a permit keep the old time pace for this long after the update

# v447: fight_go issues permits in memory. Gate refresh and first registration can still use the database. Before, it waited for db_lock behind
# every other player's save (the v429-v432 checks made a save hold the lock much longer): with many players on, the answer
# came after seconds or never — and the «Сражаться» button did nothing (log «fight button nothing … pend:true»). Now the
# permit is answered from memory at once; a writer thread stores the changed ones in kv «ftk:<uid>» every few seconds, and
# at start everything is read back. The hero's floor and clan rest perk the permit needs are kept in memory too (taken at
# every accepted save).
_FTK = {}                # uid -> {"n": permits given, "u": rest over at (server time), "c": wheel/clock credit}
_FTK_DIRTY = set()
_FLOOR = {}              # uid -> the record floor (maxCleared) last seen
_PERK_REST = {}          # uid -> the clan's rest perk in %, last seen
_PERK_T = {}             # uid -> when it was looked up
_ftk_mem = threading.Lock()
_REST_CFG = {"s": None, "prev": None, "t": 0.0}   # rest setting and the one before it (refreshed by the writer thread)
_FTK_T0 = [0.0]

def _ftk(uid):
    with _ftk_mem:
        v = _FTK.get(uid)
        return dict(v) if v else None

def _ftk_put(uid, v):
    with _ftk_mem:
        _FTK[uid] = dict(v)
        _FTK_DIRTY.add(uid)

def _ftk_load():
    """At start: every stored permit record, the record floors and the rest setting into memory."""
    with db_lock:
        for k, v in db.execute("SELECT k, v FROM kv WHERE k LIKE 'ftk:%'").fetchall():
            try:
                uid = int(k[4:])
                d = json.loads(v)
            except (ValueError, TypeError):
                continue
            if isinstance(d, dict):
                _FTK[uid] = d
        for uid, room in db.execute("SELECT id, room FROM players").fetchall():
            _FLOOR[int(uid)] = as_int(room, 0, 10**7)
        try:
            _FTK_T0[0] = float(_kv_get("ftk:t0", "0") or 0)
        except ValueError:
            _FTK_T0[0] = 0.0
        if not _FTK_T0[0]:
            _FTK_T0[0] = time.time()
            _kv_set("ftk:t0", str(_FTK_T0[0]))
        _rest_cfg_refresh()
        db.commit()
    log.info("permits in memory: %d heroes, %d floors", len(_FTK), len(_FLOOR))

def _rest_cfg_refresh():
    """Caller holds db_lock."""
    _REST_CFG["s"] = rest_seconds()
    try:
        _REST_CFG["prev"] = json.loads(_kv_get("rest_prev", "null") or "null")
    except ValueError:
        _REST_CFG["prev"] = None
    _REST_CFG["t"] = time.time()

def _rest_floor_mem(fl):
    """_rest_floor_s from memory (no database)."""
    cfg = _REST_CFG["s"] if _REST_CFG["s"] is not None else REST_DEFAULT
    prev = _REST_CFG["prev"]
    if isinstance(prev, dict) and time.time() - prev.get("t", 0) < 86400:
        try:
            cfg = min(cfg, int(prev.get("s", cfg)))
        except (TypeError, ValueError):
            pass
    return cfg * max(0.0, min(1.0, (max(1, fl) - 1) / 99))

def _ftk_seen(uid, max_cleared=None, perk_rest=None):
    """An accepted save (caller holds db_lock): what the permit needs about the hero."""
    if max_cleared is not None:
        _FLOOR[uid] = max(as_int(max_cleared, 0, 10**7), 0)
    if perk_rest is not None:
        _PERK_REST[uid] = perk_rest

def _ftk_writer():
    while True:
        time.sleep(3)
        with _ftk_mem:
            dirty = list(_FTK_DIRTY)
            _FTK_DIRTY.clear()
            rows = [(u, json.dumps(_FTK[u])) for u in dirty if u in _FTK]
        try:
            with db_lock:
                for u, v in rows:
                    _kv_set(f"ftk:{u}", v)
                if time.time() - _REST_CFG["t"] > 30:
                    _rest_cfg_refresh()
                _GATE_C[1], _GATE_C[0] = gate_closed(), time.time()   # v450: keep the gate off the request path (no lock for reads)
                db.commit()
        except Exception as e:                       # never let the writer die: try those again next time
            log.error("permit writer: %s", e)
            try:
                db.rollback()
            except Exception:
                pass
            with _ftk_mem:
                _FTK_DIRTY.update(u for u, _ in rows)

def fight_go(user, body):
    uid, now = user["id"], time.time()
    if not rate_ok(uid, "fightgo"):
        return 200, {"ok": False, "reason": "slow", "wait": 1}
    # v447: memory only — no db_lock (see _FTK)
    fl = _FLOOR.get(uid, 0) + 1
    perk = _PERK_REST.get(uid, 35)          # not seen yet: the largest clan perk, so the server is never stricter than the game
    rest = _rest_floor_mem(fl) * (1 - perk / 100) * 0.9
    with _ftk_mem:
        v = dict(_FTK.get(uid) or {"n": 0, "u": 0, "c": 1.0})
        left = (v.get("u") or 0) - now
        if left > 1.5 and uid not in ADMIN_IDS:
            if (v.get("c") or 0) >= 1:
                v["c"] = round(v["c"] - 1, 3)          # the wheel's «Сброс отдыха», or a clock a little off
            else:
                return 200, {"ok": False, "wait": int(left + 0.999)}
        v["n"] = int(v.get("n") or 0) + 1
        v["u"] = now + rest
        v["c"] = round(min(3.0, (v.get("c") or 0) + 0.03), 3)
        _FTK[uid] = v
        _FTK_DIRTY.add(uid)
    return 200, {"ok": True}

# ---- v439 the fortune wheel is spun by the SERVER. Before, the phone rolled it and the server could only guess (credits): a
# «Сброс отдыха» the guess did not cover was lost (the next permit said «wait»), and a «+1 уровень» could get a save refused.
# Now the game asks /api/wheel/spin after a won fight; the server rolls, applies what concerns it (rest reset → the next
# permit comes at once; a level → a level credit; gold, experience, an item → the save's allowance) and tells the game what
# came up. One spin per fight permit, from a bank of at most 6 (raid fights ask no permit).
WHEEL_SRV = (("none", 20), ("gold", 26), ("reset", 1), ("xp", 19.4), ("none", 10), ("gold3", 9), ("item", 5), ("x2", 7),
             ("legend", 0.6), ("level", 2))

def wheel_spin(user, body):
    uid, now = user["id"], time.time()
    if not rate_ok(uid, "wheel"):
        return 200, {"ok": False, "reason": "rate"}
    with db_lock:
        v = _ftk(uid) or {"n": 0, "u": 0, "c": 1.0}
        try:
            w = json.loads(_kv_get(f"whl:{uid}", "null") or "null") or {}
        except ValueError:
            w = {}
        # a bank of spins: one more for every fight permit since the last spin, at most 6 (raid fights have no permit)
        pn = as_int(v.get("n"), 0, 10**9)
        if "n" not in w or pn < as_int(w.get("n"), 0, 10**9):
            w = {"n": pn, "b": 3.0}
        w["b"] = min(6.0, float(w.get("b") or 0) + (pn - as_int(w.get("n"), 0, 10**9)))
        w["n"] = pn
        if w["b"] < 1 and uid not in ADMIN_IDS:
            _kv_set(f"whl:{uid}", json.dumps(w))
            db.commit()
            return 200, {"ok": False, "reason": "no_fight"}
        w["b"] = max(0.0, w["b"] - 1)
        tot = sum(x[1] for x in WHEEL_SRV)
        x = random.random() * tot
        k = 0
        for k, (_, wt) in enumerate(WHEEL_SRV):
            x -= wt
            if x <= 0:
                break
        pid = WHEEL_SRV[k][0]
        room = max(1, _FLOOR.get(uid, 0) + 1)      # v447: from memory (the last accepted save; it may be a fight behind)
        out = {"ok": True, "k": k, "id": pid}
        if pid in ("gold", "gold3"):
            g = round((20 + room * 6) * (3 if pid == "gold3" else 1))
            out["gold"] = g
            _ecr_add(uid, g=g)
        elif pid == "xp":
            xp = round((18 + room * 7) * 1.2)
            out["xp"] = xp
            _ecr_add(uid, x=xp)
        elif pid in ("item", "legend"):
            _ecr_add(uid, i=1)
        elif pid == "reset":
            with _ftk_mem:
                cur_v = dict(_FTK.get(uid) or v)
                cur_v["u"] = 0
                _FTK[uid] = cur_v
                _FTK_DIRTY.add(uid)
        elif pid == "level":
            try:
                e = json.loads(_kv_get(f"eco:{uid}", "null") or "null")
            except ValueError:
                e = None
            if isinstance(e, dict):
                e["bl"] = round(float(e.get("bl") or 0) + 1, 2)
                _kv_set(f"eco:{uid}", json.dumps(e))
            else:
                _kv_set(f"wlv:{uid}", str(as_int(_kv_get(f"wlv:{uid}", 0), 0, 10**6) + 1))
        _kv_set(f"whl:{uid}", json.dumps(w))
        db.commit()
    return 200, out

def _ftk_skip(uid):
    """Caller holds db_lock. A rest skip was spent: the next permit may come at once."""
    with _ftk_mem:
        v = dict(_FTK.get(uid) or {"n": 0, "u": 0, "c": 1.0})
        v["u"] = 0
        _FTK[uid] = v
        _FTK_DIRTY.add(uid)

PACE_PB_MAX = 4        # v448: permits given but not yet seen as fights (a save came while the fight was on) — carried this many at most
PACE_UB_MAX = 6.0        # v447: fights without a permit (the server's answer was lost) that real time can cover at most
PACE_CAP_H = 0.25        # v431: at most 15 min of rest-paced fights saved up — with the app closed nobody fights, and autofarm's
                         # catch-up spends a rest skip per fight (counted apart, star_ledger «skip-used»)

def _pace_check(uid, old, new, old_ts):
    """Caller holds db_lock. A refusal message, or None.
    v428: a running allowance (kv pace:<uid> = {t, b}) instead of a fresh one at every save. It grows with real time
    (one fight per rest ×PACE_X, at most PACE_CAP_H hours of it) and with the rest skips used, and every fight, floor
    and level spends from it. Before, each save got PACE_PLUS fights and floors of its own on top of the time: a save
    every few seconds (F12) climbed ~15 floors each, thousands an hour, while the client sent them as fast as it liked."""
    now = time.time()
    try:
        stored = _kv_get(f"pace:{uid}", "")
        prev = json.loads(stored or "null")
    except ValueError:
        prev = None
    t0 = prev.get("t") if isinstance(prev, dict) else None
    b0 = prev.get("b") if isinstance(prev, dict) else None
    if not t0:
        # the first look: from the server's own first sight of the player (the save's timestamp is the phone's word)
        fs = db.execute("SELECT first_seen FROM players WHERE id=?", (uid,)).fetchone()
        first = (_epoch(fs[0]) if fs else 0) or now
        t0 = max(now - 30 * 86400, min(now, first))
    dt = max(0.0, now - t0)
    a, bb = _eco_of(old), _eco_of(new)
    fights = bb["f"] - a["f"]
    floors = bb["room"] - a["room"]
    levels = as_int(new.get("level"), 1, 10**6) - as_int(old.get("level"), 1, 10**6)
    wins = new["st"]["wins"] - as_int((old.get("st") or {}).get("wins"))
    if floors > wins and uid not in ADMIN_IDS:
        return f"этажей +{floors} при {wins} новых победах"
    bosses = new["st"]["bosses"] - as_int((old.get("st") or {}).get("bosses"))
    if uid not in ADMIN_IDS and bosses != bb["room"] // 50 - a["room"] // 50:
        return "число побед над боссами не совпадает с пройденными этажами"

    rest = _rest_floor_s(a["room"] + 1) * (1 - (clan_perk_of(uid).get("rest", 0) or 0) / 100)
    fk = _ftk(uid)
    kk = int(fk.get("n") or 0) if fk else 0
    prev = prev if isinstance(prev, dict) else {}
    k0 = prev.get("k")
    # PostgreSQL rounds ledger timestamps to seconds. Once migrated, advance by row id
    # only after accepting the save, so consecutive skips within a second count once each.
    cursor = prev.get("skip_id")
    if cursor is None:
        cursor = db.execute("SELECT MAX(id) FROM star_ledger WHERE uid=? AND what='skip-used' AND ts<=?",
                            (uid, t0)).fetchone()[0] or 0
    last_id, used = db.execute("SELECT MAX(id), COALESCE(SUM(n),0) FROM star_ledger WHERE uid=? AND what='skip-used' AND id>?",
                               (uid, cursor)).fetchone()
    used = int(used or 0)
    # Even on the first floors with no rest, a save cannot add unlimited fights.
    interval = max(1.0, rest)
    cap = PACE_CAP_H * 3600 / max(20, interval) * PACE_X + PACE_PLUS
    base = float(b0) if isinstance(b0, (int, float)) else float(PACE_PLUS)
    elapsed = dt / interval * PACE_X
    allow = min(cap, base + elapsed) + used
    ub = min(max(PACE_UB_MAX, cap), float(prev.get("ub", 3.0)) + elapsed)
    pb = 0
    if rest >= 20 and uid not in ADMIN_IDS:
        # Count all newly issued permits before limiting what carries over. A mid-fight
        # save can arrive between /fight/go and the win, even in a batch of many fights.
        permits = max(0, kk - int(k0 or 0))
        available = min(PACE_PB_MAX, max(0, int(prev.get("pb", 0)))) + permits
        pb = min(PACE_PB_MAX, max(0, available - fights))
        # A paid skip can also explain a lost permit request, never a second fight.
        extra = max(0, fights - max(available, used))
        newbie = new["level"] <= 20 and bb["room"] <= 40
        grace = not fk and (not _FTK_T0[0] or now - _FTK_T0[0] <= FTK_GRACE_H * 3600)
        if not newbie and not grace:
            if extra > ub:
                return f"боёв +{fights} без разрешения сервера (доступно {available}, пропусков {used}, по времени ещё {int(ub)})"
            ub -= extra
    def span():
        return ("за " + _ac_dur(dt)) if dt >= 1 else "мгновенно"
    why = None
    if fights > allow:
        why = f"боёв +{fights} {span()}, можно не больше {int(allow)}"
    elif floors > allow + 5:
        why = f"этажей +{floors} {span()}, можно не больше {int(allow) + 5}"
    elif levels > allow * 5 + 5:
        why = f"уровней +{levels} {span()}"
    if why:
        return why
    # Roll back the exact old cursor, time and balances if a later check fails.
    _UNSPENT.setdefault(uid, {})[f"pace:{uid}"] = stored
    balance = min(cap, max(0, allow - max(fights, floors, 0)))
    _kv_set(f"pace:{uid}", json.dumps({"t": now, "b": balance, "k": kk, "ub": ub,
                                        "pb": pb, "skip_id": last_id or cursor}))
    return None

_eco_soft = {}        # uid -> why the server refused his save; the anti-cheat check puts it on the list
REFUSE_TELL_GAP = 3600   # the owners hear about one player's refused saves at most once an hour

SAVE_BAD_TXT = "прогресс не прошёл проверку сервера"   # v429: the player is told no reason and no number — they were a recipe
REFUSE_HIDE_N = 3       # v429: this many refused saves in a day hide the player from the tops (the owner decides on a ban)

def _refused(uid, why, data):
    """Caller holds db_lock. A save was refused: the anti-cheat list gets the player with the reason, the owners get a message."""
    try:
        rc = json.loads(_kv_get(f"rfc:{uid}", "null") or "null")
    except ValueError:
        rc = None
    # Autosave, a manual flush and a closing WebView may deliver the same rejected
    # snapshot. Reject each request but count the incident only once.
    now = time.time()
    payload = {k: v for k, v in data.items() if k != "savedAt"}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    if isinstance(rc, dict) and rc.get("digest") == digest and 0 <= now - rc.get("t", 0) < 60:
        return
    log.warning("save refused for %s: %s", uid, why)
    _eco_soft[uid] = "сервер не принял сохранение: " + why
    day = q_day()
    n = (rc.get("n", 0) if isinstance(rc, dict) and rc.get("d") == day else 0) + 1
    _kv_set(f"rfc:{uid}", json.dumps({"d": day, "n": n, "t": now, "digest": digest}))
    if n >= REFUSE_HIDE_N and uid not in ADMIN_IDS:
        db.execute("UPDATE players SET flagged=1 WHERE id=?", (uid,))
        why = why + f" — {n}-й отказ за сутки, игрок скрыт из топа"
    _kv_set(f"refused:{uid}", json.dumps({"t": time.time(), "why": why}, ensure_ascii=False))   # v257: for good (friend rewards)
    k = f"acn:{uid}"
    try:
        last = float(_kv_get(k, "0") or 0)
    except ValueError:
        last = 0
    if now - last < REFUSE_TELL_GAP:
        return
    _kv_set(k, str(now))
    pl = db.execute("SELECT name, username FROM players WHERE id=?", (uid,)).fetchone()
    name, un = (pl[0] if pl else "") or "Игрок", (pl[1] if pl else "") or ""
    txt = (f"🛡 Сервер не принял сохранение\n{name}{' @' + un if un else ''} (id {uid}): {why}.\n\n"
           "Сервер отклонил изменения. Подробности доступны в разделе «Анти-чит».")
    def send():
        for a in ADMIN_IDS:
            try:
                tg("sendMessage", chat_id=a, text=txt)
            except Exception as e:
                log.info("refused-save notice: %s", e)
    threading.Thread(target=send, daemon=True).start()

AC_SAVE = None          # v429: a worker of its own for the save check — the background one may be busy with long boss tries
AC_SAVE_KINDS = {"stat", "ilvl", "points", "skill", "cls", "level", "inv", "wins"}

def _forged_new(uid, old, new):
    """Caller holds db_lock. The anti-cheat's hard findings the NEW save brings and the stored one did not have
    (a forged item, item levels above anything earned, skill points above the level…), or None. Admins and what the owner
    already cleared for this player pass. A worker that does not answer lets the save through (the background check still runs)."""
    global AC_SAVE
    if uid in ADMIN_IDS or not NODE:
        return None
    if AC_SAVE is None:
        AC_SAVE = _ACWorker()
    rw = 0
    for t in ("gr_claims", "wb_claims", "cw_claims"):
        try:
            for (r,) in db.execute(f"SELECT reward FROM {t} WHERE uid=?", (uid,)).fetchall():
                for m in _RWIL_RE.findall(str(r or "")):
                    rw = max(rw, int(m))
        except Exception:
            pass
    rn = AC_SAVE.call({"op": "check", "save": new, "rwIl": rw}, timeout=5)
    if not rn:
        return None
    hn = {i["msg"] for i in rn.get("issues") or [] if i.get("hard") and i.get("k") in AC_SAVE_KINDS}
    if not hn:
        return None
    ro = AC_SAVE.call({"op": "check", "save": old, "rwIl": rw}, timeout=5) or {}
    ho = {i["msg"] for i in ro.get("issues") or [] if i.get("hard")}
    fresh = sorted(hn - ho)
    if not fresh:
        return None
    row = db.execute("SELECT status, cleared FROM ac_flags WHERE uid=?", (uid,)).fetchone()
    if row and row[0] == "cleared":
        kinds = {i["k"] for i in rn.get("issues") or [] if i.get("hard") and i["msg"] in fresh}
        if kinds <= set((row[1] or "").split(",")):
            return None
    return "; ".join(fresh[:3])

def _fresh_bad(uid, d):
    """Caller holds db_lock. v430: what a hero that has just started (first save, «Новая игра») can have: a few floors and
    levels, starting gold and gear, plus whatever the server itself paid him (welcome, partner gift) in the last two days."""
    if uid in ADMIN_IDS:
        return None
    g, c, i, u, x, dd = _ecr_since(uid, time.time() - 2 * 86400)
    st = d.get("st") if isinstance(d.get("st"), dict) else {}
    mats = d.get("mats") if isinstance(d.get("mats"), dict) else {}
    inv = d.get("inv") if isinstance(d.get("inv"), list) else []
    checks = (("поражения", st.get("losses", 0), 40), ("боссы", st.get("bosses", 0), 0),
              ("убийства", st.get("kills", 0), (st.get("wins", 0) + st.get("losses", 0)) * 40 + 10),
              ("этаж", as_int(d.get("maxCleared"), 0, 10**7), 15), ("уровень", as_int(d.get("level"), 1, 10**6), 15),
              ("победы", as_int(st.get("wins"), 0, 10**9), 40), ("золото", as_int(d.get("gold"), -10**15, 10**15), 20000 + g),
              ("пыль", as_int(mats.get("dust"), 0, 10**15), 2000 + dd), ("ядра", as_int(mats.get("core"), 0, 10**12), 10 + c),
              ("вещей", len(inv), 25 + i))
    for name, v, lim in checks:
        if v > lim:
            return f"новый герой: {name} {v}, можно {lim}"
    for it in inv:
        if isinstance(it, dict) and (as_int(it.get("ilvl"), 1, 10**6) > 25 or as_int(it.get("fused"), 0, 999) > 0 or as_int(it.get("up"), 0, 999) > 3):
            return f"новый герой: вещь {it.get('name') or it.get('tid')} ур. {it.get('ilvl')}"
    return None

def _save_impossible(d):
    """v246: a save no honest game can make is refused outright, not only reported. Only rules without exceptions:
    one skill point per level (skills + mastery), and every floor is a won fight (the game itself keeps the record
    at most at its wins since v224; 5 of slack for very old saves). Returns why, or None."""
    try:
        lv = int(d.get("level") or 1)
        if d.get("xp", 0) >= _xp_need(lv):
            return "опыт превышает порог следующего уровня"
        sk = d.get("skills") or {}
        spent = sum(int(v) for v in sk.values() if isinstance(v, (int, float)) and v > 0) if isinstance(sk, dict) else 0
        if spent > lv:
            return f"навыков вложено {spent} при уровне {lv}"
        st = d.get("st") or {}
        floor, wins = int(d.get("maxCleared") or 0), int((st.get("wins") if isinstance(st, dict) else 0) or 0)
        if floor > wins + 5:
            return f"рекорд {floor} при {wins} победах"
    except (TypeError, ValueError):
        return "сохранение не читается"
    return None

def save_put(user, body):
    data = body.get("save")
    if not isinstance(data, dict):
        return 400, {"ok": False}
    # v385 SECURITY: the owner is always the account the signed Telegram launch data names — a value in the body is ignored
    data["owner"] = user["id"]
    # The legacy stars field was retired. A client cannot re-arm the conversion.
    data["starsMig"], data["stars"] = 1, 0
    st = data.get("st")
    if not isinstance(st, dict) or not isinstance(data.get("inv"), list):
        return 400, {"ok": False}
    if data.get("cls") is not None and not isinstance(data["cls"], str):
        return 400, {"ok": False}
    for obj, key, low, high in ((data, "level", 1, 10000), (data, "maxCleared", 0, 10**7),
                                (data, "xp", 0, 10**15),
                                *((st, k, 0, 10**9) for k in ("wins", "losses", "bosses", "kills"))):
        v = obj.get(key, low)
        if type(v) is not int or not low <= v <= high:
            return 400, {"ok": False}
        obj[key] = v
    # Wipe marks can contain fractional milliseconds from time.time().
    generation = data.get("gen", 0)
    if type(generation) not in (int, float) or not 0 <= generation <= 10**14:
        return 400, {"ok": False}
    if generation:
        data["gen"] = min(generation, int(time.time() * 1000) + 60000)
    if user["id"] not in ADMIN_IDS:
        data["room"] = data["maxCleared"] + 1
    # Same ordering as playScore(), independent of the client's score field.
    score = (st["wins"] + st["losses"]) * 10**6 + data["maxCleared"] * 1000 + data["level"]
    try:
        ts = float(body.get("ts") or 0)
        if not math.isfinite(ts) or ts < 0:
            return 400, {"ok": False}
        ts = min(ts, time.time() * 1000 + 60000)
        raw = json.dumps(data, ensure_ascii=False, allow_nan=False)
        reported_kills = st["kills"]
    except (ValueError, TypeError, OverflowError):
        return 400, {"ok": False}
    sid, dev = _clean_id(body.get("sid")), _clean_id(body.get("dev"))
    with db_lock:
        if not _session_ok(user["id"], sid):
            _sd = db.execute("SELECT dev FROM sessions WHERE uid=?", (user["id"],)).fetchone()
            return 200, {"ok": 0, "taken": True, "dev": (_sd[0] if _sd else "") or ""}
        _qbase_all(user["id"])          # today's starting point for the daily quests, taken from the save before it changes
        cur = db.execute("SELECT score, ts, data FROM saves WHERE uid=?", (user["id"],)).fetchone()
        # «Новая игра» starts a new generation of the hero: a newer generation replaces the old save whatever its score,
        # and an older one (a phone that still holds the hero from before the restart) can no longer overwrite it
        gen = _save_gen(data)
        cur_gen = _save_gen(cur[2]) if cur else 0
        w = _wipe_of(user["id"])
        # v385 W2: the generation the server already accepted also lives in its own key, so deleting the save on a wipe
        # cannot lose it — a phone that kept the old hero can no longer slip back in through a fresh number.
        try:
            saved_gen = float(_kv_get(f"sgen:{user['id']}", "0") or 0)
        except (TypeError, ValueError):
            saved_gen = 0
        base_gen = max(cur_gen, saved_gen, w)
        lowered = bool(base_gen and gen < base_gen)
        # v385 W2: a newer generation means a «Новая игра»; it is accepted only when the hero truly starts over,
        # otherwise it is the old progress with a bumped number, which is exactly how a wipe used to be dodged.
        jumped = bool(cur and gen > base_gen and not _looks_restarted(data, cur[2]))
        if w and gen < w:
            return 200, {"ok": 0, "wipe": w}
        # v385 W2: both refusals start in shadow — they only write to the log until the owner sets kv «w2:on» (see _w2_on).
        if lowered:
            # v430: an older generation never overwrites a newer hero (it was W2's shadow rule): before, it also slipped
            # past every check. No penalty — an old phone that still holds the hero from before a restart is not a cheat.
            log.warning("gen lower refused for %s: %s < %s", user["id"], gen, base_gen)
            return 200, {"ok": 0, "score": cur[0] if cur else 0, "gen": base_gen}
        elif jumped:
            log.warning("gen jump%s for %s: %s > %s without a restart", " refused" if _w2_on() else " (only noted)", user["id"], gen, base_gen)
            if _w2_on():
                return 200, {"ok": 0, "score": cur[0], "gen": base_gen}
        if cur and gen == cur_gen and (cur[0] > score or (cur[0] == score and cur[1] > ts)):
            return 200, {"ok": 0, "score": cur[0]}
        uid = user["id"]
        _UNSPENT.pop(uid, None)

        def reject(reason, stuck=False):
            _unspend(uid)
            _refused(uid, reason, data)
            db.commit()
            ac_enqueue(uid, time.time())
            return 200, {"ok": 0, "bad": SAVE_BAD_TXT, "stuck": int(stuck)}

        try:
            old = json.loads(cur[2]) if cur else None
        except (ValueError, TypeError):
            old = None
        genuine_restart = bool(cur and gen > cur_gen and not lowered and not jumped)
        if cur and not genuine_restart and not isinstance(old, dict):
            log.error("Cannot read stored save for %s", uid)
            return 500, {"ok": False}
        bad = _save_impossible(data)
        if bad:
            return reject(bad, bool(old and _save_impossible(old)))
        if not cur or genuine_restart:
            fresh_bad = _fresh_bad(uid, data)
            if fresh_bad:
                return reject(fresh_bad)
        else:
            # Out-of-order uploads must never rewind a counter and free up fights.
            before = old.get("st") or {}
            if (any(st[k] < as_int(before.get(k)) for k in ("wins", "losses", "bosses")) or
                    data["maxCleared"] < as_int(old.get("maxCleared")) or data["level"] < as_int(old.get("level"), 1)):
                return 200, {"ok": 0, "score": cur[0]}
            # The economy relies on the fight count, so validate the pace first.
            fast = _pace_check(uid, old, data, cur[1])
            if fast:
                return reject(fast)
            hard, soft = _eco_check(uid, old, data)
            if hard:
                return reject(hard)
            if soft:
                log.info("economy (only noted): %s %s", uid, soft)
            bypass = _paid_bypass(uid, old, data)
            if bypass:
                return reject(bypass)
        forged = _forged_new(uid, {} if genuine_restart or not cur else old, data)
        if forged:
            return reject(forged)
        if genuine_restart:
            _restart_hero(user["id"], data, cur[2])
        if not cur or genuine_restart:
            # Do not let a new hero inherit the previous season's skips or XP allowance.
            last = db.execute("SELECT MAX(id) FROM star_ledger WHERE uid=? AND what='skip-used'", (uid,)).fetchone()[0]
            _kv_set(f"pace:{uid}", json.dumps({"t": time.time(), "b": PACE_PLUS, "k": (_ftk(uid) or {}).get("n", 0),
                                                "skip_id": last or 0}))
            db.execute("DELETE FROM kv WHERE k=?", (f"eco:{uid}",))
        # Only the checked save feeds the leaderboard. Never copy legacy score claims back into the hero.
        if st["kills"] != reported_kills:
            raw = json.dumps(data, ensure_ascii=False)
        db.execute("INSERT OR REPLACE INTO saves(uid, data, score, ts) VALUES(?,?,?,?)", (uid, raw, score, ts))
        # v447: what the fight permit needs (it reads memory only): the record floor and, every 10 min, the clan rest perk
        _pk = None
        if time.time() - _PERK_T.get(user["id"], 0) > 600:
            _PERK_T[user["id"]] = time.time()
            _pk = clan_perk_of(user["id"]).get("rest", 0) or 0
        referral = _publish_progress(user, data)
        if dev:
            _kv_set(f"sdev:{user['id']}", dev)       # which device wrote last: another device starting up takes this save as it is
        if gen:
            _kv_set(f"sgen:{user['id']}", str(int(gen)))   # v385 W2: the generation floor, kept outside the save
        if sid:
            db.execute("UPDATE sessions SET ts=? WHERE uid=? AND sid=?", (time.time(), user["id"], sid))
        if not cur:
            _qbase_all(user["id"])      # the very first save: today's quests count from it
        db.commit()
        _ftk_seen(user["id"], data["maxCleared"], _pk)
        _UNSPENT.pop(user["id"], None)
    if referral:
        _ref_ping(*referral)
    ac_enqueue(user["id"], time.time())
    return 200, {"ok": 1}

# ---------------------------------------------------------------- reminders
def notify_set(user, body):
    on = 1 if body.get("on") else 0
    with db_lock:
        db.execute("UPDATE players SET notify=?, notify_off=?, can_pm=CASE WHEN ?=1 THEN 1 ELSE can_pm END WHERE id=?", (on, 1 - on, on, user["id"]))
        db.commit()
    return 200, {"ok": True}

def rest_set(user, body):
    at = as_int(body.get("at"), 0, 10**14) / 1000.0
    with db_lock:
        now = time.time()
        db.execute("UPDATE players SET rest_at=? WHERE id=?", (max(at, now) if now - 120 < at < now + 86400 else 0, user["id"]))
        db.commit()
    return 200, {"ok": True}

def reminder_loop():
    while True:
        tx_end()     # v391: the last round's reads must not leave this thread's connection «idle in transaction»
        time.sleep(15)
        now = time.time()
        try:
            with db_lock:
                # only those away for a while, at most once per REMIND_EVERY; the game reports rest_at whenever it is closed
                # rest_at / reminded are TIMESTAMP columns: the numeric bounds go through the adapter's to_timestamp() wrapper,
                # so they must be bound parameters (rest_at>? with 0), not literals — "rest_at>0" is invalid in PostgreSQL.
                # v255: only rest_at is compared in SQL; seen and reminded are checked here. In PostgreSQL they are TIMESTAMP
                # columns that may be NULL (a player made by the bot's migration has no «reminded» yet), and «NULL < x» is
                # never true there — such players were never reminded.
                rows = db.execute("""SELECT id, room, seen, reminded FROM players WHERE notify=1 AND can_pm=1 AND rest_at>? AND rest_at<=?""",
                                  (0, now)).fetchall()
                due = [(uid, room) for uid, room, seen, rem in rows
                       if (_epoch(seen) or 0) <= now - REMIND_AWAY and (_epoch(rem) or 0) < now - REMIND_EVERY]
                if gate_closed():   # v354: the game is shut — remind only the owner and those let in
                    _ok = _gate_ids()
                    due = [(uid, room) for uid, room in due if uid in ADMIN_IDS or str(uid) in _ok]
                for (uid, _r) in due:
                    db.execute("UPDATE players SET reminded=?, rest_at=? WHERE id=?", (now, 0, uid))
                db.commit()
            for (uid, room) in due:
                try:
                    tg("sendMessage", chat_id=uid, parse_mode="HTML", text="⚔️ <b>Герой отдохнул и готов к бою!</b>\n\n" + (f"Комната <b>{room + 1}</b> ждёт." if room else "Башня ждёт!"),
                       reply_markup={"inline_keyboard": [[{"text": "Войти в башню", "web_app": {"url": WEBAPP_URL}}]]})
                except Exception as e:
                    log.info("reminder to %s not sent: %s", uid, e)
        except Exception as e:
            log.warning("reminder loop: %s", e)

def share_photo_file_id(uid, jpeg):
    """Put the JPEG on Telegram's servers and return file_id. sendPhoto by URL often yields a black
    placeholder because Telegram cannot fetch WEBAPP_URL/cards/ (localhost, HTTP, or a proxy that
    only serves the Mini App). file_id does not need a public URL. The bot-chat copy is deleted."""
    r = tg_multipart("sendPhoto", {"photo": ("card.jpg", jpeg, "image/jpeg")},
                     chat_id=uid, disable_notification=True)
    if not r.get("ok"):
        log.warning("share upload sendPhoto not ok: %s", r)
        return None
    msg = r.get("result") or {}
    sizes = msg.get("photo") or []
    fid = sizes[-1].get("file_id") if sizes else None
    mid = msg.get("message_id")
    if mid:   # v407: the service copy goes away in the background — the player does not wait for it
        def _rm():
            d = tg_try("deleteMessage", chat_id=uid, message_id=mid)
            if not d.get("ok"):
                log.info("share upload delete: %s", d)
        threading.Thread(target=_rm, daemon=True).start()
    return fid

_CARD_FID = {}
def _card_fid_get(name):
    """v407: a card Telegram already has (the same picture: one boss level, an unchanged hero) is not uploaded again."""
    f = _CARD_FID.get(name)
    if f:
        return f
    try:
        with db_lock:
            row = db.execute("SELECT v FROM kv WHERE k=?", ("cfid:" + name,)).fetchone()
        if row and row[0]:
            _CARD_FID[name] = row[0]
            return row[0]
    except Exception:
        pass
    return None

def _card_fid_put(name, fid):
    _CARD_FID[name] = fid
    try:
        with db_lock:
            db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", ("cfid:" + name, fid))
            db.commit()
    except Exception as e:
        log.warning("card fid keep: %s", e)

# ---------------------------------------------------------------- challenge card shared to a chat
def _card_k(im):
    """The game draws a chat card on a small pixel grid; it is enlarged by a whole number to about 1200 px wide
    (240 wide ×5 from the old versions, 400 wide ×3 since v266), so every pixel stays a clean square."""
    return max(1, min(5, 1200 // max(1, im.width)))

_SHARE_KEEP = {}
def _share_keep(key, uid, result):
    now = time.time()
    for k in [k for k, v in _SHARE_KEEP.items() if now - v[0] > 3600]:
        _SHARE_KEEP.pop(k, None)
    _SHARE_KEEP[key] = (now, uid, dict(result, id="sh" + key))
    if not _SHARE_KEEP.get("_gc") or now - _SHARE_KEEP["_gc"][0] > 3600:
        _SHARE_KEEP["_gc"] = (now, 0, {})
        try:
            with db_lock:
                for (k, v) in db.execute("SELECT k, v FROM kv WHERE k LIKE 'shr:%'").fetchall():
                    if now - (json.loads(v).get("t") or 0) > 86400:
                        db.execute("DELETE FROM kv WHERE k=?", (k,))
                db.commit()
        except Exception as e:
            log.warning("share gc: %s", e)
    try:
        with db_lock:
            db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", ("shr:" + key, json.dumps({"t": now, "u": uid, "r": result})))
            db.commit()
    except Exception as e:
        log.warning("share keep: %s", e)

def _share_get(key, uid):
    v = _SHARE_KEEP.get(key)
    if v:
        return v[2] if v[1] == uid else None
    try:
        with db_lock:
            row = db.execute("SELECT v FROM kv WHERE k=?", ("shr:" + key,)).fetchone()
        d = json.loads(row[0]) if row else None
        if d and d.get("u") == uid and time.time() - d.get("t", 0) < 86400:
            return dict(d["r"], id="sh" + key)
    except Exception:
        pass
    return None

def share_prepare(user, body):
    """Turn the game's card into a JPEG Telegram already has (file_id), then prepare a message with the button."""
    if not rate_ok(user["id"], "share"):
        return SLOW(user["id"], "share")
    text, image, link = str(body.get("text", ""))[:900], str(body.get("image", "")), str(body.get("link", ""))
    log.info("share_prepare from %s: link=%s image_prefix=%s text_len=%d webapp=%s",
             user["id"], link[:60], image[:30], len(text), (WEBAPP_URL or "")[:60])
    if not link.startswith("https://t.me/") or not image.startswith("data:image/"):
        log.warning("share_prepare rejected: link_ok=%s image_ok=%s", link.startswith("https://t.me/"), image.startswith("data:image/"))
        return 400, {"ok": False}
    try:
        from PIL import Image
    except ImportError:
        log.warning("share_prepare: python3-pil is not installed")
        return 503, {"ok": False, "reason": "python3-pil is not installed"}
    try:
        raw = base64.b64decode(image.split(",", 1)[1], validate=True)
        name = hashlib.sha256(raw).hexdigest()[:24] + ".jpg"
        fid0 = _card_fid_get(name)
    except Exception as e:
        log.info("bad card from %s: %s", user["id"], e)
        return 400, {"ok": False}
    if fid0:
        jpeg, im = None, None
        log.info("share_prepare: card %s already on Telegram", name)
    else:
      try:
        if len(raw) > 400_000:
            log.warning("share_prepare: image too big (%d bytes)", len(raw))
            return 413, {"ok": False}
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        if im.width > 1000 or im.height > 1000:
            log.warning("share_prepare: image too large %dx%d", im.width, im.height)
            return 413, {"ok": False}
        k = _card_k(im)
        im = im.resize((im.width * k, im.height * k), Image.NEAREST)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=95, subsampling=0)
        jpeg = buf.getvalue()
        with open(os.path.join(CARDS, name), "wb") as fh:
            fh.write(jpeg)
        log.info("share_prepare: card saved %s (%dx%d jpeg=%d from %d png)", name, im.width, im.height, len(jpeg), len(raw))
      except Exception as e:
        log.info("bad card from %s: %s", user["id"], e)
        return 400, {"ok": False}
    url = WEBAPP_URL + "cards/" + name
    did = str(body.get("duel") or "")
    rid = ("duel_" + did) if did.isalnum() and len(did) <= 16 else name[:24]
    btn_text = {"duel": "⚔️ Принять вызов", "gr": "🛡 Вступить в группу", "clan": "🏰 Вступить в клан"}.get(body.get("button"), "Войти в башню")
    kb = {"inline_keyboard": [[{"text": btn_text, "url": link}]]}
    fid = fid0 or share_photo_file_id(user["id"], jpeg)
    if fid and not fid0:
        _card_fid_put(name, fid)
    if fid:
        result = {"type": "photo", "id": rid, "photo_file_id": fid, "caption": text, "reply_markup": kb}
        log.info("share_prepare: using photo_file_id")
    else:
        result = {"type": "photo", "id": rid, "photo_url": url, "thumbnail_url": url,
                  "photo_width": im.width, "photo_height": im.height, "caption": text, "reply_markup": kb}
        log.warning("share_prepare: no file_id, falling back to photo_url=%s", url)
    # v406: the same card is kept for the inline way too («@bot sh_<key>»): Telegram apps without shareMessage
    # (the desktop ones) still send the pretty card instead of a bare link
    key = base64.urlsafe_b64encode(os.urandom(7)).decode().rstrip("=").replace("-", "x").replace("_", "y")
    _share_keep(key, user["id"], result)
    try:
        r = tg("savePreparedInlineMessage", user_id=user["id"], result=result,
               allow_user_chats=True, allow_group_chats=True, allow_channel_chats=True, allow_bot_chats=False)
        if r.get("ok"):
            log.info("share_prepare: savePreparedInlineMessage ok, id=%s", r["result"]["id"])
            return 200, {"id": r["result"]["id"], "key": key}
        log.warning("savePreparedInlineMessage not ok: %s", r)
    except Exception as e:
        log.warning("savePreparedInlineMessage: %s", e)
    # Fallback: the pretty share needs inline mode + a fresh Telegram client. If either is missing,
    # send the photo + button straight to the player's own chat with the bot — they can forward it.
    try:
        if body.get("inline_ok"):
            return 200, {"ok": True, "key": key}          # v406: the game will offer the card through inline mode
        r = (tg_multipart("sendPhoto", {"photo": ("card.jpg", jpeg, "image/jpeg")}, chat_id=user["id"], caption=text, reply_markup=kb)
             if jpeg else tg("sendPhoto", chat_id=user["id"], photo=fid, caption=text, reply_markup=kb))
        if r.get("ok"):
            log.info("share fallback: sent card to user %s", user["id"])
            return 200, {"ok": True, "sent": True, "key": key}
        log.warning("share fallback sendPhoto not ok: %s", r)
    except Exception as e:
        log.warning("share fallback sendPhoto: %s", e)
    return 502, {"ok": False, "reason": "tg"}

def cards_cleanup():
    cutoff = time.time() - 14 * 86400
    for n in os.listdir(CARDS):
        p = os.path.join(CARDS, n)
        try:
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
        except OSError:
            pass


# ---------------------------------------------------------------- duels
# Anyone can be challenged at any moment: the heroes fight as their latest cloud saves have them dressed and trained.
# The fight itself is the game's own engine (duel_engine.js runs the page's logic script with Node.js).
import subprocess, shutil
db.execute("""CREATE TABLE IF NOT EXISTS duels(id TEXT PRIMARY KEY, from_uid INTEGER, from_snap TEXT, created REAL,
              to_uid INTEGER, to_snap TEXT, result TEXT, done_at REAL, from_claimed INTEGER DEFAULT 0)""")
for col, typ in [("kind", "TEXT DEFAULT 'link'"), ("declined", "INTEGER DEFAULT 0")]:
    try:
        db.execute(f"ALTER TABLE duels ADD COLUMN {col} {typ}")
    except sqlite3.OperationalError:
        pass
try:
    db.execute("ALTER TABLE players ADD COLUMN dtag TEXT")
except sqlite3.OperationalError:
    pass
db.execute("CREATE INDEX IF NOT EXISTS duels_from ON duels(from_uid, created)")
db.execute("CREATE INDEX IF NOT EXISTS duels_to ON duels(to_uid, done_at)")
db.execute("UPDATE duels SET from_claimed=1 WHERE kind='direct' AND result IS NOT NULL AND from_claimed=0 AND done_at<?", (1793000000,))
db.execute("CREATE TABLE IF NOT EXISTS duel_paid(uid INTEGER, day INTEGER, n INTEGER, PRIMARY KEY(uid, day))")
db.commit()
# ---------------------------------------------------------------- anti-spam (v194)
# In memory, per player: how many times an action was done in a sliding window. A restart forgets it, which is fine.
import collections
_rl_lock = threading.Lock()
_rl_hits = collections.defaultdict(collections.deque)
RL = {                       # action: (times, seconds)
    "post": (150, 60),
    "wheel": (60, 60),       # one spin per won fight, including catch-up
    "fightgo": (60, 60),     # catch-up can use a skip every 1.25 seconds
    "giftfind": (40, 60),
    "duel_new": (10, 3600), "duel_direct": (1, 15), "duel_answer": (30, 60),
    "gr_new": (6, 600), "gr_join": (20, 60), "gr_public": (8, 600), "gr_start": (10, 60), "gr_kick": (20, 60),
    "share": (12, 60), "duel_card": (12, 60), "ghost": (20, 60), "pcode": (8, 60), "pwd": (4, 60),
    "gr_notify": (3, 3600),
    "wb_join": (20, 60), "wb_bot": (30, 60),
    "cw": (20, 600), "clan_new": (3, 3600), "clan_join": (10, 300), "clan_search": (30, 60), "clan_kick": (20, 300),
    "skip": (150, 60),       # v216: rest skips on their own (autofarm catching up spends about one a second)  # a host may call players by bot message to three groups an hour (admins too)
}
def rate_ok(uid, key, now=None):
    """True and counted when the player may do this now; False when he has done it too often lately."""
    if uid in ADMIN_IDS and key != "gr_notify":
        return True
    n, sec = RL[key]
    now = now or time.time()
    with _rl_lock:
        q = _rl_hits[(uid, key)]
        while q and now - q[0] > sec:
            q.popleft()
        if len(q) >= n:
            return False
        q.append(now)
        if len(_rl_hits) > 200_000:          # a forgotten-player sweep, so memory never grows without bound
            for k in [k for k, v in _rl_hits.items() if not v or now - v[-1] > 3600]:
                del _rl_hits[k]
        return True

def rate_wait(uid, key):
    n, sec = RL[key]
    with _rl_lock:
        q = _rl_hits.get((uid, key))
        return max(1, int(sec - (time.time() - q[0]))) if q else 1

SLOW = lambda uid, key: (200, {"ok": False, "reason": "slow", "wait": rate_wait(uid, key)})
DUEL_PM_PER_DAY = 10         # challenge messages one player gets from the bot a day; past that the challenge waits in the game

DUEL_OPEN_MAX = 3            # open challenge links per player
DUEL_CANCEL_AFTER = 3600     # v240: a challenge nobody answered can be taken back by its author after an hour
DUEL_TTL = 3 * 86400         # an unanswered link expires
DUEL_PAID_PER_DAY = 5        # duels a day that pay gold (to each player)
DUEL_DIRECT_PER_DAY = 15     # direct challenges a player may throw a day
DUEL_SAME_GAP = 3600         # the same opponent once an hour
ENGINE = os.path.join(HERE, "duel_engine.js")
NODE = shutil.which("node") or shutil.which("nodejs")

DUEL_WORKER = os.path.join(HERE, "duel_worker.js")

class _DuelWorkers:
    """v384: two duel engines kept running (duel_worker.js). Before, every duel and every strength check started Node anew and made it
    read and compile the whole 2 MB page — at a rush of players duels and anything waiting for them stood in a queue for seconds."""
    def __init__(self, n=2):
        self.slots = [{"p": None, "lock": threading.Lock()} for _ in range(n)]
        self.rr = 0
    def call(self, q, timeout=30):
        if not NODE or not os.path.exists(DUEL_WORKER):
            return None
        order = list(range(len(self.slots)))
        self.rr = (self.rr + 1) % len(self.slots)
        order = order[self.rr:] + order[:self.rr]
        slot = None
        for i in order:                      # a free engine first; if both are busy, wait for the next in turn
            if self.slots[i]["lock"].acquire(blocking=False):
                slot = self.slots[i]
                break
        if slot is None:
            slot = self.slots[order[0]]
            slot["lock"].acquire()
        try:
            for attempt in (0, 1):
                try:
                    if not slot["p"] or slot["p"].poll() is not None:
                        slot["p"] = subprocess.Popen([NODE, DUEL_WORKER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                     stderr=subprocess.DEVNULL, cwd=HERE)
                    p = slot["p"]
                    p.stdin.write((json.dumps(q) + "\n").encode())
                    p.stdin.flush()
                    r, _w, _x = select.select([p.stdout], [], [], timeout)
                    if not r:
                        raise TimeoutError("duel worker timeout")
                    line = p.stdout.readline()
                    if not line:
                        raise EOFError("duel worker gone")
                    return json.loads(line.decode())
                except Exception as e:
                    log.warning("duel worker (%s): %s", attempt, e)
                    try:
                        slot["p"].kill()
                    except Exception:
                        pass
                    slot["p"] = None
            return None
        finally:
            slot["lock"].release()

DUELW = _DuelWorkers(2)

def engine(q):
    if not NODE:
        log.warning("duels need Node.js: apt install -y nodejs")
        return None
    if q.get("mode") in ("stats", "fight", "gr", "wb"):
        r = DUELW.call(q, timeout=40)
        if r is not None and not r.get("error"):
            return r
        if r is not None:
            log.warning("duel worker: %s", r.get("error"))
    try:
        p = subprocess.run([NODE, ENGINE], input=json.dumps(q).encode(), capture_output=True, timeout=40)
        r = json.loads(p.stdout.decode() or "{}")
    except Exception as e:
        log.warning("duel engine: %s", e)
        return None
    if r.get("error"):
        log.warning("duel engine: %s", r["error"])
        return None
    return r

def engine_unlocked(q):
    """v384: the caller holds db_lock and has already marked its lobby «fighting» and committed. A group or world boss fight
    takes a second or more: the lock is let go meanwhile, so the rest of the game (tops, duels, saves) does not stand still."""
    db_lock.release()
    try:
        return engine(q)
    finally:
        db_lock.acquire()

def _save_of(uid):
    r = db.execute("SELECT data FROM saves WHERE uid=?", (uid,)).fetchone()
    try:
        sv = json.loads(r[0]) if r else None
    except ValueError:
        sv = None
    return sv if isinstance(sv, dict) and sv.get("cls") and isinstance(sv.get("inv"), list) else None

def _look(sv):
    eq, inv = sv.get("eq") or {}, sv.get("inv") or []
    out = {"cls": str(sv.get("cls", "knight"))[:16]}
    out["p"] = str(sv.get("path") or "")[:16]          # v272 mage; v371 every class — sets and effects follow his own path, not the viewer's
    for k, slot in (("w", "weapon"), ("a", "armor"), ("h", "helmet"), ("b", "boots")):
        it = next((i for i in inv if isinstance(i, dict) and i.get("slot") == slot and eq.get(slot) == i.get("uid")), None)
        if it:
            out[k] = {"tid": str(it.get("tid", ""))[:32], "r": as_int(it.get("rarity"), 0, 5)}
    return out

def _card(uid, sv, st=None):
    p = db.execute("SELECT name, room FROM players WHERE id=?", (uid,)).fetchone() or ("Игрок", 0)
    c = {"name": p[0], "room": p[1], "cls": str(sv.get("cls", "knight"))[:16], "level": as_int(sv.get("level"), 1, 100000), "look": _look(sv),
         "tag": _tag(uid)}
    if st:
        c.update(power=st.get("power", 0), hp=st.get("hp", 0))
    return c

LB_PAGE = 50

def leaderboard_page(user, qs):
    """v275: the whole board, 50 a page. ?cls= one class, ?q= a name to find, ?page=N, ?me=1 the page with my place."""
    key = _cls_key((qs.get("cls") or [""])[0])
    q = str((qs.get("q") or [""])[0]).strip().lstrip("@")[:40]
    page = as_int((qs.get("page") or ["0"])[0], 0, 100000)
    uid = user["id"]
    if q and not rate_ok(uid, "giftfind"):
        return SLOW(uid, "giftfind")
    with db_lock:
        where, args = "flagged=0 AND room>0", []
        if key:
            al = _cls_aliases(key)
            where += f" AND cls IN ({','.join('?' * len(al))})"
            args += list(al)
        total = db.execute(f"SELECT COUNT(*) FROM players WHERE {where}", tuple(args)).fetchone()[0]
        me = db.execute("SELECT room, reached, cls, flagged FROM players WHERE id=?", (uid,)).fetchone()
        my_rank = None
        if me and (me[0] or 0) > 0 and not me[3] and (not key or _cls_key(me[2]) == key):
            my_rank = 1 + db.execute(f"SELECT COUNT(*) FROM players WHERE {where} AND (room>? OR (room=? AND reached<?))",
                                     (*args, me[0], me[0], me[1])).fetchone()[0]
        if (qs.get("me") or [""])[0] and my_rank:
            page = (my_rank - 1) // LB_PAGE
        if q:
            ql = q.lower()       # matched here, not in SQL: SQLite's LOWER()/LIKE leave Cyrillic case as it is
            rows = [r[:6] + (r[7],) for r in db.execute(f"""SELECT id, name, cls, room, level, reached, username, dtag FROM players WHERE {where}
                                                 ORDER BY room DESC, reached ASC""", tuple(args)).fetchall()
                    if ql in (r[1] or "").lower() or ql in (r[6] or "").lower()][:LB_PAGE]
            ranks = [1 + db.execute(f"SELECT COUNT(*) FROM players WHERE {where} AND (room>? OR (room=? AND reached<?))",
                                    (*args, r[3], r[3], r[5])).fetchone()[0] for r in rows]
            pages = 1
        else:
            rows = db.execute(f"""SELECT id, name, cls, room, level, reached, dtag FROM players WHERE {where}
                                  ORDER BY room DESC, reached ASC LIMIT {LB_PAGE} OFFSET {page * LB_PAGE}""", tuple(args)).fetchall()
            ranks = [page * LB_PAGE + i + 1 for i in range(len(rows))]
            pages = max(1, (total + LB_PAGE - 1) // LB_PAGE)
        out = [{"rank": rk, "name": n or "Игрок", "cls": CLS_RU.get(c, c), "room": r, "level": lv or 0, "me": pid == uid, "tag": dt or _tag(pid)}
               for (pid, n, c, r, lv, _re, dt), rk in zip(rows, ranks)]     # v384: the tag comes with the row, not a query each
        db.commit()
    return 200, {"ok": True, "rows": out, "page": page, "pages": pages, "total": total, "per": LB_PAGE, "my_rank": my_rank, "cls": key, "q": q}

def _tag(uid):
    r = db.execute("SELECT dtag FROM players WHERE id=?", (uid,)).fetchone()
    if r and r[0]:
        return r[0]
    t = base64.urlsafe_b64encode(os.urandom(6)).decode().replace("-", "x").replace("_", "y")
    db.execute("UPDATE players SET dtag=? WHERE id=?", (t, uid))
    return t

def _pay(uid, room, won):
    """Gold for the first duels of the day; the counter is per player."""
    day = day_id()
    n = (db.execute("SELECT n FROM duel_paid WHERE uid=? AND day=?", (uid, day)).fetchone() or (0,))[0]
    if n >= DUEL_PAID_PER_DAY:
        return 0
    db.execute("INSERT OR REPLACE INTO duel_paid(uid, day, n) VALUES(?,?,?)", (uid, day, n + 1))
    room = max(1, room)
    v = int((60 + room * 9) if won else (20 + room * 3))
    _ecr_add(uid, g=v)
    return v

# ---------------------------------------------------------------- anti-cheat
# The game runs on the phone, so the server checks what it receives. A long-running Node worker (ac_worker.js) applies the
# game's own rules: skill points, item levels and stats against the most the game can make, and whether the hero can really
# beat the boss of a floor it claims. The server adds what only it knows: real time between saves.
# A suspect gets a record in ac_flags. In 'watch' mode nothing happens to the player, the owner just sees the list;
# in 'enforce' mode the suspect leaves the leaderboard and the season, and can't duel, haunt floors or hit raid bosses.
import queue, select
AC_WORKER = os.path.join(HERE, "ac_worker.js")
AC_SEC_PER_WIN = float(os.environ.get("AC_SEC_PER_WIN", "1.0"))   # no fight is won faster than this, even by a monster of a hero
AC_WIN_SLACK = 60
AC_CANWIN_STEP = 50                                                  # re-check the boss each time the record grows this much
AC_VER = "1"
db.execute("""CREATE TABLE IF NOT EXISTS ac_flags(uid INTEGER PRIMARY KEY, ts REAL, status TEXT, reasons TEXT,
  kinds TEXT, cleared TEXT DEFAULT '', notified REAL DEFAULT 0, info TEXT)""")
db.execute("CREATE TABLE IF NOT EXISTS ac_state(uid INTEGER PRIMARY KEY, wins INTEGER, ts REAL, checked INTEGER DEFAULT 0)")
db.commit()

class _ACWorker:
    def __init__(self):
        self.p, self.lock = None, threading.Lock()
    def _start(self):
        self.p = subprocess.Popen([NODE, AC_WORKER], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=HERE)
    def call(self, q, timeout=60):
        if not NODE:
            return None
        with self.lock:
            for attempt in (0, 1):
                try:
                    if not self.p or self.p.poll() is not None:
                        self._start()
                    self.p.stdin.write((json.dumps(q) + "\n").encode())
                    self.p.stdin.flush()
                    r, _w, _x = select.select([self.p.stdout], [], [], timeout)
                    if not r:
                        raise TimeoutError("worker timeout")
                    line = self.p.stdout.readline()
                    if not line:
                        raise EOFError("worker gone")
                    out = json.loads(line.decode())
                    if out.get("error"):
                        log.warning("ac worker: %s", out["error"])
                        return None
                    return out
                except Exception as e:
                    log.warning("ac worker (%s): %s", attempt, e)
                    try:
                        self.p.kill()
                    except Exception:
                        pass
                    self.p = None
            return None
AC = _ACWorker()
ac_queue = queue.PriorityQueue()        # (due time, uid)
_ac_waiting = set()
AC_MIN_GAP = 30          # v232: one player is checked at most once per this many seconds (a save comes every 6 s)
_ac_last, _ac_ts = {}, {}

def ac_mode():
    r = db.execute("SELECT v FROM kv WHERE k='ac_mode'").fetchone()
    return r[0] if r and r[0] in ("watch", "enforce") else "watch"

def ac_enqueue(uid, ts):
    _ac_ts[uid] = ts                     # the check reads the newest save anyway: its time is the one that counts
    if uid not in _ac_waiting:
        _ac_waiting.add(uid)
        ac_queue.put((_ac_last.get(uid, 0) + AC_MIN_GAP, uid))

def _ac_dur(sec):
    return (f"{int(sec // 3600)} ч {int(sec % 3600 // 60)} мин" if sec >= 3600 else
            f"{int(sec // 60)} мин" if sec >= 60 else f"{max(1, int(sec))} с")

_RWIL_RE = re.compile(r'"ilvl":\s*(\d+)')
def _reward_il(uid):
    """v405: the highest item level the server itself handed this player (group boss, world boss, clan war prizes).
    A group boss pays by the GROUP's boss, not by the hero: a weak climber in a strong group honestly carries gear far
    above his record — the anti-cheat must not call that a cheat."""
    best = 0
    try:
        with db_lock:
            for t in ("gr_claims", "wb_claims", "cw_claims"):
                for (rw,) in db.execute(f"SELECT reward FROM {t} WHERE uid=?", (uid,)).fetchall():
                    for m in _RWIL_RE.findall(str(rw or "")):
                        best = max(best, int(m))
    except Exception as e:
        log.warning("reward_il %s: %s", uid, e)
    return best

def ac_check(uid, recv_ts, retro=False):
    """Checks the stored save of one player; returns the list of issues found (also stored and reported)."""
    with db_lock:
        sv = _save_of(uid)
        stt = db.execute("SELECT wins, ts, checked FROM ac_state WHERE uid=?", (uid,)).fetchone()
    if not sv:
        return []
    r = AC.call({"op": "check", "save": sv, "rwIl": _reward_il(uid)})
    if not r:
        return []
    issues = list(r.get("issues") or [])
    eco = _eco_soft.pop(uid, None)
    if eco:
        issues.append({"k": "refused", "hard": True, "msg": eco})
    wins, floor = int(r.get("wins") or 0), int(r.get("floor") or 0)
    # real time: wins can't grow faster than one per AC_SEC_PER_WIN seconds
    if stt and not retro:
        dw, dt = wins - (stt[0] or 0), recv_ts - (stt[1] or recv_ts)
        if dw > dt / AC_SEC_PER_WIN + AC_WIN_SLACK:
            issues.append({"k": "speed", "hard": True, "msg": f"+{dw} побед за {_ac_dur(dt)}"})
    checked = stt[2] if stt else 0
    # the boss of the claimed floor, tried with the real engine; a fail is checked again lower before it counts
    if floor >= 50 and floor >= (checked or 0) + AC_CANWIN_STEP:
        w = AC.call({"op": "canwin", "save": sv, "room": floor, "seeds": 4}, timeout=120)
        if w and not w.get("wins"):
            low = AC.call({"op": "canwin", "save": sv, "room": int(floor * 0.7), "seeds": 4}, timeout=120)
            hard = bool(low and not low.get("wins") and low.get("room", 0) >= 50)
            issues.append({"k": "canwin", "hard": hard,
                           "msg": f"герой не проходит босса {w['room']} этажа" + (f" и даже {low['room']}" if hard else "")})
        if w:
            checked = floor
    with db_lock:
        db.execute("INSERT OR REPLACE INTO ac_state(uid, wins, ts, checked) VALUES(?,?,?,?)", (uid, wins, recv_ts, checked))
        db.commit()
    ac_record(uid, issues, {"power": r.get("power"), "level": r.get("level"), "floor": floor, "wins": wins})
    return issues

def ac_record(uid, issues, info):
    hard = [i for i in issues if i.get("hard")]
    soft = [i for i in issues if not i.get("hard")]
    if soft:
        log.info("ac soft %s: %s", uid, "; ".join(i["msg"] for i in soft))
    if not hard:
        # v405: a suspicion that was only about item levels goes away by itself once the gear is explained (boss prizes)
        with db_lock:
            row = db.execute("SELECT status, kinds FROM ac_flags WHERE uid=?", (uid,)).fetchone()
            if row and row[0] == "open" and (row[1] or "") == "ilvl":
                db.execute("DELETE FROM ac_flags WHERE uid=?", (uid,))
                db.execute("UPDATE players SET flagged=0 WHERE id=?", (uid,))
                db.commit()
                log.info("ac: ilvl suspicion of %s lifted (boss prizes explain the gear)", uid)
        return
    log.warning("ac HARD %s: %s", uid, "; ".join(i["msg"] for i in hard))
    if uid in ADMIN_IDS:
        return                           # the owner's tests (floor jumps, given items) are not cheating
    kinds = sorted({i["k"] for i in hard})
    now = time.time()
    with db_lock:
        row = db.execute("SELECT status, reasons, cleared, notified FROM ac_flags WHERE uid=?", (uid,)).fetchone()
        if row and row[0] == "cleared" and set(kinds) <= set((row[2] or "").split(",")):
            return                       # the owner already looked at exactly this and let it go
        old = json.loads(row[1]) if row and row[1] else []
        msgs = [i["msg"] for i in hard]
        reasons = (msgs + [m for m in old if m not in msgs])[:8]
        status = "banned" if row and row[0] == "banned" else "open"
        notify = not row or row[0] == "cleared"          # "notified" keeps the moment the suspicion appeared
        db.execute("""INSERT INTO ac_flags(uid, ts, status, reasons, kinds, cleared, notified, info) VALUES(?,?,?,?,?,?,?,?)
                      ON CONFLICT(uid) DO UPDATE SET ts=excluded.ts, status=excluded.status, reasons=excluded.reasons,
                      kinds=excluded.kinds, notified=excluded.notified, info=excluded.info""",
                   (uid, now, status, json.dumps(reasons, ensure_ascii=False), ",".join(kinds), row[2] if row else "",
                    now if notify else (row[3] if row else 0), json.dumps(info)))
        if ac_mode() == "enforce" or status == "banned":
            db.execute("UPDATE players SET flagged=1 WHERE id=?", (uid,))
        p = db.execute("SELECT name, username, room FROM players WHERE id=?", (uid,)).fetchone()
        mode = ac_mode()
        db.commit()
    # no message per player: the owner gets one summary a day (ac_digest_loop)

AC_DIGEST_HOUR = int(os.environ.get("AC_DIGEST_HOUR", "12"))      # local hour of the daily summary
AC_TZ = float(os.environ.get("AC_TZ", "3"))                         # owner's time zone, hours from UTC

def ac_digest():
    """One message: who was newly suspected since the last summary, and how many are still waiting for a decision."""
    with db_lock:
        r = db.execute("SELECT v FROM kv WHERE k='ac_digest_ts'").fetchone()
        since = float(r[0]) if r else 0.0
        new = db.execute("""SELECT f.uid, f.reasons, p.name, p.username, p.room FROM ac_flags f LEFT JOIN players p ON p.id=f.uid
                            WHERE f.status='open' AND f.notified>? ORDER BY p.room DESC LIMIT 20""", (since,)).fetchall()
        n_open = db.execute("SELECT COUNT(*) FROM ac_flags WHERE status='open'").fetchone()[0]
        mode = ac_mode()
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('ac_digest_ts', ?)", (str(time.time()),))
        db.commit()
    lines = [f"• {mention(u, n or 'Игрок', un)} (этаж {rm or 0}): " + html_esc("; ".join(json.loads(rs or "[]")[:2]))
             for u, rs, n, un, rm in new]
    txt = ("🛡 Анти-чит за сутки\n\n" +
           (f"Новых подозрительных: {len(new)}\n" + "\n".join(lines) if new else "Новых подозрительных нет.") +
           f"\n\nВсего ждут решения: {n_open}." +
           ("\nРежим наблюдения: игроки ничего не замечают." if mode == "watch" else "\nРежим наказания: подозреваемые скрыты из топа и дуэлей.") +
           ("\nРешить: игра → ⚙ Меню → Анти-чит." if n_open else ""))
    for a in ADMIN_IDS:
        try:
            tg("sendMessage", chat_id=a, text=txt, parse_mode="HTML")
        except Exception as e:
            log.info("ac digest: %s", e)

def ac_digest_loop():
    while True:
        tx_end()     # v391: the last round's reads must not leave this thread's connection «idle in transaction»
        try:
            lt = time.gmtime(time.time() + AC_TZ * 3600)
            day = time.strftime("%Y-%m-%d", lt)
            if lt.tm_hour >= AC_DIGEST_HOUR:
                with db_lock:
                    r = db.execute("SELECT v FROM kv WHERE k='ac_digest_day'").fetchone()
                    due = not r or r[0] != day
                    if due:
                        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('ac_digest_day', ?)", (day,))
                        db.commit()
                if due:
                    ac_digest()
        except Exception as e:
            log.warning("ac digest: %s", e)
        tx_end()     # v392: close the round's reads before the long sleep
        time.sleep(60)

def ac_loop():
    while True:
        tx_end()     # v391: the last round's reads must not leave this thread's connection «idle in transaction»
        due, uid = ac_queue.get()
        wait = due - time.time()
        if wait > 0:
            ac_queue.put((due, uid))
            time.sleep(min(wait, 0.5))
            continue
        _ac_waiting.discard(uid)
        ts = _ac_ts.get(uid) or time.time()
        _ac_last[uid] = time.time()
        try:
            ac_check(uid, ts)
        except Exception as e:
            log.warning("ac check %s: %s", uid, e)

def ac_scan():
    """Once per rules version: every stored hero is checked; the owner gets one summary instead of a message per player."""
    time.sleep(20)
    with db_lock:
        r = db.execute("SELECT v FROM kv WHERE k='ac_scan'").fetchone()
        if r and r[0] == AC_VER:
            return
        uids = [x[0] for x in db.execute("SELECT uid FROM saves")]
    ac_record.quiet = True
    found = []
    try:
        for uid in uids:
            try:
                iss = [i for i in ac_check(uid, time.time(), retro=True) if i.get("hard")]
                if iss and uid not in ADMIN_IDS:
                    found.append((uid, iss))
            except Exception as e:
                log.warning("ac scan %s: %s", uid, e)
    finally:
        ac_record.quiet = False
    with db_lock:
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('ac_scan', ?)", (AC_VER,))
        names = {u: db.execute("SELECT name, username, room FROM players WHERE id=?", (u,)).fetchone() for u, _ in found}
        db.commit()
    lines = []
    for u, iss in found[:25]:
        p = names.get(u) or ("Игрок", None, 0)
        lines.append(f"• {mention(u, p[0], p[1])} (этаж {p[2]}): " + html_esc("; ".join(i["msg"] for i in iss[:2])))
    txt = (f"🛡 Анти-чит проверил всех игроков ({len(uids)}).\n" +
           (f"Подозрительных: {len(found)}\n" + "\n".join(lines) if found else "Подозрительных нет.") +
           "\n\nСейчас режим наблюдения: игроки ничего не заметили. Список и решения: игра → ⚙ Меню → Анти-чит.")
    for a in ADMIN_IDS:
        try:
            tg("sendMessage", chat_id=a, text=txt, parse_mode="HTML")
        except Exception as e:
            log.info("ac summary: %s", e)

def ac_admin_get(user):
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    with db_lock:
        rows = db.execute("""SELECT f.uid, f.ts, f.status, f.reasons, f.info, p.name, p.username, p.room, p.cls FROM ac_flags f
                             LEFT JOIN players p ON p.id=f.uid ORDER BY CASE f.status WHEN 'open' THEN 0 WHEN 'banned' THEN 1 ELSE 2 END, f.ts DESC
                             LIMIT 60""").fetchall()
        mode = ac_mode()
    out = []
    for uid, ts, st, rs, info, name, un, room, cls in rows:
        out.append({"uid": uid, "ts": ts, "status": st, "reasons": json.loads(rs or "[]"), "info": json.loads(info or "{}"),
                    "name": name or "Игрок", "username": un, "room": room or 0, "cls": cls})
    return 200, {"ok": True, "mode": mode, "rows": out}

def ac_admin_set(user, body):
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    act, uid = str(body.get("action", "")), as_int(body.get("uid"), 0, 10**13)
    with db_lock:
        if act == "mode":
            mode = "enforce" if body.get("mode") == "enforce" else "watch"
            db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('ac_mode', ?)", (mode,))
            db.execute("UPDATE players SET flagged=0 WHERE id IN (SELECT uid FROM ac_flags WHERE status<>'banned')")
            if mode == "enforce":
                db.execute("UPDATE players SET flagged=1 WHERE id IN (SELECT uid FROM ac_flags WHERE status='open')")
            db.execute("UPDATE players SET flagged=1 WHERE id IN (SELECT uid FROM ac_flags WHERE status='banned')")
        elif act == "clear":
            db.execute("UPDATE ac_flags SET status='cleared', cleared=kinds WHERE uid=?", (uid,))
            db.execute("DELETE FROM kv WHERE k=?", (f"refused:{uid}",))   # v397: «Оправдать» also lifts the old refused save — his inviter gets the rewards again
            db.execute("UPDATE players SET flagged=0 WHERE id=?", (uid,))
        elif act == "ban":
            # v258: «Скрыть» from a player's card works for anyone, not only for someone the anti-cheat already listed
            if not db.execute("SELECT 1 FROM ac_flags WHERE uid=?", (uid,)).fetchone():
                db.execute("INSERT INTO ac_flags(uid, ts, status, reasons, kinds, cleared, notified, info) VALUES(?,?,?,?,?,?,?,?)",
                           (uid, int(time.time()), "banned", json.dumps(["скрыт админом из карточки игрока"], ensure_ascii=False),
                            "admin", "", int(time.time()), "{}"))
            db.execute("UPDATE ac_flags SET status='banned' WHERE uid=?", (uid,))
            db.execute("UPDATE players SET flagged=1 WHERE id=?", (uid,))
        elif act == "rescan":
            db.execute("DELETE FROM kv WHERE k='ac_scan'")
            db.execute("UPDATE ac_state SET checked=0")
        else:
            return 400, {"ok": False}
        db.commit()
    log.info("ac admin %s: %s %s", user["id"], act, uid or body.get("mode"))
    if act == "rescan":
        threading.Thread(target=ac_scan, daemon=True).start()
    return ac_admin_get(user)

def is_flagged(uid):
    r = db.execute("SELECT flagged FROM players WHERE id=?", (uid,)).fetchone()
    return bool(r and r[0])

def _fight(a_uid, b_uid, seed):
    """a is the side that challenged (left), b the one who answered or was called (right)."""
    sa, sb = _save_of(a_uid), _save_of(b_uid)
    if not sa or not sb:
        return None, "nosave"
    if is_flagged(a_uid) or is_flagged(b_uid):
        return None, "review"
    r = engine({"mode": "fight", "a": sa, "b": sb, "seed": seed})
    if not r:
        return None, "engine"
    st = r.pop("stats", [{}, {}])
    r["from"], r["to"] = _card(a_uid, sa, st[0]), _card(b_uid, sb, st[1])
    return r, None

def _duel_pm(uid, txt, btn=None):
    """btn = (text, start param). v241: a group message had «Посмотреть дуэль» — now each message gets its own button."""
    bt, sp = btn or ("Посмотреть дуэль", "duels")
    kb = {"inline_keyboard": [[{"text": bt, "url": app_link(sp) if sp else app_link()}]]}
    try:
        tg("sendMessage", chat_id=uid, text=txt, parse_mode="HTML", disable_web_page_preview=True, reply_markup=kb)
    except Exception as e:
        if isinstance(e, urllib.error.HTTPError) and e.code == 400:   # v344: markup Telegram refuses must not lose the message — plain text instead
            try:
                tg("sendMessage", chat_id=uid, text=_html.unescape(_re.sub(r"</?b>", "", txt)), disable_web_page_preview=True, reply_markup=kb)
                return
            except Exception as e2:
                e = e2
        log.info("duel pm to %s: %s", uid, e)

def _E(s):
    """v344: player-written text (names, clans, prizes) inside an HTML notification."""
    return _html.escape(str(s), quote=False)

def _tell(uid, txt, btn=None):
    """v344: the text is HTML — a bold title, an empty line, the details; every name in it goes through _E()."""
    pm = db.execute("SELECT can_pm FROM players WHERE id=?", (uid,)).fetchone()
    if pm and pm[0]:
        threading.Thread(target=_duel_pm, args=(uid, txt, btn), daemon=True).start()

def _seed(did):
    return int(hashlib.sha256(did.encode()).hexdigest()[:7], 16)   # fits a 32-bit int for the engine

def duel_new(user, body):
    now = time.time()
    if not rate_ok(user["id"], "duel_new", now):
        return SLOW(user["id"], "duel_new")
    with db_lock:
        if is_flagged(user["id"]):
            return 200, {"ok": False, "reason": "review"}
        if not _save_of(user["id"]):
            return 200, {"ok": False, "reason": "nosave"}
        n = db.execute("SELECT COUNT(*) FROM duels WHERE from_uid=? AND to_uid IS NULL AND kind='link' AND declined=0 AND result IS NULL AND created>?",
                       (user["id"], now - DUEL_TTL)).fetchone()[0]
        if n >= DUEL_OPEN_MAX:
            return 200, {"ok": False, "reason": "many", "max": DUEL_OPEN_MAX}
        did = base64.urlsafe_b64encode(os.urandom(6)).decode().replace("-", "x").replace("_", "y")
        db.execute("INSERT INTO duels(id, from_uid, from_snap, created, kind) VALUES(?,?,?,?, 'link')", (did, user["id"], "{}", now))
        db.commit()
    return 200, {"ok": True, "id": did, "link": app_link("duel_" + did)}

def _duel_res(res, fsnap, tsnap):
    """A finished fight; the very first duels kept the heroes' cards apart from the result."""
    try:
        R = json.loads(res)
    except ValueError:
        R = {"win": 0, "log": []}
    for k, raw in (("from", fsnap), ("to", tsnap)):
        if not isinstance(R.get(k), dict):
            try:
                R[k] = json.loads(raw or "{}") or {"name": "Игрок"}
            except ValueError:
                R[k] = {"name": "Игрок"}
    R.setdefault("win", 0)
    return R

def duel_get(user, did):
    did = str(did)[:16]
    uid = user["id"]
    with db_lock:
        r = db.execute("SELECT from_uid, created, to_uid, result, kind, declined FROM duels WHERE id=?", (did,)).fetchone()
        if not r:
            return 404, {"ok": False, "reason": "none"}
        fu, created, tu, res, kind, declined = r
        if res:
            sn = db.execute("SELECT from_snap, to_snap FROM duels WHERE id=?", (did,)).fetchone()
            R = _duel_res(res, sn[0], sn[1])
            side = 0 if fu == uid else 1 if tu == uid else -1
            return 200, {"ok": True, "id": did, "status": "done", "from": R.get("from"), "to": R.get("to"), "result": R, "side": side}
        if declined:
            st = "cancelled" if declined == 2 else "declined"
        elif created < time.time() - DUEL_TTL:
            st = "expired"
        elif fu == uid:
            st = "mine"
        elif kind == "direct" and tu != uid:
            st = "notyou"          # a personal challenge: only the one who was called can answer it
        else:
            st = "open"
        sv = _save_of(fu)
    stats = engine({"mode": "stats", "saves": [sv]}) if sv else None
    with db_lock:
        card = _card(fu, sv, (stats or {}).get("stats", [{}])[0]) if sv else {"name": "Игрок"}
        db.commit()
    return 200, {"ok": True, "id": did, "status": st, "from": card, "kind": kind}


def _duel_msgs(did):
    with db_lock:
        a = db.execute("SELECT v FROM kv WHERE k=?", ("dmsg:" + did,)).fetchone()
        b = db.execute("SELECT v FROM kv WHERE k=?", ("dpm:" + did,)).fetchone()
    return (json.loads(a[0]) if a else []), (json.loads(b[0]) if b else None)

def _duel_caption(R):
    w, l = (R["from"], R["to"]) if R["win"] == 0 else (R["to"], R["from"])
    cls = {"knight": "Рыцарь", "gunner": "Стрелок", "necro": "Некромант", "assassin": "Ассасин", "gladiator": "Гладиатор", "mage": "Маг", "samurai": "Самурай", "shaman": "Шаман", "executioner": "Палач", "fairy": "Фея", "pistoleer": "Пистольер", "candle": "Свечник"}.get(w.get("cls"), "Герой")
    return f"🏆 Победитель дуэли: {w.get('name', 'Игрок')} ({cls}, {w.get('level', '?')} ур.)\n⚔️ {w.get('name', 'Игрок')} против {l.get('name', 'Игрок')}"

def duel_announce(did, R, photo=None):
    """Turn the invitation in the chat (the card) and in private messages into the result."""
    inl, pm = _duel_msgs(did)
    cap = _duel_caption(R)
    kb = {"inline_keyboard": [[{"text": "👁 Посмотреть бой", "url": app_link("duel_" + did)}]]}
    for imid in inl:
        try:
            if photo:
                tg("editMessageMedia", inline_message_id=imid, media={"type": "photo", "media": photo, "caption": cap}, reply_markup=kb)
            else:
                tg("editMessageCaption", inline_message_id=imid, caption=cap, reply_markup=kb)
        except Exception as e:
            log.info("duel card edit: %s", e)
    if pm and not photo:
        try:
            tg("editMessageText", chat_id=pm[0], message_id=pm[1], parse_mode="HTML", text="⚔️ <b>Дуэль окончена!</b>\n\n" + _E(cap), reply_markup=kb)
        except Exception as e:
            log.info("duel pm edit: %s", e)

def duel_card(user, body):
    """The winner's card drawn by the game replaces the challenge picture in the chat."""
    if not rate_ok(user["id"], "duel_card"):
        return SLOW(user["id"], "duel_card")
    did, image = str(body.get("id", ""))[:16], str(body.get("image", ""))
    with db_lock:
        r = db.execute("SELECT from_uid, to_uid, result FROM duels WHERE id=?", (did,)).fetchone()
    if not r or not r[2] or user["id"] not in (r[0], r[1]) or not image.startswith("data:image/png;base64,"):
        return 200, {"ok": False}
    try:
        from PIL import Image
        raw = base64.b64decode(image.split(",", 1)[1], validate=True)
        if len(raw) > 400_000:
            return 413, {"ok": False}
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        if im.width > 1000 or im.height > 1000:
            return 413, {"ok": False}
        k = _card_k(im)
        im = im.resize((im.width * k, im.height * k), Image.NEAREST)
        name = hashlib.sha256(raw).hexdigest()[:24] + ".jpg"
        im.save(os.path.join(CARDS, name), "JPEG", quality=95, subsampling=0)
    except Exception as e:
        log.info("bad duel card: %s", e)
        return 400, {"ok": False}
    R = json.loads(r[2])
    if _duel_msgs(did)[0]:
        threading.Thread(target=duel_announce, args=(did, R, WEBAPP_URL + "cards/" + name), daemon=True).start()
    return 200, {"ok": True}

def duel_accept(user, body):
    """The fight happens only here: when the one who was challenged says yes."""
    if not rate_ok(user["id"], "duel_answer"):
        return SLOW(user["id"], "duel_answer")
    did, uid = str(body.get("id", ""))[:16], user["id"]
    with db_lock:
        r = db.execute("SELECT from_uid, created, to_uid, result, kind, declined FROM duels WHERE id=?", (did,)).fetchone()
        if not r:
            return 404, {"ok": False, "reason": "none"}
        fu, created, tu, res, kind, declined = r
        if res or (kind != "direct" and tu):
            return 200, {"ok": False, "reason": "taken"}
        if declined:
            return 200, {"ok": False, "reason": "cancelled" if declined == 2 else "declined"}
        if fu == uid:
            return 200, {"ok": False, "reason": "self"}
        if kind == "direct" and tu != uid:
            return 200, {"ok": False, "reason": "notyou"}
        if created < time.time() - DUEL_TTL:
            return 200, {"ok": False, "reason": "expired"}
        if kind != "direct":
            db.execute("UPDATE duels SET to_uid=? WHERE id=? AND to_uid IS NULL", (uid, did))   # taken: nobody else can answer
            db.commit()
        R, err = _fight(fu, uid, _seed(did))
        if not R:
            if kind != "direct":
                db.execute("UPDATE duels SET to_uid=NULL WHERE id=?", (did,))
                db.commit()
            return 200, {"ok": False, "reason": err}
        won = R["win"] == 1
        gold = _pay(uid, _player_room(uid), won)
        db.execute("UPDATE duels SET result=?, done_at=? WHERE id=?", (json.dumps(R), time.time(), did))
        db.commit()
        name = R["to"]["name"]
    _tell(fu, f"⚔️ <b>{_E(name)} принял твой вызов!</b>\n\n" + ("Ты проиграл — отомсти!" if won else "🏆 Ты победил!")
          + "\n\nОткрой игру: посмотри бой и забери награду.")
    threading.Thread(target=duel_announce, args=(did, R), daemon=True).start()
    return 200, {"ok": True, "id": did, "from": R["from"], "to": R["to"], "result": R, "side": 1, "reward": {"gold": gold}}

def duel_decline(user, body):
    if not rate_ok(user["id"], "duel_answer"):
        return SLOW(user["id"], "duel_answer")
    did, uid = str(body.get("id", ""))[:16], user["id"]
    with db_lock:
        r = db.execute("SELECT from_uid, to_uid, result, kind FROM duels WHERE id=?", (did,)).fetchone()
        if not r or r[2] or r[3] != "direct" or r[1] != uid:
            return 200, {"ok": False}
        db.execute("UPDATE duels SET declined=1, done_at=? WHERE id=?", (time.time(), did))
        db.commit()
        fu = r[0]
        name = (db.execute("SELECT name FROM players WHERE id=?", (uid,)).fetchone() or ("Игрок",))[0]
    _tell(fu, f"🛡 <b>{_E(name)} отказался от дуэли</b>")
    return 200, {"ok": True}

def duel_cancel(user, body):
    """v240: the author takes back his challenge (a link in a chat or a personal one) that waited an hour or more without
    an answer. It frees a place among the 3 open links; the link then says the challenge was cancelled."""
    if not rate_ok(user["id"], "duel_answer"):
        return SLOW(user["id"], "duel_answer")
    did, uid, now = str(body.get("id", ""))[:16], user["id"], time.time()
    with db_lock:
        r = db.execute("SELECT from_uid, to_uid, result, kind, declined, created FROM duels WHERE id=?", (did,)).fetchone()
        if not r or r[0] != uid or r[2] or r[4] or r[3] == "ghost":
            return 200, {"ok": False, "reason": "none"}
        if now - (r[5] or 0) < DUEL_CANCEL_AFTER:
            return 200, {"ok": False, "reason": "early", "left": int(DUEL_CANCEL_AFTER - (now - (r[5] or 0)))}
        db.execute("UPDATE duels SET declined=2, done_at=? WHERE id=? AND result IS NULL", (now, did))
        db.commit()
        pm = db.execute("SELECT v FROM kv WHERE k=?", ("dpm:" + did,)).fetchone()
    if pm:      # the personal invite in the bot chat goes away too
        try:
            c, m = json.loads(pm[0])
            threading.Thread(target=lambda: tg("deleteMessage", chat_id=c, message_id=m), daemon=True).start()
        except Exception:
            pass
    log.info("duel %s cancelled by its author %s", did, uid)
    return 200, {"ok": True}

def duel_direct(user, body):
    """A personal challenge to a player (from the leaderboard or a past duel). Nothing happens until they accept."""
    tag, now, uid = str(body.get("tag", ""))[:16], time.time(), user["id"]
    if not rate_ok(uid, "duel_direct", now):
        return SLOW(uid, "duel_direct")
    with db_lock:
        if is_flagged(user["id"]):
            return 200, {"ok": False, "reason": "review"}
        t = db.execute("SELECT id FROM players WHERE dtag=?", (tag,)).fetchone()
        if not t:
            return 404, {"ok": False, "reason": "none"}
        tid = t[0]
        if tid == uid:
            return 200, {"ok": False, "reason": "self"}
        if not _save_of(uid):
            return 200, {"ok": False, "reason": "nosave_me"}
        n = db.execute("SELECT COUNT(*) FROM duels WHERE from_uid=? AND kind='direct' AND created>=?", (uid, day_id() * 86400)).fetchone()[0]
        if n >= DUEL_DIRECT_PER_DAY:
            return 200, {"ok": False, "reason": "limit", "max": DUEL_DIRECT_PER_DAY}
        if db.execute("""SELECT 1 FROM duels WHERE from_uid=? AND to_uid=? AND kind='direct' AND result IS NULL AND declined=0
                         AND created>?""", (uid, tid, now - DUEL_TTL)).fetchone():
            return 200, {"ok": False, "reason": "pending"}
        did = base64.urlsafe_b64encode(os.urandom(6)).decode().replace("-", "x").replace("_", "y")
        db.execute("INSERT INTO duels(id, from_uid, from_snap, created, to_uid, kind) VALUES(?,?,?,?,?, 'direct')", (did, uid, "{}", now, tid))
        db.commit()
        name = (db.execute("SELECT name FROM players WHERE id=?", (uid,)).fetchone() or ("Игрок",))[0]
        tname = (db.execute("SELECT name FROM players WHERE id=?", (tid,)).fetchone() or ("Игрок",))[0]
        pm = (db.execute("SELECT can_pm FROM players WHERE id=?", (tid,)).fetchone() or (0,))[0]
        if pm and db.execute("SELECT COUNT(*) FROM duels WHERE to_uid=? AND kind='direct' AND created>=?", (tid, now - 86400)).fetchone()[0] > DUEL_PM_PER_DAY:
            pm = 0
    if pm:
        threading.Thread(target=_duel_invite_pm, args=(tid, name, did), daemon=True).start()
    return 200, {"ok": True, "id": did, "to": tname}

def _duel_invite_pm(uid, name, did):
    try:
        r = tg("sendMessage", chat_id=uid, parse_mode="HTML", text=f"⚔️ <b>Вызов на дуэль!</b>\n\n{_E(name)} вызывает тебя на бой. Примешь?",
               reply_markup={"inline_keyboard": [[{"text": "⚔️ Ответить на вызов", "url": app_link("duel_" + did)}]]})
        with db_lock:
            db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", ("dpm:" + did, json.dumps([uid, r["result"]["message_id"]])))
            db.commit()
    except Exception as e:
        log.info("duel invite pm to %s: %s", uid, e)

def duel_mine(user):
    """Everything about my duels: challenges waiting for me, mine waiting for an answer, and the history."""
    uid, now = user["id"], time.time()
    with db_lock:
        rows = db.execute("""SELECT id, from_uid, to_uid, result, done_at, from_claimed, created, kind, declined, from_snap, to_snap FROM duels
                             WHERE (from_uid=? OR to_uid=?) AND created>? ORDER BY COALESCE(done_at, created) DESC LIMIT 60""",
                          (uid, uid, now - 30 * 86400)).fetchall()
        name = lambda i: (db.execute("SELECT name FROM players WHERE id=?", (i,)).fetchone() or ("Игрок",))[0]
        cls = lambda i: (db.execute("SELECT cls FROM players WHERE id=?", (i,)).fetchone() or ("",))[0]
        gold, fresh, hist, inc, out, opened = 0, [], [], [], [], 0
        for did, fu, tu, res, done, claimed, created, kind, declined, fsnap, tsnap in rows:
            mine = fu == uid
            other = tu if mine else fu
            alive = created > now - DUEL_TTL
            if not res:
                if declined == 2 and kind != "direct":
                    pass                            # v240: a link its author took back just disappears
                elif declined:
                    hist.append({"id": did, "vs": name(other), "cls": cls(other), "state": "cancelled" if declined == 2 else "declined", "mine": mine,
                                 "at": int((done or created) * 1000), "tag": _tag(other)})
                elif not alive:
                    if kind == "direct":
                        hist.append({"id": did, "vs": name(other), "cls": cls(other), "state": "expired", "mine": mine, "at": int(created * 1000), "tag": _tag(other)})
                elif mine:
                    opened += 1 if kind != "direct" else 0
                    out.append({"id": did, "vs": name(other) if other else None, "kind": kind, "at": int(created * 1000),
                                "cancel_in": max(0, int(DUEL_CANCEL_AFTER - (now - created)))})
                elif kind == "direct" and tu == uid:
                    inc.append({"id": did, "vs": name(fu), "cls": cls(fu), "at": int(created * 1000)})
                continue
            R = _duel_res(res, fsnap, tsnap)
            won = (R["win"] == 0) == mine
            oc = (R["to"] if mine else R["from"]) or {}
            hist.append({"id": did, "vs": oc.get("name", "Игрок"), "cls": oc.get("cls"), "state": "won" if won else "lost", "won": won,
                         "mine": mine, "at": int(done * 1000), "tag": _tag(other), "kind": kind, "room": R.get("room")})
            if kind == "ghost":
                if not mine and not claimed:    # my ghost fought while I was away
                    g = _ghost_gold(uid, R.get("room") or _player_room(uid), won)
                    gold += g
                    fresh.append({"id": did, "vs": oc.get("name", "Игрок"), "won": won, "gold": g, "ghost": 1})
                    db.execute("UPDATE duels SET from_claimed=1 WHERE id=?", (did,))
                continue
            if mine and not claimed:            # I threw the challenge: my gold comes when I open the game
                g = _pay(uid, _player_room(uid), won)
                gold += g
                fresh.append({"id": did, "vs": oc.get("name", "Игрок"), "won": won, "gold": g})
                db.execute("UPDATE duels SET from_claimed=1 WHERE id=?", (did,))
        db.commit()
    wins = sum(1 for d in hist if d["state"] == "won" and d.get("kind") != "ghost")
    losses = sum(1 for d in hist if d["state"] == "lost" and d.get("kind") != "ghost")
    return 200, {"ok": True, "open": opened, "max": DUEL_OPEN_MAX, "incoming": inc, "outgoing": out, "history": hist[:30],
                 "recent": [h for h in hist if h["state"] in ("won", "lost")][:12], "fresh": fresh, "gold": gold, "wins": wins, "losses": losses}


# ---------------------------------------------------------------- ghosts: players stand on the floor where they stopped
# Climbing the tower you may meet another player on that very floor, dressed and trained as they are now.
# The same player is offered to you at most once a day, wherever either of you goes, so a climbing ghost never follows you up.
db.execute("CREATE TABLE IF NOT EXISTS ghost_offers(uid INTEGER, gid INTEGER, room INTEGER, ts REAL, PRIMARY KEY(uid, gid))")
db.commit()
GHOST_GAP = 86400            # one meeting with the same player a day
GHOST_PAID_PER_DAY = 10      # the ghost's owner is paid for at most this many fights a day

def ghost_find(user, room):
    uid, now, room = user["id"], time.time(), as_int(room, 1, 10**6)
    with db_lock:
        rows = db.execute("""SELECT p.id FROM players p JOIN saves s ON s.uid=p.id
                             WHERE p.room+1=? AND p.id<>? AND p.flagged=0 AND p.id NOT IN
                               (SELECT gid FROM ghost_offers WHERE uid=? AND ts>? AND room<>?)""",
                          (room, uid, uid, now - GHOST_GAP, room)).fetchall()
        if not rows:
            return 200, {"ok": True, "ghost": None}
        import random
        gid = random.choice(rows)[0]
        sv = _save_of(gid)
        if not sv:
            return 200, {"ok": True, "ghost": None}
        db.execute("INSERT OR REPLACE INTO ghost_offers(uid, gid, room, ts) VALUES(?,?,?,?)", (uid, gid, room, now))
        db.commit()
    st = engine({"mode": "stats", "saves": [sv]})
    with db_lock:
        card = _card(gid, sv, (st or {}).get("stats", [{}])[0])
        db.commit()
    return 200, {"ok": True, "ghost": card}

def _ghost_gold(uid, room, won):
    day = -day_id()          # its own daily counter, apart from duels
    n = (db.execute("SELECT n FROM duel_paid WHERE uid=? AND day=?", (uid, day)).fetchone() or (0,))[0]
    if n >= GHOST_PAID_PER_DAY:
        return 0
    db.execute("INSERT OR REPLACE INTO duel_paid(uid, day, n) VALUES(?,?,?)", (uid, day, n + 1))
    room = max(1, room)
    v = int((30 + room * 3) if won else (10 + room))
    _ecr_add(uid, g=v)
    return v

def ghost_fight(user, body):
    if not rate_ok(user["id"], "ghost"):
        return SLOW(user["id"], "ghost")
    uid, tag, now = user["id"], str(body.get("tag", ""))[:16], time.time()
    with db_lock:
        t = db.execute("SELECT id FROM players WHERE dtag=?", (tag,)).fetchone()
        if not t:
            return 200, {"ok": False, "reason": "none"}
        gid = t[0]
        off = db.execute("SELECT room, ts FROM ghost_offers WHERE uid=? AND gid=?", (uid, gid)).fetchone()
        if not off or now - off[1] > 2 * 3600 or off[0] != _FLOOR.get(uid, 0) + 1 or off[0] % 50 == 0:
            return 200, {"ok": False, "reason": "expired"}
        if db.execute("SELECT 1 FROM duels WHERE kind='ghost' AND from_uid=? AND to_uid=? AND created>?", (uid, gid, off[1] - 1)).fetchone():
            return 200, {"ok": False, "reason": "taken"}          # one fight per meeting
        did = base64.urlsafe_b64encode(os.urandom(6)).decode().replace("-", "x").replace("_", "y")
        R, err = _fight(uid, gid, _seed(did))
        if not R:
            return 200, {"ok": False, "reason": err}
        # A ghost also finishes through finishFight and consumes one tower fight.
        _, permit = fight_go(user, {"mode": "progress"})
        if not permit["ok"]:
            return 200, permit
        R["room"] = off[0]
        db.execute("""INSERT INTO duels(id, from_uid, from_snap, created, to_uid, to_snap, result, done_at, kind)
                      VALUES(?,?,?,?,?,?,?,?, 'ghost')""", (did, uid, "{}", now, gid, "{}", json.dumps(R), now))
        db.commit()
        me = R["from"]["name"]
    ghost_won = R["win"] == 1
    _tell(gid, f"👻 <b>Твой призрак принял бой</b>\n\n{_E(me)} встретил его на <b>{off[0]} этаже</b> — " + ("🏆 призрак победил!" if ghost_won else "и одолел его.")
          + "\n\nЗагляни в игру: за бой призрака тебе положено немного золота.")
    return 200, {"ok": True, "id": did, "from": R["from"], "to": R["to"], "result": R, "side": 0, "room": off[0]}

# ---------------------------------------------------------------- stars: bought by the player, never earned in the game
# The balance lives only here, so it can't be edited on the phone. Every change is written to star_ledger.
# Stars are bought with real Telegram Stars (1 ★ in the game = 1 Telegram Star): the game asks for an invoice link
# (createInvoiceLink, currency XTR), Telegram takes the payment, the bot answers the pre-checkout and its successful_payment
# adds the stars (once per telegram_payment_charge_id). STARS_TEST=1 brings back the free test button for everyone;
# the owners always have it (the «+50 звёзд» debug button) to test without paying.
STARS_TEST = os.environ.get("STARS_TEST", "0") == "1"   # only the default: the owners switch it in the game (kv stars_test)

def _stars_test():
    r = db.execute("SELECT v FROM kv WHERE k='stars_test'").fetchone()
    return STARS_TEST if r is None else r[0] == "1"

def stars_mode(user, body):
    """Owners: {test: true} — buying is free for everyone (testers); {test: false} — real Telegram Stars."""
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    with db_lock:
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('stars_test', ?)", ("1" if body.get("test") else "0",))
        db.commit()
        st = _stars_state(user["id"])
    log.info("stars mode by %s: %s", user["id"], "test" if st["test"] else "real")
    return 200, dict(st, ok=True)
STAR_INVOICE_MAX = 2500
STAR_PACKS = (10, 25, 50, 100, 250, 500)
PRICE = {"reset": 5, "path": 10, "class": 25, "luck": 1}      # rest skips cost 1 star each, 1..100 at a time; autofarm runs on skips, not sold
_pc = {r[1] for r in db.execute("PRAGMA table_info(players)")}
for col, decl in [("stars", "INTEGER DEFAULT 0"), ("skips", "INTEGER DEFAULT 0"), ("class_changes", "INTEGER DEFAULT 0"), ("autofarm", "INTEGER DEFAULT 0")]:
    if col not in _pc:
        db.execute(f"ALTER TABLE players ADD COLUMN {col} {decl}")
db.execute("""CREATE TABLE IF NOT EXISTS star_ledger(id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER, delta INTEGER,
  what TEXT, n INTEGER, ts REAL)""")
db.execute("""CREATE TABLE IF NOT EXISTS star_pay(charge TEXT PRIMARY KEY, uid INTEGER, n INTEGER, payload TEXT, ts REAL,
  refunded INTEGER DEFAULT 0)""")
db.commit()

def _stars_state(uid):
    r = db.execute("SELECT stars, skips, class_changes, autofarm FROM players WHERE id=?", (uid,)).fetchone() or (0, 0, 0, 0)
    return {"balance": r[0] or 0, "skips": r[1] or 0, "class_free": (r[2] or 0) == 0, "autofarm": bool(r[3]), "prices": PRICE,
            "packs": list(STAR_PACKS), "test": _stars_test(), "free_reset": _free_reset(uid), "class_lock": cls_locked()}

def _free_reset(uid):
    r = db.execute("SELECT v FROM kv WHERE k=?", (f"rstfree:{uid}",)).fetchone()
    fr = json.loads(r[0]) if r else None
    return fr if fr and fr.get("until", 0) > time.time() else None

def stars_get(user):
    with db_lock:
        return 200, _stars_state(user["id"])

def stars_topup(user, body):
    """TEST STUB: adds a pack without payment. Off in release (STARS_TEST=0), where only a paid invoice adds stars."""
    n = as_int(body.get("n"), 0, 100000)
    with db_lock:
        test = _stars_test()
    if not test and user["id"] not in ADMIN_IDS:
        return 403, {"ok": False, "reason": "payments"}
    if n not in STAR_PACKS:
        return 400, {"ok": False, "reason": "pack"}
    with db_lock:
        db.execute("UPDATE players SET stars=stars+? WHERE id=?", (n, user["id"]))
        db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (user["id"], n, "topup-test", n, time.time()))
        db.commit()
        st = _stars_state(user["id"])
    log.info("stars test top-up %s +%s", user["id"], n)
    return 200, dict(st, ok=True)

def stars_invoice(user, body):
    """{n}: a Telegram Stars invoice link for n stars (a pack, or exactly what a purchase is short of)."""
    n = as_int(body.get("n"), 0, STAR_INVOICE_MAX)
    if n < 1:
        return 400, {"ok": False, "reason": "pack"}
    payload = f"st:{user['id']}:{n}:{int(time.time())}"
    try:
        r = tg("createInvoiceLink", title=f"{n} звёзд для еБашни",
               description="Звёзды на счёт героя: пропуски отдыха и автофарм, удача, сброс навыков и пути.",
               payload=payload, provider_token="", currency="XTR", prices=[{"label": f"{n} звёзд", "amount": n}], _tries=3)
    except Exception as e:
        log.warning("createInvoiceLink: %s", e)
        return 200, {"ok": False, "reason": "tg"}
    if not r.get("ok"):
        log.warning("createInvoiceLink: %s", r)
        return 200, {"ok": False, "reason": "tg"}
    return 200, {"ok": True, "link": r["result"], "n": n}

def _star_payload(p):
    try:
        k, uid, n, _ = str(p).split(":")
        return (int(uid), int(n)) if k == "st" else None
    except Exception:
        return None

def stars_precheckout(q):
    """Telegram asks right before taking the money: the invoice must be ours and for this player. Answered within 10 s."""
    pl, fr = _star_payload(q.get("invoice_payload")), (q.get("from") or {}).get("id")
    ok = bool(pl) and pl[0] == fr and pl[1] == q.get("total_amount") and q.get("currency") == "XTR"
    # v453: the answer must reach Telegram inside its 10 s, and this used to wait for the global lock (a lookup in players,
    # once per payment) behind another player's save. A late answer is a payment Telegram cancels — the player reads
    # «сервер не ответил, звёзды не списаны». Telegram asks only about an invoice this very bot made, and the payload holds
    # the payer and the sum, so the check above is the whole decision and the database is left out of it entirely.
    tg("answerPreCheckoutQuery", pre_checkout_query_id=q["id"], ok=ok, _tries=2, _timeout=3,
       **({} if ok else {"error_message": "Не получилось оформить покупку. Открой игру заново и попробуй ещё раз."}))

def stars_paid(msg):
    """The money is taken: the stars go on the player's account, once per charge id."""
    sp, fr = msg["successful_payment"], (msg.get("from") or {}).get("id")
    pl, charge = _star_payload(sp.get("invoice_payload")), sp.get("telegram_payment_charge_id")
    n = int(sp.get("total_amount") or 0)
    if not pl or not charge or sp.get("currency") != "XTR":
        log.warning("strange payment %s from %s", sp, fr)
        return
    uid = pl[0]
    with db_lock:
        if db.execute("SELECT 1 FROM star_pay WHERE charge=?", (charge,)).fetchone():
            return
        db.execute("INSERT INTO star_pay(charge, uid, n, payload, ts) VALUES(?,?,?,?,?)", (charge, uid, n, sp.get("invoice_payload"), time.time()))
        db.execute("UPDATE players SET stars=stars+? WHERE id=?", (n, uid))
        db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (uid, n, "topup", n, time.time()))
        partner_credit(uid, n)
        db.commit()
    log.info("stars paid: %s +%s", uid, n)
    try:
        tg("sendMessage", chat_id=msg["chat"]["id"], parse_mode="HTML", text=f"⭐ <b>Оплата прошла: +{n} ★</b>\n\nЗвёзды на счёте героя. Возвращайся в башню!",
           reply_markup={"inline_keyboard": [[{"text": "Войти в башню", "web_app": {"url": WEBAPP_URL}}]]})
    except Exception as e:
        log.info("paid note: %s", e)

def refund_command(msg):
    """Owners: /refund <charge id> — gives the Telegram Stars back and takes the stars off the account (it may go below 0)."""
    if (msg.get("from") or {}).get("id") not in ADMIN_IDS:
        return
    parts, chat = (msg.get("text") or "").split(), msg["chat"]["id"]
    if len(parts) < 2:
        with db_lock:
            rows = db.execute("SELECT charge, uid, n, ts, refunded FROM star_pay ORDER BY ts DESC LIMIT 50").fetchall()
        lines = [f"{time.strftime('%d.%m %H:%M', time.localtime(r[3]))} · id {r[1]} · {r[2]} ★{' · возврат' if r[4] else ''}\n{r[0]}" for r in rows]
        # a Telegram message holds 4096 characters: 50 purchases go out in several messages
        parts, cur = [], "Последние покупки звёзд (до 50):"
        for ln in lines or ["пока нет"]:
            if len(cur) + len(ln) + 2 > 3800:
                parts.append(cur)
                cur = ""
            cur += "\n\n" + ln
        parts.append(cur + "\n\nВернуть: /refund <id платежа>")
        for t in parts:
            tg("sendMessage", chat_id=chat, text=t.strip())
        return
    charge = parts[1]
    with db_lock:
        r = db.execute("SELECT uid, n, refunded FROM star_pay WHERE charge=?", (charge,)).fetchone()
    if not r:
        tg("sendMessage", chat_id=chat, text="Такого платежа нет.")
        return
    if r[2]:
        tg("sendMessage", chat_id=chat, text="Этот платёж уже возвращён.")
        return
    res = tg("refundStarPayment", user_id=r[0], telegram_payment_charge_id=charge)
    if not res.get("ok"):
        tg("sendMessage", chat_id=chat, text=f"Telegram не вернул: {res.get('description')}")
        return
    with db_lock:
        db.execute("UPDATE star_pay SET refunded=1 WHERE charge=?", (charge,))
        db.execute("UPDATE players SET stars=stars-? WHERE id=?", (r[1], r[0]))
        db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (r[0], -r[1], "refund", r[1], time.time()))
        partner_credit(r[0], -r[1])
        db.commit()
    tg("sendMessage", chat_id=chat, text=f"Вернул {r[1]} ★ игроку {r[0]}.")

# ---------------------------------------------------------------- v274: rest skips as a gift
# Bought with the giver's stars (1 ★ a skip, as in the shop) and put on the friend's account at once. Only stars can be given:
# free skips (quests, friends, luck) never move between accounts. The friend hears it from the bot and sees it in the game.
GIFT_MAX_N = 300            # skips in one gift
GIFT_DAY = 150              # gifts a giver may send in a Moscow day

def _gift_row(uid):
    r = db.execute("SELECT id, name, username, cls, level, room FROM players WHERE id=?", (uid,)).fetchone()
    if not r:
        return None
    return {"uid": r[0], "name": r[1] or (("@" + r[2]) if r[2] else "Игрок"), "username": r[2] or "", "cls": _cls_key(r[3]) or "knight",
            "level": r[4] or 1, "room": r[5] or 0}

def gift_find(user, qs):
    """?q=@nick or a name or an id: who can get a gift. Without q: friends (invited, or the one who invited), duel rivals."""
    uid, q = user["id"], str((qs.get("q") or [""])[0]).strip().lstrip("@")[:40]
    if q and not rate_ok(uid, "giftfind"):
        return SLOW(uid, "giftfind")
    out, seen = [], {uid}
    with db_lock:
        if q:
            ids = []
            if q.isdigit():
                ids.append(as_int(q, 0, 10**15))
            ql, like = q.lower(), "%" + q.lower().replace("%", "").replace("_", "\\_") + "%"
            ids += [r[0] for r in db.execute("SELECT id FROM players WHERE LOWER(username)=? LIMIT 3", (ql,)).fetchall()]
            ids += [r[0] for r in db.execute("""SELECT id FROM players WHERE flagged=0 AND (LOWER(username) LIKE ? OR LOWER(name) LIKE ? OR name LIKE ?)
                                                ORDER BY room DESC LIMIT 30""", (like, like, "%" + q + "%")).fetchall()]
        else:
            ids = [r[0] for r in db.execute("SELECT id FROM players WHERE ref_by=? ORDER BY room DESC LIMIT 20", (uid,)).fetchall()]
            rb = db.execute("SELECT ref_by FROM players WHERE id=?", (uid,)).fetchone()
            if rb and rb[0]:
                ids.insert(0, rb[0])
            for a, b in db.execute("SELECT from_uid, to_uid FROM duels WHERE (from_uid=? OR to_uid=?) AND to_uid IS NOT NULL ORDER BY created DESC LIMIT 30", (uid, uid)).fetchall():
                ids.append(b if a == uid else a)
            for (w,) in db.execute("SELECT what FROM star_ledger WHERE uid=? AND what LIKE 'gift-to:%' ORDER BY ts DESC LIMIT 10", (uid,)).fetchall():
                ids.insert(0, as_int(w.split(":", 1)[1], 0, 10**15))
        for i in ids:
            if i in seen or len(out) >= 12:
                continue
            seen.add(i)
            r = _gift_row(i)
            if r:
                out.append(r)
    return 200, {"ok": True, "list": out}

def gift_send(user, body):
    """{to: uid, n: 1..300, note, k}: n skips to a friend for n stars. k (one per press) makes a retry free of a second charge."""
    uid, to, n = user["id"], as_int(body.get("to"), 0, 10**15), as_int(body.get("n"), 0, GIFT_MAX_N)
    note = re.sub(r"\s+", " ", str(body.get("note") or "")).strip()[:80]
    k = re.sub(r"[^A-Za-z0-9]", "", str(body.get("k") or ""))[:24]
    if n < 1:
        return 200, {"ok": False, "reason": "Сколько пропусков подарить?"}
    if not to or to == uid:
        return 200, {"ok": False, "reason": "Выбери, кому подарить."}
    with db_lock:
        if k and _kv_get(f"giftk:{uid}:{k}", ""):
            return 200, dict(_stars_state(uid), ok=True, n=n, again=True)
        friend = _gift_row(to)
        if not friend:
            return 200, {"ok": False, "reason": "Такого игрока нет в игре."}
        day0 = q_day_start(q_day())
        sent = db.execute("SELECT COUNT(*) FROM star_ledger WHERE uid=? AND what LIKE 'gift-to:%' AND ts>=?", (uid, day0)).fetchone()[0]
        if sent >= GIFT_DAY:
            return 200, {"ok": False, "reason": f"Сегодня уже {GIFT_DAY} подарков — продолжим завтра."}
        bal = (db.execute("SELECT stars FROM players WHERE id=?", (uid,)).fetchone() or (0,))[0] or 0
        if bal < n:
            return 200, dict(_stars_state(uid), ok=False, reason="balance", need=n)
        now = time.time()
        db.execute("UPDATE players SET stars=stars-? WHERE id=?", (n, uid))
        db.execute("UPDATE players SET skips=skips+? WHERE id=?", (n, to))
        db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (uid, -n, "gift-skips", n, now))
        db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (uid, 0, f"gift-to:{to}", n, now))   # the id in «what»: n is 32-bit in PostgreSQL
        db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (to, 0, "gift-skips-in", n, now))
        db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (to, 0, f"gift-from:{uid}", n, now))
        q = json.loads(_kv_get(f"giftq:{to}", "[]") or "[]")[-19:]
        q.append({"from": display_name(user), "un": user.get("username") or "", "uid": uid, "n": n, "note": note, "cls": _cls_key(
            (db.execute("SELECT cls FROM players WHERE id=?", (uid,)).fetchone() or ("",))[0]) or "knight", "at": int(now)})
        _kv_set(f"giftq:{to}", json.dumps(q, ensure_ascii=False))
        if k:
            _kv_set(f"giftk:{uid}:{k}", "1")
        pm = db.execute("SELECT can_pm FROM players WHERE id=?", (to,)).fetchone()
        db.commit()
        st = _stars_state(uid)
    log.info("gift: %s -> %s, %s skips", uid, to, n)
    if pm and pm[0]:
        who = ("@" + html_esc(user["username"])) if user.get("username") else html_esc(display_name(user))
        txt = (f"🎁 {who} подарил тебе <b>{n} {plural_ru(n, 'пропуск', 'пропуска', 'пропусков')} отдыха</b>!"
               + (f"\n\n«{html_esc(note)}»" if note else "") + "\n\nОни уже на твоём счёте в игре.")
        threading.Thread(target=lambda: tg_try("sendMessage", chat_id=to, text=txt, parse_mode="HTML",
                         reply_markup={"inline_keyboard": [[{"text": "🎮 Открыть игру", "url": app_link()}]]}), daemon=True).start()
    return 200, dict(st, ok=True, n=n, to=friend)

def gift_take(user, body):
    """The gifts that came while the player was away. {seen: at}: the game has shown those up to this time — they go.
    Nothing is dropped before the game says so: a reload in between shows the gift again instead of losing it."""
    seen = as_int(body.get("seen"), 0, 10**11)
    with db_lock:
        q = json.loads(_kv_get(f"giftq:{user['id']}", "[]") or "[]")
        if seen and q:
            q = [g for g in q if as_int(g.get("at"), 0, 10**11) > seen]
            _kv_set(f"giftq:{user['id']}", json.dumps(q, ensure_ascii=False))
            db.commit()
    return 200, {"ok": True, "gifts": q}

def stars_buy(user, body):
    """{item: skips (n 1..100) | reset | path | class | luck}. Takes the stars and gives the right; the game applies it."""
    item, uid = str(body.get("item", "")), user["id"]
    with db_lock:
        r = db.execute("SELECT stars, skips, class_changes FROM players WHERE id=?", (uid,)).fetchone() or (0, 0, 0)
        bal = r[0] or 0
        n = 1
        if item == "skips":
            n = as_int(body.get("n"), 1, 100)
            cost = n
        elif item == "class":
            if cls_locked() and uid not in ADMIN_IDS:
                return 200, dict(_stars_state(uid), ok=False, reason="cls_lock")
            cost = 0 if (r[2] or 0) == 0 else PRICE["class"]
        elif item == "reset":
            # «Умения» and «Мастерство» are reset apart; after a paid one the other is free for a day, once
            kind = "mastery" if body.get("kind") == "mastery" else "skills"
            k = f"rstfree:{uid}"
            fr = db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
            fr = json.loads(fr[0]) if fr else None
            if fr and fr.get("kind") == kind and fr.get("until", 0) > time.time():
                cost = 0
                db.execute("DELETE FROM kv WHERE k=?", (k,))
            else:
                cost = PRICE["reset"]
                if bal >= cost:
                    db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)",
                               (k, json.dumps({"kind": "skills" if kind == "mastery" else "mastery", "until": time.time() + 86400})))
        elif item in PRICE:
            cost = PRICE[item]
        else:
            return 400, {"ok": False, "reason": "item"}
        if bal < cost:
            return 200, dict(_stars_state(uid), ok=False, reason="balance", need=cost)
        db.execute("UPDATE players SET stars=stars-? WHERE id=?", (cost, uid))
        if item == "skips":
            db.execute("UPDATE players SET skips=skips+? WHERE id=?", (n, uid))
        if item == "class":
            db.execute("UPDATE players SET class_changes=class_changes+1 WHERE id=?", (uid,))
        db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (uid, -cost, item, n, time.time()))
        db.commit()
        st = _stars_state(uid)
    return 200, dict(st, ok=True, item=item, n=n, cost=cost)

# ---------------------------------------------------------------- «Удача»: the shop's slot machine for stars
# The server rolls and pays: stars go out, rest skips come in here; gold, cores and items are written into the save by the
# game from the answer. Prizes are only things of the game. 2★ a spin, ×10 for 20★, no daily limit.
LUCK_TABLE = [("jack", 1), ("stars", 4), ("cherry", 5), ("bag", 5), ("pair", 45), ("none", 40)]
LUCK_SYMS = ["cherry", "bag", "star", "seven", "blade", "shield", "card", "dice"]
LUCK_LIMIT = 10**9   # no daily limit any more (kept as a number for old games that still show «left»)
_lrng = random.SystemRandom()

def _luck_one():
    x, k = _lrng.random() * 100, "none"
    for kk, w in LUCK_TABLE:
        x -= w
        if x <= 0:
            k = kk
            break
    def other(ex):
        while True:
            s = _lrng.choice(LUCK_SYMS)
            if s not in ex:
                return s
    if k == "jack":
        syms, prize = ["seven"] * 3, {"item": 4, "skips": 10}
    elif k == "stars":
        syms, prize = ["star"] * 3, {"item": 3}
    elif k == "cherry":
        syms, prize = ["cherry"] * 3, {"skips": 3}
    elif k == "bag":
        syms, prize = ["bag"] * 3, {"cores": 5}
    elif k == "pair":
        a = other([]); b = other([a]); syms = [a, a, a]; syms[_lrng.randrange(3)] = b
        prize = {"gold": 5} if _lrng.random() < 0.5 else {"cores": 1}
    else:
        a = other([]); b = other([a]); c = other([a, b]); syms = [a, b, c]; prize = {"gold": 1}
    return {"k": k, "syms": syms, "prize": prize}

LUCK_ROOM = 51

def luck_spin(user, body):
    n = 10 if as_int(body.get("n"), 1, 10) >= 10 else 1
    cost, uid, day = (20 if n == 10 else 2), user["id"], day_id()
    with db_lock:
        bal = (db.execute("SELECT stars FROM players WHERE id=?", (uid,)).fetchone() or (0,))[0] or 0
        rm = (db.execute("SELECT room FROM players WHERE id=?", (uid,)).fetchone() or (0,))[0] or 0
        if rm < LUCK_ROOM and uid not in ADMIN_IDS:      # v300: the machine opens from floor 51
            return 200, dict(_stars_state(uid), ok=False, reason="room", need_room=LUCK_ROOM, left=0)
        k = f"luck:{uid}:{day}"
        used = as_int((db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone() or ("0",))[0])
        if used + n > LUCK_LIMIT:
            return 200, dict(_stars_state(uid), ok=False, reason="limit", left=LUCK_LIMIT - used)
        if bal < cost:
            return 200, dict(_stars_state(uid), ok=False, reason="balance", need=cost, left=LUCK_LIMIT - used)
        res = [_luck_one() for _ in range(n)]
        skips = sum(r["prize"].get("skips", 0) for r in res)
        db.execute("UPDATE players SET stars=stars-?, skips=skips+? WHERE id=?", (cost, skips, uid))
        db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (uid, -cost, "luck", n, time.time()))
        if skips:
            db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (uid, 0, "luck-skips", skips, time.time()))
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (k, str(used + n)))
        _ecr_add(uid, c=sum(r["prize"].get("cores", 0) for r in res), i=sum(1 for r in res if r["prize"].get("item")),
                 u=sum(r["prize"].get("gold", 0) for r in res))
        db.commit()
        st = _stars_state(uid)
    if any(r["k"] == "jack" for r in res):
        log.info("luck jackpot for %s", uid)
    return 200, dict(st, ok=True, results=res, cost=cost, left=LUCK_LIMIT - used - n)

def luck_info(user):
    with db_lock:
        used = as_int((db.execute("SELECT v FROM kv WHERE k=?", (f"luck:{user['id']}:{day_id()}",)).fetchone() or ("0",))[0])
    return 200, {"left": LUCK_LIMIT - used, "limit": LUCK_LIMIT}

def stars_skip(user, body=None):
    """One bought rest skip is used: the hero may fight right now.
    v216: the game sends a one-time key {n}; the same key again (a retry after a lost answer) is answered «ok» without a
    second charge. Skips have their own rate limit (autofarm catching up spends one a second), apart from the general one."""
    uid, key = user["id"], str((body or {}).get("n") or "")[:40]
    if not rate_ok(uid, "skip"):
        with db_lock:
            st = _stars_state(uid)
        return 200, dict(st, ok=False, reason="slow")
    with db_lock:
        if key:
            r = db.execute("SELECT v FROM kv WHERE k=?", (f"skipn:{uid}",)).fetchone()
            if r and r[0] == key:
                return 200, dict(_stars_state(uid), ok=True, again=True)
        cur = db.execute("UPDATE players SET skips=skips-1 WHERE id=? AND skips>0", (uid,))
        ok = cur.rowcount == 1
        if ok:
            db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (uid, 0, "skip-used", 1, time.time()))
            _ftk_skip(uid)
            if key:
                db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (f"skipn:{uid}", key))
        db.commit()
        st = _stars_state(uid)
    return 200, dict(st, ok=ok)

# ---------------------------------------------------------------- quests: the «Задания» tab
# Daily ones reset at midnight in AC_TZ (Moscow by default), achievements are once per player.
# Progress is counted here from what the server already knows, so a claim can't be faked from the phone.
# Rewards scale with the player's floor: G is about ten fights of gold, X about five fights of experience.
db.execute("CREATE TABLE IF NOT EXISTS quest_claims(uid INTEGER, qid TEXT, period INTEGER, ts REAL, PRIMARY KEY(uid, qid, period))")
db.commit()
# v288: daily quests change every day. Two stay every day (login, 10 skips); five more come from the pool below, one per
# group (rooms, fights, people, workshop) plus one extra from any group — the same set for everyone on a given day.
# A goal may be a number or "gold": about thirty fights of gold at the player's floor.
QUESTS_FIXED = [
    # id, daily, title, goal, reward {skips, G, X, cores}
    ("d_login",   1, "Зайти в игру",                    1,   {"skips": 1, "G": 1, "X": 1}),
    # v239: was the one-time «a_skip10»; daily now, so buying is worth it every day (100 stays a one-time achievement)
    ("d_skip10",  1, "Купить 10 пропусков отдыха за сегодня", 10, {"skips": 5, "G": 10, "X": 3, "cores": 2}),
    # v423: the bot's name in the player's Telegram name — every day anew (who took it out gets nothing the next day)
    ("d_nick",    1, "Вписать @ebashnyagame в своё имя в Telegram", 1, {"skips": 10}),
]
NICK_TAG = "@ebashnyagame"
_NICK_OK = {}    # uid → the name Telegram signed in the last initData has NICK_TAG (seen by quests_get / quests_claim)

def _nick_note(user):
    nm = ((user.get("first_name") or "") + " " + (user.get("last_name") or "")).lower()
    _NICK_OK[user["id"]] = NICK_TAG in nm
QPOOL = {
    "rooms": [
        ("d_win10",   1, "Пройти 10 комнат за сегодня",     10,  {"skips": 1, "G": 2, "X": 1}),
        ("d_win30",   1, "Пройти 30 комнат за сегодня",     30,  {"skips": 2, "G": 4, "X": 2}),
        ("d_win50",   1, "Пройти 50 комнат за сегодня",     50,  {"skips": 3, "G": 6, "X": 3, "cores": 1}),
        ("d_kill100", 1, "Убить 100 монстров",              100, {"skips": 1, "G": 3, "X": 2}),
        ("d_kill300", 1, "Убить 300 монстров",              300, {"skips": 2, "G": 6, "X": 4, "cores": 1}),
    ],
    "fights": [
        ("d_elite3",  1, "Пройти 3 элитных этажа",          3,   {"skips": 1, "G": 2, "X": 2}),
        ("d_elite5",  1, "Пройти 5 элитных этажей",         5,   {"skips": 1, "G": 3, "X": 2, "cores": 1}),
        ("d_boss1",   1, "Убить босса",                     1,   {"skips": 1, "G": 3, "X": 2, "cores": 1}),
        ("d_boss2",   1, "Убить 2 боссов",                  2,   {"skips": 2, "G": 5, "X": 4, "cores": 2}),
        ("d_gold",    1, "Заработать золото: 30 боёв на твоём этаже", "gold", {"skips": 1, "G": 3, "X": 2}),
    ],
    "people": [
        ("d_duel",    1, "Сыграть дуэль",                   1,   {"G": 2, "X": 1, "cores": 1}),
        ("d_duelw",   1, "Выиграть дуэль",                  1,   {"skips": 1, "G": 3, "X": 2, "cores": 1}),
        ("d_duel3",   1, "Сыграть 3 дуэли",                 3,   {"skips": 1, "G": 4, "X": 2, "cores": 1}),
        ("d_share",   1, "Позвать друга: кто-то зашёл по твоей ссылке", 1, {"skips": 1, "G": 2, "X": 1, "cores": 1}),
        ("d_group",   1, "Победить группового босса",       1,   {"skips": 2, "G": 4, "X": 3, "cores": 1}),
        ("d_wboss",   1, "Сразиться с общим боссом",        1,   {"skips": 2, "G": 5, "X": 3, "cores": 2}),
    ],
    "craft": [
        ("d_fuse2",   1, "Сделать 2 слияния в кузнице",     2,   {"G": 3, "X": 1, "cores": 1}),
        ("d_upg3",    1, "Заточить вещь 3 раза",            3,   {"skips": 1, "G": 3, "X": 1}),
        ("d_items15", 1, "Найти 15 вещей",                  15,  {"skips": 1, "G": 2, "X": 2}),
        ("d_wheel",   1, "Крутануть колесо фортуны",        1,   {"G": 2, "X": 1}),
        ("d_mb",      1, "Сыграть в бойне",                 1,   {"skips": 1, "G": 3, "X": 2, "cores": 1}),
    ],
}
QUESTS_ACH = [
    ("a_invite1", 0, "Пригласить друга",                1,   {"skips": 3, "G": 5, "X": 2}),
    ("a_invite3", 0, "Пригласить трёх друзей",          3,   {"skips": 10, "G": 10, "X": 5, "cores": 3}),
    ("a_skip1",   0, "Купить пропуск отдыха",           1,   {"skips": 3, "G": 5, "X": 2, "cores": 1}),
    ("a_skip100", 0, "Купить 100 пропусков отдыха",     100, {"skips": 20, "G": 30, "X": 10, "cores": 5}),
    ("a_duel10",  0, "Выиграть 10 дуэлей",              10,  {"skips": 5, "G": 10, "X": 5, "cores": 3}),
    ("a_channel", 0, "Подписаться на канал eBashnya (@yourebashnya)", 1,   {"skips": 3, "G": 5, "X": 2, "cores": 1}),
]
QUESTS = QUESTS_FIXED + [q for g in QPOOL.values() for q in g] + QUESTS_ACH
# save counters the daily quests count from (today's value minus the value at the first save of the day)
Q_FIELDS = ("ekills", "bkills", "kills", "goldTotal", "items", "fuse", "upg", "wheel", "mb")

def q_today(day=None, lv=None):
    """Today's daily quests: the fixed two, then one from each group and one more, by a shuffle seeded with the day.
    A hero below the first world boss (level 25) never gets its quest: the same draw goes on without it."""
    import random as _r
    rnd = _r.Random(day if day is not None else q_day())
    picked = []
    rest = []
    for g in ("rooms", "fights", "people", "craft"):
        pool = [q for q in QPOOL[g] if not (q[0] == "d_wboss" and lv is not None and lv < 25)]
        rnd.shuffle(pool)
        picked.append(pool[0])
        rest += pool[1:]
    # the extra one: not a second quest of the same kind as one already picked (win10 + win30 counts the same rooms)
    fam = lambda q: q[0].rstrip("0123456789")
    rest = [q for q in rest if fam(q) not in {fam(p) for p in picked}]
    rnd.shuffle(rest)
    if rest:
        picked.append(rest[0])
    return QUESTS_FIXED[:1] + picked + QUESTS_FIXED[1:]

QMAP = {q[0]: q for q in QUESTS}

def q_day(now=None):
    return int(((now or time.time()) + AC_TZ * 3600) // 86400)

def q_day_start(d):
    return d * 86400 - AC_TZ * 3600

def _qbase_f(uid, field):
    """Like _qbase, for another counter of the save (st.ekills, st.bkills). Caller holds db_lock."""
    k = f"qb:{uid}:{q_day()}:{field}"
    r = db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    if r:
        return as_int(r[0], -10**9)
    sv = _save_of(uid)
    if not sv:
        return None
    v = as_int((sv.get("st") or {}).get(field), 0, 10**9)
    db.execute("INSERT OR IGNORE INTO kv(k, v) VALUES(?,?)", (k, str(v)))
    return v

def _qbase_all(uid):
    """Today's starting points for every counter the daily quests use. Caller holds db_lock."""
    _qbase(uid)
    for f in Q_FIELDS:
        _qbase_f(uid, f)

def _qbase(uid):
    """Won fights at the start of today (from the save): the daily «rooms» quests count from here. Caller holds db_lock."""
    k = f"qb:{uid}:{q_day()}"
    r = db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    if r:
        return as_int(r[0], -10**9)
    sv = _save_of(uid)
    if not sv:
        return None             # no save yet: the first one that arrives becomes the starting point
    w = as_int((sv.get("st") or {}).get("wins"), 0, 10**9)
    db.execute("INSERT OR IGNORE INTO kv(k, v) VALUES(?,?)", (k, str(w)))
    return w

def _q_room(uid):
    return max(1, (db.execute("SELECT room FROM players WHERE id=?", (uid,)).fetchone() or (1,))[0] or 1)

# v312: early on a day of quests paid more gold than the whole climb (on floor 94 ~50 000 against ~22 000 for floors 1–94).
# Quest gold is now cut on the low floors and the cut fades out: ×0.6 on floor 1, ×0.79 on 94, ×0.9 on 150, as before from 200.
# The «gold» quest goal counts real fights (a fight pays (8 + floor·3.2)·0.65, GOLD_K in the game) — thirty of them, as it says.
Q_GOLD_K = 0.65
def Q_EARLY(room):
    return 0.6 + 0.4 * min(1.0, room / 200)

def _q_goal(uid, goal):
    if goal == "gold":
        return round((8 + _q_room(uid) * 3.2) * Q_GOLD_K * 30)      # thirty real fights of gold, as the quest says
    return goal

def _q_reward(uid, rw):
    room = _q_room(uid)
    G = round((8 + room * 3.2) * 10 * Q_EARLY(room))
    X = round((18 + room * 7 + room * room * 0.05) * 1)  # v191: one ordinary fight per unit (was 5)
    return {"skips": rw.get("skips", 0), "gold": G * rw.get("G", 0), "xp": X * rw.get("X", 0), "cores": rw.get("cores", 0)}

def _q_progress(uid):
    day = q_day()
    t0 = q_day_start(day)
    sv = _save_of(uid) or {}
    wins_now = as_int((sv.get("st") or {}).get("wins"), 0, 10**9)
    base = _qbase(uid)
    won_today = 0 if base is None else max(0, wins_now - base)
    duels_today = db.execute("""SELECT COUNT(*) FROM duels WHERE result IS NOT NULL AND done_at>=?
                                AND (from_uid=? OR to_uid=?)""", (t0, uid, uid)).fetchone()[0]
    # v315: after a wipe (everyone's or his own) the quests start over, so what counts is bought and invited AFTER it — the
    # purchases and friends of the last season had already paid their quests and achievements once
    w0 = _wipe_of(uid) / 1000.0
    try:
        invites = db.execute("SELECT COUNT(*) FROM players WHERE ref_by=? AND first_seen>=?", (uid, w0)).fetchone()[0]
    except Exception:
        invites = db.execute("SELECT COUNT(*) FROM players WHERE ref_by=?", (uid,)).fetchone()[0]
    bought = db.execute("SELECT COALESCE(SUM(n),0) FROM star_ledger WHERE uid=? AND what='skips' AND ts>=?", (uid, w0)).fetchone()[0]
    bought_today = db.execute("SELECT COALESCE(SUM(n),0) FROM star_ledger WHERE uid=? AND what='skips' AND ts>=?", (uid, max(t0, w0))).fetchone()[0]
    dw = 0
    for fu, res in db.execute("SELECT from_uid, result FROM duels WHERE result IS NOT NULL AND (from_uid=? OR to_uid=?)", (uid, uid)):
        try:
            win = json.loads(res).get("win")
        except (ValueError, AttributeError):
            continue
        if (fu == uid and win == 0) or (fu != uid and win == 1):
            dw += 1
    def today(field):
        b = _qbase_f(uid, field)
        return 0 if b is None else max(0, as_int((sv.get("st") or {}).get(field), 0, 10**9) - b)
    hits = db.execute("SELECT COUNT(*) FROM ref_hits WHERE inviter=? AND day=?", (uid, day)).fetchone()[0]
    chan = 1 if db.execute("SELECT 1 FROM kv WHERE k=?", (f"chan:{uid}",)).fetchone() else 0
    dw_today = 0
    for fu, res in db.execute("SELECT from_uid, result FROM duels WHERE result IS NOT NULL AND done_at>=? AND (from_uid=? OR to_uid=?)",
                              (t0, uid, uid)):
        try:
            win = json.loads(res).get("win")
        except (ValueError, AttributeError):
            continue
        if (fu == uid and win == 0) or (fu != uid and win == 1):
            dw_today += 1
    group = db.execute("SELECT COUNT(*) FROM gr_claims WHERE uid=? AND day=?", (uid, day)).fetchone()[0]
    try:       # world-boss fights today (won or lost): the member list holds [uid, joined, seen]
        wb = db.execute("SELECT COUNT(*) FROM wb_lobby WHERE status='done' AND done_at>=? AND members LIKE ?", (t0, f"%[{uid},%")).fetchone()[0]
    except Exception:
        wb = 0
    ek, bk = today("ekills"), today("bkills")
    # v394: the massacres of the server (made by admins, joined through /mb/join) are not counted by the game itself — only its
    # local test massacre added to st.mb — so «Сыграть в бойне» never counted. Every massacre he was in that started today counts.
    try:
        mb_srv = db.execute("""SELECT COUNT(*) FROM mb_players p JOIN mb_games g ON g.id=p.gid
                               WHERE p.uid=? AND g.status IN ('running', 'done') AND g.start_at>=?""", (uid, t0)).fetchone()[0] or 0
    except Exception:
        mb_srv = 0
    return {"d_login": 1, "d_win10": won_today, "d_win30": won_today, "d_win50": won_today, "d_duel": duels_today, "d_duel3": duels_today,
            "d_duelw": dw_today, "d_kill100": today("kills"), "d_kill300": today("kills"), "d_gold": today("goldTotal"),
            "d_elite3": ek, "d_elite5": ek, "d_boss1": bk, "d_boss2": bk, "d_share": hits, "a_channel": chan,
            "d_group": group, "d_wboss": wb, "d_fuse2": today("fuse"), "d_upg3": today("upg"), "d_items15": today("items"),
            "d_wheel": today("wheel"), "d_mb": max(today("mb"), mb_srv),
            "d_nick": 1 if _NICK_OK.get(uid) else 0, "a_invite1": invites, "a_invite3": invites, "a_skip1": bought, "d_skip10": bought_today, "a_skip100": bought, "a_duel10": dw}

def _q_list(uid):
    day = q_day()
    prog = _q_progress(uid)
    claimed = {(q, p) for q, p in db.execute("SELECT qid, period FROM quest_claims WHERE uid=? AND (period=? OR period=0)", (uid, day))}
    out = []
    sv = _save_of(uid) or {}
    for qid, daily, title, goal, rw in q_today(day, as_int(sv.get("level"), 1, 10**6)) + QUESTS_ACH:
        per = day if daily else 0
        n = prog.get(qid, 0)
        goal = _q_goal(uid, goal)
        out.append({"id": qid, "daily": daily, "title": title, "goal": goal, "n": min(n, goal), "done": n >= goal,
                    "claimed": (qid, per) in claimed, "reward": _q_reward(uid, rw)})
        if qid == "a_channel" and n < goal:
            w = _chan_wait(uid)
            if w is not None:
                out[-1]["wait"] = w
    return {"quests": out, "resetAt": int(q_day_start(day + 1) * 1000), "wbase": _qbase(uid), "ebase": _qbase_f(uid, "ekills"), "bbase": _qbase_f(uid, "bkills")}

def quests_get(user):
    _nick_note(user)
    with db_lock:
        v = _q_list(user["id"])
        db.commit()
    return 200, v

CHANNEL = os.environ.get("CHANNEL", "").strip() or "@yourebashnya"

CHAN_WAIT = 300   # v219: a found subscription counts after 5 minutes and a second look — not for a tap on the link

def _chan_member(uid):
    """True / False from Telegram, None when the bot can't see the channel (it must be an admin there)."""
    try:
        if not CHANNEL:
            raise RuntimeError("CHANNEL is empty")
        r = tg("getChatMember", chat_id=CHANNEL, user_id=uid)
        if not r.get("ok"):
            raise RuntimeError(r.get("description") or "Telegram returned ok=false")
        member = r.get("result") or {}
        status = member.get("status")
        return status in ("member", "administrator", "creator") or (status == "restricted" and member.get("is_member") is True)
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8")).get("description", str(e))
        except Exception:
            detail = str(e)
        log.warning("channel check for %s failed (CHANNEL=%r, bot must be channel admin): Telegram %s: %s",
                    uid, CHANNEL, e.code, detail)
        return None
    except Exception as e:
        log.warning("channel check for %s failed (CHANNEL=%r, bot must be channel admin): %s", uid, CHANNEL, e)
        return None

def check_channel_access():
    """Log a clear startup diagnostic when the configured channel cannot be checked."""
    if not BOT_ID:
        log.warning("channel check skipped: bot identity is not available")
        return
    try:
        r = tg("getChatMember", chat_id=CHANNEL, user_id=BOT_ID)
        if not r.get("ok"):
            raise RuntimeError(r.get("description") or "Telegram returned ok=false")
        status = (r.get("result") or {}).get("status")
        if status not in ("administrator", "creator"):
            log.error("CHANNEL check is not reliable: bot status in %r is %r; promote it to administrator",
                      CHANNEL, status)
        else:
            log.info("channel membership checks enabled for %s", CHANNEL)
    except Exception as e:
        log.error("CHANNEL check is unavailable for %r: %s; verify the channel username and make the bot an administrator",
                  CHANNEL, e)

def _chan_wait(uid):
    """Seconds left of the 5-minute check, or None. Caller holds db_lock."""
    r = db.execute("SELECT v FROM kv WHERE k=?", (f"chan_p:{uid}",)).fetchone()
    return None if not r else max(0, int(float(r[0]) + CHAN_WAIT - time.time()))

def quest_channel(user):
    """«Подписаться на канал»: the bot asks Telegram whether the player is in the channel. A subscription that is found
    starts a 5-minute wait («в процессе»); after it the bot looks again and only then the quest is done — a player who
    opened the channel and came back without subscribing, or unsubscribed at once, gets nothing."""
    uid = user["id"]
    with db_lock:
        if db.execute("SELECT 1 FROM kv WHERE k=?", (f"chan:{uid}",)).fetchone():
            return 200, {"ok": True}
    m = _chan_member(uid)
    if m is None:
        return 200, {"ok": False, "reason": "unchecked"}
    with db_lock:
        if not m:
            db.execute("DELETE FROM kv WHERE k=?", (f"chan_p:{uid}",))
            db.commit()
            return 200, {"ok": False, "reason": "not member"}
        left = _chan_wait(uid)
        if left is None:
            db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (f"chan_p:{uid}", str(time.time())))
            left = CHAN_WAIT
        if left > 0:
            db.commit()
            return 200, {"ok": False, "reason": "pending", "wait": left}
        db.execute("DELETE FROM kv WHERE k=?", (f"chan_p:{uid}",))
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (f"chan:{uid}", "1"))
        db.commit()
    return 200, {"ok": True}

def chan_loop():
    """The 5 minutes are up: look again; still subscribed — the quest is done and the bot says the reward waits,
    unsubscribed — the wait is dropped and the bot says so."""
    while True:
        tx_end()     # v391: the last round's reads must not leave this thread's connection «idle in transaction»
        time.sleep(20)
        try:
            with db_lock:
                due = [(int(k.split(":")[1]), float(v)) for k, v in db.execute("SELECT k, v FROM kv WHERE k LIKE 'chan_p:%'")
                       if float(v) + CHAN_WAIT <= time.time()]
            for uid, _ in due:
                m = _chan_member(uid)
                if m is None:
                    continue
                with db_lock:
                    db.execute("DELETE FROM kv WHERE k=?", (f"chan_p:{uid}",))
                    if m:
                        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (f"chan:{uid}", "1"))
                    db.commit()
                text = ("✅ <b>Подписка подтверждена!</b>\n\nНаграда за задание ждёт в игре: «Задания» → «Забрать»." if m else
                        "❌ <b>Подписки не видно</b>\n\nЗадание «Подписаться на канал» не засчитано. Подпишись и нажми «Перейти» ещё раз.")
                try:
                    tg("sendMessage", chat_id=uid, text=text, parse_mode="HTML", reply_markup={"inline_keyboard": [[{"text": "Войти в башню", "web_app": {"url": WEBAPP_URL}}]]})
                except Exception as e:
                    log.info("channel note to %s not sent: %s", uid, e)
        except Exception as e:
            log.warning("chan loop: %s", e)

# ---------------------------------------------------------------- v-NY «Новогодняя ёлка» (owner, 21.12.2026)
# Every player has his OWN tree. Each day he can open 2 gifts: one after 15 rooms won today, one after 50 (counted by the
# server from the save, like the daily quests). The tree grows with the days in a row he opened at least one gift:
# 6 / 8 / 10 / 12 / 14 / 17 / 20 gifts (a missed day takes it one step back). Inside: skips, gold, experience, dust —
# what exactly is decided here when he opens the box, the size grows with his floor and his tree. From the prize day on
# (NY_PRIZE_FROM) a full tree hides special gifts, NY_PRIZES a day for the whole game (10 in all, one a person): who opens one
# wins, the admins get a message in the bot, everyone after that finds an ordinary gift there. The special prize is never named anywhere.
NY_FROM = os.environ.get("NY_FROM", "2026-12-23")          # first day (owner's time zone, AC_TZ)
NY_TO = os.environ.get("NY_TO", "2026-12-31")              # last day
NY_PRIZE_FROM = os.environ.get("NY_PRIZE_FROM", "2026-12-29")
NY_SIZES = (6, 8, 10, 12, 14, 17, 20)
NY_NEED = tuple(int(x) for x in os.environ.get("NY_NEED", "15,50").split(","))   # rooms won today for the 1st and the 2nd gift
NY_BACK = int(os.environ.get("NY_BACK", "1"))              # steps the tree loses for every missed day (0 = it only does not grow)
NY_PRIZES = tuple(int(x) for x in os.environ.get("NY_PRIZES", "3,3,4").split(","))   # special gifts by day from NY_PRIZE_FROM: 10 in all
NY_HOURS = (12, 21)                                        # each of them is put under the tree at its own secret moment between these hours
RL.update({"ny": (20, 60)})

def _ny_dayn(iso):
    y, m, d = (int(x) for x in iso.split("-"))
    import datetime as _dt
    return int((_dt.datetime(y, m, d, tzinfo=_dt.timezone.utc).timestamp()) // 86400)

def _ny_on(uid=None):
    d = q_day()
    if _ny_dayn(NY_FROM) <= d <= _ny_dayn(NY_TO):
        return True
    return bool(uid in ADMIN_IDS or _kv_get("ny:force", "") == "1")   # admins see it before the start (to test); the switch opens it

def _ny_get(uid):
    try:
        v = json.loads(_kv_get(f"ny:{uid}", "") or "{}")
    except ValueError:
        v = {}
    return v if isinstance(v, dict) else {}

def _ny_level(v, day):
    """The tree's level today: its stored level when he already opened a gift today, else what it will be after the first."""
    if v.get("day") == day:
        return int(v.get("lvl") or 1)
    last, lvl = v.get("last"), int(v.get("lvl") or 0)
    if not last:
        return 1
    gap = day - int(last)
    if gap <= 1:
        return lvl + 1
    return max(1, min(lvl, len(NY_SIZES)) - (gap - 1) * NY_BACK)          # owner, 22.12: a missed day makes the tree one step smaller than it was

def _ny_winners():
    try:
        v = json.loads(_kv_get("ny:winners", "[]") or "[]")
    except ValueError:
        v = []
    return v if isinstance(v, list) else []

def _ny_slots(day):
    """The day's special gifts: [{at, box}] — the secret moment of each and the order of boxes it lies in. Made once a day, never
    sent to the game. What was not found on the days before is added to today's number. Caller holds db_lock."""
    k = f"ny:slots:{day}"
    raw = _kv_get(k, "")
    if not raw:
        rnd = random.SystemRandom()
        n = max(0, sum(NY_PRIZES[:day - _ny_dayn(NY_PRIZE_FROM) + 1]) - len(_ny_winners()))
        part = (NY_HOURS[1] - NY_HOURS[0]) * 3600 / max(1, n)      # every gift has its own part of the window, so they do not come at once
        out = [{"at": int(q_day_start(day) + NY_HOURS[0] * 3600 + part * (j + rnd.random())),
                "box": rnd.sample(range(NY_SIZES[-1]), NY_SIZES[-1])} for j in range(n)]
        db.execute("INSERT OR IGNORE INTO kv(k, v) VALUES(?,?)", (k, json.dumps(out)))
        raw = _kv_get(k, "") or json.dumps(out)
    return json.loads(raw)

def _ny_special(uid, day, i, size):
    """Does the special gift lie in box i for this player now? Full tree only, one a person, never more than NY_PRIZES in all.
    A gift lies in one box of 20 (5 %); every hour nobody finds it, one box more. Caller holds db_lock."""
    if size < NY_SIZES[-1] or not _ny_dayn(NY_PRIZE_FROM) <= day <= _ny_dayn(NY_TO) or uid in ADMIN_IDS or is_flagged(uid) or is_banned(uid):
        return False
    won = _ny_winners()
    if len(won) >= sum(NY_PRIZES) or any(w.get("uid") == uid for w in won):
        return False
    now = time.time()
    for j, sl in enumerate(_ny_slots(day)):
        if now < sl["at"] or i not in sl["box"][:1 + int((now - sl["at"]) // 3600)] or _kv_get(f"ny:prize:{day}:{j}", ""):
            continue
        if db.execute("INSERT OR IGNORE INTO kv(k, v) VALUES(?,?)", (f"ny:prize:{day}:{j}", str(uid))).rowcount == 1:
            return True
    return False

def _ny_won_today(uid):
    sv = _save_of(uid) or {}
    base = _qbase(uid)
    return 0 if base is None else max(0, as_int((sv.get("st") or {}).get("wins"), 0, 10**9) - base)

def _ny_state(uid):
    day = q_day()
    v = _ny_get(uid)
    lvl = _ny_level(v, day)
    size = NY_SIZES[min(lvl, len(NY_SIZES)) - 1]
    opened = v.get("open") if v.get("day") == day else {}
    won = _ny_won_today(uid)
    can = sum(1 for n in NY_NEED if won >= n) - len(opened or {})
    nxt = next((n for n in NY_NEED if won < n), None)
    return {"ok": True, "on": _ny_on(uid), "lvl": lvl, "size": size, "next": NY_SIZES[min(lvl + 1, len(NY_SIZES)) - 1],
            "open": opened or {}, "can": max(0, can), "won": won, "need": list(NY_NEED), "nextAt": nxt,
            "resetAt": int(q_day_start(day + 1) * 1000), "endsAt": int(q_day_start(_ny_dayn(NY_TO) + 1) * 1000),
            "startsAt": int(q_day_start(_ny_dayn(NY_FROM)) * 1000), "now": int(time.time() * 1000)}

def ny_get(user):
    with db_lock:
        st = _ny_state(user["id"])
        db.commit()
    return 200, st

def _ny_roll(uid, lvl):
    room = _q_room(uid)
    G = round((8 + room * 3.2) * 10 * Q_EARLY(room))
    X = round(18 + room * 7 + room * room * 0.05)
    k = 1 + 0.1 * (lvl - 1)                                    # +10 % a day of the streak
    r = random.random()
    if r < 0.30:
        return {"skips": random.choices((1, 2, 3), weights=(60, 30, 10))[0] + (1 if lvl >= 7 and random.random() < 0.3 else 0)}
    if r < 0.55:
        return {"gold": int(G * random.uniform(1.0, 3.0) * k)}
    if r < 0.80:
        return {"xp": int(X * random.uniform(1.5, 4.0) * k)}
    return {"dust": int((6 + room * 0.15) * random.uniform(2.0, 5.0) * k)}

def ny_open(user, body):
    uid = user["id"]
    if not rate_ok(uid, "ny"):
        return 429, {"ok": False, "reason": "slow"}
    i = as_int(body.get("i"), -1, 99)
    with db_lock:
        if not _ny_on(uid):
            return 200, {"ok": False, "reason": "off"}
        day = q_day()
        v = _ny_get(uid)
        lvl = _ny_level(v, day)
        size = NY_SIZES[min(lvl, len(NY_SIZES)) - 1]
        if not 0 <= i < size:
            return 200, {"ok": False, "reason": "box"}
        opened = (v.get("open") if v.get("day") == day else None) or {}
        if str(i) in opened:
            return 200, {"ok": False, "reason": "opened"}
        won = _ny_won_today(uid)
        if sum(1 for n in NY_NEED if won >= n) - len(opened) <= 0:
            return 200, dict(_ny_state(uid), ok=False, reason="rooms")
        if v.get("day") != day:                               # the first gift of the day: the streak moves on
            v["day"] = v["last"] = day
            v["lvl"] = lvl
        rw = {"special": 1} if _ny_special(uid, day, i, size) else None
        if rw is None:
            rw = _ny_roll(uid, lvl)
        opened[str(i)] = rw
        v["open"] = opened
        _kv_set(f"ny:{uid}", json.dumps(v))
        if rw.get("gold") or rw.get("xp") or rw.get("dust"):
            _ecr_add(uid, g=rw.get("gold", 0), x=rw.get("xp", 0), d=rw.get("dust", 0))
        if rw.get("skips"):
            db.execute("UPDATE players SET skips=skips+? WHERE id=?", (rw["skips"], uid))
            db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (uid, 0, "ny-skips", rw["skips"], time.time()))
        if rw.get("special"):
            lst = _ny_winners()
            lst.append({"day": day, "uid": uid, "name": (user.get("first_name") or "") + (" @" + user["username"] if user.get("username") else ""), "t": int(time.time())})
            _kv_set("ny:winners", json.dumps(lst))
            nwin = len(lst)
        st = _ny_state(uid)
        sst = _stars_state(uid)
        db.commit()
    if rw.get("special"):
        who = (user.get("first_name") or "игрок") + (f" (@{user['username']})" if user.get("username") else "")
        log.info("NY: special gift of %s found by %s", day, uid)
        for a in ADMIN_IDS:
            try:
                tg("sendMessage", chat_id=a, text=f"🎄 Ёлка: главный подарок найден ({nwin} из {sum(NY_PRIZES)})!\nИгрок: {who}\nID: {uid}")
            except Exception as e:
                log.info("NY note to admin %s: %s", a, e)
    return 200, dict(st, ok=True, i=i, reward=rw, stars=sst)

def admin_ny(user, body):
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    with db_lock:
        if "force" in body:
            _kv_set("ny:force", "1" if body.get("force") else "0")
        lst = _ny_winners()
        out = {"ok": True, "force": _kv_get("ny:force", "") == "1", "winners": lst, "from": NY_FROM, "to": NY_TO, "prizeFrom": NY_PRIZE_FROM, "total": sum(NY_PRIZES)}
        db.commit()
    return 200, out

def quests_claim(user, body):
    qid = str(body.get("id", ""))
    q = QMAP.get(qid)
    if not q:
        return 400, {"ok": False, "reason": "quest"}
    uid = user["id"]
    _nick_note(user)
    if qid == "a_channel" and _chan_member(uid) is False:   # took the check and left the channel: back to the start
        with db_lock:
            db.execute("DELETE FROM kv WHERE k IN (?,?)", (f"chan:{uid}", f"chan_p:{uid}"))
            db.commit()
        return 200, {"ok": False, "reason": "left"}
    with db_lock:
        lv = as_int((_save_of(uid) or {}).get("level"), 1, 10**6)
    if q[1] and q not in q_today(lv=lv):
        return 200, {"ok": False, "reason": "not today"}
    with db_lock:
        prog = _q_progress(uid)
        if prog.get(qid, 0) < _q_goal(uid, q[3]):
            db.commit()
            return 200, {"ok": False, "reason": "not done"}
        per = q_day() if q[1] else 0
        cur = db.execute("INSERT OR IGNORE INTO quest_claims(uid, qid, period, ts) VALUES(?,?,?,?)", (uid, qid, per, time.time()))
        if cur.rowcount != 1:
            db.commit()
            return 200, {"ok": False, "reason": "claimed"}
        rw = _q_reward(uid, q[4])
        _ecr_add(uid, g=rw["gold"], c=rw["cores"], x=rw["xp"])
        if rw["skips"]:
            db.execute("UPDATE players SET skips=skips+? WHERE id=?", (rw["skips"], uid))
            db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (uid, 0, "quest-skips:" + qid, rw["skips"], time.time()))
        db.commit()
        v = _q_list(uid)
        st = _stars_state(uid)
        db.commit()
    return 200, dict(v, ok=True, id=qid, reward=rw, stars=st)


# ---------------------------------------------------------------- GROUP BOSS: 2–4 heroes against one boss, gathered by a link
# Boss levels 5, 10, 15, 20, then every 15 (must match the game). A hero may fight a boss from 2 levels below to 5 above it
# (from the 20th boss on: 5 below, 9 above); the boss is as strong as the group's average level within that range.
# Each boss level pays once a day per player (a lost fight does not use it up). The fight is computed here by the game's engine;
# everyone sees the same replay, and the reward waits on the server until the player picks it up.
GR_MAX, GR_TTL = 4, 2 * 3600
db.execute("""CREATE TABLE IF NOT EXISTS gr_lobby(id TEXT PRIMARY KEY, b INTEGER, host INTEGER, members TEXT, created REAL,
  status TEXT DEFAULT 'open', result TEXT, done_at REAL)""")
db.execute("""CREATE TABLE IF NOT EXISTS gr_claims(uid INTEGER, b INTEGER, day INTEGER, lobby TEXT, reward TEXT, claimed INTEGER DEFAULT 0,
  PRIMARY KEY(uid, b, day))""")
db.execute("CREATE INDEX IF NOT EXISTS gr_lobby_host ON gr_lobby(host, created)")
try:
    db.execute("ALTER TABLE gr_lobby ADD COLUMN public INTEGER DEFAULT 0")   # an open group anyone of a fitting level can find
except sqlite3.OperationalError:
    pass
db.commit()

def gr_levels(up_to):
    a = [5, 10, 15]
    b = 20
    while b <= up_to:
        a.append(b)
        b += 15
    return [x for x in a if x <= up_to]

def gr_lo(b):
    return 2 if b <= 15 else 5

def gr_hi(b):
    return 5 if b <= 15 else 9

def gr_win(b):
    return gr_hi(b)

def gr_for(lv):
    """From 2 levels below the boss to 5 above (from the 20th boss: 5 below, 9 above). Must match the game."""
    return [b for b in gr_levels(lv + 10) if b - gr_lo(b) <= lv <= b + gr_hi(b)]

# ---- telling players of a fitting level about an open group (v194)
GR_NAMES = ["Король Скелетов", "Королева пауков", "Огненный повелитель", "Минотавр", "Лич", "Король Пепла", "Призрак Принцессы",
            "Повелитель бездны", "Идейный", "Андре Охевич", "Павол Дерув"]          # the game's GR_TYPES order
GR_NOTE_MAX = 40             # players told about one group
GR_NOTE_GAP = 1800           # one player hears about a group at most once in 30 minutes…
GR_NOTE_DAY = 5              # …and five times a day
def gr_boss_name(b):
    return GR_NAMES[(len(gr_levels(b)) - 1) % len(GR_NAMES)]

def _gr_pick_note(L):
    """Who to tell (called under db_lock): fitting level, wrote to the bot, seen in the last week, not muted, not over the limits."""
    now, b = time.time(), L["b"]
    lo, hi = b - gr_lo(b), b + gr_hi(b)
    today = q_day()
    out = []
    rows = db.execute("""SELECT id FROM players WHERE can_pm=1 AND flagged=0 AND level BETWEEN ? AND ? AND seen>?
                         ORDER BY seen DESC LIMIT 400""", (lo, hi, now - 7 * 86400)).fetchall()
    for (pid,) in rows:
        if len(out) >= GR_NOTE_MAX:
            break
        if pid in L["members"] or db.execute("SELECT 1 FROM kv WHERE k=?", (f"grmute:{pid}",)).fetchone():
            continue
        c = db.execute("SELECT v FROM kv WHERE k=?", (f"grnc:{pid}",)).fetchone()
        c = json.loads(c[0]) if c else {"t": 0, "d": 0, "n": 0}
        if now - c.get("t", 0) < GR_NOTE_GAP or (c.get("d") == today and c.get("n", 0) >= GR_NOTE_DAY):
            continue
        lv, sv = _gr_level(pid)
        if not sv or b not in gr_for(lv) or _gr_won_today(pid, b):
            continue
        n = c.get("n", 0) + 1 if c.get("d") == today else 1
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (f"grnc:{pid}", json.dumps({"t": now, "d": today, "n": n})))
        out.append(pid)
    return out

def _gr_send_note(gid, b, host_name, free, who):
    text = (f"👥 <b>Группа на босса!</b>\n\n{_E(host_name)} собирает группу на «{_E(gr_boss_name(b))}», <b>{b} ур.</b>\n\n"
            f"Свободно мест: <b>{free} из {GR_MAX}</b>. Награда — по вкладу в урон.")
    kb = {"inline_keyboard": [[{"text": "⚔️ Вступить в группу", "url": app_link("gr_" + gid)}],
                              [{"text": "🔕 Не присылать о группах", "callback_data": "grm:off"}]]}
    sent = []
    for pid in who:
        r = tg_try("sendMessage", chat_id=pid, text=text, parse_mode="HTML", reply_markup=kb)
        if r and r.get("ok"):
            sent.append([pid, r["result"]["message_id"]])
        elif r and r.get("error_code") == 403:  # blocked the bot: stop writing to him
            with db_lock:
                db.execute("UPDATE players SET can_pm=0 WHERE id=?", (pid,))
                db.commit()
        time.sleep(0.05)                       # Telegram allows about 30 messages a second
    with db_lock:
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (f"grmsg:{gid}", json.dumps(sent)))
        db.commit()

def gr_note_done(gid, why):
    """The group went into battle or closed: the invitations lose their button."""
    with db_lock:
        r = db.execute("SELECT v FROM kv WHERE k=?", (f"grmsg:{gid}",)).fetchone()
        if not r:
            return
        db.execute("DELETE FROM kv WHERE k=?", (f"grmsg:{gid}",))
        db.commit()
    for pid, mid in json.loads(r[0]):
        tg_try("editMessageText", chat_id=pid, message_id=mid, text=why)
        time.sleep(0.05)

def gr_mute_callback(cq):
    uid, on = cq["from"]["id"], (cq.get("data") or "") == "grm:on"
    with db_lock:
        if on:
            db.execute("DELETE FROM kv WHERE k=?", (f"grmute:{uid}",))
        else:
            db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (f"grmute:{uid}", "1"))
        db.commit()
    tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Снова буду звать в группы" if on else "Больше не буду звать в группы")
    m = cq.get("message") or {}
    if m:
        btn = {"text": "🔔 Звать в группы снова", "callback_data": "grm:on"} if not on else {"text": "🔕 Не присылать о группах", "callback_data": "grm:off"}
        rows = [r for r in ((m.get("reply_markup") or {}).get("inline_keyboard") or []) if not any(str(x.get("callback_data", "")).startswith("grm:") for x in r)]
        tg_try("editMessageReplyMarkup", chat_id=m["chat"]["id"], message_id=m["message_id"], reply_markup={"inline_keyboard": rows + [[btn]]})

GR_BOT = 10**12
def _gr_save_of(m, host=None):
    """A test bot (admins only) has a negative id: -uid fights as a copy of that player's hero, below -GR_BOT as the host's."""
    if m >= 0:
        return _save_of(m)
    return _save_of(host) if -m >= GR_BOT else _save_of(-m)

def _gr_level(uid):
    sv = _save_of(uid)
    return (as_int(sv.get("level"), 1, 100000) if sv else 0), sv

# v244: «once a day» for group bosses and the chat boss's tries counts Moscow days (q_day), like the quests;
# with UTC days a boss beaten at 01:00 MSK could be beaten again the same evening
def _gr_won_today(uid, b):
    return db.execute("SELECT 1 FROM gr_claims WHERE uid=? AND b=? AND day=?", (uid, b, q_day())).fetchone() is not None

def _gr_row(gid):
    r = db.execute("SELECT id, b, host, members, created, status, result, done_at, public FROM gr_lobby WHERE id=?", (gid,)).fetchone()
    if not r:
        return None
    try:
        mem = json.loads(r[3] or "[]")
    except ValueError:
        mem = []
    return {"id": r[0], "b": r[1], "host": r[2], "members": mem, "created": r[4], "status": r[5], "result": r[6], "done_at": r[7], "public": r[8] or 0}

def _gr_view(L, uid, full=False):
    cards = []
    for m in L["members"]:
        sv = _gr_save_of(m, L["host"])
        src = m if m >= 0 else (L["host"] if -m >= GR_BOT else -m)
        c = _card(src, sv) if sv else {"name": "Игрок", "cls": "knight", "level": 1, "look": {"cls": "knight"}}
        if m < 0:
            c["name"] = "Бот · " + str(c.get("name", "Игрок"))
            c["bot"] = 1
            c.pop("tag", None)
        c["uid"] = m
        c["host"] = 1 if m == L["host"] else 0
        cards.append(c)
    v = {"ok": True, "id": L["id"], "b": L["b"], "status": L["status"], "members": cards, "host": L["host"] == uid,
         "me": L["members"].index(uid) if uid in L["members"] else -1, "link": app_link("gr_" + L["id"]),
         "max": GR_MAX, "expired": L["status"] == "open" and L["created"] < time.time() - GR_TTL, "public": L.get("public", 0),
         "lo": L["b"] - gr_lo(L["b"]), "hi": L["b"] + gr_hi(L["b"])}
    if L["status"] == "done" and L["result"]:
        try:
            R = json.loads(L["result"])
        except ValueError:
            R = None
        if R:
            if not full:
                R.pop("hs", None)
            v["result"] = R
            c = db.execute("SELECT reward, claimed FROM gr_claims WHERE uid=? AND lobby=?", (uid, L["id"])).fetchone()
            if c:
                v["claimed"] = bool(c[1])
    return v

def _gr_stale_close(L, why="Создатель группы перерос этого босса — группа закрыта."):
    """Caller holds db_lock. v241: an open group whose HOST no longer fits its boss (he levelled up past it) can never
    start: close it instead of letting players keep joining a group nobody can lead."""
    db.execute("UPDATE gr_lobby SET status='closed' WHERE id=? AND status='open'", (L["id"],))
    threading.Thread(target=gr_note_done, args=(L["id"], why), daemon=True).start()
    log.info("group %s (boss %s) closed: host %s no longer fits", L["id"], L["b"], L["host"])
    return [m for m in L["members"] if m > 0 and m != L["host"]]

def gr_new(user, body):
    if not rate_ok(user["id"], "gr_new"):
        return SLOW(user["id"], "gr_new")
    uid, b = user["id"], as_int(body.get("b"), 0, 100000)
    with db_lock:
        if is_flagged(uid):
            return 200, {"ok": False, "reason": "review"}
        lv, sv = _gr_level(uid)
        if not sv:
            return 200, {"ok": False, "reason": "nosave_me"}
        if b not in gr_for(lv):
            return 200, {"ok": False, "reason": "level"}
        if _gr_won_today(uid, b):
            return 200, {"ok": False, "reason": "today"}
        # one open group per host: an old one closes
        for (og,) in db.execute("SELECT id FROM gr_lobby WHERE host=? AND status='open'", (uid,)).fetchall():
            threading.Thread(target=gr_note_done, args=(og, "Эта группа закрыта."), daemon=True).start()
        db.execute("UPDATE gr_lobby SET status='closed' WHERE host=? AND status='open'", (uid,))
        gid = base64.urlsafe_b64encode(os.urandom(6)).decode().replace("-", "x").replace("_", "y")
        db.execute("INSERT INTO gr_lobby(id, b, host, members, created) VALUES(?,?,?,?,?)", (gid, b, uid, json.dumps([uid]), time.time()))
        db.commit()
        L = _gr_row(gid)
        v = _gr_view(L, uid)
        db.commit()
    return 200, v

def gr_get(user, gid):
    with db_lock:
        L = _gr_row(str(gid)[:16])
        if not L:
            return 404, {"ok": False, "reason": "none"}
        v = _gr_view(L, user["id"], full=True)
        db.commit()
    return 200, v

def gr_join(user, body):
    if not rate_ok(user["id"], "gr_join"):
        return SLOW(user["id"], "gr_join")
    uid, gid = user["id"], str(body.get("id", ""))[:16]
    with db_lock:
        L = _gr_row(gid)
        if not L:
            return 404, {"ok": False, "reason": "none"}
        if uid in L["members"]:
            v = _gr_view(L, uid); db.commit()
            return 200, v
        if L["status"] != "open":
            return 200, {"ok": False, "reason": "started" if L["status"] == "done" else "closed"}
        if L["created"] < time.time() - GR_TTL:
            return 200, {"ok": False, "reason": "expired"}
        if len(L["members"]) >= GR_MAX:
            return 200, {"ok": False, "reason": "full"}
        if is_flagged(uid):
            return 200, {"ok": False, "reason": "review"}
        lv, sv = _gr_level(uid)
        if not sv:
            return 200, {"ok": False, "reason": "nosave_me"}
        if L["b"] not in gr_for(lv):
            return 200, {"ok": False, "reason": "level", "b": L["b"], "lv": lv}
        if _gr_won_today(uid, L["b"]):
            return 200, {"ok": False, "reason": "today"}
        hlv, _ = _gr_level(L["host"])
        if L["host"] not in L["members"]:
            db.execute("UPDATE gr_lobby SET status='closed' WHERE id=? AND status='open'", (gid,))
            db.commit()
            return 200, {"ok": False, "reason": "closed"}
        if hlv and L["b"] not in gr_for(hlv):
            left = _gr_stale_close(L)
            db.commit()
            for m in left:
                _tell(m, f"🛡 <b>Группа закрыта</b>\n\nГруппа на босса <b>{L['b']} уровня</b> распущена: её создатель уже перерос этого босса.\n\nСобери свою!", ("Открыть игру", ""))
            return 200, {"ok": False, "reason": "closed"}
        L["members"].append(uid)
        db.execute("UPDATE gr_lobby SET members=? WHERE id=?", (json.dumps(L["members"]), gid))
        db.commit()
        if len(L["members"]) >= GR_MAX:
            threading.Thread(target=gr_note_done, args=(gid, "👥 Эта группа уже собрана."), daemon=True).start()
        v = _gr_view(L, uid)
        db.commit()
        host = L["host"]
        name = (db.execute("SELECT name FROM players WHERE id=?", (uid,)).fetchone() or ("Игрок",))[0]
    _tell(host, f"🛡 <b>{_E(name)} в твоей группе</b>\n\nБосс <b>{L['b']} уровня</b> · бойцов: <b>{len(L['members'])}/{GR_MAX}</b>", ("🛡 Открыть группу", "gr_" + gid))
    return 200, v

def gr_leave(user, body):
    uid, gid = user["id"], str(body.get("id", ""))[:16]
    with db_lock:
        L = _gr_row(gid)
        if not L or L["status"] != "open" or uid not in L["members"]:
            return 200, {"ok": True}
        if uid == L["host"]:
            db.execute("UPDATE gr_lobby SET status='closed' WHERE id=?", (gid,))
            threading.Thread(target=gr_note_done, args=(gid, "Эта группа закрыта."), daemon=True).start()
        else:
            L["members"].remove(uid)
            db.execute("UPDATE gr_lobby SET members=? WHERE id=?", (json.dumps(L["members"]), gid))
        db.commit()
    return 200, {"ok": True}

def gr_kick(user, body):
    if not rate_ok(user["id"], "gr_kick"):
        return SLOW(user["id"], "gr_kick")
    uid, gid, who = user["id"], str(body.get("id", ""))[:16], as_int(body.get("uid"), -10**15, 10**15)
    with db_lock:
        L = _gr_row(gid)
        if not L or L["status"] != "open" or uid != L["host"] or who == uid or who not in L["members"]:
            return 200, {"ok": False}
        L["members"].remove(who)
        db.execute("UPDATE gr_lobby SET members=? WHERE id=?", (json.dumps(L["members"]), gid))
        db.commit()
        v = _gr_view(L, uid)
        db.commit()
    return 200, v

def gr_bot(user, body):
    """Admins only, for testing: a bot joins the group as a copy of a real hero of a fitting level (or of the host)."""
    uid, gid = user["id"], str(body.get("id", ""))[:16]
    if uid not in ADMIN_IDS:
        return 403, {"ok": False, "reason": "admin"}
    with db_lock:
        L = _gr_row(gid)
        if not L or L["status"] != "open" or uid != L["host"]:
            return 200, {"ok": False, "reason": "closed"}
        if len(L["members"]) >= GR_MAX:
            return 200, {"ok": False, "reason": "full"}
        taken = {abs(m) for m in L["members"]}
        lo, hi = L["b"] - gr_lo(L["b"]), L["b"] + gr_hi(L["b"])
        rows = db.execute("SELECT p.id FROM players p JOIN saves s ON s.uid=p.id WHERE p.level BETWEEN ? AND ? ORDER BY RANDOM() LIMIT 40", (lo, hi)).fetchall()
        bot = None
        for (pid,) in rows:
            if pid in taken:
                continue
            lv, sv = _gr_level(pid)
            if sv and lo <= lv <= hi:
                bot = -pid
                break
        if bot is None:
            n = sum(1 for m in L["members"] if m <= -GR_BOT)
            bot = -(GR_BOT + n + 1)
        L["members"].append(bot)
        db.execute("UPDATE gr_lobby SET members=? WHERE id=?", (json.dumps(L["members"]), gid))
        db.commit()
        v = _gr_view(L, uid)
        db.commit()
    return 200, v

def gr_public(user, body):
    """The host shows the group to everyone of a fitting level (or hides it again)."""
    if not rate_ok(user["id"], "gr_public"):
        return SLOW(user["id"], "gr_public")
    uid, gid, on = user["id"], str(body.get("id", ""))[:16], 1 if body.get("on") else 0
    with db_lock:
        L = _gr_row(gid)
        if not L or L["status"] != "open" or uid != L["host"]:
            return 200, {"ok": False, "reason": "closed"}
        db.execute("UPDATE gr_lobby SET public=? WHERE id=?", (on, gid))
        db.commit()
        L["public"] = on
        v = _gr_view(L, uid)
        who, host_name = [], ""
        if on and not db.execute("SELECT 1 FROM kv WHERE k=?", (f"grn:{gid}",)).fetchone() and len(L["members"]) < GR_MAX:
            if rate_ok(uid, "gr_notify"):
                db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (f"grn:{gid}", "1"))
                who = _gr_pick_note(L)
                host_name = (db.execute("SELECT name FROM players WHERE id=?", (uid,)).fetchone() or ("Игрок",))[0]
            else:
                v["notify_wait"] = rate_wait(uid, "gr_notify")
        db.commit()
    if who:
        threading.Thread(target=_gr_send_note, args=(gid, L["b"], host_name, GR_MAX - len(L["members"]), who), daemon=True).start()
    v["notified"] = len(who)
    return 200, v

def gr_list(user):
    """Open groups anyone may join: only bosses that fit the asker's level, not full, not his own, not one he beat today."""
    uid, day = user["id"], q_day()
    with db_lock:
        lv, _ = _gr_level(uid)
        fit = set(gr_for(lv)) if lv else set()
        won = {r[0] for r in db.execute("SELECT b FROM gr_claims WHERE uid=? AND day=?", (uid, day))}
        out = []
        for r in db.execute("SELECT id FROM gr_lobby WHERE public=1 AND status='open' AND created>? ORDER BY created DESC LIMIT 200",
                            (time.time() - GR_TTL,)).fetchall():
            L = _gr_row(r[0])
            if not L or L["b"] not in fit or L["b"] in won or uid in L["members"] or len(L["members"]) >= GR_MAX:
                continue
            hp = db.execute("SELECT name FROM players WHERE id=?", (L["host"],)).fetchone()
            hsv = _save_of(L["host"]) or {}
            if hsv and L["b"] not in gr_for(as_int(hsv.get("level"), 1, 100000)):
                continue                      # v241: its host outgrew the boss — nobody could start it
            if L["host"] not in L["members"]:  # v244: a group whose host is gone (dropped at the start) can never start
                db.execute("UPDATE gr_lobby SET status='closed' WHERE id=? AND status='open'", (L["id"],))
                continue
            out.append({"id": L["id"], "b": L["b"], "n": len(L["members"]), "host": hp[0] if hp else "Игрок",
                        "hlv": as_int(hsv.get("level"), 1, 100000), "hcls": str(hsv.get("cls", "knight"))[:16]})
            if len(out) >= 50:
                break
        db.commit()
    return 200, {"ok": True, "level": lv, "groups": out}

def gr_start(user, body):
    if not rate_ok(user["id"], "gr_start"):
        return SLOW(user["id"], "gr_start")
    uid, gid = user["id"], str(body.get("id", ""))[:16]
    with db_lock:
        L = _gr_row(gid)
        if not L:
            return 404, {"ok": False, "reason": "none"}
        if L["status"] == "done":
            v = _gr_view(L, uid, full=True); db.commit()
            return 200, v
        if L["status"] != "open":
            return 200, {"ok": False, "reason": "closed"}
        if uid != L["host"]:
            return 200, {"ok": False, "reason": "nothost"}
        if len(L["members"]) < 2:
            return 200, {"ok": False, "reason": "few"}
        saves, drop = [], []
        for m in L["members"]:
            if m < 0:
                sv = _gr_save_of(m, L["host"])
                (saves.append(sv) if sv else drop.append(m))
                continue
            lv, sv = _gr_level(m)
            if not sv or L["b"] not in gr_for(lv) or _gr_won_today(m, L["b"]) or is_flagged(m):
                drop.append(m)
            else:
                saves.append(sv)
        if L["host"] in drop:      # v244: the host himself can't fight it (beaten today / outgrew it): close, not a headless group
            db.execute("UPDATE gr_lobby SET status='closed' WHERE id=? AND status='open'", (gid,))
            db.commit()
            threading.Thread(target=gr_note_done, args=(gid, "Эта группа закрыта."), daemon=True).start()
            others = [m for m in L["members"] if m > 0 and m != uid]
            for m in others:
                _tell(m, f"🛡 <b>Группа закрыта</b>\n\nГруппа на босса <b>{L['b']} уровня</b> распущена: её создатель не может биться с этим боссом сегодня.\n\nСобери свою!", ("Открыть игру", ""))
            return 200, {"ok": False, "reason": "hostout"}
        if drop:
            L["members"] = [m for m in L["members"] if m not in drop]
            db.execute("UPDATE gr_lobby SET members=? WHERE id=?", (json.dumps(L["members"]), gid))
            db.commit()
            return 200, {"ok": False, "reason": "dropped", "n": len(drop)}
        db.execute("UPDATE gr_lobby SET status='fighting' WHERE id=? AND status='open'", (gid,))
        db.commit()
        seed = _seed("gr" + gid)
        R = engine_unlocked({"mode": "gr", "saves": saves, "b": L["b"], "seed": seed})
        if not R:
            db.execute("UPDATE gr_lobby SET status='open' WHERE id=?", (gid,))
            db.commit()
            return 200, {"ok": False, "reason": "engine"}
        R["b"], R["seed"], R["uids"] = L["b"], seed, L["members"]
        R["cards"] = [{"name": c["name"], "cls": c["cls"], "level": c["level"], "look": c["look"]} for c in _gr_view(L, uid)["members"]]
        rws = R.pop("rewards", None) or []
        day = q_day()
        if any(m < 0 for m in L["members"]):
            R["test"] = 1          # a fight with test bots: no reward and the boss is not marked as beaten today
        if R.get("win") and not R.get("test"):
            for i, m in enumerate(L["members"]):
                if m < 0:
                    continue
                rw = rws[i] if i < len(rws) else {"gold": 0}
                db.execute("INSERT OR IGNORE INTO gr_claims(uid, b, day, lobby, reward, claimed) VALUES(?,?,?,?,?,0)",
                           (m, L["b"], day, gid, json.dumps(rw)))
        R["rewards"] = rws if R.get("win") and not R.get("test") else []
        db.execute("UPDATE gr_lobby SET status='done', result=?, done_at=? WHERE id=?", (json.dumps(R), time.time(), gid))
        db.commit()
        threading.Thread(target=gr_note_done, args=(gid, "⚔️ Эту группу уже собрали — она ушла в бой."), daemon=True).start()
        L = _gr_row(gid)
        v = _gr_view(L, uid, full=True)
        db.commit()
        members = list(L["members"])
    for m in members:
        if m != uid and m > 0:
            _tell(m, f"🛡 <b>Бой с боссом {L['b']} уровня окончен</b>\n\nОткрой игру и посмотри, чем всё закончилось.", ("🛡 Посмотреть бой", "gr_" + L["id"]))   # v314: no spoiler
    return 200, v

def gr_claim(user, body):
    uid, gid = user["id"], str(body.get("id", ""))[:16]
    with db_lock:
        r = db.execute("SELECT reward, claimed FROM gr_claims WHERE uid=? AND lobby=?", (uid, gid)).fetchone()
        if not r:
            return 200, {"ok": False, "reason": "none"}
        if r[1]:
            return 200, {"ok": False, "reason": "claimed"}
        cur = db.execute("UPDATE gr_claims SET claimed=1 WHERE uid=? AND lobby=? AND claimed=0", (uid, gid))
        db.commit()
        if cur.rowcount != 1:
            return 200, {"ok": False, "reason": "claimed"}
        try:
            rw = json.loads(r[0] or "{}")
        except ValueError:
            rw = {}
        if isinstance(rw, dict):
            _ecr_add(uid, g=as_int(rw.get("gold"), 0, 10**12), c=as_int(rw.get("core"), 0, 10**6), i=1 if rw.get("item") else 0,
                     x=as_int(rw.get("xp"), 0, 10**15), d=as_int(rw.get("dust"), 0, 10**12))
            db.commit()
    return 200, {"ok": True, "id": gid, "reward": rw}

def gr_mine(user):
    uid, day = user["id"], q_day()
    with db_lock:
        done = [r[0] for r in db.execute("SELECT b FROM gr_claims WHERE uid=? AND day=?", (uid, day))]
        rows = db.execute("SELECT id FROM gr_lobby WHERE created>? AND status IN ('open','fighting','done') AND members LIKE ? ORDER BY created DESC LIMIT 20",
                          (time.time() - 2 * 86400, f"%{uid}%")).fetchall()
        open_, fresh, stale_tell = [], [], []
        mylv = _gr_level(uid)[0]
        for (gid,) in rows:
            L = _gr_row(gid)
            if not L or uid not in L["members"]:
                continue
            # keep 'fighting' in open: otherwise a refresh mid-fight clears the bar and cancels
            # the member's watch loop, and they never get the «Подключиться» offer
            if L["status"] in ("open", "fighting") and L["created"] > time.time() - GR_TTL:
                if L["status"] == "open" and L["host"] == uid and mylv and L["b"] not in gr_for(mylv):
                    for m in _gr_stale_close(L, "Создатель группы перерос этого босса — группа закрыта."):
                        stale_tell.append((m, L["b"]))
                    continue
                open_.append({"id": gid, "b": L["b"], "n": len(L["members"]), "host": L["host"] == uid,
                              "fighting": 1 if L["status"] == "fighting" else 0, "created": int(L["created"] * 1000)})
            elif L["status"] == "done":
                c = db.execute("SELECT claimed FROM gr_claims WHERE uid=? AND lobby=?", (uid, gid)).fetchone()
                try:
                    R = json.loads(L["result"] or "{}")
                except ValueError:
                    R = {}
                fresh.append({"id": gid, "b": L["b"], "win": bool(R.get("win")), "test": 1 if R.get("test") else 0, "unclaimed": bool(c and not c[0]), "at": L["done_at"]})
        lv, _ = _gr_level(uid)
        db.commit()
    for m, b in stale_tell:
        _tell(m, f"🛡 <b>Группа закрыта</b>\n\nГруппа на босса <b>{b} уровня</b> распущена: её создатель уже перерос этого босса.\n\nСобери свою!", ("Открыть игру", ""))
    return 200, {"ok": True, "done": done, "open": open_, "recent": fresh[:8], "level": lv, "bosses": gr_for(lv) if lv else []}


# ---------------------------------------------------------------- WORLD BOSS («Общий босс», v288): 8–10 heroes, one queue per boss
# Boss levels 50, 100, 150… (every 50, must match the game's wbLevels); a hero may come from 25 levels below the boss to 30 above.
# The queue is always open: the fight starts 30 seconds after the 8th hero stands in it (at once with 10). A hero who waits
# longer than WB_IDLE without the game open drops out of the queue. A WIN pays once a day per player (any boss).
WB_LO, WB_HI, WB_MIN, WB_MAX = 25, 30, 8, 10
WB_WAIT, WB_IDLE = 30, 20 * 60
WB_BOT = 10**12
db.execute("""CREATE TABLE IF NOT EXISTS wb_lobby(id TEXT PRIMARY KEY, b INTEGER, members TEXT, created REAL DEFAULT 0, status TEXT DEFAULT 'open',
  start_at REAL DEFAULT 0, result TEXT, done_at REAL DEFAULT 0)""")
db.execute("""CREATE TABLE IF NOT EXISTS wb_claims(uid BIGINT, day INTEGER, b INTEGER, lobby TEXT, reward TEXT, claimed INTEGER DEFAULT 0,
  PRIMARY KEY(uid, day))""")
db.execute("CREATE INDEX IF NOT EXISTS wb_lobby_st ON wb_lobby(status, b)")
try:   # v338: when the win was — the world boss may be fought again 6 hours after a win (was: once a day)
    db.execute("ALTER TABLE wb_claims ADD COLUMN at REAL DEFAULT 0")
except Exception:
    pass
db.commit()
WB_CD = 6 * 3600

def wb_levels(up_to):
    return list(range(50, up_to + 1, 50))

def wb_for(lv):
    return [b for b in wb_levels(lv + WB_LO + 50) if b - WB_LO <= lv <= b + WB_HI]

WB_NAMES = ["Минотавр", "Король Пепла", "Повелитель бездны", "Лич", "Огненный повелитель", "Призрак Принцессы", "Король Скелетов", "Королева пауков"]
def wb_boss_name(b):
    return WB_NAMES[(b // 50 - 1) % len(WB_NAMES)]

def _wb_row(wid):
    r = db.execute("SELECT id, b, members, created, status, start_at, result, done_at FROM wb_lobby WHERE id=?", (wid,)).fetchone()
    if not r:
        return None
    try:
        mem = json.loads(r[2] or "[]")
    except ValueError:
        mem = []
    return {"id": r[0], "b": r[1], "members": mem, "created": r[3], "status": r[4], "start_at": r[5] or None, "result": r[6], "done_at": r[7]}

def _wb_open(b):
    """The open queue of this boss (made when there is none). Caller holds db_lock."""
    r = db.execute("SELECT id FROM wb_lobby WHERE b=? AND status='open' ORDER BY created LIMIT 1", (b,)).fetchone()
    if r:
        return _wb_row(r[0])
    wid = "w" + base64.urlsafe_b64encode(os.urandom(6)).decode().replace("-", "x").replace("_", "y")
    db.execute("INSERT INTO wb_lobby(id, b, members, created) VALUES(?,?,?,?)", (wid, b, "[]", time.time()))
    return _wb_row(wid)

def _wb_put(L):
    """Members are [uid, joined, seen]; the countdown starts at WB_MIN and stops if the queue falls below it."""
    n = len(L["members"])
    if n >= WB_MAX:
        L["start_at"] = min(L["start_at"] or time.time(), time.time())
    elif n >= WB_MIN:
        L["start_at"] = L["start_at"] or time.time() + WB_WAIT
    else:
        L["start_at"] = None
    db.execute("UPDATE wb_lobby SET members=?, start_at=? WHERE id=?", (json.dumps(L["members"]), L["start_at"] or 0, L["id"]))

def _wb_cd_left(uid):
    """v338: seconds until this player may fight the world boss again (6 h after his last win; 0 = now)."""
    r = db.execute("SELECT MAX(at) FROM wb_claims WHERE uid=?", (uid,)).fetchone()
    at = (r[0] or 0) if r else 0
    return max(0, int(at + WB_CD - time.time())) if at else 0

def _wb_won_today(uid):
    return _wb_cd_left(uid) > 0

def _wb_src(e):
    """A member's hero: his own, or for a test bot (negative id) the real hero it copies (entry's 4th field)."""
    return e[0] if e[0] >= 0 else (e[3] if len(e) > 3 else 0)

def _wb_save_of(e):
    return _save_of(_wb_src(e))

def _wb_card(e):
    m, src = e[0], _wb_src(e)
    sv = _save_of(src)
    c = _card(src, sv) if sv else {"name": "Игрок", "cls": "knight", "level": 1, "look": {"cls": "knight"}}
    if m < 0:
        c["name"] = "Бот · " + str(c.get("name", "Игрок"))
        c["bot"] = 1
    c["uid"] = m
    return {k: c.get(k) for k in ("uid", "name", "cls", "level", "look", "bot") if c.get(k) is not None}

def _wb_prune(L):
    """Drop who left the game open too long ago, or no longer fits. Caller holds db_lock. True when something changed."""
    now, keep = time.time(), []
    for e in L["members"]:
        m = e[0]
        if m >= 0:
            lv = (_gr_level(m)[0])
            if now - e[2] > WB_IDLE or not (L["b"] - WB_LO <= lv <= L["b"] + WB_HI) or _wb_won_today(m) or is_flagged(m):
                continue
        keep.append(e)
    if len(keep) != len(L["members"]):
        L["members"] = keep
        _wb_put(L)
        return True
    return False

def _wb_run(L):
    """The countdown is over: the fight is computed now. Caller holds db_lock; returns who to tell."""
    _wb_prune(L)
    if len(L["members"]) < WB_MIN:
        return []
    db.execute("UPDATE wb_lobby SET status='fighting' WHERE id=? AND status='open'", (L["id"],))
    db.commit()
    mem = [e[0] for e in L["members"]]
    saves = [_wb_save_of(e) for e in L["members"]]
    if not all(saves):
        L["members"] = [e for e, sv in zip(L["members"], saves) if sv]
        _wb_put(L)
        db.commit()
        return []
    seed = _seed("wb" + L["id"])
    R = engine_unlocked({"mode": "wb", "saves": saves, "b": L["b"], "seed": seed})
    if not R:
        db.execute("UPDATE wb_lobby SET status='open', start_at=? WHERE id=?", (time.time() + WB_WAIT, L["id"]))
        db.commit()
        return []
    R["b"], R["seed"], R["uids"], R["wb"] = L["b"], seed, mem, 1
    R["cards"] = [_wb_card(e) for e in L["members"]]
    rws = R.pop("rewards", None) or []
    if any(m < 0 for m in mem):
        R["test"] = 1            # with test bots: no reward, the day is not used up
    day = q_day()
    if R.get("win") and not R.get("test"):
        now = time.time()
        for i, m in enumerate(mem):
            # v338: one row per win (the «day» key is the win's minute, so several wins a day fit); «at» drives the 6-hour wait
            db.execute("INSERT OR IGNORE INTO wb_claims(uid, day, b, lobby, reward, claimed, at) VALUES(?,?,?,?,?,0,?)",
                       (m, int(now // 60), L["b"], L["id"], json.dumps(rws[i] if i < len(rws) else {"gold": 0}), now))
    R["rewards"] = rws if R.get("win") and not R.get("test") else []
    db.execute("UPDATE wb_lobby SET status='done', result=?, done_at=? WHERE id=?", (json.dumps(R), time.time(), L["id"]))
    db.commit()
    return [(m, R.get("win"), L["id"], L["b"]) for m in mem if m > 0]

def _wb_tell(rows):
    for m, win, wid, b in rows:
        # v314: the result is not told — the player finds it out watching the fight
        _tell(m, f"🐉 <b>Бой с общим боссом окончен</b>\n\n«{_E(wb_boss_name(b))}», {b} ур.\n\nОткрой игру и посмотри, чем всё закончилось.", ("🐉 Посмотреть бой", "wb_" + wid))

def wb_tick():
    """Start every queue whose countdown is over. Called from the loop and from requests (whichever comes first)."""
    tell = []
    with db_lock:
        due = [r[0] for r in db.execute("SELECT id FROM wb_lobby WHERE status='open' AND start_at>0 AND start_at<=?", (time.time(),))]
        for wid in due:
            L = _wb_row(wid)
            if L and L["status"] == "open":
                tell += _wb_run(L)
        db.commit()
    if tell:
        _wb_tell(tell)

def wb_loop():
    while True:
        tx_end()     # v391: the last round's reads must not leave this thread's connection «idle in transaction»
        time.sleep(3)
        try:
            wb_tick()
        except Exception as e:
            log.warning("wb loop: %s", e)

def _wb_view(L, uid, full=False):
    v = {"id": L["id"], "b": L["b"], "name": wb_boss_name(L["b"]), "status": L["status"], "n": len(L["members"]),
         "in": any(e[0] == uid for e in L["members"]), "members": [_wb_card(e) for e in L["members"]],
         "start_in": max(0, int((L["start_at"] or 0) - time.time())) if L["start_at"] else None,
         "lo": L["b"] - WB_LO, "hi": L["b"] + WB_HI, "min": WB_MIN, "max": WB_MAX}
    if L["status"] == "done" and L["result"]:
        try:
            R = json.loads(L["result"])
        except ValueError:
            R = None
        if R:
            if not full:
                R.pop("hs", None)
            v["result"] = R
            c = db.execute("SELECT claimed FROM wb_claims WHERE uid=? AND lobby=?", (uid, L["id"])).fetchone()
            if c:
                v["claimed"] = bool(c[0])
    return v

def wb_state(user):
    wb_tick()
    uid = user["id"]
    with db_lock:
        lv, sv = _gr_level(uid)
        mine = None
        for (wid,) in db.execute("SELECT id FROM wb_lobby WHERE status IN ('open','fighting')").fetchall():
            L = _wb_row(wid)
            for e in L["members"]:
                if e[0] == uid:
                    e[2] = time.time()          # the game is open: he is still waiting
                    db.execute("UPDATE wb_lobby SET members=? WHERE id=?", (json.dumps(L["members"]), wid))
                    mine = L
        bosses = []
        for b in (wb_for(lv) if sv else []):
            L = _wb_open(b)
            _wb_prune(L)
            bosses.append({"b": b, "name": wb_boss_name(b), "n": len(L["members"]), "id": L["id"],
                           "start_in": max(0, int(L["start_at"] - time.time())) if L["start_at"] else None})
        recent = []
        for wid, st, res, at in db.execute("""SELECT id, status, result, done_at FROM wb_lobby WHERE status='done' AND done_at>? AND members LIKE ?
                                              ORDER BY done_at DESC LIMIT 12""", (time.time() - 2 * 86400, f"%[{uid},%")).fetchall():
            try:
                R = json.loads(res or "{}")
            except ValueError:
                R = {}
            if uid not in (R.get("uids") or []):
                continue
            c = db.execute("SELECT claimed FROM wb_claims WHERE uid=? AND lobby=?", (uid, wid)).fetchone()
            recent.append({"id": wid, "b": R.get("b"), "win": bool(R.get("win")), "test": 1 if R.get("test") else 0,
                           "unclaimed": bool(c and not c[0]), "at": at})
        v = {"ok": True, "level": lv, "won": _wb_won_today(uid), "cd": _wb_cd_left(uid), "bosses": bosses, "recent": recent[:5],
             "mine": _wb_view(mine, uid) if mine else None, "lo": WB_LO, "hi": WB_HI, "min": WB_MIN, "max": WB_MAX}
        db.commit()
    return 200, v

def wb_join(user, body):
    if not rate_ok(user["id"], "wb_join"):
        return SLOW(user["id"], "wb_join")
    uid, b = user["id"], as_int(body.get("b"), 0, 100000)
    with db_lock:
        if is_flagged(uid):
            return 200, {"ok": False, "reason": "review"}
        lv, sv = _gr_level(uid)
        if not sv:
            return 200, {"ok": False, "reason": "nosave_me"}
        if b not in wb_for(lv):
            return 200, {"ok": False, "reason": "level"}
        if _wb_won_today(uid):
            return 200, {"ok": False, "reason": "today", "cd": _wb_cd_left(uid)}
        for (wid,) in db.execute("SELECT id FROM wb_lobby WHERE status='fighting'").fetchall():
            if any(e[0] == uid for e in _wb_row(wid)["members"]):
                return 200, {"ok": False, "reason": "fighting"}
        for (wid,) in db.execute("SELECT id FROM wb_lobby WHERE status='open'").fetchall():   # one queue at a time
            L = _wb_row(wid)
            if any(e[0] == uid for e in L["members"]) and L["b"] != b:
                L["members"] = [e for e in L["members"] if e[0] != uid]
                _wb_put(L)
        L = _wb_open(b)
        _wb_prune(L)
        if not any(e[0] == uid for e in L["members"]):
            now = time.time()
            L["members"].append([uid, now, now])
            _wb_put(L)
            n = len(L["members"])
            if n == WB_MIN:
                for e in L["members"]:
                    if e[0] > 0 and e[0] != uid:
                        _tell(e[0], f"🐉 <b>Бой через {WB_WAIT} секунд!</b>\n\nОчередь на общего босса «{_E(wb_boss_name(b))}» собрана: <b>{n}/{WB_MAX}</b>", ("🐉 Открыть", "wb"))
        db.commit()
        v = _wb_view(L, uid)
        db.commit()
    if L["start_at"] and L["start_at"] <= time.time():
        wb_tick()
    return 200, dict(v, ok=True)

def wb_leave(user, body):
    uid = user["id"]
    with db_lock:
        for (wid,) in db.execute("SELECT id FROM wb_lobby WHERE status='open'").fetchall():
            L = _wb_row(wid)
            if any(e[0] == uid for e in L["members"]):
                L["members"] = [e for e in L["members"] if e[0] != uid]
                if uid in ADMIN_IDS:             # test bots leave with the admin
                    L["members"] = [e for e in L["members"] if e[0] >= 0]
                _wb_put(L)
        db.commit()
    return 200, {"ok": True}

def wb_bot(user, body):
    """Admins only, for testing: a bot (a copy of a real hero of a fitting level, or of the admin) stands in the admin's queue."""
    uid = user["id"]
    if uid not in ADMIN_IDS:
        return 403, {"ok": False, "reason": "admin"}
    with db_lock:
        L = None
        for (wid,) in db.execute("SELECT id FROM wb_lobby WHERE status='open'").fetchall():
            x = _wb_row(wid)
            if any(e[0] == uid for e in x["members"]):
                L = x
        if not L:
            return 200, {"ok": False, "reason": "notin"}
        if len(L["members"]) >= WB_MAX:
            return 200, {"ok": False, "reason": "full"}
        taken = {_wb_src(e) for e in L["members"]}
        lo, hi = L["b"] - WB_LO, L["b"] + WB_HI
        src = uid
        for (pid,) in db.execute("SELECT p.id FROM players p JOIN saves s ON s.uid=p.id WHERE p.level BETWEEN ? AND ? ORDER BY RANDOM() LIMIT 40", (lo, hi)).fetchall():
            if pid not in taken:
                src = pid
                break
        k = 1
        while any(e[0] == -(WB_BOT + k) for e in L["members"]):
            k += 1
        now = time.time()
        L["members"].append([-(WB_BOT + k), now, now, src])
        _wb_put(L)
        db.commit()
        v = _wb_view(L, uid)
        db.commit()
    return 200, dict(v, ok=True)

def wb_get(user, wid):
    wb_tick()
    with db_lock:
        L = _wb_row(str(wid)[:16])
        if not L:
            return 404, {"ok": False, "reason": "none"}
        v = _wb_view(L, user["id"], full=True)
        db.commit()
    return 200, dict(v, ok=True)

def wb_claim(user, body):
    uid, wid = user["id"], str(body.get("id", ""))[:16]
    with db_lock:
        r = db.execute("SELECT reward, claimed FROM wb_claims WHERE uid=? AND lobby=?", (uid, wid)).fetchone()
        if not r:
            return 200, {"ok": False, "reason": "none"}
        cur = db.execute("UPDATE wb_claims SET claimed=1 WHERE uid=? AND lobby=? AND claimed=0", (uid, wid))
        db.commit()
        if cur.rowcount != 1:
            return 200, {"ok": False, "reason": "claimed"}
        try:
            rw = json.loads(r[0] or "{}")
        except ValueError:
            rw = {}
        if isinstance(rw, dict):
            _ecr_add(uid, g=as_int(rw.get("gold"), 0, 10**12), c=as_int(rw.get("core"), 0, 10**6), i=1 if rw.get("item") else 0,
                     x=as_int(rw.get("xp"), 0, 10**15), d=as_int(rw.get("dust"), 0, 10**12))
            db.commit()
    return 200, {"ok": True, "id": wid, "reward": rw}


# ---------------------------------------------------------------- CLANS (v288)
# Any player from CLAN_LV with CLAN_COST gold may found a clan: a name and an emblem from a fixed set of emoji.
# Others join by search or by the invite link (startapp cl_<id>); the leader may kick; the rating is the sum of the members'
# best floors. Every new clan is sent to the owners in the bot with its founder and a «Удалить» button (callback wp:cl:<id> —
# the «wp:» prefix is already relayed to this bot by the main TypeScript bot); «/статистика кланы» lists them all, and the
# game's admin panel has the same list.
CLAN_COST, CLAN_LV, CLAN_MAX = 20000, 20, 60      # v386: 60 members (was 30)
CLAN_MAX_BIG, CLAN_EXPAND_COST = 100, 10           # v386: the leader widens his clan to 100 for 10 ★, once (kv «clcap:<clan id>»)
# v289: clan levels 1–5 by tower bosses the members beat on the way up (not farming); what each level gives every member.
CLAN_XP = [0, 300, 1500, 5000, 15000]     # v290: clan experience for levels 1..5 (a tower boss gives floor/50)
CLAN_NEED = [1, 5, 10, 15, 20]            # v290: and at least this many members
CLAN_PERK = {1: {"rest": 5, "skips": 0, "gold": 0, "xp": 0}, 2: {"rest": 5, "skips": 3, "gold": 0, "xp": 0},
             3: {"rest": 10, "skips": 3, "gold": 5, "xp": 0}, 4: {"rest": 10, "skips": 6, "gold": 5, "xp": 0},
             5: {"rest": 35, "skips": 10, "gold": 10, "xp": 10}}   # v329: level 5 — rest −35% (owner)
CLAN_APPS_MAX = 1                          # v290: one open application per player
CLAN_EMB = ["🐉", "🔥", "⚔️", "🛡", "👑", "💀", "🐺", "🦅", "🦁", "🐍", "🌙", "☀️", "⚡", "❄️", "🌪", "🏰",
            "🗡", "🏹", "🔱", "💎", "🍀", "🌹", "🦂", "🕷", "🐻", "🦊", "👁", "☠️", "🌋", "🌊"]
db.execute("""CREATE TABLE IF NOT EXISTS clans(id TEXT PRIMARY KEY, name TEXT, lname TEXT, emblem TEXT, leader BIGINT, founder BIGINT,
  created REAL DEFAULT 0, xp INTEGER DEFAULT 0)""")
if "xp" not in {r[1] for r in db.execute("PRAGMA table_info(clans)")}:   # v384: checked first — works the same on SQLite and PostgreSQL
    try:
        db.execute("ALTER TABLE clans ADD COLUMN xp INTEGER DEFAULT 0")      # v288 test servers made the table without it
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
db.execute("CREATE TABLE IF NOT EXISTS clan_apps(pk TEXT PRIMARY KEY, clan TEXT, uid BIGINT, ts REAL DEFAULT 0)")
db.execute("CREATE INDEX IF NOT EXISTS clan_apps_c ON clan_apps(clan)")
db.execute("CREATE TABLE IF NOT EXISTS clan_members(uid BIGINT PRIMARY KEY, clan TEXT, joined REAL DEFAULT 0)")
db.execute("CREATE INDEX IF NOT EXISTS clan_members_c ON clan_members(clan)")
db.commit()
_CLAN_NAME = _re.compile(r"^[0-9A-Za-zА-Яа-яЁё][0-9A-Za-zА-Яа-яЁё _\-]{1,18}[0-9A-Za-zА-Яа-яЁё]$")

CLAN_DEP_MAX = 3      # v407: deputies a leader may name; they take or turn down applications too

def _clan_deps(cid):
    """The clan's deputies who are still members (one who left or was kicked is no deputy any more)."""
    r = db.execute("SELECT v FROM kv WHERE k=?", (f"cldep:{cid}",)).fetchone()
    try:
        lst = [int(x) for x in json.loads(r[0])] if r and r[0] else []
    except Exception:
        lst = []
    return [u for u in lst if _clan_of(u) == cid]

def _clan_can_decide(c, uid):
    return c["leader"] == uid or uid in _clan_deps(c["id"])

# v415: a clan's chat or channel — the leader binds one where the bot is an admin; members get a button to it
def _clan_chat_get(cid):
    try:
        r = db.execute("SELECT v FROM kv WHERE k=?", (f"clchat:{cid}",)).fetchone()
        return json.loads(r[0]) if r and r[0] else None
    except Exception:
        return None

def _bot_chats_of(uid):
    """Chats and channels where this player made the bot an admin (remembered from my_chat_member)."""
    try:
        r = db.execute("SELECT v FROM kv WHERE k=?", (f"botchats:{uid}",)).fetchone()
        lst = json.loads(r[0]) if r and r[0] else []
    except Exception:
        lst = []
    return [{"id": x["id"], "title": x.get("title") or "", "username": x.get("username") or "", "type": x.get("type") or ""} for x in lst][-10:]

def _bot_chat_note(upd):
    """my_chat_member: the bot became an admin somewhere — remember it for the player who did it (his clan may bind it)."""
    ch, new, fr = upd.get("chat") or {}, upd.get("new_chat_member") or {}, upd.get("from") or {}
    if ch.get("type") not in ("group", "supergroup", "channel") or not fr.get("id"):
        return
    k = f"botchats:{fr['id']}"
    with db_lock:
        r = db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        try:
            lst = json.loads(r[0]) if r and r[0] else []
        except Exception:
            lst = []
        lst = [x for x in lst if x.get("id") != ch.get("id")]
        if new.get("status") == "administrator":
            lst.append({"id": ch.get("id"), "title": ch.get("title") or "", "username": ch.get("username") or "", "type": ch.get("type")})
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (k, json.dumps(lst[-10:], ensure_ascii=False)))
        db.commit()

def _bot_is_admin(chat_id):
    r = tg_try("getChatMember", chat_id=chat_id, user_id=BOT_ID) if BOT_ID else {"ok": False}
    return bool(r.get("ok")) and (r.get("result") or {}).get("status") == "administrator"

def clan_chat_set(user, body):
    """{link} — a public @name / t.me link; or {chat_id} — one of the chats he made the bot an admin of; {off:1} — unbind."""
    uid = user["id"]
    with db_lock:
        cid = _clan_of(uid)
        c = _clan_row(cid) if cid else None
        if not c or c["leader"] != uid:
            return 200, {"ok": False, "reason": "Чат привязывает только глава"}
    if body.get("off"):
        with db_lock:
            db.execute("DELETE FROM kv WHERE k=?", (f"clchat:{cid}",))
            v = _clan_full(c, uid)
            db.commit()
        return 200, {"ok": True, "clan": v}
    chat = None
    if body.get("chat_id"):
        want = as_int(body.get("chat_id"), -10**16, 10**16)
        with db_lock:
            mine = [x for x in _bot_chats_of(uid) if x["id"] == want]
        if not mine:
            return 200, {"ok": False, "reason": "Этот чат не найден среди твоих"}
        r = tg_try("getChat", chat_id=want)
        chat = r.get("result") if r.get("ok") else None
    else:
        raw = str(body.get("link") or "").strip()
        m = re.match(r"^(?:https?://)?(?:t\.me/|telegram\.me/)?@?([A-Za-z][A-Za-z0-9_]{3,31})/?$", raw)
        if not m:
            return 200, {"ok": False, "reason": "Нужна ссылка вида t.me/имя или @имя. Для закрытого чата: добавь бота админом — чат появится в списке ниже"}
        r = tg_try("getChat", chat_id="@" + m.group(1))
        if not r.get("ok"):
            return 200, {"ok": False, "reason": "Не нашёл такой чат или канал. Он должен быть публичным, а бот — в нём админом"}
        chat = r["result"]
    if not chat:
        return 200, {"ok": False, "reason": "Telegram не отдал этот чат — проверь, что бот всё ещё в нём админ"}
    if chat.get("type") not in ("group", "supergroup", "channel"):
        return 200, {"ok": False, "reason": "Это не чат и не канал"}
    if not _bot_is_admin(chat["id"]):
        return 200, {"ok": False, "reason": "Сделай бота админом в этом чате или канале — и попробуй снова"}
    url = f"https://t.me/{chat['username']}" if chat.get("username") else ""
    if not url:
        r = tg_try("exportChatInviteLink", chat_id=chat["id"])
        url = r.get("result") if r.get("ok") else ""
        if not url:
            return 200, {"ok": False, "reason": "Боту нужно право «Пригласительные ссылки» в этом чате"}
    rec = {"id": chat["id"], "title": chat.get("title") or "", "url": url, "type": chat.get("type")}
    with db_lock:
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (f"clchat:{cid}", json.dumps(rec, ensure_ascii=False)))
        v = _clan_full(c, uid)
        db.commit()
    log.info("clan %s: chat bound %s (%s)", cid, rec["id"], rec["title"])
    return 200, {"ok": True, "clan": v}

def clan_deputy(user, body):
    """{uid, on}: the leader names a member his deputy (on=1) or takes it back (on=0)."""
    uid, who, on = user["id"], as_int(body.get("uid"), -10**15, 10**15), bool(body.get("on"))
    with db_lock:
        cid = _clan_of(uid)
        c = _clan_row(cid) if cid else None
        if not c or c["leader"] != uid or who == uid or _clan_of(who) != cid:
            return 200, {"ok": False, "reason": "notleader"}
        deps = _clan_deps(cid)
        if on and who not in deps:
            if len(deps) >= CLAN_DEP_MAX:
                return 200, {"ok": False, "reason": "depmax"}
            deps.append(who)
        elif not on:
            deps = [u for u in deps if u != who]
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (f"cldep:{cid}", json.dumps(deps)))
        db.commit()
        v = _clan_full(c, uid)
        db.commit()
    _tell(who, (f"{c['emblem']} <b>Ты — заместитель главы</b>\n\nГлава «{_E(c['name'])}» назначил тебя замом: теперь ты тоже принимаешь заявки в клан."
                if on else f"{c['emblem']} <b>Ты больше не заместитель</b>\n\nГлава «{_E(c['name'])}» снял тебя с должности зама."), ("Открыть клан", "clan"))
    return 200, {"ok": True, "clan": v}

def _clan_of(uid):
    r = db.execute("SELECT clan FROM clan_members WHERE uid=?", (uid,)).fetchone()
    return r[0] if r else None

def _clan_row(cid):
    r = db.execute("SELECT id, name, emblem, leader, founder, created, xp FROM clans WHERE id=?", (cid,)).fetchone()
    return {"id": r[0], "name": r[1], "emblem": r[2], "leader": r[3], "founder": r[4], "created": r[5], "xp": r[6] or 0} if r else None

def clan_level(xp, n=CLAN_MAX):
    """Both the experience and the members must reach a level."""
    return max(1, min(sum(1 for t in CLAN_XP if (xp or 0) >= t), sum(1 for t in CLAN_NEED if (n or 0) >= t)))

def clan_perk_of(uid):
    """Caller holds db_lock. The perks of the player's clan level ({} outside a clan)."""
    cid = _clan_of(uid)
    if not cid:
        return {}
    r = db.execute("SELECT xp FROM clans WHERE id=?", (cid,)).fetchone()
    if not r:
        return {}
    lv = clan_level(r[0], _clan_sum(cid)[0])
    return dict(CLAN_PERK[lv], lv=lv)

def _clan_cap(cid):
    """Caller holds db_lock. How many members this clan may have."""
    r = db.execute("SELECT v FROM kv WHERE k=?", (f"clcap:{cid}",)).fetchone()
    return as_int(r[0], CLAN_MAX, CLAN_MAX_BIG) if r else CLAN_MAX

def _clan_sum(cid):
    """Members and rating (sum of their best floors)."""
    r = db.execute("""SELECT COUNT(*), COALESCE(SUM(p.room), 0) FROM clan_members m LEFT JOIN players p ON p.id=m.uid
                      WHERE m.clan=?""", (cid,)).fetchone()
    return int(r[0] or 0), int(r[1] or 0)

def _clan_brief(c):
    n, rating = _clan_sum(c["id"])
    lv = clan_level(c.get("xp"), n)
    cap = _clan_cap(c["id"])
    return {"id": c["id"], "name": c["name"], "emblem": c["emblem"], "n": n, "max": cap, "big": 1 if cap >= CLAN_MAX_BIG else 0,
            "rating": rating, "lv": lv,
            "xp": c.get("xp") or 0, "next": CLAN_XP[lv] if lv < len(CLAN_XP) else None,
            "need": CLAN_NEED[lv] if lv < len(CLAN_NEED) else None, **_clan_wl(c["id"])}

def _clan_wl(cid):
    """v409: the clan's record in clan battles: wins and losses."""
    try:
        w = db.execute("SELECT COUNT(*) FROM clan_wars WHERE status='done' AND ((a=? AND win=0) OR (b=? AND win=1))", (cid, cid)).fetchone()[0]
        l = db.execute("SELECT COUNT(*) FROM clan_wars WHERE status='done' AND ((a=? AND win=1) OR (b=? AND win=0))", (cid, cid)).fetchone()[0]
    except Exception:
        w = l = 0
    return {"cw_w": w, "cw_l": l}

def _clan_members(c, uid=0):
    mem, deps = [], set(_clan_deps(c["id"]))
    for m, name, room, lv, cls in db.execute("""SELECT m.uid, p.name, p.room, p.level, p.cls FROM clan_members m
                                                LEFT JOIN players p ON p.id=m.uid WHERE m.clan=?""", (c["id"],)):
        mem.append({"uid": m, "name": name or "Игрок", "room": room or 0, "level": lv or 1, "cls": cls or "", "leader": 1 if m == c["leader"] else 0,
                    "dep": 1 if m in deps and m != c["leader"] else 0, "me": 1 if m == uid else 0})
    mem.sort(key=lambda x: -x["room"])
    return mem

def _clan_full(c, uid):
    v = _clan_brief(c)
    dep = c["leader"] != uid and uid in _clan_deps(c["id"])
    v.update(members=_clan_members(c, uid), leader=c["leader"] == uid, dep=dep, depmax=CLAN_DEP_MAX, link=app_link("cl_" + c["id"]), perk=CLAN_PERK[v["lv"]])
    if c["leader"] == uid or dep:
        v["apps"] = [{"uid": a, "name": n or "Игрок", "username": un or "", "room": r or 0, "level": l or 1, "cls": k or "", "ts": t}
                     for a, n, un, r, l, k, t in db.execute("""SELECT a.uid, p.name, p.username, p.room, p.level, p.cls, a.ts FROM clan_apps a
                                                            LEFT JOIN players p ON p.id=a.uid WHERE a.clan=? ORDER BY a.ts""", (c["id"],))]
    ch = _clan_chat_get(c["id"])
    if ch:
        v["chat"] = {"id": ch.get("id"), "title": ch.get("title") or "", "url": ch.get("url") or "", "kind": ch.get("type") or ""}
    if c["leader"] == uid:
        v["chat_cands"] = _bot_chats_of(uid)
    day = q_day()
    v["daily"] = 0 if not CLAN_PERK[v["lv"]]["skips"] or db.execute("SELECT 1 FROM kv WHERE k=?", (f"cld:{uid}:{day}",)).fetchone() else CLAN_PERK[v["lv"]]["skips"]
    return v

def _clan_top(limit=20):
    rows = db.execute("""SELECT c.id, c.name, c.emblem, c.xp, COUNT(m.uid), COALESCE(SUM(p.room), 0) AS r FROM clans c
                         LEFT JOIN clan_members m ON m.clan=c.id LEFT JOIN players p ON p.id=m.uid
                         GROUP BY c.id, c.name, c.emblem, c.xp ORDER BY r DESC LIMIT ?""", (limit,)).fetchall()
    return [{"id": a, "name": b, "emblem": e, "n": int(n or 0), "max": _clan_cap(a), "rating": int(r or 0), "lv": clan_level(x, n)}
            for a, b, e, x, n, r in rows]

def clan_state(user):
    uid = user["id"]
    with db_lock:
        cid = _clan_of(uid)
        c = _clan_row(cid) if cid else None
        v = {"ok": True, "clan": _clan_full(c, uid) if c else None, "top": _clan_top(), "cost": CLAN_COST, "lv": CLAN_LV,
             "max": CLAN_MAX, "max_big": CLAN_MAX_BIG, "expand_cost": CLAN_EXPAND_COST, "emblems": CLAN_EMB, "perks": CLAN_PERK, "xps": CLAN_XP, "needs": CLAN_NEED,
             "apps": [r[0] for r in db.execute("SELECT clan FROM clan_apps WHERE uid=?", (uid,))]}
        if c:
            top_ids = [x["id"] for x in v["top"]]
            v["clan"]["place"] = top_ids.index(c["id"]) + 1 if c["id"] in top_ids else None
        db.commit()
    return 200, v

def clan_search(user, q):
    if not rate_ok(user["id"], "clan_search"):
        return SLOW(user["id"], "clan_search")
    q = (q or "").strip().lower()[:20]
    with db_lock:
        if not q:
            out = _clan_top(30)
        else:
            out = [_clan_brief(_clan_row(r[0])) for r in
                   db.execute("SELECT id FROM clans WHERE lname LIKE ? ORDER BY created DESC LIMIT 30", (f"%{q}%",)).fetchall()]
        db.commit()
    return 200, {"ok": True, "clans": out}

def clan_get(user, cid):
    with db_lock:
        c = _clan_row(str(cid)[:16])
        if not c:
            return 404, {"ok": False, "reason": "none"}
        v = _clan_brief(c)
        v["mine"] = _clan_of(user["id"]) == c["id"]
        v["members"] = _clan_members(c, user["id"])          # v289: any clan can be opened, with its own top of players
        v["applied"] = bool(db.execute("SELECT 1 FROM clan_apps WHERE pk=?", (f"{c['id']}:{user['id']}",)).fetchone())
        v["perk"] = CLAN_PERK[v["lv"]]
        ch = _clan_chat_get(c["id"])     # v425: the clan's chat / channel is shown on its card to everyone («Подробнее»)
        if ch and ch.get("url"):
            v["chat"] = {"title": ch.get("title") or "", "url": ch.get("url") or "", "kind": ch.get("type") or ""}
        db.commit()
    return 200, dict(v, ok=True)

def _clan_tell_owners(c, founder):
    who = display_name(founder) + (f" (@{founder['username']})" if founder.get("username") else "") + f", id {founder['id']}"
    text = f"🏰 Новый клан: {c['emblem']} «{c['name']}»\nСоздал: {who}"
    kb = {"inline_keyboard": [[{"text": "🗑 Удалить клан", "callback_data": f"wp:cl:{c['id']}"}],
                              [{"text": "📋 Все кланы в игре", "url": app_link("cladm")}]]}
    for a in ADMIN_IDS:
        tg_try("sendMessage", chat_id=a, text=text, reply_markup=kb)

def clan_create(user, body):
    if not rate_ok(user["id"], "clan_new"):
        return SLOW(user["id"], "clan_new")
    uid = user["id"]
    name = _re.sub(r"\s+", " ", str(body.get("name", ""))).strip()
    emb = str(body.get("emblem", ""))
    if not _CLAN_NAME.match(name):
        return 200, {"ok": False, "reason": "name"}
    if emb not in CLAN_EMB:
        return 200, {"ok": False, "reason": "emblem"}
    with db_lock:
        if is_flagged(uid):
            return 200, {"ok": False, "reason": "review"}
        if _clan_of(uid):
            return 200, {"ok": False, "reason": "inclan"}
        sv = _save_of(uid) or {}
        if as_int(sv.get("level"), 0, 10**6) < CLAN_LV:
            return 200, {"ok": False, "reason": "level"}
        if as_int(sv.get("gold"), 0, 10**15) < CLAN_COST:
            return 200, {"ok": False, "reason": "gold"}
        if db.execute("SELECT 1 FROM clans WHERE lname=?", (name.lower(),)).fetchone():
            return 200, {"ok": False, "reason": "taken"}
        cid = base64.urlsafe_b64encode(os.urandom(5)).decode().replace("-", "x").replace("_", "y").rstrip("=")
        now = time.time()
        db.execute("INSERT INTO clans(id, name, lname, emblem, leader, founder, created) VALUES(?,?,?,?,?,?,?)",
                   (cid, name, name.lower(), emb, uid, uid, now))
        db.execute("INSERT INTO clan_members(uid, clan, joined) VALUES(?,?,?)", (uid, cid, now))
        db.commit()
        c = _clan_row(cid)
        v = _clan_full(c, uid)
        db.commit()
    log.info("clan %s «%s» founded by %s", cid, name, uid)
    threading.Thread(target=_clan_tell_owners, args=(c, user), daemon=True).start()
    return 200, {"ok": True, "clan": v, "cost": CLAN_COST}

def clan_join(user, body):
    if not rate_ok(user["id"], "clan_join"):
        return SLOW(user["id"], "clan_join")
    uid, cid = user["id"], str(body.get("id", ""))[:16]
    with db_lock:
        c = _clan_row(cid)
        if not c:
            return 200, {"ok": False, "reason": "none"}
        cur = _clan_of(uid)
        if cur == cid:
            v = _clan_full(c, uid); db.commit()
            return 200, {"ok": True, "clan": v}
        if cur:
            return 200, {"ok": False, "reason": "inclan"}
        if is_flagged(uid):
            return 200, {"ok": False, "reason": "review"}
        if _clan_sum(cid)[0] >= _clan_cap(cid):
            return 200, {"ok": False, "reason": "full"}
        if db.execute("SELECT 1 FROM kv WHERE k=?", (f"clkick:{cid}:{uid}",)).fetchone():
            return 200, {"ok": False, "reason": "kicked"}
        # v289: joining is an application; the leader takes it or turns it down
        pk = f"{cid}:{uid}"
        if db.execute("SELECT 1 FROM clan_apps WHERE pk=?", (pk,)).fetchone():
            return 200, {"ok": True, "applied": True}
        if db.execute("SELECT COUNT(*) FROM clan_apps WHERE uid=?", (uid,)).fetchone()[0] >= CLAN_APPS_MAX:
            return 200, {"ok": False, "reason": "apps"}
        db.execute("INSERT INTO clan_apps(pk, clan, uid, ts) VALUES(?,?,?,?)", (pk, cid, uid, time.time()))
        db.commit()
    with db_lock:
        deps = _clan_deps(cid)
    for to in [c["leader"]] + deps:      # v407: the deputies hear about it too
        _tell(to, f"{c['emblem']} <b>Заявка в клан</b>\n\n{_E(display_name(user))} просится в «{_E(c['name'])}».\n\nОткрой клан, чтобы принять или отказать.", ("Открыть клан", "clan"))
    return 200, {"ok": True, "applied": True}

def clan_expand(user, body):
    """v386: the leader widens the clan from CLAN_MAX to CLAN_MAX_BIG members for CLAN_EXPAND_COST stars, once."""
    uid = user["id"]
    with db_lock:
        cid = _clan_of(uid)
        c = _clan_row(cid) if cid else None
        if not c or c["leader"] != uid:
            return 200, {"ok": False, "reason": "notleader"}
        if _clan_cap(cid) >= CLAN_MAX_BIG:
            return 200, {"ok": False, "reason": "already"}
        bal = (db.execute("SELECT stars FROM players WHERE id=?", (uid,)).fetchone() or (0,))[0] or 0
        if bal < CLAN_EXPAND_COST:
            return 200, dict(_stars_state(uid), ok=False, reason="balance", need=CLAN_EXPAND_COST)
        db.execute("UPDATE players SET stars=stars-? WHERE id=?", (CLAN_EXPAND_COST, uid))
        db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (uid, -CLAN_EXPAND_COST, "clan-expand", CLAN_MAX_BIG, time.time()))
        _kv_set(f"clcap:{cid}", str(CLAN_MAX_BIG))
        db.commit()
        v = _clan_full(c, uid)
        st = _stars_state(uid)
    log.info("clan %s widened to %s by %s", cid, CLAN_MAX_BIG, uid)
    return 200, dict(st, ok=True, clan=v)

def clan_unapply(user, body):
    with db_lock:
        db.execute("DELETE FROM clan_apps WHERE pk=?", (f"{str(body.get('id', ''))[:16]}:{user['id']}",))
        db.commit()
    return 200, {"ok": True}

def clan_decide(user, body):
    """The leader or one of his deputies takes (ok=1) or turns down an application."""
    uid, who, ok = user["id"], as_int(body.get("uid"), 0, 10**15), bool(body.get("ok"))
    tell = None
    with db_lock:
        cid = _clan_of(uid)
        c = _clan_row(cid) if cid else None
        if not c or not _clan_can_decide(c, uid):
            return 200, {"ok": False, "reason": "notleader"}
        pk = f"{cid}:{who}"
        if not db.execute("SELECT 1 FROM clan_apps WHERE pk=?", (pk,)).fetchone():
            return 200, {"ok": False, "reason": "none"}
        db.execute("DELETE FROM clan_apps WHERE pk=?", (pk,))
        why = None
        if ok:
            if _clan_of(who):
                why = "inclan"
            elif _clan_sum(cid)[0] >= _clan_cap(cid):
                why = "full"
            else:
                db.execute("INSERT OR REPLACE INTO clan_members(uid, clan, joined) VALUES(?,?,?)", (who, cid, time.time()))
                db.execute("DELETE FROM clan_apps WHERE uid=?", (who,))      # his other applications are gone
                tell = f"{c['emblem']} <b>Тебя приняли в клан!</b>\n\nДобро пожаловать в «{_E(c['name'])}»."
        else:
            tell = f"🏳 <b>Заявка отклонена</b>\n\nКлан «{_E(c['name'])}» не принял тебя. Попробуй другой клан."
        db.commit()
        v = _clan_full(c, uid)
        db.commit()
    if tell:
        _tell(who, tell, ("Открыть клан", "clan"))
    return 200, {"ok": why is None, "reason": why, "clan": v}

def clan_daily(user, body):
    """The clan's daily rest skips (from level 2), once a Moscow day per player."""
    uid = user["id"]
    with db_lock:
        pk = clan_perk_of(uid)
        n = pk.get("skips", 0)
        if not n:
            return 200, {"ok": False, "reason": "none"}
        k = f"cld:{uid}:{q_day()}"
        if db.execute("SELECT 1 FROM kv WHERE k=?", (k,)).fetchone():
            return 200, {"ok": False, "reason": "taken"}
        db.execute("INSERT INTO kv(k, v) VALUES(?,?)", (k, "1"))
        db.execute("UPDATE players SET skips=skips+? WHERE id=?", (n, uid))
        db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (uid, 0, "clan-skips", n, time.time()))
        db.commit()
        st = _stars_state(uid)
        db.commit()
    return 200, {"ok": True, "skips": n, "stars": st}

def _clan_drop(cid):
    """Caller holds db_lock."""
    db.execute("DELETE FROM clan_apps WHERE clan=?", (cid,))
    db.execute("DELETE FROM clan_members WHERE clan=?", (cid,))
    db.execute("DELETE FROM clans WHERE id=?", (cid,))
    db.execute("DELETE FROM kv WHERE k LIKE ?", (f"clkick:{cid}:%",))

def clan_leave(user, body):
    uid = user["id"]
    with db_lock:
        cid = _clan_of(uid)
        if not cid:
            return 200, {"ok": True}
        c = _clan_row(cid)
        db.execute("DELETE FROM clan_members WHERE uid=?", (uid,))
        gone = False
        if c and c["leader"] == uid:
            dl = _clan_deps(cid)
            nxt = (dl[0],) if dl else db.execute("SELECT uid FROM clan_members WHERE clan=? ORDER BY joined LIMIT 1", (cid,)).fetchone()
            if nxt:
                db.execute("UPDATE clans SET leader=? WHERE id=?", (nxt[0], cid))
            else:
                _clan_drop(cid)
                gone = True
        db.commit()
    if c and c["leader"] == uid and not gone and nxt:
        _tell(nxt[0], f"{c['emblem']} <b>Ты — глава клана!</b>\n\nПрежний глава ушёл, теперь «{_E(c['name'])}» ведёшь ты.", ("Открыть клан", "clan"))
    return 200, {"ok": True}

def clan_kick(user, body):
    if not rate_ok(user["id"], "clan_kick"):
        return SLOW(user["id"], "clan_kick")
    uid, who = user["id"], as_int(body.get("uid"), -10**15, 10**15)   # v343: test bots have negative ids
    with db_lock:
        cid = _clan_of(uid)
        c = _clan_row(cid) if cid else None
        if not c or c["leader"] != uid or who == uid or _clan_of(who) != cid:
            return 200, {"ok": False}
        db.execute("DELETE FROM clan_members WHERE uid=?", (who,))
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (f"clkick:{cid}:{who}", str(time.time())))  # can't come back by himself
        db.commit()
        v = _clan_full(c, uid)
        db.commit()
    _tell(who, f"{c['emblem']} <b>Ты исключён из клана</b>\n\nГлава «{_E(c['name'])}» исключил тебя.", ("Открыть игру", ""))
    return 200, {"ok": True, "clan": v}

def clan_admin_list(user):
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    with db_lock:
        out = []
        for cid, name, emb, leader, founder, created, xp in db.execute(
                "SELECT id, name, emblem, leader, founder, created, xp FROM clans ORDER BY created DESC LIMIT 500").fetchall():
            f = db.execute("SELECT name, username FROM players WHERE id=?", (founder,)).fetchone() or ("?", "")
            n, rating = _clan_sum(cid)
            out.append({"id": cid, "name": name, "emblem": emb, "founder": founder, "fname": f[0], "fuser": f[1] or "", "n": n,
                        "rating": rating, "created": created, "lv": clan_level(xp, n)})
        db.commit()
    return 200, {"ok": True, "clans": out}

def clan_admin_del(user, body):
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    return 200, {"ok": _clan_delete(str(body.get("id", ""))[:16])}

def _clan_delete(cid):
    with db_lock:
        c = _clan_row(cid)
        if not c:
            return False
        mem = [r[0] for r in db.execute("SELECT uid FROM clan_members WHERE clan=?", (cid,))]
        _clan_drop(cid)
        db.commit()
    log.warning("clan %s «%s» deleted by the owners", cid, c["name"])
    for m in mem:
        _tell(m, f"🏳 <b>Клан удалён</b>\n\nКлан «{_E(c['name'])}» удалён администрацией.", ("Открыть игру", ""))
    return True

# ---------------------------------------------------------------- CLAN WARS (v338)
# The leader of a clan challenges another clan; its leader accepts or declines within a day. On acceptance every member of both
# clans fights in one big hall, each clan from its own side (mb_engine.js «cw»: the arena's honest engine with teams), until one
# side has nobody left. A fighter: his class and path, the arena's default skills for them, and his strength (the game's own
# power of his hero) against the average of both clans. Prizes: the winners about 4/5 of a world boss's reward for their own level
# (sometimes an epic item), the losers a third without the item; each player is paid for his first war of a Moscow day only.
# The winning clan gets clan experience (once a day per clan).
CW_MIN, CW_TTL, CW_PER_DAY, CW_OUT = 3, 86400, 5, 3     # v416: 5 battles a clan a day — as many as are rewarded (CW_PAID_DAY)
db.execute("""CREATE TABLE IF NOT EXISTS clan_wars(id TEXT PRIMARY KEY, a TEXT, b TEXT, by_uid BIGINT, status TEXT, created REAL DEFAULT 0,
  done_at REAL DEFAULT 0, seed INTEGER DEFAULT 0, win INTEGER DEFAULT -1, result TEXT)""")
db.execute("CREATE INDEX IF NOT EXISTS clan_wars_a ON clan_wars(a)")
db.execute("CREATE INDEX IF NOT EXISTS clan_wars_b ON clan_wars(b)")
db.execute("CREATE TABLE IF NOT EXISTS cw_claims(pk TEXT PRIMARY KEY, uid BIGINT, war TEXT, reward TEXT, claimed INTEGER DEFAULT 0, ts REAL DEFAULT 0)")
db.execute("CREATE INDEX IF NOT EXISTS cw_claims_u ON cw_claims(uid)")
db.commit()

def _cw_expire():
    """Caller holds db_lock."""
    db.execute("UPDATE clan_wars SET status='expired' WHERE status='pending' AND created<?", (time.time() - CW_TTL,))

def _cw_brief(r, cid=None, uid=0):
    wid, a, b, by, st, cr, da, seed, win = r[:9]
    ca, cb = _clan_row(a) or {"name": "?", "emblem": "🏰"}, _clan_row(b) or {"name": "?", "emblem": "🏰"}
    def side(cid, c):
        n = _clan_sum(cid)[0] if c.get("id") else 0
        return {"id": cid, "name": c["name"], "emblem": c["emblem"], "n": n, "lv": clan_level(c.get("xp"), n) if c.get("id") else 0}   # v343: size and level
    v = {"id": wid, "a": side(a, ca), "b": side(b, cb),
         "status": st, "created": cr, "done": da, "win": win, "left": max(0, int(cr + CW_TTL - time.time())) if st == "pending" else 0}
    if cid:
        v["side"] = 0 if cid == a else 1 if cid == b else -1
    if st == "done" and r[9]:
        res = {}
        try:
            res = json.loads(r[9])
            v["n"] = [sum(1 for f in res["fighters"] if f[6] == 0), sum(1 for f in res["fighters"] if f[6] == 1)]
            v["alive"] = res.get("left", [0, 0])
        except (ValueError, KeyError, TypeError):
            pass
        if uid:
            c = db.execute("SELECT reward, claimed FROM cw_claims WHERE pk=?", (f"{uid}:{wid}",)).fetchone()
            if c:
                v["claim"] = 0 if c[1] else 1
            elif isinstance(res, dict) and any(isinstance(f, list) and len(f) > 7 and f[7] == uid for f in (res.get("fighters") or [])):
                v["nopay"] = 1   # v399: he fought, but the day's rewarded battles were already used up
    return v

def cw_list(user):
    uid = user["id"]
    with db_lock:
        _cw_expire()
        cid = _clan_of(uid)
        if not cid:
            db.commit()
            return 200, {"ok": True, "wars": []}
        rows = db.execute("""SELECT id, a, b, by_uid, status, created, done_at, seed, win, result FROM clan_wars WHERE (a=? OR b=?)
                             ORDER BY created DESC LIMIT 15""", (cid, cid)).fetchall()
        out = [_cw_brief(r, cid, uid) for r in rows if r[4] in ("pending", "done") or time.time() - r[5] < 86400]
        # v433: the day's count (accepted battles count too) and, on a challenge to us, whether the challenger has used his up
        for v in out:
            if v.get("status") == "pending" and v.get("side") == 1:
                v["them_day"] = 1 if _cw_today(v["a"]["id"]) >= CW_PER_DAY else 0
        today = _cw_today(cid)
        db.commit()
    return 200, {"ok": True, "wars": out, "min": CW_MIN, "per_day": CW_PER_DAY, "today": today}

def _cw_today(cid):
    d0 = q_day_start(q_day())
    return db.execute("SELECT COUNT(*) FROM clan_wars WHERE (a=? OR b=?) AND status='done' AND done_at>=?", (cid, cid, d0)).fetchone()[0]

def cw_challenge(user, body):
    uid = user["id"]
    if not rate_ok(uid, "cw"):
        return SLOW(uid, "cw")
    to = str(body.get("clan", ""))[:16]
    with db_lock:
        _cw_expire()
        cid = _clan_of(uid)
        c = _clan_row(cid) if cid else None
        if not c or c["leader"] != uid:
            return 200, {"ok": False, "reason": "leader"}
        t = _clan_row(to)
        if not t or t["id"] == cid:
            return 200, {"ok": False, "reason": "none"}
        if _clan_sum(cid)[0] < CW_MIN or _clan_sum(to)[0] < CW_MIN:
            return 200, {"ok": False, "reason": "few", "min": CW_MIN}
        if db.execute("SELECT 1 FROM clan_wars WHERE status='pending' AND ((a=? AND b=?) OR (a=? AND b=?))", (cid, to, to, cid)).fetchone():
            return 200, {"ok": False, "reason": "already"}
        if db.execute("SELECT COUNT(*) FROM clan_wars WHERE a=? AND status='pending'", (cid,)).fetchone()[0] >= CW_OUT:
            return 200, {"ok": False, "reason": "many"}
        if _cw_today(cid) >= CW_PER_DAY and uid not in ADMIN_IDS:
            return 200, {"ok": False, "reason": "day", "per_day": CW_PER_DAY}
        wid = secrets.token_hex(6)
        db.execute("INSERT INTO clan_wars(id, a, b, by_uid, status, created, seed) VALUES(?,?,?,?,?,?,?)",
                   (wid, cid, to, uid, "pending", time.time(), secrets.randbelow(2**31)))
        db.commit()
    _tell(t["leader"], f"⚔️ <b>Вызов на битву кланов!</b>\n\n{c['emblem']} <b>«{_E(c['name'])}»</b> против {t['emblem']} <b>«{_E(t['name'])}»</b>\n\n"
                       f"В бой выйдут все участники обоих кланов. Ответить можно в течение суток.", ("Ответить на вызов", "cw"))
    return 200, {"ok": True, "id": wid}

def _cw_fighter(uid, team):
    """Caller holds db_lock. One member as the war's engine wants him, or None without a hero."""
    sv = _save_of(uid)
    if not sv:
        return None
    cls = str(sv.get("cls", "knight"))
    if cls not in MB_CLASSES:
        cls = "knight"
    lv = as_int(sv.get("level"), 1, 100000)
    base, paths = MB_TREE.get(cls, MB_TREE["knight"])
    path = str(sv.get("path") or "")
    if path not in paths:
        path = next(iter(paths))
    late = lv >= 100
    p = db.execute("SELECT name FROM players WHERE id=?", (uid,)).fetchone()
    return {"uid": uid, "name": (p[0] if p and p[0] else "Игрок")[:24], "cls": cls, "path": path, "skills": mb_fill(cls, path, {}, late),
            "late": 1 if late else 0, "level": lv, "team": team, "kit": "leather" if lv < 60 else "steel" if lv < 150 else "guardian", "sv": sv}

def cw_answer(user, body):
    uid = user["id"]
    if not rate_ok(uid, "cw"):
        return SLOW(uid, "cw")
    wid, ok = str(body.get("id", ""))[:16], bool(body.get("ok"))
    with db_lock:
        _cw_expire()
        r = db.execute("SELECT a, b, status, seed FROM clan_wars WHERE id=?", (wid,)).fetchone()
        if not r:
            db.commit()
            return 200, {"ok": False, "reason": "none"}
        a, b, st, seed = r
        cb, ca = _clan_row(b), _clan_row(a)
        if not cb or cb["leader"] != uid:
            db.commit()
            return 200, {"ok": False, "reason": "leader"}
        if st != "pending" or not ca:
            db.commit()
            return 200, {"ok": False, "reason": st if st != "pending" else "none"}
        if not ok:
            db.execute("UPDATE clan_wars SET status='declined', done_at=? WHERE id=?", (time.time(), wid))
            db.commit()
            _tell(ca["leader"], f"🏳 <b>Вызов отклонён</b>\n\nКлан {cb['emblem']} «{_E(cb['name'])}» не принял битву.", ("Открыть клан", "clan"))
            return 200, {"ok": True, "status": "declined"}
        test = ca["leader"] in ADMIN_IDS or cb["leader"] in ADMIN_IDS or ca["leader"] <= BOT_UID0 or cb["leader"] <= BOT_UID0
        if not test and _cw_today(b) >= CW_PER_DAY:
            db.commit()
            return 200, {"ok": False, "reason": "day", "per_day": CW_PER_DAY}
        if not test and _cw_today(a) >= CW_PER_DAY:          # v433: say whose limit it is — the challenger's
            db.commit()
            return 200, {"ok": False, "reason": "day_them", "per_day": CW_PER_DAY, "name": ca["name"]}
        fs = []
        for team, cid in ((0, a), (1, b)):
            for (m,) in db.execute("SELECT uid FROM clan_members WHERE clan=?", (cid,)).fetchall():
                f = _cw_fighter(m, team)
                if f:
                    fs.append(f)
        if sum(1 for f in fs if f["team"] == 0) < CW_MIN or sum(1 for f in fs if f["team"] == 1) < CW_MIN:
            db.commit()
            return 200, {"ok": False, "reason": "few", "min": CW_MIN}
        if db.execute("UPDATE clan_wars SET status='running' WHERE id=? AND status='pending'", (wid,)).rowcount != 1:
            db.commit()
            return 200, {"ok": False, "reason": "none"}
        db.commit()
    # outside the lock: the heroes' strength and the battle itself
    st = engine({"mode": "stats", "saves": [f["sv"] for f in fs]})
    pw = [max(1.0, float((x or {}).get("power") or 1)) for x in ((st or {}).get("stats") or [])]
    if len(pw) != len(fs):
        pw = [1.0] * len(fs)
    avg = sum(pw) / len(pw)
    for f, p in zip(fs, pw):
        f["w"] = round(max(0.45, min(2.2, math.sqrt(p / avg))), 3)   # only if the engine can't weigh them itself
        f["pw"] = p
    q = {"mode": "cw", "seed": seed, "fighters": [{k: f[k] for k in ("cls", "path", "skills", "team", "w", "pw", "late", "level", "kit")} for f in fs]}
    res = None
    if NODE:
        try:
            p = subprocess.run([NODE, MB_ENGINE], input=json.dumps(q).encode(), capture_output=True, timeout=120)
            res = json.loads(p.stdout.decode() or "{}")
        except Exception as e:
            log.warning("clan war engine: %s", e)
    if not res or res.get("error") or res.get("win") not in (0, 1):
        log.warning("clan war %s failed: %s", wid, (res or {}).get("error"))
        with db_lock:
            db.execute("UPDATE clan_wars SET status='pending' WHERE id=?", (wid,))
            db.commit()
        return 200, {"ok": False, "reason": "engine"}
    for f, w in zip(fs, res.get("w") or []):
        f["w"] = w   # the weight the battle really used (the replay draws the same blows)
    win, now, day = res["win"], time.time(), q_day()
    names = [ca, cb]
    with db_lock:
        paid = []
        for i, f in enumerate(fs):
            # v399: up to CW_PAID_DAY rewarded battles a day per player (was only the first), wins and losses alike.
            # kv cwday:<uid>:<day> holds how many were paid today (an old value — a battle id — counts as one).
            k = f"cwday:{f['uid']}:{day}"
            kr = db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
            got = (int(kr[0]) if str(kr[0]).isdigit() and len(str(kr[0])) < 4 else 1) if kr else 0
            if got >= CW_PAID_DAY:
                paid.append(None)
                continue
            rw = dict((res.get("rw") or [{}] * len(fs))[i] or {})
            if f["team"] != win:
                rw = {"gold": rw.get("gold", 0) // 3, "xp": rw.get("xp", 0) // 3, "dust": rw.get("dust", 0) // 3, "core": max(1, rw.get("core", 0) // 3), "item": None}
            rw["win"] = 1 if f["team"] == win else 0
            db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (k, str(got + 1)))
            db.execute("INSERT INTO cw_claims(pk, uid, war, reward, claimed, ts) VALUES(?,?,?,?,0,?)", (f"{f['uid']}:{wid}", f["uid"], wid, json.dumps(rw), now))
            paid.append(rw)
        cxp = 0
        wc = names[win]["id"]
        if not db.execute("SELECT 1 FROM kv WHERE k=?", (f"cwxp:{wc}:{day}",)).fetchone():
            nl = sum(1 for f in fs if f["team"] != win)
            cxp = min(200, 50 + 10 * nl)
            db.execute("INSERT INTO kv(k, v) VALUES(?,?)", (f"cwxp:{wc}:{day}", wid))
            db.execute("UPDATE clans SET xp=xp+? WHERE id=?", (cxp, wc))
        left = [sum(1 for i, f in enumerate(fs) if f["team"] == t and res["alive"][i]) for t in (0, 1)]
        out = {"fighters": [[f["name"], f["cls"], f["path"], f["skills"], f["w"], f["kit"], f["team"], f["uid"], f["level"]] for f in fs],
               "log": res["log"], "end": res["end"], "kills": res["kills"], "alive": res["alive"], "left": left, "cxp": cxp, "seed": seed}
        db.execute("UPDATE clan_wars SET status='done', done_at=?, win=?, result=? WHERE id=?", (now, win, json.dumps(out), wid))
        db.commit()
    na, nb = sum(1 for x in fs if x["team"] == 0), sum(1 for x in fs if x["team"] == 1)
    for i, f in enumerate(fs):   # v344: no outcome here — it is for the replay
        txt = (f"⚔️ <b>Битва кланов состоялась!</b>\n\n"
               f"{ca['emblem']} <b>«{_E(ca['name'])}»</b> · {na} бойцов\nпротив\n{cb['emblem']} <b>«{_E(cb['name'])}»</b> · {nb} бойцов\n\n"
               "Посмотри бой — кто победил, узнаешь в конце.\n\n"
               + ("🎁 Награда ждёт в «Мир → Клан → Битвы кланов»." if paid[i] else "Награду за битвы кланов ты сегодня уже получил."))
        _tell(f["uid"], txt, ("▶ Смотреть битву", "cw"))
    with db_lock:
        r = db.execute("SELECT id, a, b, by_uid, status, created, done_at, seed, win, result FROM clan_wars WHERE id=?", (wid,)).fetchone()
        v = _cw_brief(r, b, uid)
        db.commit()
    return 200, {"ok": True, "status": "done", "war": v}

def cw_get(user, wid):
    uid = user["id"]
    with db_lock:
        r = db.execute("SELECT id, a, b, by_uid, status, created, done_at, seed, win, result FROM clan_wars WHERE id=?", (str(wid)[:16],)).fetchone()
        if not r or r[4] != "done":
            db.commit()
            return 404, {"ok": False, "reason": "none"}
        v = _cw_brief(r, _clan_of(uid), uid)
        try:
            v["res"] = json.loads(r[9])
        except ValueError:
            v["res"] = None
        db.commit()
    if v["res"]:
        v["me"] = next((i for i, f in enumerate(v["res"]["fighters"]) if f[7] == uid), -1)
    return 200, dict(v, ok=True)

CW_PAID_DAY = 5    # v399: rewarded clan battles per player per day

def cw_claim(user, body):
    uid, wid = user["id"], str(body.get("id", ""))[:16]
    with db_lock:
        r = db.execute("SELECT reward FROM cw_claims WHERE pk=?", (f"{uid}:{wid}",)).fetchone()
        if not r:
            return 200, {"ok": False, "reason": "none"}
        if db.execute("UPDATE cw_claims SET claimed=1 WHERE pk=? AND claimed=0", (f"{uid}:{wid}",)).rowcount != 1:
            db.commit()
            return 200, {"ok": False, "reason": "claimed"}
        try:
            rw = json.loads(r[0] or "{}")
        except ValueError:
            rw = {}
        _ecr_add(uid, g=as_int(rw.get("gold"), 0, 10**12), c=as_int(rw.get("core"), 0, 10**6), i=1 if rw.get("item") else 0,
                     x=as_int(rw.get("xp"), 0, 10**15), d=as_int(rw.get("dust"), 0, 10**12))
        db.commit()
    return 200, {"ok": True, "id": wid, "reward": rw}


# ---------------------------------------------------------------- v342: admin test bots for clan wars
# Bots are players with ids below BOT_UID0 (Telegram ids are positive): hidden from the tops (flagged), never messaged (can_pm 0),
# with a generated save (epic gear of their floor). Only the owners can make or remove them; the full wipe removes them with the saves.
BOT_UID0 = -900000000
BOT_CLASSES = ("knight", "mage", "necro", "gladiator", "samurai", "shaman", "executioner", "fairy", "pistoleer", "candle")

def _bot_make(n, lv):
    """Caller does NOT hold db_lock (the engine runs outside it). Returns the new bot ids."""
    with db_lock:
        lo = db.execute("SELECT MIN(id) FROM players WHERE id<=?", (BOT_UID0,)).fetchone()[0]
    start = (lo - 1) if lo else BOT_UID0
    specs = []
    for i in range(n):
        uid = start - i
        blv = max(1, int(lv * (0.75 + 0.5 * secrets.randbelow(1000) / 1000)))
        specs.append([uid, blv, BOT_CLASSES[secrets.randbelow(len(BOT_CLASSES))], secrets.randbelow(2)])
    r = engine({"mode": "mkbot", "specs": specs}) or {}
    bots = r.get("bots") or []
    now = time.time()
    ru = {"knight": "Рыцарь", "mage": "Маг", "necro": "Некромант", "gladiator": "Гладиатор", "samurai": "Самурай", "shaman": "Шаман",
          "executioner": "Палач", "fairy": "Фея", "pistoleer": "Пистольер", "candle": "Свечник"}
    out = []
    with db_lock:
        for b, (uid, blv, cls, _pi) in zip(bots, specs):
            sv = b["save"]
            db.execute("""INSERT OR REPLACE INTO players(id, name, username, cls, room, level, first_seen, updated, flagged, can_pm)
                          VALUES(?,?,?,?,?,?,?,?,1,0)""", (uid, f"🤖 {ru.get(cls, cls)} {abs(uid) % 1000}", None, cls, sv["maxCleared"], blv, now, now))
            db.execute("INSERT OR REPLACE INTO saves(uid, data, score, ts) VALUES(?,?,?,?)", (uid, json.dumps(sv), float(sv["maxCleared"]), now * 1000))
            out.append(uid)
        db.commit()
    return out

def admin_cwtest(user, body):
    uid = user["id"]
    if uid not in ADMIN_IDS:
        return 403, {"ok": False}
    op = str(body.get("op", "state"))
    n = as_int(body.get("n"), 1, 40)
    with db_lock:
        sv = _save_of(uid)
    lv = as_int(body.get("lv"), 1, 3000) if body.get("lv") else max(1, int((sv or {}).get("level") or 50))
    if op == "bots_clan":
        ids = _bot_make(max(3, n), lv)
        if not ids:
            return 200, {"ok": False, "reason": "engine"}
        with db_lock:
            cid = secrets.token_hex(4)
            nm = f"Боты №{db.execute('SELECT COUNT(*) FROM clans WHERE leader<=?', (BOT_UID0,)).fetchone()[0] + 1}"
            db.execute("INSERT INTO clans(id, name, lname, emblem, leader, founder, created, xp) VALUES(?,?,?,?,?,?,?,0)",
                       (cid, nm, nm.lower(), "🤖", ids[0], ids[0], time.time()))
            for b in ids:
                db.execute("INSERT OR REPLACE INTO clan_members(uid, clan, joined) VALUES(?,?,?)", (b, cid, time.time()))
            db.commit()
        return 200, {"ok": True, "msg": f"Клан «{nm}»: {len(ids)} ботов, уровень около {lv}"}
    if op == "bots_mine":
        with db_lock:
            cid = _clan_of(uid)
            if not cid:
                cid = secrets.token_hex(4)
                db.execute("INSERT INTO clans(id, name, lname, emblem, leader, founder, created, xp) VALUES(?,?,?,?,?,?,?,0)",
                           (cid, "Тест-клан", "тест-клан", "🧪", uid, uid, time.time()))
                db.execute("INSERT OR REPLACE INTO clan_members(uid, clan, joined) VALUES(?,?,?)", (uid, cid, time.time()))
                db.commit()
        ids = _bot_make(n, lv)
        with db_lock:
            for b in ids:
                db.execute("INSERT OR REPLACE INTO clan_members(uid, clan, joined) VALUES(?,?,?)", (b, cid, time.time()))
            db.commit()
        return 200, {"ok": True, "msg": f"В твой клан добавлено ботов: {len(ids)}"}
    if op in ("call", "fight"):
        to = str(body.get("clan", ""))[:16]
        with db_lock:
            mine = _clan_of(uid)
            t = _clan_row(to)
            if not mine or not t or t["leader"] > BOT_UID0 or mine == to:
                return 200, {"ok": False, "reason": "Нужен свой клан и клан ботов"}
            m = _clan_row(mine)
            if m["leader"] != uid:
                return 200, {"ok": False, "reason": "Ты не глава своего клана"}
            wid = secrets.token_hex(6)
            a, b, by = (to, mine, t["leader"]) if op == "call" else (mine, to, uid)
            db.execute("INSERT INTO clan_wars(id, a, b, by_uid, status, created, seed) VALUES(?,?,?,?,?,?,?)",
                       (wid, a, b, by, "pending", time.time(), secrets.randbelow(2**31)))
            db.commit()
        if op == "call":
            _tell(uid, f"⚔️ <b>Вызов на битву кланов!</b> (тест)\n\n🤖 <b>«{_E(t['name'])}»</b> вызывает твой клан.", ("Ответить на вызов", "cw"))
            return 200, {"ok": True, "msg": "Вызов от ботов создан — прими его в «Мир → Клан»", "id": wid}
        return cw_answer({"id": t["leader"]}, {"id": wid, "ok": 1})
    if op == "clear":
        with db_lock:
            bc = [r[0] for r in db.execute("SELECT id FROM clans WHERE leader<=?", (BOT_UID0,)).fetchall()]
            for c in bc:
                db.execute("DELETE FROM clan_wars WHERE a=? OR b=?", (c, c))
                db.execute("DELETE FROM clan_members WHERE clan=?", (c,))
                db.execute("DELETE FROM clans WHERE id=?", (c,))
            nb = db.execute("SELECT COUNT(*) FROM players WHERE id<=?", (BOT_UID0,)).fetchone()[0]
            for t in ("clan_members", "cw_claims"):
                db.execute(f"DELETE FROM {t} WHERE uid<=?", (BOT_UID0,))
            db.execute("DELETE FROM saves WHERE uid<=?", (BOT_UID0,))
            db.execute("DELETE FROM players WHERE id<=?", (BOT_UID0,))
            db.commit()
        return 200, {"ok": True, "msg": f"Удалено ботов: {nb}, кланов ботов: {len(bc)}"}
    with db_lock:
        cid = _clan_of(uid)
        c = _clan_row(cid) if cid else None
        mine = None
        if c:
            nm, nb = db.execute("SELECT COUNT(*), SUM(CASE WHEN uid<=? THEN 1 ELSE 0 END) FROM clan_members WHERE clan=?", (BOT_UID0, cid)).fetchone()
            mine = {"id": cid, "name": c["name"], "emblem": c["emblem"], "n": nm, "bots": nb or 0, "leader": c["leader"] == uid}
        bots = [{"id": r[0], "name": r[1], "n": r[2]} for r in db.execute(
            """SELECT c.id, c.name, (SELECT COUNT(*) FROM clan_members m WHERE m.clan=c.id) FROM clans c WHERE c.leader<=? ORDER BY c.created DESC LIMIT 10""",
            (BOT_UID0,)).fetchall()]
        total = db.execute("SELECT COUNT(*) FROM players WHERE id<=?", (BOT_UID0,)).fetchone()[0]
    return 200, {"ok": True, "mine": mine, "bot_clans": bots, "bots": total, "lv": lv}

def clan_callback(cq):
    """wp:cl:<id> — «Удалить клан» under the owners' message about a new clan."""
    me = (cq.get("from") or {}).get("id")
    m = cq.get("message") or {}
    if me not in ADMIN_IDS:
        tg_try("answerCallbackQuery", callback_query_id=cq["id"])
        return
    cid = (cq.get("data") or "").split(":", 2)[2]
    ok = _clan_delete(cid)
    tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Клан удалён" if ok else "Клана уже нет")
    if m:
        tg_try("editMessageText", chat_id=m["chat"]["id"], message_id=m["message_id"],
               text=(m.get("text") or "") + ("\n\n🗑 Удалён." if ok else "\n\n(клана уже нет)"))

def clans_command(msg):
    """«/статистика кланы» in the bot's private chat (owners only): every clan with its founder, newest first."""
    me = (msg.get("from") or {}).get("id")
    chat = msg.get("chat", {}).get("id")
    if me not in ADMIN_IDS:
        return
    _, v = clan_admin_list({"id": me})
    rows = v.get("clans") or []
    if not rows:
        tg_try("sendMessage", chat_id=chat, text="Кланов пока нет.")
        return
    for k in range(0, len(rows), 20):
        part = rows[k:k + 20]
        text = (f"🏰 Кланы: {len(rows)}\n\n" if k == 0 else "") + "\n".join(
            f"{x['emblem']} «{x['name']}» — {x['n']} чел., рейтинг {x['rating']}\n   создал {x['fname']}" + (f" @{x['fuser']}" if x["fuser"] else "") + f" (id {x['founder']})"
            for x in part)
        kb = {"inline_keyboard": [[{"text": f"🗑 {x['emblem']} {x['name']}"[:40], "callback_data": f"wp:cl:{x['id']}"}] for x in part]}
        tg_try("sendMessage", chat_id=chat, text=text, reply_markup=kb)
        time.sleep(0.1)


# ---------------------------------------------------------------- NFT: a very rare drop from a beaten tower boss
# The roll is made here, never on the phone. The owner hands the NFTs out himself: the player presses «Вывести»
# in «Мои награды», the bot tells the owners, they send the gift and press «Выдал» under that message.
db.execute("""CREATE TABLE IF NOT EXISTS nft_drops(id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER, name TEXT, room INTEGER,
              ts REAL, status TEXT DEFAULT 'new', req_ts REAL, done_ts REAL)""")
if "link" not in [c[1] for c in db.execute("PRAGMA table_info(nft_drops)")]:
    db.execute("ALTER TABLE nft_drops ADD COLUMN link TEXT")
db.commit()
NFT_RATE_DEFAULT = 0.01          # percent per beaten boss: one boss in 10 000
NFT_POOL_DEFAULT = ["NFT еБашни"]
NFT_FLOOR = 150                  # only bosses from this floor up can drop one (150, 200, 250…) — v302, was 250
NFT_GAP = 15                     # seconds between two counted bosses of one player (a boss fight is longer than that)
NFT_DAY_CAP = 300                # bosses a day that can roll at all
NFT_ST = {"new": "получено", "pending": "на выводе", "done": "выдано", "rejected": "отклонено"}

def _kv_get(k, dflt=None):
    r = db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return r[0] if r else dflt

def _kv_set(k, v):
    db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (k, str(v)))

# v384: at import, so it happens under server_postgres.py too (it does not run server.py's main block)
with db_lock:
    _bans()                      # the ban list in memory before the first request

# v385 W2: align the tower's record with the saves once, in the background, so the switch to a server-kept record can
# never drop anyone's floors. Also at import, for the same reason as the ban list above.
threading.Thread(target=_w2_backfill, daemon=True).start()

def _duel_warm():
    time.sleep(3)
    for _sl in DUELW.slots:      # both duel engines read the game page now, not on the first duel
        try:
            DUELW.call({"mode": "stats", "saves": []})
        except Exception as e:
            log.warning("duel warm: %s", e)
threading.Thread(target=_duel_warm, daemon=True).start()

def nft_rate():
    try:
        return max(0.0, min(100.0, float(_kv_get("nft:rate", NFT_RATE_DEFAULT))))
    except ValueError:
        return NFT_RATE_DEFAULT

def nft_cap():
    return as_int(_kv_get("nft:cap", NFT_DAY_CAP), 1, 10**6)

def nft_pool():
    try:
        p = json.loads(_kv_get("nft:pool", "null") or "null") or []
        return [str(x)[:300] for x in p if str(x).strip()] or NFT_POOL_DEFAULT
    except (ValueError, TypeError):
        return NFT_POOL_DEFAULT

def _nft_split(entry):
    """«Plush Pepe | https://t.me/nft/PlushPepe-1» → name and the gift's page (the link is optional)."""
    name, _, link = str(entry).partition("|")
    link = link.strip()
    return name.strip()[:60], (link if link.startswith("https://") else "")

# v304: the prize stock. The owner puts prizes in (/nft добавить), every win takes one at random out of it; an empty stock
# drops nothing until the owner adds more. The chance per boss stays as it is (/nft шанс), each roll is fully random.
def nft_stock():
    try:
        p = json.loads(_kv_get("nft:stock", "null") or "null") or []
        return [str(x)[:300] for x in p if str(x).strip()]
    except (ValueError, TypeError):
        return []

def _nft_stock_set(lst):
    _kv_set("nft:stock", json.dumps(lst, ensure_ascii=False))

def _nft_take():
    """Caller holds db_lock. One prize out of the stock at random, or None when it is empty."""
    st = nft_stock()
    if not st:
        return None
    e = st.pop(random.randrange(len(st)))
    _nft_stock_set(st)
    return e

def _nft_row(r):
    return {"id": r[0], "name": r[1], "room": r[2], "ts": int(r[3] * 1000), "status": r[4], "st": NFT_ST.get(r[4], r[4]), "link": r[5] or ""}

def _nft_list(uid):
    # v454: «id» is TEXT on the live PostgreSQL, so ORDER BY id sorts as text («10» before «9»); the list is short and is
    # ordered here by the real number instead. Newest first, as before.
    rows = list(db.execute("SELECT id, name, room, ts, status, link FROM nft_drops WHERE uid=?", (uid,)))
    rows.sort(key=lambda r: as_int(float(r[0] or 0), 0, 10**12), reverse=True)
    return [_nft_row(r) for r in rows]

def _admins_tell(text, markup=None):
    for a in ADMIN_IDS:
        tg_try("sendMessage", chat_id=a, text=text, parse_mode="HTML", disable_web_page_preview=True, **({"reply_markup": markup} if markup else {}))

def _who(uid):
    r = db.execute("SELECT name, username, room FROM players WHERE id=?", (uid,)).fetchone() or ("Игрок", None, 0)
    return f"{mention(uid, r[0], r[1])} (id <code>{int(uid)}</code>, этаж {r[2] or 0})"

def _nft_give(uid, room, why, pick=None):
    """Caller holds db_lock. Records one NFT and returns it."""
    name, link = pick or _nft_split(random.choice(nft_pool()))
    now = time.time()
    # v446: the number is set here, not left to the database — on the live PostgreSQL the old nft_drops table has no counter
    # for «id» (every prize failed with «null value in column id»), and lastrowid is not given there either. The caller
    # holds db_lock, so two prizes cannot take the same number.
    ids = [x[0] for x in db.execute("SELECT id FROM nft_drops").fetchall()]   # a few rows; whatever type the old column has
    nid = max([int(float(x)) for x in ids if str(x or "").replace(".", "", 1).isdigit()] or [0]) + 1
    db.execute("INSERT INTO nft_drops(id, uid, name, room, ts, link) VALUES(?,?,?,?,?,?)", (nid, uid, name, room, now, link))
    db.commit()
    who = _who(uid)
    threading.Thread(target=_admins_tell, args=(f"🎉 Выпало NFT «{html_esc(name)}» (#{nid})" + (f"\n{html_esc(link)}" if link else "") + f"\nИгрок: {who}\n{why}",), daemon=True).start()
    log.info("nft #%s %r to %s (%s)", nid, name, uid, why)
    return {"id": nid, "name": name, "room": room, "ts": int(now * 1000), "status": "new", "st": NFT_ST["new"], "link": link}

def nft_boss(user, body):
    """The game calls this after a tower boss from floor 150 is beaten for the first time on the climb (never from the farm)."""
    uid, room = user["id"], as_int(body.get("room"), 0, 10**7)
    if room < NFT_FLOOR or room % 50:
        return 200, {"ok": True, "nft": None}
    now = time.time()
    with db_lock:
        sv = _save_of(uid) or {}
        top = as_int(sv.get("maxCleared"), 0, 10**7)
        # only a boss beaten for the first time on the climb: each floor rolls once per player, ever (farming it again,
        # or starting over with «Новая игра», gives nothing), and it has to be the new record, not one far below it
        done = as_int(_kv_get(f"nftmax:{uid}", 0), 0, 10**7)
        if room > top or room < top // 50 * 50 or room <= done:
            return 200, {"ok": True, "nft": None}
        flagged = is_flagged(uid)
        last = float(_kv_get(f"nftlast:{uid}", 0) or 0)
        dk = f"nftn:{uid}:{q_day()}"
        n = as_int(_kv_get(dk, 0), 0, 10**9)
        if now - last < NFT_GAP or n >= nft_cap():
            return 200, {"ok": True, "nft": None}
        _kv_set(f"nftlast:{uid}", now)
        _kv_set(f"nftmax:{uid}", room)
        _kv_set(dk, n + 1)
        _kv_set("nft:rolls", as_int(_kv_get("nft:rolls", 0), 0, 10**12) + 1)
        db.commit()
        # v438: «/nft выдать ID» — the owner chose this player: his next boss that rolls at all drops a prize for sure
        fq = _kv_get(f"nfq:{uid}", "")
        forced = None
        if fq:
            try:
                forced = json.loads(fq) or {}
            except ValueError:
                forced = {}
        if forced is None and random.random() * 100 >= nft_rate():
            return 200, {"ok": True, "nft": None}
        entry = None
        if forced is not None:
            st = nft_stock()
            want = str(forced.get("pick") or "")
            if want and want in st:
                st.remove(want)
                _nft_stock_set(st)
                entry = want
            else:
                entry = _nft_take()
            if entry is not None:
                db.execute("DELETE FROM kv WHERE k=?", (f"nfq:{uid}",))
                got = _nft_give(uid, room, f"Босс {room} этажа · назначено командой /nft выдать", _nft_split(entry))
                return 200, {"ok": True, "nft": got}
        else:
            entry = _nft_take()
        if entry is None:
            # the roll hit, but no prizes are left this season
            _kv_set("nft:missed", as_int(_kv_get("nft:missed", 0), 0, 10**9) + 1)
            db.commit()
            return 200, {"ok": True, "nft": None}
        db.commit()
        if flagged:
            # the anticheat has this player marked: the owner decides, the player sees nothing until then (the prize is held)
            name, link = _nft_split(entry)
            tok = hashlib.sha1(f"{uid}:{now}".encode()).hexdigest()[:12]
            _kv_set(f"nfg:{tok}", json.dumps({"uid": uid, "room": room, "name": name, "link": link}, ensure_ascii=False))
            db.commit()
            who = _who(uid)
            kb = {"inline_keyboard": [[{"text": "✅ Выдать всё равно", "callback_data": f"nf:g:{tok}"}, {"text": "❌ Не выдавать", "callback_data": f"nf:x:{tok}"}]]}
            threading.Thread(target=_admins_tell, args=(f"⚠️ NFT «{html_esc(name)}» выбил игрок под античитом\nИгрок: {who}\nБосс {room} этажа\n\n"
                                                        "Пока он ничего не получил. Выдать?", kb), daemon=True).start()
            log.info("nft roll won by flagged %s: %r, waiting for the owner", uid, name)
            return 200, {"ok": True, "nft": None}
        got = _nft_give(uid, room, f"Босс {room} этажа", _nft_split(entry))
    return 200, {"ok": True, "nft": got}

def nft_mine(user):
    with db_lock:
        return 200, {"ok": True, "items": _nft_list(user["id"]), "rate": nft_rate()}

def nft_withdraw(user, body):
    uid, nid = user["id"], as_int(body.get("id"), 0, 10**12)
    with db_lock:
        # v454: «id» of app_nft_drops is TEXT on the live PostgreSQL (the table came from the bot's migration, not from our
        # CREATE), so a numeric parameter gave «operator does not exist: text = integer» and «Вывести» answered 500. The id is
        # compared as text — the very number here — which SQLite also matches against its INTEGER column by affinity.
        sid = str(nid)
        r = db.execute("SELECT name, status FROM nft_drops WHERE id=? AND uid=?", (sid, uid)).fetchone()
        if not r:
            return 404, {"ok": False, "reason": "not found"}
        if r[1] != "new":
            return 200, {"ok": True, "items": _nft_list(uid)}
        db.execute("UPDATE nft_drops SET status='pending', req_ts=? WHERE id=?", (time.time(), sid))
        db.commit()
        who = _who(uid)
        items = _nft_list(uid)
    kb = {"inline_keyboard": [[{"text": "✅ Выдал", "callback_data": f"nf:d:{nid}"}, {"text": "❌ Отклонить", "callback_data": f"nf:r:{nid}"}]]}
    threading.Thread(target=_admins_tell, args=(f"📤 Заявка на вывод NFT «{html_esc(r[0])}» (#{nid})\nИгрок: {who}\n\n"
                                                "Отправь подарок и нажми «Выдал» — игроку придёт уведомление.", kb), daemon=True).start()
    return 200, {"ok": True, "items": items}

def nft_callback(cq):
    """nf:d:<id> — the owner handed the NFT out, nf:r:<id> — refused. The player gets a message either way."""
    me = (cq.get("from") or {}).get("id")
    if me not in ADMIN_IDS:
        tg_try("answerCallbackQuery", callback_query_id=cq["id"])
        return
    parts = (cq.get("data") or "").split(":")
    if len(parts) == 3 and parts[1] in ("g", "x"):
        with db_lock:
            raw = _kv_get(f"nfg:{parts[2]}")
            if not raw:
                tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Уже решено")
                return
            db.execute("DELETE FROM kv WHERE k=?", (f"nfg:{parts[2]}",))
            d = json.loads(raw)
            got = _nft_give(d["uid"], d["room"], "Выдано вручную (игрок под античитом)", (d["name"], d.get("link") or "")) if parts[1] == "g" else None
            if not got:
                # not given: the prize goes back into the stock
                _nft_stock_set(nft_stock() + [d["name"] + (f" | {d['link']}" if d.get("link") else "")])
            db.commit()
            pm = db.execute("SELECT can_pm FROM players WHERE id=?", (d["uid"],)).fetchone()
        m = cq.get("message") or {}
        if m:
            tg_try("editMessageText", chat_id=m["chat"]["id"], message_id=m["message_id"], disable_web_page_preview=True,
                   text=(m.get("text") or "") + ("\n\n✅ Выдано" if got else "\n\n❌ Не выдано"))
        tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Выдано" if got else "Не выдаём")
        if got and pm and pm[0]:
            tg_try("sendMessage", chat_id=d["uid"], parse_mode="HTML", text=f"🎁 <b>С босса выпало NFT!</b>\n\n«{_E(got['name'])}» — твой.\n\nОткрой игру → «Задания» → «Мои награды» и нажми «Вывести».")
        return
    act, nid = (parts[1], as_int(parts[2], 0, 10**12)) if len(parts) == 3 else ("", 0)
    with db_lock:
        # v454: same reason as in nft_withdraw — the id of app_nft_drops is TEXT on the live base, compare it as text
        r = db.execute("SELECT uid, name, status FROM nft_drops WHERE id=?", (str(nid),)).fetchone()
        if not r or r[2] != "pending" or act not in ("d", "r"):
            tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Эта заявка уже закрыта")
            return
        st = "done" if act == "d" else "rejected"
        db.execute("UPDATE nft_drops SET status=?, done_ts=? WHERE id=?", (st, time.time(), str(nid)))
        db.commit()
        pm = db.execute("SELECT can_pm FROM players WHERE id=?", (r[0],)).fetchone()
    m = cq.get("message") or {}
    if m:
        tg_try("editMessageText", chat_id=m["chat"]["id"], message_id=m["message_id"], parse_mode="HTML", disable_web_page_preview=True,
               text=html_esc(m.get("text") or "") + ("\n\n✅ Выдано" if act == "d" else "\n\n❌ Отклонено"))
    tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Отмечено")
    if pm and pm[0]:
        txt = (f"🎁 <b>NFT отправлено!</b>\n\n«{_E(r[1])}» уже у тебя — проверь подарки в профиле Telegram." if act == "d"
               else f"❌ <b>Вывод NFT отклонён</b>\n\nЗаявка на «{_E(r[1])}» отклонена. Напиши в поддержку, если это ошибка.")
        tg_try("sendMessage", chat_id=r[0], text=txt, parse_mode="HTML")

def nft_command(msg):
    """/nft (or /нфт), owners only, in the bot's private chat: what dropped and to whom, and the settings.
       /nft шанс 0.01 — chance in percent per boss; /nft добавить A; B — prizes into the stock (each drops once);
       /nft призы — the stock; /nft убрать N; /nft тест — give yourself one (the stock is not touched)."""
    me = (msg.get("from") or {}).get("id")
    if me not in ADMIN_IDS:
        return
    chat = msg["chat"]["id"]
    args = (msg.get("text") or "").split(None, 1)
    rest = args[1].strip() if len(args) > 1 else ""
    low = rest.lower()
    with db_lock:
        if low.startswith(("шанс", "rate")):
            try:
                v = float(rest.split(None, 1)[1].replace(",", ".").rstrip("%"))
                _kv_set("nft:rate", max(0.0, min(100.0, v)))
                db.commit()
                return tg("sendMessage", chat_id=chat, text=f"Шанс NFT с босса: {nft_rate():g}% (1 на {round(100 / nft_rate()) if nft_rate() else '∞'} боссов)")
            except (IndexError, ValueError):
                r = nft_rate()
                return tg("sendMessage", chat_id=chat, text=f"Сейчас шанс: {r:g}% за босса (1 на {round(100 / r) if r else '∞'}).\nИзменить: /nft шанс 0.01")
        if low.startswith(("лимит", "cap")):
            try:
                _kv_set("nft:cap", max(1, int(rest.split(None, 1)[1])))
                db.commit()
                return tg("sendMessage", chat_id=chat, text=f"Лимит: {nft_cap()} боссов в день на игрока, дальше шанс не проверяется")
            except (IndexError, ValueError):
                return tg("sendMessage", chat_id=chat, text="Так: /nft лимит 300")
        if low.startswith(("добавить", "add")):
            names = [x.strip() for x in rest.split(None, 1)[1:][0].replace("\n", ";").split(";")] if len(rest.split(None, 1)) > 1 else []
            names = [x for x in names if x]
            if not names:
                return tg("sendMessage", chat_id=chat, text="Так: /nft добавить Plush Pepe | https://t.me/nft/PlushPepe-1\n"
                                                           "Несколько призов — через «;» или с новой строки. Каждый — один приз; два одинаковых = напиши дважды.")
            st = nft_stock() + names
            _nft_stock_set(st)
            db.commit()
            return tg("sendMessage", chat_id=chat, disable_web_page_preview=True, text=f"Добавил {len(names)}. Призов осталось разыграть: {len(st)}\n" + _stock_txt(st))
        if low.startswith(("убрать", "remove")):
            try:
                i = int(rest.split(None, 1)[1]) - 1
                st = nft_stock()
                gone = st.pop(i) if 0 <= i < len(st) else None
            except (IndexError, ValueError):
                gone, st = None, nft_stock()
            if gone is None:
                return tg("sendMessage", chat_id=chat, text="Так: /nft убрать 2 — номер из /nft призы")
            _nft_stock_set(st)
            db.commit()
            return tg("sendMessage", chat_id=chat, disable_web_page_preview=True, text=f"Убрал «{_nft_split(gone)[0]}». Осталось: {len(st)}\n" + _stock_txt(st))
        if low.startswith(("список", "pool")) and len(rest.split(None, 1)) > 1:
            # v305: «/nft список A; B; C» (the old habit) — the prizes become exactly these
            st = [x.strip() for x in rest.split(None, 1)[1].replace("\n", ";").split(";") if x.strip()]
            _nft_stock_set(st)
            db.commit()
            return tg("sendMessage", chat_id=chat, disable_web_page_preview=True, text=f"Призы на сезон теперь такие ({len(st)}), каждый выпадет один раз:\n" + _stock_txt(st)
                      + "\n\nДобавить ещё, не трогая эти: /nft добавить Имя")
        if low.startswith(("призы", "склад", "список", "pool", "stock")):
            st = nft_stock()
            return tg("sendMessage", chat_id=chat, disable_web_page_preview=True, text=f"Призов осталось разыграть: {len(st)}\n" + _stock_txt(st))
        if low.startswith(("выдать", "give")):
            # v438: /nft выдать ID [N] — this player's next boss (from floor 150, first time on the climb) drops a prize for
            # sure: prize N from /nft призы, or a random one. The stock is not touched until then.
            parts = rest.split()
            try:
                tid = int(parts[1])
            except (IndexError, ValueError):
                return tg("sendMessage", chat_id=chat, text="Так: /nft выдать 313686135 — следующий босс этого игрока (с 150 этажа, впервые на подъёме) точно даст приз.\n"
                                                           "/nft выдать 313686135 3 — именно приз №3 из /nft призы.\n/nft отменить 313686135 — снять.")
            if not db.execute("SELECT 1 FROM players WHERE id=?", (tid,)).fetchone():
                return tg("sendMessage", chat_id=chat, text=f"Игрока с id {tid} нет в игре.")
            st = nft_stock()
            pick = ""
            if len(parts) > 2:
                try:
                    i = int(parts[2]) - 1
                    pick = st[i] if 0 <= i < len(st) else None
                except ValueError:
                    pick = None
                if pick is None:
                    return tg("sendMessage", chat_id=chat, text="Нет такого номера в /nft призы.")
            if not st:
                return tg("sendMessage", chat_id=chat, text="Призов не осталось — сначала /nft добавить Имя | ссылка")
            _kv_set(f"nfq:{tid}", json.dumps({"pick": pick, "t": int(time.time()), "by": me}, ensure_ascii=False))
            db.commit()
            r = db.execute("SELECT room FROM players WHERE id=?", (tid,)).fetchone()
            fl = as_int(r[0] if r else 0, 0, 10**7)
            nxt = max(NFT_FLOOR, (fl // 50 + 1) * 50)
            return tg("sendMessage", chat_id=chat, parse_mode="HTML", disable_web_page_preview=True,
                      text=f"Готово: {_who(tid)}\nПриз: {html_esc(_nft_split(pick)[0]) if pick else 'случайный из запаса'}\n"
                           f"Выпадет на его следующем боссе — ближайший {nxt} этаж (если он его ещё не проходил на подъёме).\n"
                           f"Для игрока это будет обычное выпадение. Снять: /nft отменить {tid}")
        if low.startswith(("отменить", "cancel")):
            try:
                tid = int(rest.split()[1])
            except (IndexError, ValueError):
                return tg("sendMessage", chat_id=chat, text="Так: /nft отменить 313686135")
            had = _kv_get(f"nfq:{tid}", "")
            db.execute("DELETE FROM kv WHERE k=?", (f"nfq:{tid}",))
            db.commit()
            return tg("sendMessage", chat_id=chat, text="Снял." if had else "У этого игрока ничего не назначено.")
        if low.startswith(("тест", "test")):
            got = _nft_give(me, 0, "Тестовая выдача командой /nft тест")
            return tg("sendMessage", chat_id=chat, text=f"Выдал тебе тестовое NFT «{got['name']}» (#{got['id']}). Открой игру → Задания → «Мои награды».")
        # v454: the two «name» columns must not share a name — psycopg2's RealDictCursor keeps one key per name, so a row
        # came back with 7 values instead of 8 and the report died with «/nft: tuple index out of range» (and showed the
        # player's name in place of the prize's). Aliased, the positions stay: 2 the prize, 6 the player, 7 the username.
        rows = db.execute("""SELECT d.id, d.uid, d.name, d.room, d.ts, d.status, p.name AS p_name, p.username AS p_username FROM nft_drops d
                             LEFT JOIN players p ON p.id=d.uid ORDER BY d.id DESC""").fetchall()
        rolls = as_int(_kv_get("nft:rolls", 0), 0, 10**12)
        queued = [(int(k[4:]), v) for k, v in db.execute("SELECT k, v FROM kv WHERE k LIKE 'nfq:%'").fetchall() if k[4:].isdigit()]
        queued_txt = ""
        for q_uid, q_v in queued:
            try:
                q_pick = (json.loads(q_v) or {}).get("pick") or ""
            except ValueError:
                q_pick = ""
            queued_txt += f"\n• {_who(q_uid)} — {html_esc(_nft_split(q_pick)[0]) if q_pick else 'случайный'}"
        rate, stock, missed = nft_rate(), nft_stock(), as_int(_kv_get("nft:missed", 0), 0, 10**9)
    when = lambda t: time.strftime("%d.%m %H:%M", time.gmtime(t + AC_TZ * 3600)) if t else "—"
    by_name, by_st = {}, {}
    for r in rows:
        by_name[r[2]] = by_name.get(r[2], 0) + 1
        by_st[r[5]] = by_st.get(r[5], 0) + 1
    head = (f"💎 <b>NFT с боссов</b>\n\nШанс: {rate:g}% за босса с {NFT_FLOOR} этажа (1 на {round(100 / rate) if rate else '∞'})\n"
            f"Призов осталось разыграть: <b>{len(stock)}</b>" + (" ⚠️ пусто — ничего не выпадет, добавь: /nft добавить" if not stock else "") + "\n"
            + html_esc(_stock_txt(stock)) + f"\nБоссов с бросками: {rolls} · лимит {nft_cap()} в день на игрока"
            + (f"\nШанс срабатывал, когда призов не было: {missed}" if missed else "") + "\n\n"
            f"Выпало всего: <b>{sum(1 for r in rows if r[3])}</b>" + (f" (и тестовых: {sum(1 for r in rows if not r[3])})" if any(not r[3] for r in rows) else "") + "\n"
            + ("".join(f"• {html_esc(k)}: {v}\n" for k, v in sorted(by_name.items(), key=lambda x: -x[1])) if rows else "")
            + f"\nЖдут вывода: <b>{by_st.get('pending', 0)}</b> · выдано: {by_st.get('done', 0)} · не выведено: {by_st.get('new', 0)}"
            + (f" · отклонено: {by_st['rejected']}" if by_st.get("rejected") else "")
            + (f"\n\nНазначено командой (выпадет на следующем боссе):{queued_txt}" if queued_txt else ""))
    # room 0 is what «/nft тест» gives: no boss behind it
    where = lambda room: f"с босса {room} этажа" if room else "тестовая выдача"
    lines = [f"#{r[0]} {html_esc(r[2])} — {mention(r[1], r[6], r[7])}, {where(r[3])}, {when(r[4])} · {NFT_ST.get(r[5], r[5])}" for r in rows[:40]]
    tail = ("\n\nПоследние:\n" + "\n".join(lines)) if lines else ""
    tail += "\n\nНастройки:\n/nft добавить Имя | ссылка — положить приз (можно несколько через «;»)\n/nft список Имя1; Имя2 — заменить все призы этими\n/nft призы — что осталось\n/nft убрать 2 — убрать приз по номеру\n/nft шанс 0.01\n/nft лимит 300\n/nft выдать ID — следующий босс игрока точно даст приз (ID N — приз №N)\n/nft отменить ID\n/nft тест — выдать себе для проверки (призы не трогает)"
    text = head + tail
    for i in range(0, len(text), 3900):
        tg("sendMessage", chat_id=chat, text=text[i:i + 3900], parse_mode="HTML", disable_web_page_preview=True)

def _stock_txt(st):
    return "\n".join(f"{i + 1}. " + (lambda n, l: n + (f" — {l}" if l else ""))(*_nft_split(x)) for i, x in enumerate(st)) if st else "(пусто)"

def nft_stats_line():
    """One line for /статистика. Caller holds db_lock."""
    # SUM(status='pending') is SQLite-only: under PostgreSQL the comparison is BOOLEAN and sum() has no such overload
    n = db.execute("SELECT COUNT(*), SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) FROM nft_drops").fetchone()
    return f"NFT: выпало {n[0] or 0}, ждут вывода {n[1] or 0} (подробно: /nft)"

# ---------------------------------------------------------------- http
BOT_USERNAME = ""
BOT_ID = 0

# ---- brotli for the game page (v196): Python has no brotli of its own, Node (already here for duels) does it once per version
_br_cache, _br_busy, _br_lock = {}, set(), threading.Lock()
_BR_JS = ("const z=require('zlib');const b=[];process.stdin.on('data',d=>b.push(d));process.stdin.on('end',()=>"
          "process.stdout.write(z.brotliCompressSync(Buffer.concat(b),{params:{[z.constants.BROTLI_PARAM_QUALITY]:11}})))")
def _br_make(raw, key):
    try:
        r = subprocess.run(["node", "-e", _BR_JS], input=raw, capture_output=True, timeout=60)
        if r.returncode == 0 and r.stdout:
            with _br_lock:
                if len(_br_cache) > 20:
                    _br_cache.clear()
                _br_cache[key] = r.stdout
    except Exception as e:
        log.info("brotli: %s", e)
    finally:
        with _br_lock:
            _br_busy.discard(key)

def brotli_of(raw, key):
    """The brotli copy if it is ready; otherwise start making it in the background and answer plain (Caddy gzips that) this time."""
    with _br_lock:
        if key in _br_cache:
            return _br_cache[key]
        if key in _br_busy:
            return None
        _br_busy.add(key)
    threading.Thread(target=_br_make, args=(raw, key), daemon=True).start()
    return None

# ---------------------------------------------------------------- МАССОВАЯ БОЙНЯ (v256)
# A chat giveaway shown as one big automatic battle. The server decides everything that matters:
#   * who may join (chat member, channel subscription, N NFT gifts in the profile),
#   * the draw: secrets.SystemRandom shuffles the fighters once; the last one in that order wins (1/N each),
#   * who kills whom: mb_engine.js runs the game's own battle simulation (Node.js) with that order,
#   * the clock: every client gets the same start time and the same death log, and draws the battle with its own camera.
# The log is handed out at most MB_LOOKAHEAD seconds ahead of the battle, so nobody learns the winner early.
# The draw (order, seed) and a SHA-256 of the whole protocol are stored before the battle; a restart changes nothing.
import secrets, math, re, zlib, struct
RL.update({"mbjoin": (6, 60), "mbfighter": (40, 60)})
MB_MAX = 500
MB_PTS = 15
MB_SKPTS = 20             # v263: 20 points to spend (the tree is still level 30's)
# the class's skills a level-15 hero can take: base skills and, per path, its nodes open by level 15 (must match the game)
MB_TREE = {
    "knight":    (("bash", "guard", "holy_blade", "bastion"), {"guardian": ("p_bulwark", "p_ironskin", "p_faithwall"), "crusader": ("p_judgement", "p_zeal", "p_wrath")}),
    "mage":      (("m_bolt", "m_wave", "m_comet", "m_mind"), {"pyro": ("p_flamewave", "p_ignite", "p_inferno"), "cryo": ("p_icelance", "p_frostbite", "p_tide")}),
    "necro":     (("raise_dead", "bone_spear", "life_drain", "dark_pact"), {"bonelord": ("p_bonearmy", "p_gravepower", "p_legion"), "plague": ("p_plaguecloud", "p_rot", "p_pestilence")}),
    "gladiator": (("energy_wave", "cross_wave", "blade_dance", "crowd"), {"arena": ("p_dualstrike", "p_crowdroar", "p_champion"), "energyblade": ("p_energystorm", "p_resonance", "p_overload")}),
    "samurai":   (("k_iai", "k_cres", "k_flurry", "k_breath"), {"thunder": ("p_k_god", "p_k_static", "p_k_flash"), "moon": ("p_k_wave", "p_k_bleed", "p_k_eclipse")}),
    "shaman":    (("sh_thunder", "sh_rage", "sh_life", "sh_voice"), {"storm": ("p_sh_storm", "p_sh_fast", "p_sh_chain"), "keeper": ("p_sh_spirit", "p_sh_wood", "p_sh_roots")}),
    "executioner": (("x_verdict", "x_exec", "x_block", "x_harvest"), {"inquisitor": ("p_x_brand", "p_x_fire", "p_x_judge"), "reaper": ("p_x_wide", "p_x_terror", "p_x_grave")}),
    "fairy":     (("f_pollen", "f_bloom", "f_sleep", "f_flutter"), {"spring": ("p_f_vines", "p_f_thorns", "p_f_dew"), "night": ("p_f_dark", "p_f_venom", "p_f_swarm")}),
    "pistoleer": (("pg_twin", "pg_fan", "pg_fuse", "pg_drum"), {"duel": ("pp_quick", "pp_eye", "pp_cold"), "demo": ("pp_bomb", "pp_powder", "pp_fire")}),
    "candle":    (("c_spark", "c_melt", "c_shell", "c_wick"), {"torch": ("pc_ignite", "pc_pool", "pc_heat"), "wax": ("pw_double", "pw_sticky", "pw_thick")}),
}
MB_SKMAX = 5
MB_SKMAX3 = {"p_faithwall", "p_wrath", "p_inferno", "p_tide", "p_legion", "p_pestilence", "p_champion", "p_overload", "p_k_flash", "p_k_eclipse", "p_sh_chain", "p_sh_roots", "p_x_judge", "p_x_grave", "p_f_dew", "p_f_swarm", "pp_cold", "pp_fire", "pc_heat", "pw_thick"}   # the third path skills: up to 3
mb_skmax = lambda k: 3 if k in MB_SKMAX3 else MB_SKMAX
# v290: a massacre «with late skills» (the organizer's choice): each fighter may also take one late active (g) and one
# late passive (p) of his class (and path, where they belong to one), up to 5 each, and gets MB_SKPTS_LATE points.
MB_SKPTS_LATE = 20   # v293: 20 with the late skills too
MB_LATE = {"knight": {"g": {"L_k_judgement": "", "L_k_oath": ""}, "p": {"L_k_laststand": "", "L_k_wrath": ""}},
           "mage": {"g": {"L_m_rain": "pyro", "L_m_nova": "pyro", "L_m_zero": "cryo", "L_m_tsunami": "cryo"},
                    "p": {"L_m_phoenix": "pyro", "L_m_heart": "pyro", "L_m_perma": "cryo", "L_m_iceheart": "cryo"}},
           "necro": {"g": {"L_n_army": "", "L_n_plague": ""}, "p": {"L_n_souls": "", "L_n_golem": ""}},
           "gladiator": {"g": {"L_gl_fury": "", "L_gl_crush": ""}, "p": {"L_gl_thirst": "", "L_gl_streak": ""}},
           "samurai": {"g": {"L_k_raijin": "thunder", "L_k_seven": "thunder", "L_k_bloodmoon": "moon", "L_k_moonrain": "moon"},
                       "p": {"L_k_body": "thunder", "L_k_over": "thunder", "L_k_lunar": "moon", "L_k_last": "moon"}},
           "shaman": {"g": {"L_sh_circle": ""}, "p": {"L_sh_earth": ""}},
           "executioner": {"g": {"L_x_word": ""}, "p": {"L_x_weight": ""}},
           "fairy": {"g": {"L_f_garden": ""}, "p": {"L_f_nectar": ""}},
           "pistoleer": {"g": {"L_p_noon": "", "L_p_dead": ""}, "p": {"L_p_hot": "", "L_p_sixth": ""}},
           "candle": {"g": {"L_c_hundred": ""}, "p": {"L_c_undying": ""}}}
# v290: the fighter's kit — how he looks and a small push in the weighted draw (the game never shows the numbers)
MB_KITS = ("leather", "steel", "guardian")    # v291: the organizer picks one for everyone

def mb_late_ok(cls, path):
    L = MB_LATE.get(cls, {})
    return {k: slot for slot in ("g", "p") for k, lp in L.get(slot, {}).items() if lp in ("", path)}

def mb_build_ok(cls, path, skills, late=False):
    """The build's skills, cleaned: only this class's and this path's, each 0…5, MB_SKPTS points at most. None when it can't be fixed."""
    base, paths = MB_TREE.get(cls, MB_TREE["knight"])
    if path not in paths:
        path = next(iter(paths))
    allowed = set(base) | set(paths[path])
    lates = mb_late_ok(cls, path) if late else {}
    out, slots = {}, set()
    for k, v in (skills or {}).items():
        if k in allowed or k in lates:
            v = int(v)
            if v < 0 or v > mb_skmax(k):
                return None
            if v:
                if k in lates:
                    if lates[k] in slots:          # one late skill per slot
                        return None
                    slots.add(lates[k])
                out[k] = v
    if sum(out.values()) > (MB_SKPTS_LATE if late else MB_SKPTS):
        return None
    return path, out
def mb_fill(cls, path, skills, late=False):
    """Points left unspent go round the skills in order: they only change how the fighter fights on the map."""
    base, paths = MB_TREE.get(cls, MB_TREE["knight"])
    order = list(base) + list(paths[path])
    left, i = (MB_SKPTS_LATE if late else MB_SKPTS) - sum(skills.values()), 0
    while left > 0 and i < 400:
        k = order[i % len(order)]
        if skills.get(k, 0) < mb_skmax(k):
            skills[k] = skills.get(k, 0) + 1
            left -= 1
        i += 1
    return skills
MB_CLASSES = ("knight", "mage", "necro", "gladiator", "samurai", "shaman", "executioner", "fairy", "pistoleer", "candle")   # must match L.CLASS_ORDER in the game
MB_LOOKAHEAD = 12.0
MB_LEAD_IN = 12.0          # seconds between the draw and the first blow: clients load the battle
MB_ENGINE = os.path.join(HERE, "mb_engine.js")
MB_REG_MIN = (2, 5, 10, 15, 30, 60, 120, 360, 720, 1440)
MB_DELAY_MIN = (0, 1, 2, 5, 10, 15, 30, 60)
MB_TZ = 3 * 3600           # times in the chat are written in Moscow time, like the rest of the game
_mb_rng = secrets.SystemRandom()
# Telegram ids are BIGINT and times REAL DEFAULT 0 (→ DOUBLE PRECISION): the same tables work in SQLite and in PostgreSQL (db_adapter)
db.execute("""CREATE TABLE IF NOT EXISTS mb_games(id TEXT PRIMARY KEY, chat_id BIGINT, chat_title TEXT, by_uid BIGINT, title TEXT,
  prize TEXT, conds TEXT, max_n INTEGER DEFAULT 500, created REAL DEFAULT 0, reg_ends REAL DEFAULT 0, plan_at REAL DEFAULT 0,
  start_at REAL DEFAULT 0, status TEXT, n INTEGER DEFAULT 0, seed INTEGER DEFAULT 0, ord TEXT, log TEXT, hash TEXT, proto TEXT,
  winner BIGINT DEFAULT 0, post_mid BIGINT DEFAULT 0, posted INTEGER DEFAULT 0, pend INTEGER DEFAULT 0, last_post REAL DEFAULT 0,
  last_edit REAL DEFAULT 0, last_n INTEGER DEFAULT 0, finished REAL DEFAULT 0, flags TEXT)""")
db.execute("""CREATE TABLE IF NOT EXISTS mb_players(pk TEXT PRIMARY KEY, gid TEXT, uid BIGINT, name TEXT, username TEXT, cls TEXT,
  stats TEXT, joined REAL DEFAULT 0)""")
db.execute("CREATE INDEX IF NOT EXISTS mb_players_gid ON mb_players(gid)")
db.execute("CREATE TABLE IF NOT EXISTS mb_msgs(pk TEXT PRIMARY KEY, chat_id BIGINT, uid BIGINT, n INTEGER DEFAULT 0)")
db.execute("CREATE TABLE IF NOT EXISTS mb_seen(pk TEXT PRIMARY KEY, ts BIGINT)")
# The existing deduplication history lasts three days, longer than the longest
# registration (24 hours). Older rows have no author and cannot affect new games.
_mb_seen_cols = {r[1] for r in db.execute("PRAGMA table_info(mb_seen)")}
if "actor" not in _mb_seen_cols:
    db.execute("ALTER TABLE mb_seen ADD COLUMN actor TEXT")
if "mid" not in _mb_seen_cols:
    db.execute("ALTER TABLE mb_seen ADD COLUMN mid BIGINT")
db.execute("CREATE INDEX IF NOT EXISTS mb_seen_actor_ts ON mb_seen(actor,ts)")
db.execute("CREATE INDEX IF NOT EXISTS mb_seen_ts ON mb_seen(ts)")
db.commit()

def mb_duration(n):
    """Mirror of mbDuration in the game: 2 → 2:00, 30 → 4:00, 500 → 5:30."""
    if n <= 2:
        return 120
    if n < 30:
        return round(120 + 120 * math.log(n / 2) / math.log(15))
    return round(240 + 90 * min(1, math.log(n / 30) / math.log(500 / 30)))

def mb_timeline(n):
    """Mirror of mbTimeline: T[k] is when the k-th death is due (seconds from the first blow)."""
    D, deaths = mb_duration(n), n - 1
    if deaths <= 0:
        return 0, []
    T = [0.0] * deaths
    fin = D if n <= 2 else min(40, D * 0.12)
    T[deaths - 1] = D
    spot = min(deaths - 1, 9)
    mass = deaths - 1 - spot
    spot_end = D - fin
    spot_start = max(D * 0.7, spot_end - spot * 14) if mass else D * 0.25
    step = (spot_end - spot_start) / spot if spot else 0
    for i in range(spot):
        T[mass + i] = spot_start + step * (i + 0.5)
    a, b = 6, max(7, spot_start - 4)
    for k in range(mass):
        q = (k + 1) / mass
        u = 1 - (1 - q) ** (1 / 2.2)
        T[k] = a + u * (b - a)
    return D, T

def mb_msk(ts):
    return time.strftime("%H:%M", time.gmtime(ts + MB_TZ))

def _mb_row(gid):
    r = db.execute("SELECT id, chat_id, chat_title, by_uid, title, prize, conds, max_n, created, reg_ends, plan_at, start_at, status, n, "
                   "seed, ord, log, hash, proto, winner, post_mid, posted, pend, last_post, last_edit, last_n, finished, flags "
                   "FROM mb_games WHERE id=?", (gid,)).fetchone()
    if not r:
        return None
    keys = ("id", "chat_id", "chat_title", "by_uid", "title", "prize", "conds", "max_n", "created", "reg_ends", "plan_at", "start_at",
            "status", "n", "seed", "ord", "log", "hash", "proto", "winner", "post_mid", "posted", "pend", "last_post", "last_edit",
            "last_n", "finished", "flags")
    g = dict(zip(keys, r))
    g["conds"] = json.loads(g["conds"] or "{}")
    g["flags"] = json.loads(g["flags"] or "{}")
    return g

def _mb_count(gid):
    return db.execute("SELECT COUNT(*) FROM mb_players WHERE gid=?", (gid,)).fetchone()[0]

def mb_clean_gid(v):
    v = str(v or "")
    return v if re.fullmatch(r"[a-f0-9]{10}", v) else ""

# ---- counting messages: every message the bot sees in a group adds one (needs privacy mode off, or the bot as admin)
# ---- the chats the bot sits in: whoever is in such a chat can start a massacre there from the game, for stars
db.execute("CREATE TABLE IF NOT EXISTS mb_chats(chat_id BIGINT PRIMARY KEY, title TEXT, username TEXT, admin INTEGER, ts REAL DEFAULT 0)")
db.commit()
_mb_seen, _mb_cache_bot, _mb_cache_mem = {}, {}, {}
MB_PRICE_DEFAULT = 35

def mb_price():
    r = db.execute("SELECT v FROM kv WHERE k='mb_price'").fetchone()
    try:
        return max(0, int(r[0])) if r else MB_PRICE_DEFAULT
    except (TypeError, ValueError):
        return MB_PRICE_DEFAULT

def mb_price_set(user, body):
    """Owners: the price of a massacre in stars (0 — free)."""
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    try:
        n = int(body.get("price"))
    except (TypeError, ValueError):
        return 400, {"ok": False, "reason": "число"}
    if not 0 <= n <= 100000:
        return 400, {"ok": False, "reason": "от 0 до 100000"}
    with db_lock:
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES('mb_price', ?)", (str(n),))
        db.commit()
    log.info("massacre price set by %s: %s", user["id"], n)
    return 200, {"ok": True, "price": n}

def mb_chat_seen(chat, admin=None):
    """A group the bot is in (a message, a command, a change of its rights). admin: True/False when known, None — unknown."""
    if chat.get("type") not in ("group", "supergroup") or not chat.get("id"):
        return
    cid, now = chat["id"], time.time()
    if admin is None and now - _mb_seen.get(cid, 0) < 300:
        return
    _mb_seen[cid] = now
    with db_lock:
        old = db.execute("SELECT admin FROM mb_chats WHERE chat_id=?", (cid,)).fetchone()
        adm = (1 if admin else 0) if admin is not None else (old[0] if old else None)
        db.execute("INSERT OR REPLACE INTO mb_chats(chat_id, title, username, admin, ts) VALUES(?,?,?,?,?)",
                   (cid, chat.get("title") or "", chat.get("username") or "", adm, now))
        db.commit()
    if admin is not None:
        _mb_cache_bot.pop(cid, None)

def mb_count_msg(msg):          # the hook in handle_update: every group message tells us the bot is in that chat
    mb_chat_seen(msg.get("chat") or {})

_mb_bot_rights0 = bot_rights
def bot_rights(upd):
    """my_chat_member: the bot's rights in a group changed — remember whether it can run a massacre there."""
    ch, new = upd.get("chat") or {}, upd.get("new_chat_member") or {}
    st = new.get("status")
    if st in ("left", "kicked"):
        with db_lock:
            db.execute("DELETE FROM mb_chats WHERE chat_id=?", (ch.get("id"),))
            db.commit()
        _mb_cache_bot.pop(ch.get("id"), None)
    else:
        mb_chat_seen(ch, admin=st == "administrator")
    _mb_bot_rights0(upd)

def mb_bot_admin(cid):
    """Is the bot an admin of this chat? Asked of Telegram, kept 5 minutes."""
    c = _mb_cache_bot.get(cid)
    if c and time.time() - c[1] < 300:
        return c[0]
    r = tg_try("getChatMember", chat_id=cid, user_id=BOT_ID) if BOT_ID else {"ok": False}
    ok = r.get("ok") and (r.get("result") or {}).get("status") == "administrator"
    _mb_cache_bot[cid] = (ok, time.time())
    if r.get("ok") or "chat not found" in str(r.get("description", "")).lower() or "kicked" in str(r.get("description", "")).lower():
        with db_lock:
            if ok:
                db.execute("UPDATE mb_chats SET admin=1 WHERE chat_id=?", (cid,))
            else:
                db.execute("DELETE FROM mb_chats WHERE chat_id=?", (cid,)) if not r.get("ok") else db.execute("UPDATE mb_chats SET admin=0 WHERE chat_id=?", (cid,))
            db.commit()
    return ok

def mb_in_chat(cid, uid):
    """Is the player in this chat? Kept 5 minutes."""
    k = (cid, uid)
    c = _mb_cache_mem.get(k)
    if c and time.time() - c[1] < 300:
        return c[0]
    r = tg_try("getChatMember", chat_id=cid, user_id=uid)
    res = r.get("result") or {}
    ok = bool(r.get("ok")) and (res.get("status") in ("creator", "administrator", "member") or (res.get("status") == "restricted" and res.get("is_member")))
    _mb_cache_mem[k] = (ok, time.time())
    return ok

_mb_seed_at = [0]
def mb_seed_chats():
    """The chats where the boss was ever called are chats the bot sits in: they join the list too. Where the main bot relays only
    some updates to the game (a separate poller), group messages never reach us — this is how those chats are found."""
    if time.time() - _mb_seed_at[0] < 600:
        return
    _mb_seed_at[0] = time.time()
    try:
        with db_lock:
            have = {r[0] for r in db.execute("SELECT chat_id FROM mb_chats").fetchall()}
            for cid, title in db.execute("SELECT chat_id, title FROM raid_events WHERE chat_id IS NOT NULL").fetchall():
                if cid and int(cid) not in have:
                    db.execute("INSERT OR IGNORE INTO mb_chats(chat_id, title, username, admin, ts) VALUES(?,?,?,?,?)", (int(cid), title or "", "", None, 0))
                    have.add(int(cid))
            db.commit()
    except Exception as e:
        log.info("mb seed chats: %s", e)

def mb_chats(user, qs):
    """The chats where this player can start a massacre: the bot is an admin there and the player is a member.
    ?q=@name — find one more chat by its username."""
    uid = user["id"]
    q = (qs.get("q") or [""])[0].strip()
    if q:
        q = re.sub(r"^(?:https?://)?t\.me/", "@", q)
        if not q.startswith("@"):
            q = "@" + q
        if re.fullmatch(r"@[A-Za-z0-9_]{4,32}", q):
            r = tg_try("getChat", chat_id=q)
            if r.get("ok"):
                mb_chat_seen(r["result"])
    mb_seed_chats()
    with db_lock:
        rows = db.execute("SELECT chat_id, title, username FROM mb_chats WHERE admin IS NULL OR admin=1 ORDER BY ts DESC LIMIT 60").fetchall()
        busy = {r[0]: r[1] for r in db.execute("SELECT chat_id, id FROM mb_games WHERE status IN ('reg','running','pay')").fetchall()}
        st = _stars_state(uid)
    def check(row):
        return row if mb_bot_admin(row[0]) and mb_in_chat(row[0], uid) else None
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as ex:
        ok = [r for r in ex.map(check, rows) if r]
    return 200, {"ok": True, "price": mb_price(), "balance": st["balance"], "test": st.get("test"),
                 "chats": [{"id": r[0], "title": r[1] or (("@" + r[2]) if r[2] else str(r[0])), "username": r[2] or "", "busy": busy.get(r[0], "")} for r in ok]}

# ---- /massacre in a group: a massacre is now made in the game; the bot shows the way there
def mb_cid_enc(cid):
    return ("n" if cid < 0 else "p") + str(abs(cid))

def mb_command(msg):
    chat = msg["chat"]
    mb_chat_seen(chat)
    with db_lock:
        busy = db.execute("SELECT id FROM mb_games WHERE chat_id=? AND status IN ('reg','running')", (chat["id"],)).fetchone()
        price = mb_price()
    if busy:
        tg_try("sendMessage", chat_id=chat["id"], text="В этом чате уже идёт массовая бойня.",
               reply_markup={"inline_keyboard": [[{"text": "⚔️ Открыть", "url": app_link("mb_" + busy[0])}]]})
        return
    tg_try("sendMessage", chat_id=chat["id"], reply_to_message_id=msg.get("message_id"), parse_mode="HTML",
           text=f"⚔️ <b>Массовая бойня</b> создаётся в игре — любым участником чата" + (f", стоит <b>{price} ★</b>." if price else ", бесплатно.")
                + ("" if mb_bot_admin(chat["id"]) else f"\n\n⚠️ Сначала сделайте @{BOT_USERNAME} админом этого чата."),
           reply_markup={"inline_keyboard": [[{"text": "⚔️ Создать бойню", "url": app_link("mbc_" + mb_cid_enc(chat["id"]))}]]})

MB_MESSAGE_TYPES = ("text", "photo", "video", "sticker", "animation", "audio", "document", "voice",
                    "video_note", "poll", "contact", "location", "venue", "dice", "game", "story")

def mb_count_message(msg):
    """Only Telegram-originated group messages, never Mini App request bodies."""
    chat, author = msg.get("chat") or {}, msg.get("from") or {}
    if (chat.get("type") not in ("group", "supergroup") or author.get("is_bot") or msg.get("sender_chat")
            or msg.get("is_from_offline") or not any(msg.get(k) for k in MB_MESSAGE_TYPES)):
        return
    cid, uid, mid, ts = chat.get("id"), author.get("id"), msg.get("message_id"), msg.get("date")
    if not all(type(v) is int for v in (cid, uid, mid, ts)) or cid >= 0 or uid <= 0 or mid <= 0:
        return
    # The deduplication window is longer than the accepted age of a delivered update.
    if ts < time.time() - 2 * 86400:
        return
    with db_lock:
        try:
            added = db.execute("INSERT OR IGNORE INTO mb_seen(pk,ts,actor,mid) VALUES(?,?,?,?)",
                               (f"{cid}:{mid}", ts, f"{cid}:{uid}", mid))
            if added.rowcount == 1:
                db.execute("INSERT INTO mb_msgs(pk,chat_id,uid,n) VALUES(?,?,?,1) "
                           "ON CONFLICT(pk) DO UPDATE SET n=mb_msgs.n+1", (f"{cid}:{uid}", cid, uid))
            db.commit()
        except Exception:
            db.rollback()
            raise

def mb_message_period(c):
    return "с начала регистрации" if c.get("message_period") == "registration" else "за всё время"

def mb_progress_check(g, uid):
    """Caller holds db_lock through registration. Existing games have no thresholds."""
    c = g["conds"]
    messages, floor = c.get("min_messages", 0), c.get("min_floor", 0)
    missing = []
    if messages:
        actor = f"{g['chat_id']}:{uid}"
        if c.get("message_period") == "registration":
            # Use Telegram send time, not delivery time. Within the first second
            # the announcement's message id separates earlier and later messages.
            start = int(g["created"])
            have = db.execute("SELECT COUNT(*) FROM mb_seen WHERE actor=? AND ts>=? AND ts<? AND ts<=? "
                              "AND (ts>? OR mid>?)",
                              (actor, start, g["reg_ends"], int(time.time()), start, g.get("post_mid") or 0)).fetchone()[0]
        else:
            row = db.execute("SELECT n FROM mb_msgs WHERE pk=?", (actor,)).fetchone()
            have = row[0] if row else 0
        if have < messages:
            missing.append(f"Сообщений в этом чате {mb_message_period(c)} — {have} из {messages}.")
    if floor:
        have = _player_room(uid) or 0
        if have < floor:
            missing.append(f"Нужно пройти этаж {floor}. Твой рекорд — {have}.")
    return " ".join(missing)

def _mb_conds_text(c):
    out = []
    if c.get("chan"):
        out.append(f"📢 подписка на {html_esc(c['chan'])}")
    if c.get("prem"):
        out.append("💎 Telegram Premium")
    if mb_nft_need(c):
        n = mb_nft_need(c)
        out.append(f"🎁 не меньше {n} NFT-{plural_ru(n, 'подарка', 'подарков', 'подарков')} в профиле")
    if c.get("min_messages"):
        out.append(f"💬 Сообщений в этом чате {mb_message_period(c)} — от {c['min_messages']}")
    if c.get("min_floor"):
        out.append(f"🏰 Пройти этаж {c['min_floor']} или выше")
    return out

def mb_tgtime(ts, fallback):
    """v263: a time Telegram itself counts down in the message (Bot API 9.5 «date_time» entity, format r = «через 5 минут»).
    Old apps show the fallback text."""
    return f'<tg-time unix="{int(ts)}" format="r">{html_esc(fallback)}</tg-time>'

def _mb_announce_text(g, n):
    """The giveaway post: blocks with air between them, the important bits in bold, the fine print in a quote."""
    c = _mb_conds_text(g["conds"])
    reg, plan = mb_msk(g["reg_ends"]), mb_msk(g["plan_at"])
    now = time.time()
    bt = f"🗡 Битва в <b>{plan} МСК</b>" + (f" · {mb_tgtime(g['plan_at'], 'в ' + plan)}" if g["plan_at"] > now else "")
    rt = f"⏳ Регистрация до {reg}" + (f" · закроется {mb_tgtime(g['reg_ends'], 'в ' + reg)}" if g["reg_ends"] > now else "")
    when = f"{bt}\n{rt}" if reg != plan else bt
    return (f"⚔️ <b>{html_esc(g['title'])}</b>\n"
            f"<i>Массовая бойня: все на одной арене, выживет один</i>\n\n"
            + mb_prizes_text(g) + "\n\n"
            + when + "\n"
            + f"👥 Участников: <b>{n}</b> из {g['max_n']}\n\n"
            + ("📋 <b>Условия</b>\n" + "\n".join(c) + "\n\n" if c else "")
            + _mb_rule_note(g))

def _mb_rule_note(g):
    """v405: the fine print matches the battle that will really happen (the old lottery note is gone with the lottery)."""
    if ((g["conds"] or {}).get("mode")) == "rooms":
        return (f"<blockquote>Каждый боец проходит комнаты башни. На комнату — {MB_ROOM_LIMIT} секунд: не зачистил — выбыл. "
                "Побеждает тот, кто продержится дольше всех.</blockquote>")
    return "<blockquote>Честный бой: исход решает сама битва, без жребия и без подыгрывания.</blockquote>"

def mb_new(user, body):
    try:
        chat_id = int(body.get("chat"))
    except (TypeError, ValueError):
        return 400, {"ok": False, "reason": "Выбери чат."}
    if not mb_bot_admin(chat_id):
        return 403, {"ok": False, "reason": f"Бот не админ в этом чате: попроси админов сделать @{BOT_USERNAME} администратором."}
    if not mb_in_chat(chat_id, user["id"]):
        return 403, {"ok": False, "reason": "Ты не состоишь в этом чате."}
    with db_lock:
        crow = db.execute("SELECT title FROM mb_chats WHERE chat_id=?", (chat_id,)).fetchone()
    t = {"t": crow[0] if crow else ""}
    title = str(body.get("title", "")).strip()[:40] or "Массовая бойня"
    raw = body.get("prizes")
    raw = [str(x) for x in raw][:10] if isinstance(raw, list) else [str(body.get("prize", ""))]
    # v271: rest skips may be a prize too, paid now with the price; the bot puts them on the winners' accounts itself
    sks = body.get("skips") if isinstance(body.get("skips"), list) else []
    sks = [as_int(x, 0, MB_SK_MAX) for x in sks[:10]]
    prizes = []
    for i in range(len(raw)):
        n, img, u = mb_prize(raw[i])
        k = sks[i] if i < len(sks) else 0
        if not n and not k:
            break
        if k:
            n = (n + " + " if n else "") + mb_sk_txt(k)
        prizes.append({"n": n[:90], "i": img, "u": u, "sk": k})
    if not prizes:
        return 400, {"ok": False, "reason": "Укажи приз."}
    try:
        mx = max(2, min(MB_MAX, int(body.get("max", MB_MAX))))
        reg = int(body.get("reg", 10))
        delay = int(body.get("delay", 0))
        nnft = max(0, min(1000, int(body.get("nft", 0) or 0)))
        places = max(1, min(10, int(body.get("places", 1) or 1)))
    except (TypeError, ValueError):
        return 400, {"ok": False, "reason": "Проверь числа."}
    period = body.get("message_period", "all")
    if period not in ("all", "registration"):
        return 400, {"ok": False, "reason": "Выбери период подсчёта сообщений."}
    limits = {"message_period": period}
    for key, maximum in (("min_messages", 10**9), ("min_floor", 10**7)):
        value = body.get(key, 0)
        if type(value) is not int or not 0 <= value <= maximum:
            return 400, {"ok": False, "reason": "Проверь минимальное число сообщений и этаж. Укажи целые числа от нуля."}
        limits[key] = value
    if reg not in MB_REG_MIN or delay not in MB_DELAY_MIN:
        return 400, {"ok": False, "reason": "Неверное время."}
    places = min(places, mx)
    if len(prizes) < places:
        return 400, {"ok": False, "reason": f"Укажи приз для каждого места: заполнено {len(prizes)} из {places}."}
    prizes = prizes[:places]
    sk_cost = sum(p["sk"] for p in prizes)
    prize, pimg, purl = prizes[0]["n"], prizes[0]["i"], prizes[0]["u"]
    chan = str(body.get("chan", "") or "").strip()[:64]
    if chan:
        if re.fullmatch(r"[A-Za-z0-9_]{4,32}", chan):
            chan = "@" + chan
        chan = re.sub(r"^(?:https?://)?t\.me/", "@", chan)
        if not re.fullmatch(r"@[A-Za-z0-9_]{4,32}|-100\d{5,16}", chan):
            return 400, {"ok": False, "reason": "Канал пиши как @name."}
        # the bot itself must sit in the channel as an admin: only then Telegram shows it who is subscribed
        r = tg_try("getChatMember", chat_id=chan, user_id=BOT_ID) if BOT_ID else {"ok": False}
        st = ((r.get("result") or {}).get("status")) if r.get("ok") else None
        if st not in ("administrator", "creator"):
            return 400, {"ok": False, "reason": f"Бота нет среди админов канала {chan}: добавь @{BOT_USERNAME} в канал админом, иначе подписку не проверить и розыгрыш не создать."}
    if nnft:
        r = tg_try("getUserGifts", user_id=user["id"], limit=1)
        if not r.get("ok"):
            return 400, {"ok": False, "reason": "Telegram не дал боту проверить подарки, условие с NFT сейчас недоступно."}
    now = time.time()
    with db_lock:
        if db.execute("SELECT id FROM mb_games WHERE chat_id=? AND status IN ('reg','running')", (chat_id,)).fetchone():
            return 409, {"ok": False, "reason": "В этом чате уже идёт массовая бойня."}
        # the price comes off the hero's star balance; short — the game tops up exactly what is missing and comes back
        price, bal = mb_price(), (db.execute("SELECT stars FROM players WHERE id=?", (user["id"],)).fetchone() or (0,))[0] or 0
        if bal < price + sk_cost:
            return 200, {"ok": False, "reason": "balance", "need": price + sk_cost, "balance": bal}
        if price:
            db.execute("UPDATE players SET stars=stars-? WHERE id=?", (price, user["id"]))
            db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (user["id"], -price, "massacre", 1, now))
        if sk_cost:
            db.execute("UPDATE players SET stars=stars-? WHERE id=?", (sk_cost, user["id"]))
            db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (user["id"], -sk_cost, "massacre-skips", sk_cost, now))
        gid = secrets.token_hex(5)
        reg_ends = now + reg * 60
        plan_at = reg_ends + delay * 60 + (MB_LEAD_IN if delay == 0 else 0)
        db.execute("INSERT INTO mb_games(id, chat_id, chat_title, by_uid, title, prize, conds, max_n, created, reg_ends, plan_at, status, flags) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (gid, chat_id, t.get("t", ""), user["id"], title, prize, json.dumps({**limits, "chan": chan, "nft": nnft, "prem": 1 if body.get("prem") else 0, "places": places, "prizes": prizes, "pimg": pimg, "purl": purl,
                                                  "late": 1 if body.get("late") else 0, "mode": "rooms" if body.get("mode") == "rooms" else "fair",   # v377: the lottery arena is gone — an arena is always the honest one
                                                  "kit": body.get("kit") if body.get("kit") in MB_KITS else "steel"}),
                    mx, now, reg_ends, plan_at, "reg", json.dumps({"paid": price + sk_cost, "sk": sk_cost})))
        db.commit()
        g = _mb_row(gid)
    kb = {"inline_keyboard": [[{"text": "⚔️ Участвовать", "url": app_link("mb_" + gid)}]]}
    r = tg_try("sendMessage", chat_id=chat_id, text=_mb_announce_text(g, 0), parse_mode="HTML", reply_markup=kb)
    if not r.get("ok"):          # the post didn't go out: no massacre, the stars go back
        with db_lock:
            db.execute("UPDATE mb_games SET status='cancelled' WHERE id=?", (gid,))
            if price + sk_cost:
                db.execute("UPDATE players SET stars=stars+? WHERE id=?", (price + sk_cost, user["id"]))
                db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (user["id"], price + sk_cost, "massacre-refund", 1, time.time()))
            db.commit()
        return 200, {"ok": False, "reason": f"Бот не смог написать в чат ({r.get('description') or 'ошибка Telegram'}). Звёзды вернулись на счёт."}
    if r.get("ok") and isinstance(r.get("result"), dict):
        with db_lock:
            db.execute("UPDATE mb_games SET post_mid=? WHERE id=?", (r["result"]["message_id"], gid))
            db.commit()
        tg_try("pinChatMessage", chat_id=chat_id, message_id=r["result"]["message_id"], disable_notification=True)
    return 200, {"ok": True, "gid": gid, "cost": price + sk_cost}

MB_MEDAL = {1: "🥇", 2: "🥈", 3: "🥉"}
MB_SK_MAX = 1000          # rest skips for one place

def mb_sk_txt(k):
    k = int(k)
    w = "пропуск" if k % 10 == 1 and k % 100 != 11 else "пропуска" if 2 <= k % 10 <= 4 and not 12 <= k % 100 <= 14 else "пропусков"
    return f"{k} {w} отдыха"

def mb_sk_refund(g, k, why):
    """Caller holds db_lock. Skips nobody won (fewer fighters than places, or no battle at all) go back to the organizer as stars."""
    if k > 0:
        db.execute("UPDATE players SET stars=stars+? WHERE id=?", (k, g["by_uid"]))
        db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (g["by_uid"], k, why, k, time.time()))
def mb_prize_list(g):
    c = g["conds"]
    return c.get("prizes") or [{"n": g["prize"], "i": c.get("pimg", ""), "u": c.get("purl", "")}]
def mb_prize_html(p):
    """A prize in a chat message: plain text; a Telegram gift is a link to it."""
    return f'<a href="{html_esc(p["u"])}">{html_esc(p["n"])}</a>' if p.get("u") else html_esc(p["n"])
def mb_prizes_text(g):
    ps = mb_prize_list(g)
    if len(ps) == 1:
        return f"🏆 <b>Приз:</b> {mb_prize_html(ps[0])}"
    return "🏆 <b>Призы</b>\n" + "\n".join(f"{MB_MEDAL.get(i, f'{i}.')} {mb_prize_html(p)}" for i, p in enumerate(ps, 1))

MB_GIFT_RE = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/nft/([A-Za-z0-9]+)-(\d+)", re.I)
def mb_prize(text):
    """The prize as typed. A Telegram gift link (t.me/nft/PlushPepe-123) brings the gift's own picture: (name, picture, link)."""
    text = text.strip()
    m = MB_GIFT_RE.search(text)
    if not m:
        return text[:60], "", ""
    slug, num = m.group(1), m.group(2)
    name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", slug) + f" #{num}"
    rest = (text[:m.start()] + text[m.end():]).strip(" ·-—:")
    return (rest or name)[:60], f"https://nft.fragment.com/gift/{slug.lower()}-{num}.large.jpg", f"https://t.me/nft/{slug}-{num}"

def mb_nft_need(c):
    try:
        return max(0, int(c.get("nft") or 0))
    except (TypeError, ValueError):
        return 0              # a game made before v258 named a gift: no count to check

def _mb_nft_count(uid, need):
    """How many NFT (upgraded, unique) gifts are in the profile, counted up to `need`; None when Telegram doesn't answer."""
    n, off = 0, ""
    for _ in range(20):
        p = {"user_id": uid, "exclude_unlimited": True, "exclude_limited_upgradable": True,
             "exclude_limited_non_upgradable": True, "limit": 100}
        if off:
            p["offset"] = off
        r = tg_try("getUserGifts", **p)
        if not r.get("ok"):
            return None
        res = r.get("result") or {}
        n += sum(1 for og in res.get("gifts") or [] if og.get("type") == "unique")
        off = res.get("next_offset") or ""
        if n >= need or not off:
            return n
    return n

def mb_check(g, uid, user=None):
    """None when the player may join, otherwise the reason in plain words. Every check asks Telegram itself."""
    r = tg_try("getChatMember", chat_id=g["chat_id"], user_id=uid)
    st = ((r.get("result") or {}).get("status")) if r.get("ok") else None
    if not r.get("ok"):
        return "Не получилось проверить, что ты в чате розыгрыша. Попробуй ещё раз."
    if st in ("left", "kicked") or (st == "restricted" and not (r.get("result") or {}).get("is_member")):
        un = _mb_chat_un(g["chat_id"])
        return "Участвовать могут только участники чата, где идёт розыгрыш." + (f" Вступи в чат: t.me/{un} — и попробуй снова." if un else "")
    c = g["conds"]
    # v273: Telegram itself puts is_premium into the signed launch data, so it can't be faked from the game
    if c.get("prem") and not (user or {}).get("is_premium"):
        return "Участвовать могут только игроки с Telegram Premium."
    if c.get("chan"):
        r = tg_try("getChatMember", chat_id=c["chan"], user_id=uid)
        if not r.get("ok"):
            return "Не получилось проверить подписку на канал. Попробуй позже."
        m = r.get("result") or {}
        if not (m.get("status") in ("member", "administrator", "creator") or (m.get("status") == "restricted" and m.get("is_member"))):
            return f"Подпишись на {c['chan']} и попробуй снова."
    need = mb_nft_need(c)
    if need:
        have = _mb_nft_count(uid, need)
        if have is None:
            return "Telegram не ответил на проверку подарков. Попробуй через минуту."
        if have < need:
            return f"Нужно не меньше {need} NFT-{plural_ru(need, 'подарка', 'подарков', 'подарков')} в профиле, у тебя {have}. Считаются только улучшенные подарки, видимые в профиле."
    return None

MB_SHOWN = ("shaman", "executioner", "fairy", "pistoleer", "candle")   # v372: the classes players may pick (must match L.CLASS_PICK)

def _mb_default_cls(uid):
    r = db.execute("SELECT cls FROM players WHERE id=?", (uid,)).fetchone()
    return r[0] if r and r[0] in MB_SHOWN else MB_SHOWN[0]

def mb_join(user, body):
    gid = mb_clean_gid(body.get("gid"))
    with db_lock:
        g = _mb_row(gid) if gid else None
    if not g:
        return 404, {"ok": False, "reason": "Розыгрыш не найден."}
    if g["status"] != "reg" or time.time() >= g["reg_ends"]:
        return 409, {"ok": False, "reason": "Регистрация закрыта."}
    pk = f"{gid}:{user['id']}"
    with db_lock:
        if db.execute("SELECT 1 FROM mb_players WHERE pk=?", (pk,)).fetchone():
            return 200, {"ok": True, "already": True}
    if not rate_ok(user["id"], "mbjoin"):
        return 429, {"ok": False, "reason": "Слишком часто. Подожди немного."}
    why = mb_check(g, user["id"], user)
    if why:
        return 403, {"ok": False, "reason": why}
    with db_lock:      # count and insert under one lock: two taps or two players at once can't pass the limit
        g = _mb_row(gid)
        if g["status"] != "reg" or time.time() >= g["reg_ends"]:
            return 409, {"ok": False, "reason": "Регистрация закрыта."}
        why = mb_progress_check(g, user["id"])
        if why:
            return 403, {"ok": False, "reason": why}
        if _mb_count(gid) >= g["max_n"]:
            return 409, {"ok": False, "reason": "Мест больше нет."}
        db.execute("INSERT OR IGNORE INTO mb_players(pk, gid, uid, name, username, cls, stats, joined) VALUES(?,?,?,?,?,?,?,?)",
                   (pk, gid, user["id"], display_name(user)[:40] or "Игрок", (user.get("username") or "")[:40], _mb_default_cls(user["id"]),
                    json.dumps({"path": "", "skills": {}}), time.time()))
        db.commit()
    return 200, {"ok": True}

def mb_fighter(user, body):
    gid = mb_clean_gid(body.get("gid"))
    cls = str(body.get("cls", ""))
    sk = body.get("skills") or {}
    if cls not in MB_CLASSES or not isinstance(sk, dict):
        return 400, {"ok": False}
    with db_lock:
        g = _mb_row(gid) if gid else None
    late = bool(g and (g["conds"] or {}).get("late"))
    kit = (g["conds"] or {}).get("kit") if g else None       # v291: the kit is the organizer's choice, the same for all
    kit = kit if kit in MB_KITS else "steel"
    try:
        b = mb_build_ok(cls, str(body.get("path", "")), sk, late)
    except (TypeError, ValueError):
        b = None
    if not b:
        return 400, {"ok": False, "reason": "Очков больше, чем можно."}
    with db_lock:
        g = _mb_row(gid) if gid else None
        if not g or g["status"] != "reg":
            return 409, {"ok": False, "reason": "Битва уже началась: бойца не изменить."}
        n = db.execute("UPDATE mb_players SET cls=?, stats=? WHERE pk=?", (cls, json.dumps({"path": b[0], "skills": b[1], "kit": kit}), f"{gid}:{user['id']}")).rowcount
        db.commit()
    if n:
        mb_rate_bg(cls, b[0], b[1], kit, late)
    return (200, {"ok": True}) if n else (404, {"ok": False, "reason": "Сначала зарегистрируйся."})

def mb_wipe(g, notice):
    """v328: a massacre that was cancelled leaves nothing behind (owner's request 05.12):
    the announcement and the «pinned» service line are deleted, the pin goes, the players' entries and the game itself
    are removed from the base; the short «cancelled» note stays a minute and deletes itself."""
    cid, mid = g["chat_id"], g.get("post_mid") or 0
    if mid:
        tg_try("unpinChatMessage", chat_id=cid, message_id=mid)
        tg_try("deleteMessage", chat_id=cid, message_id=mid)
    pin = int(((g.get("flags") or {}) if isinstance(g.get("flags"), dict) else {}).get("pin_mid", 0) or 0)
    if pin:
        tg_try("deleteMessage", chat_id=cid, message_id=pin)
    with db_lock:
        db.execute("DELETE FROM mb_players WHERE gid=?", (g["id"],))
        db.execute("DELETE FROM mb_games WHERE id=?", (g["id"],))
        db.commit()
    r = tg_try("sendMessage", chat_id=cid, text=notice, parse_mode="HTML")
    if r.get("ok") and isinstance(r.get("result"), dict):
        nm = r["result"]["message_id"]
        threading.Timer(60, lambda: tg_try("deleteMessage", chat_id=cid, message_id=nm)).start()

def mb_pin_seen(msg):
    """v328: the «bot pinned …» service line of a massacre post: remembered, so a cancel deletes it too."""
    try:
        pm = msg.get("pinned_message") or {}
        if not pm or (msg.get("from") or {}).get("id") != BOT_ID:
            return False
        cid, pmid = msg["chat"]["id"], pm.get("message_id")
        with db_lock:
            row = db.execute("SELECT id, flags FROM mb_games WHERE chat_id=? AND post_mid=?", (cid, pmid)).fetchone()
            if not row:
                return False
            fl = json.loads(row[1] or "{}") if isinstance(row[1], str) else (row[1] or {})
            fl["pin_mid"] = msg["message_id"]
            db.execute("UPDATE mb_games SET flags=? WHERE id=?", (json.dumps(fl), row[0]))
            db.commit()
        return True
    except Exception as e:
        log.warning("mb pin seen: %s", e)
        return False

def mb_cancel(user, body):
    gid = mb_clean_gid(body.get("gid"))
    with db_lock:
        g = _mb_row(gid) if gid else None
    if not g or g["status"] != "reg":
        return 409, {"ok": False, "reason": "Отменить можно только до начала битвы."}
    if not (user["id"] == g["by_uid"] or user["id"] in ADMIN_IDS or _is_chat_admin(g["chat_id"], user["id"])):
        return 403, {"ok": False}
    with db_lock:
        n = db.execute("UPDATE mb_games SET status='cancelled', finished=? WHERE id=? AND status='reg'", (time.time(), gid)).rowcount
        paid = int((g.get("flags") or {}).get("paid", 0) or 0) if isinstance(g.get("flags"), dict) else 0
        if n and paid:           # cancelled before the battle: the organizer gets his stars back
            db.execute("UPDATE players SET stars=stars+? WHERE id=?", (paid, g["by_uid"]))
            db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (g["by_uid"], paid, "massacre-refund", 1, time.time()))
        db.commit()
    mb_wipe(g, f"❌ Массовая бойня «{html_esc(g['title'])}» отменена организатором.")
    return 200, {"ok": True}

def _mb_canon(proto):
    return json.dumps(proto, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

def _mb_parts(rows, late=False, kit_all="steel"):
    parts = []
    for uid, name, un, cls, st in rows:
        cls = cls if cls in MB_CLASSES else "knight"
        raw = json.loads(st or "{}")
        try:
            bd = mb_build_ok(cls, str(raw.get("path", "")), raw.get("skills") or {}, late) or mb_build_ok(cls, "", {})
        except (TypeError, ValueError, AttributeError):
            bd = mb_build_ok(cls, "", {})
        kit = kit_all if kit_all in MB_KITS else "steel"
        parts.append({"uid": uid, "name": name, "username": un or "", "cls": cls, "path": bd[0], "skills": mb_fill(cls, bd[0], dict(bd[1]), late), "kit": kit})
    return parts

def mb_draw(gid):
    """Registration is over: freeze the fighters and draw the order of deaths. Runs once per game (status changes under the lock)."""
    with db_lock:
        pre = db.execute("SELECT uid, name, username, cls, stats FROM mb_players WHERE gid=? ORDER BY joined, pk", (gid,)).fetchall()
        g0 = _mb_row(gid)
    late = bool(g0 and (g0["conds"] or {}).get("late"))
    rooms = bool(g0 and (g0["conds"] or {}).get("mode") == "rooms")
    fair = bool(g0 and (g0["conds"] or {}).get("mode") == "fair")     # v318 the honest arena: the battle itself decides
    kit0 = (g0["conds"] or {}).get("kit", "steel") if g0 else "steel"
    RR, rseed = None, _mb_rng.getrandbits(31)
    if rooms:          # v290 «Комнаты»: the honest fight, run once now (Node, the game's engine); outside the lock
        pp = _mb_parts(pre, late, kit0)
        if len(pp) >= 2 and NODE and os.path.exists(MB_ENGINE):
            try:
                q = {"mode": "rooms", "level": 150 if late else 30, "seed": rseed,
                     "fighters": [{"cls": x["cls"], "path": x["path"], "skills": x["skills"], "kit": x["kit"]} for x in pp]}
                pr = subprocess.run([NODE, MB_ENGINE], input=json.dumps(q).encode(), capture_output=True, timeout=600)
                RR = json.loads(pr.stdout.decode() or "{}")
                if not RR.get("order") or len(RR["order"]) != len(pp):
                    log.warning("mb rooms: %s", (RR.get("error") or pr.stderr.decode()[-300:]))
                    RR = None
                else:
                    RR["uids"] = [x["uid"] for x in pp]
            except Exception as e:
                log.warning("mb rooms: %s", e)
                RR = None
    elif fair:         # v318: the whole battle runs once now on the server (Node), no draw — who falls, when and to whom
        pp = _mb_parts(pre, late, kit0)
        if len(pp) >= 2 and NODE and os.path.exists(MB_ENGINE):
            try:
                q = {"mode": "fair", "late": 1 if late else 0, "seed": rseed,
                     "fighters": [{"cls": x["cls"], "path": x["path"], "skills": x["skills"], "kit": x["kit"]} for x in pp]}
                pr = subprocess.run([NODE, MB_ENGINE], input=json.dumps(q).encode(), capture_output=True, timeout=600)
                RR = json.loads(pr.stdout.decode() or "{}")
                if not RR.get("order") or len(RR["order"]) != len(pp):
                    log.warning("mb fair: %s", (RR.get("error") or pr.stderr.decode()[-300:]))
                    RR = None
                else:
                    RR["uids"] = [x["uid"] for x in pp]
            except Exception as e:
                log.warning("mb fair: %s", e)
                RR = None
        if RR is None:
            mb_rate([(p["cls"], p["path"], p["skills"], p["kit"]) for p in pp], late)
    else:
        mb_rate([(p["cls"], p["path"], p["skills"], p["kit"]) for p in _mb_parts(pre, late, kit0)], late)     # v263: the builds' weights, outside the lock
    with db_lock:
        g = _mb_row(gid)
        if not g or g["status"] != "reg":
            return
        rows = db.execute("SELECT uid, name, username, cls, stats FROM mb_players WHERE gid=? ORDER BY joined, pk", (gid,)).fetchall()
        now = time.time()
        if len(rows) < 2:
            db.execute("UPDATE mb_games SET status='cancelled', finished=? WHERE id=?", (now, gid))
            mb_sk_refund(g, int((g.get("flags") or {}).get("sk", 0) or 0), "massacre-skips-back")
            db.commit()
            cancel = True
        else:
            cancel = False
            parts = _mb_parts(rows, late, kit0)
            extra = {}
            if rooms and RR and RR.get("uids") == [p["uid"] for p in parts]:
                # v290 «Комнаты»: the order is the honest fight's (who fell first, the duel's loser, the duel's winner)
                order, seed = RR["order"], rseed
                extra = {"mode": "rooms", "level": 150 if late else 30, "rooms": RR.get("rooms") or [], "fin": RR.get("fin"), "rv": RR.get("rv", 0)}
                if RR.get("T"):     # v296: real time — each falls when his own fight ends, the final when the last two are left
                    extra.update({"T": RR["T"], "d0": RR.get("d0", 0)})
            elif fair and RR and RR.get("uids") == [p["uid"] for p in parts]:
                # v318 the honest arena: the order, the times and the killers are the battle's own; everyone weighs 1
                order, seed = RR["order"], rseed
                extra = {"mode": "fair", "T": RR["T"], "flog": RR["log"]}
            else:
                if fair:
                    log.warning("mb %s: fair battle missing — fell back to the draw", gid)
                ws = mb_rate([(p["cls"], p["path"], p["skills"], p["kit"]) for p in parts], late)
                for p, w in zip(parts, ws):
                    p["w"] = w
                # the weighted draw (Efraimidis–Spirakis): each fighter draws u^(1/w); the highest survives, so a fighter wins
                # with probability w / (sum of all w), and the lower draws fall first
                keys = [_mb_rng.random() ** (1.0 / max(0.01, p["w"])) for p in parts]
                order = sorted(range(len(parts)), key=lambda i: keys[i])
                seed = _mb_rng.getrandbits(31)
                if rooms:
                    log.warning("mb %s: rooms result missing — fell back to the draw", gid)
            start_at = max(now + MB_LEAD_IN, g["plan_at"])
            proto = {"game": gid, "chat": g["chat_id"], "title": g["title"], "prize": g["prize"], "drawn": round(now, 3),
                     "start": round(start_at, 3), "fighters": parts, "order": order, "seed": seed}
            proto.update(extra)
            h = hashlib.sha256(_mb_canon(proto)).hexdigest()
            db.execute("UPDATE mb_games SET status='running', n=?, seed=?, ord=?, proto=?, hash=?, start_at=?, winner=? WHERE id=? AND status='reg'",
                       (len(parts), seed, json.dumps(order), json.dumps(proto, ensure_ascii=False), h, start_at, parts[order[-1]]["uid"], gid))
            db.commit()
    if cancel:
        mb_wipe(g, f"❌ Массовая бойня «{html_esc(g['title'])}» отменена: участников меньше двух.")
        return
    threading.Thread(target=mb_compute, args=(gid,), daemon=True).start()
    threading.Thread(target=mb_tell_fighters, args=(g, [p["uid"] for p in parts], start_at), daemon=True).start()
    tg_try("sendMessage", chat_id=g["chat_id"], parse_mode="HTML",
           text=(f"🔥 <b>{html_esc(g['title'])}</b>\n<i>Регистрация закрыта</i>\n\n"
                 f"👥 Бойцов: <b>{len(parts)}</b>\n🗡 Битва начнётся {mb_tgtime(start_at, 'через ' + str(int(start_at - time.time() + 0.5)) + ' с')}\n\n"
                 + mb_prizes_text(g) + "\n\n"
                 + ("<blockquote>Честный бой: исход решает сама битва, без жребия и без подыгрывания — урон проходит как есть. Проверить, что результат не подменили, можно в игре: «Реплей бойни» → «Проверить протокол».</blockquote>"
                  if extra.get("mode") == "fair" else
                  f"<blockquote>Каждый проходит комнаты башни, на комнату — {MB_ROOM_LIMIT} секунд. Проверить, что результат не подменили, можно в игре: «Реплей бойни» → «Проверить протокол».</blockquote>")),
           reply_markup={"inline_keyboard": [[{"text": "📺 Смотреть трансляцию", "url": app_link("mb_" + gid)}]]})

def mb_tell_fighters(g, uids, start_at):
    """v263: everyone who signed up hears from the bot in private that the battle is about to begin (only those who
    started the bot can be written to). About 20 messages a second: well inside Telegram's limit for a bot."""
    with db_lock:
        ok = {r[0] for r in db.execute(f"SELECT id FROM players WHERE can_pm=1 AND id IN ({','.join('?' * len(uids))})", tuple(uids)).fetchall()} if uids else set()
    kb = {"inline_keyboard": [[{"text": "📺 Смотреть битву", "url": app_link("mb_" + g["id"])}]]}
    sent = 0
    for uid in uids:
        if uid not in ok:
            continue
        left = int(start_at - time.time() + 0.5)
        txt = (f"⚔️ <b>{html_esc(g['title'])}</b>: массовая бойня начинается "
               + (mb_tgtime(start_at, f"через {left} с") if left > 0 else "прямо сейчас") + "!\n\nТы в списке бойцов — открой трансляцию и смотри, как пройдёт твой бой.")
        for _ in range(3):
            r = tg_try("sendMessage", chat_id=uid, text=txt, parse_mode="HTML", reply_markup=kb)
            if r.get("ok") or r.get("error_code") != 429:
                break
            time.sleep(float(((r.get("parameters") or {}).get("retry_after")) or 2))
        sent += 1
        time.sleep(0.05)
    log.info("mb %s: told %s of %s fighters in private", g["id"], sent, len(uids))

# ---- v263: the weighted draw. The draw still decides, but a stronger build has better odds: from ×0.7 to ×1.5 against the
# class's default build (×1). The weight comes from mb_engine.js «rate» (duels of the game's own engine), cached per build.
MB_W_MIN, MB_W_MAX, MB_W_POW = 0.7, 1.5, 3.5
_mb_wcache = {}

def _mb_bkey(cls, path, skills, kit="steel", late=False):
    return f"{'L' if late else ''}{cls}|{path}|{kit}|" + ",".join(f"{k}:{v}" for k, v in sorted((skills or {}).items()) if v)

def mb_weight_of(ratio):
    return round(max(MB_W_MIN, min(MB_W_MAX, (ratio or 1) ** MB_W_POW)), 3)

def mb_rate(builds, late=False):
    """[(cls, path, skills, kit)] already filled → [weight]. Unknown builds go to Node in one run; without Node everyone gets ×1."""
    builds = [tuple(b) + (("steel",) if len(b) < 4 else ()) for b in builds]
    keys = [_mb_bkey(*b, late=late) for b in builds]
    miss = [i for i, k in enumerate(keys) if k not in _mb_wcache]
    if miss and NODE and os.path.exists(MB_ENGINE):
        defaults = {}
        for c in MB_CLASSES:
            p0 = next(iter(MB_TREE[c][1]))
            defaults[c] = {"cls": c, "path": p0, "skills": mb_fill(c, p0, {}, late)}
        uniq = {}
        for i in miss:
            uniq.setdefault(keys[i], builds[i])
        pdef = {f"{c}|{pp}": {"cls": c, "path": pp, "skills": mb_fill(c, pp, {}, late)} for c in MB_CLASSES for pp in MB_TREE[c][1]}
        q = {"mode": "rate", "level": 150 if late else 30, "defaults": defaults, "pathDefaults": pdef,
             "builds": [{"cls": b[0], "path": b[1], "skills": b[2], "kit": b[3]} for b in uniq.values()]}
        try:
            p = subprocess.run([NODE, MB_ENGINE], input=json.dumps(q).encode(), capture_output=True, timeout=90)
            r = json.loads(p.stdout.decode() or "{}")
            for k, ratio in zip(uniq.keys(), r.get("ratio") or []):
                _mb_wcache[k] = mb_weight_of(ratio)
        except Exception as e:
            log.warning("mb rate: %s", e)
    return [_mb_wcache.get(k, 1.0) for k in keys]

def mb_rate_bg(cls, path, skills, kit="steel", late=False):
    """A player changed his build: work its weight out now, so the draw doesn't wait for it."""
    try:
        bd = mb_build_ok(cls, path, skills, late) or mb_build_ok(cls, "", {})
        threading.Thread(target=mb_rate, args=([(cls, bd[0], mb_fill(cls, bd[0], dict(bd[1]), late), kit)], late), daemon=True).start()
    except Exception:
        pass

_mb_computing = set()
def mb_compute(gid):
    """Who kills whom: the game's battle simulation with the drawn order (Node.js). Without Node: a fair fallback."""
    if gid in _mb_computing:
        return
    _mb_computing.add(gid)
    try:
        with db_lock:
            g = _mb_row(gid)
        if not g or g["log"] or g["status"] != "running":
            return
        proto = json.loads(g["proto"])
        parts, order, seed = proto["fighters"], proto["order"], proto["seed"]
        log_rows = None
        if proto.get("mode") == "fair" and proto.get("flog"):
            log_rows = proto["flog"]          # v318: the honest battle already ran (row: k, victim, killer, time)
        if proto.get("mode") == "rooms":
            # v290: who falls when follows the battle's timeline; monsters take everyone but the duel's loser (row: …, room)
            T = proto.get("T") or mb_timeline(len(parts))[1]
            rms = proto.get("rooms") or []
            log_rows = [[k, v, (order[-1] if k == len(order) - 2 else -1), round(T[k], 2), (rms[v] if v < len(rms) else 0)]
                        for k, v in enumerate(order[:-1])]
        if log_rows is None and NODE and os.path.exists(MB_ENGINE):
            try:
                q = {"fighters": [{"cls": p["cls"]} for p in parts], "order": order, "seed": seed}
                p = subprocess.run([NODE, MB_ENGINE], input=json.dumps(q).encode(), capture_output=True, timeout=120)
                r = json.loads(p.stdout.decode() or "{}")
                if r.get("log") and len(r["log"]) == len(parts) - 1:
                    log_rows = r["log"]
                else:
                    log.warning("mb engine: %s", (r.get("error") or p.stderr.decode()[-300:]))
            except Exception as e:
                log.warning("mb engine: %s", e)
        if log_rows is None:
            # the fallback still keeps the draw: each victim is killed by a fighter who dies later (or by the winner)
            D, T = mb_timeline(len(parts))
            rnd = random.Random(seed)
            rank = {v: k for k, v in enumerate(order)}
            log_rows = []
            for k, v in enumerate(order[:-1]):
                later = order[k + 1:]
                kl = later[rnd.randrange(len(later))]
                log_rows.append([k, v, kl, round(T[k], 2)])
        with db_lock:
            db.execute("UPDATE mb_games SET log=? WHERE id=? AND (log IS NULL OR log='')", (json.dumps(log_rows), gid))
            db.commit()
        _mb_cache.pop(gid, None)
    finally:
        _mb_computing.discard(gid)

# ---- what the game asks while the giveaway runs (cached for a second: hundreds of players poll the same battle)
_mb_cache = {}
def _mb_snapshot(gid):
    now = time.time()
    c = _mb_cache.get(gid)
    if c and now - c["at"] < 1.0:
        return c
    with db_lock:
        g = _mb_row(gid)
        if not g:
            return None
        n = _mb_count(gid) if g["status"] == "reg" else g["n"]
        players = {}
        if g["status"] == "reg":
            for uid, cls, st in db.execute("SELECT uid, cls, stats FROM mb_players WHERE gid=?", (gid,)).fetchall():
                players[uid] = (cls, json.loads(st or "{}") or {})
    c = {"at": now, "g": g, "n": n, "players": players}
    if g["proto"]:
        proto = json.loads(g["proto"])
        c["fighters"] = [[p["username"] or p["name"], p["cls"], p.get("path", ""), p.get("skills", {}), p.get("w", 1), p.get("kit", "steel")] for p in proto["fighters"]]
        c["uid2i"] = {p["uid"]: i for i, p in enumerate(proto["fighters"])}
        c["T"] = proto.get("T") or mb_timeline(len(proto["fighters"]))[1]
        c["d0"] = proto.get("d0")
        c["mode"], c["level"], c["fin"] = proto.get("mode", "arena"), proto.get("level", 30), proto.get("fin")
        c["rv"] = proto.get("rv", 0)
        c["log"] = json.loads(g["log"]) if g["log"] else None
    _mb_cache[gid] = c
    return c

def mb_state(user, q):
    gid = mb_clean_gid(q.get("gid", [""])[0])
    c = _mb_snapshot(gid) if gid else None
    if not c:
        return 404, {"ok": False, "reason": "Розыгрыш не найден."}
    g, now = c["g"], time.time()
    out = {"ok": True, "gid": gid, "title": g["title"], "prize": g["prize"], "conds": g["conds"], "max": g["max_n"],
           "status": g["status"], "regEnds": int(g["reg_ends"] * 1000), "planAt": int(g["plan_at"] * 1000),
           "startAt": int(g["start_at"] * 1000), "now": int(now * 1000), "count": c["n"], "chat": g["chat_title"] or "",
           "manage": user["id"] == g["by_uid"] or user["id"] in ADMIN_IDS}
    me = c["players"].get(user["id"])
    if me:
        out["me"] = {"joined": True, "cls": me[0], "path": me[1].get("path", ""), "skills": me[1].get("skills", {}), "kit": me[1].get("kit", "steel")}
    if c.get("mode") == "fair":
        out["mode"] = "fair"
    if c.get("mode") == "rooms":
        out["mode"], out["level"] = "rooms", c.get("level", 30)
        if c.get("d0") is not None:
            out["rt"] = 1           # v296: the rooms play in real time
        out["rv"] = c.get("rv", 0)  # v426: the rules the battle was fought by (2: classes evened out, rage in the final) — an old one replays the old way
        if c.get("fin"):
            out["fseed"] = c["fin"].get("seed")
            Tn = c.get("T") or []
            # the two finalists (their duel's sides) only when the final is near: before that they would give the ending away
            if g["status"] == "done" or (len(Tn) >= 2 and now - g["start_at"] + MB_LOOKAHEAD >= Tn[max(0, len(Tn) - 2)]):
                out["fab"] = [c["fin"].get("a"), c["fin"].get("b")]
                if c.get("d0") is not None:
                    out["d0"] = c["d0"]
    if "fighters" in c:
        i = c["uid2i"].get(user["id"])
        out["me"] = {"joined": i is not None, "idx": i}
        if i is not None:
            out["me"].update({"cls": c["fighters"][i][1], "path": c["fighters"][i][2], "skills": c["fighters"][i][3], "kit": c["fighters"][i][5]})
        out["n"] = len(c["fighters"])
        out["fighters"] = c["fighters"]
        out["seed"] = g["seed"]
        out["hash"] = g["hash"]
        if c["log"] is None:
            out["log"], out["computing"] = [], True
        else:
            try:
                frm = max(0, int(q.get("from", ["0"])[0]))
            except ValueError:
                frm = 0
            t = now - g["start_at"]
            done = g["status"] == "done"
            rt = c.get("d0") is not None      # v296 rooms in real time: the row carries its time (the game shows each fight to its end)
            fr = c.get("mode") == "fair"      # v318 the honest arena: each row carries the moment it really happened
            out["log"] = [(r[:3] + [r[4]] + ([r[3]] if rt else []) if len(r) > 4 else (r[:4] if fr else r[:3])) for r in c["log"][frm:] if done or c["T"][r[0]] <= t + MB_LOOKAHEAD]
        if g["status"] == "done":
            out["winner"] = c["uid2i"].get(g["winner"])
    return 200, out

def mb_proto(user, q):
    """The whole protocol of a finished battle: anyone can hash it and compare with the fingerprint posted before the battle."""
    gid = mb_clean_gid(q.get("gid", [""])[0])
    with db_lock:
        g = _mb_row(gid) if gid else None
    if not g or g["status"] != "done":
        return 404, {"ok": False, "reason": "Протокол открывается после битвы."}
    proto = json.loads(g["proto"])
    return 200, {"ok": True, "hash": g["hash"], "canonical": _mb_canon(proto).decode("utf-8"), "log": json.loads(g["log"] or "[]")}

def mb_mine(user):
    with db_lock:
        rows = db.execute("SELECT g.id, g.title, g.status, g.reg_ends, g.start_at, g.chat_title FROM mb_games g WHERE g.status IN ('reg','running') "
                          "AND (g.by_uid=? OR g.id IN (SELECT gid FROM mb_players WHERE uid=?)) ORDER BY g.created DESC LIMIT 5",
                          (user["id"], user["id"])).fetchall()
    return 200, {"ok": True, "games": [{"gid": r[0], "title": r[1], "status": r[2], "chat": r[5] or ""} for r in rows]}

# ---- v318: open massacres for the «Рейд» tab — only those in PUBLIC chats (the chat has an @username: anyone can come in)
_mb_pub_un = {}
def _mb_chat_un(cid):
    """The chat's @username ('' for a private chat); asked from Telegram once in 6 hours."""
    c = _mb_pub_un.get(cid)
    if c and time.time() - c[1] < 6 * 3600:
        return c[0]
    r = tg_try("getChat", chat_id=cid)
    un = ((r.get("result") or {}).get("username") or "") if r.get("ok") else (c[0] if c else "")
    _mb_pub_un[cid] = (un, time.time())
    return un

_mb_pub_cache = {"at": 0, "games": []}
def mb_public(user):
    now = time.time()
    if now - _mb_pub_cache["at"] > 15:
        with db_lock:
            rows = db.execute("SELECT id, chat_id, chat_title, title, prize, conds, max_n, reg_ends, start_at, status, n, finished FROM mb_games "
                              "WHERE status IN ('reg','running') OR (status='done' AND finished>?) ORDER BY created DESC LIMIT 40",
                              (now - 6 * 3600,)).fetchall()
            cnt = {r[0]: (_mb_count(r[0]) if r[9] == "reg" else r[10]) for r in rows}
        out = []
        for r in rows:
            un = _mb_chat_un(r[1])
            if not un:
                continue            # a private chat: its massacre stays its own
            c = json.loads(r[5] or "{}")
            out.append({"gid": r[0], "title": r[3], "chat": r[2] or "", "link": "https://t.me/" + un, "status": r[9],
                        "count": cnt.get(r[0], 0), "max": r[6], "mode": c.get("mode", "arena"), "prize": r[4] or "",
                        "regEnds": int(r[7] * 1000), "startAt": int((r[8] or 0) * 1000),
                        "conds": {"chan": c.get("chan", ""), "nft": c.get("nft", 0), "prem": c.get("prem", 0),
                                  "min_messages": c.get("min_messages", 0), "message_period": c.get("message_period", "all"),
                                  "min_floor": c.get("min_floor", 0)}})
            if len(out) >= 12:
                break
        _mb_pub_cache.update(at=now, games=out)
    games = _mb_pub_cache["games"]
    with db_lock:
        mine = {r[0] for r in db.execute("SELECT gid FROM mb_players WHERE uid=?", (user["id"],)).fetchall()} if games else set()
    return 200, {"ok": True, "now": int(now * 1000), "games": [dict(g, joined=g["gid"] in mine) for g in games]}

# ---- the bot's posts while the battle runs: one summary every 10 s while the crowd is big, every kill by name at the end
def _mb_cls(p):
    """v405: the class after the name in the results post: « · Шаман»."""
    c = MB_CLS_RU.get(str(p.get("cls") or ""))
    return f" · {c}" if c else ""

def _mb_who(p):
    return mention(p["uid"], p["name"], p["username"])

def _mb_watch_kb(g, text="📺 Смотреть трансляцию"):
    return {"inline_keyboard": [[{"text": text, "url": app_link("mb_" + g["id"])}]]}

# v265: private messages of the battle (who fell, who won) go out one by one from a queue: the battle loop never waits
_mb_dm_q = queue.Queue()

def _mb_dm_worker():
    while True:
        uid, txt, kb = _mb_dm_q.get()
        try:
            with db_lock:
                ok = db.execute("SELECT can_pm FROM players WHERE id=?", (uid,)).fetchone()
            if not ok or not ok[0]:
                continue
            for _ in range(3):
                r = tg_try("sendMessage", chat_id=uid, text=txt, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
                if r.get("ok") or r.get("error_code") != 429:
                    break
                time.sleep(float(((r.get("parameters") or {}).get("retry_after")) or 2))
        except Exception as e:
            log.info("mb dm: %s", e)
        time.sleep(0.05)

threading.Thread(target=_mb_dm_worker, daemon=True).start()

def _mb_tell_fallen(g, parts, N, rows):
    """Everyone who fell in these rows hears in private who took him out and where he finished."""
    for r in rows:
        v, k = parts[r[1]], (parts[r[2]] if r[2] >= 0 else None)
        if not v.get("uid"):
            continue
        place = N - r[0]
        if place <= int(g["conds"].get("places", 1) or 1):
            continue                    # a prize place: one message at the end, with the place and the killer
        how = f"Тебя вынес {_mb_who(k)}." if k else f"Ты пал в комнате {(r[4] if len(r) > 4 else 0) + 1}."
        _mb_dm_q.put((v["uid"], f"☠️ <b>{html_esc(g['title'])}</b>: ты выбыл из бойни.\n\n"
                                f"{how}\nТвоё место: <b>{place}</b> из {N}.",
                      _mb_watch_kb(g, "📺 Досмотреть битву")))

def _mb_send(g, text, markup=None):
    p = {"chat_id": g["chat_id"], "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if markup:
        p["reply_markup"] = markup
    r = tg_try("sendMessage", **p)
    if not r.get("ok") and r.get("error_code") == 429:
        return float(((r.get("parameters") or {}).get("retry_after")) or 5)
    return 0.0

def mb_progress(g):
    if not g["log"]:
        return
    now = time.time()
    if now < g["last_post"]:
        return                      # Telegram asked to slow down
    proto, rows = json.loads(g["proto"]), json.loads(g["log"])
    parts, N = proto["fighters"], len(proto["fighters"])
    t = now - g["start_at"]
    posted = g["posted"]
    due = [r for r in rows[posted:] if r[3] <= t]
    if not due:
        if posted >= N - 1:
            mb_finish(g)
        return
    left_after = N - 1 - (posted + len(due))
    lines, wait = [], 0.0
    if N - 1 - posted > 15 and left_after > 15:
        if now - (g["last_post"] or g["start_at"]) < 10 and left_after > 15:
            return                  # collect for the 10-second summary
        k = len(due)
        lines.append(f"💀 За последние 10 секунд погибли {k} {plural_ru(k, 'боец', 'бойца', 'бойцов')}.\n🩸 Осталось бойцов: <b>{left_after + 1}</b>")
        for m in (250, 100, 50, 25):
            if left_after + 1 < m <= N - posted:      # this summary crossed the mark
                lines.append(f"🔥 В живых меньше {m} бойцов!")
                break
    else:
        for r in due:
            alive = N - 1 - r[0]
            if r[2] < 0:      # v290 «Комнаты»: the monsters took him
                lines.append(f"☠️ {_mb_who(parts[r[1]])} пал в комнате {(r[4] if len(r) > 4 else 0) + 1}\n🩸 Осталось бойцов: <b>{alive}</b>")
            else:
                lines.append(f"☠️ {_mb_who(parts[r[1]])} уничтожен бойцом {_mb_who(parts[r[2]])}\n🩸 Осталось бойцов: <b>{alive}</b>")
            if alive == 2:
                a, b = [parts[i] for i in range(N) if i not in {x[1] for x in rows[:r[0] + 1]}][:2]
                lines.append(f"⚔️ <b>Финальная дуэль:</b> {_mb_who(a)} против {_mb_who(b)}")
    wait = _mb_send(g, "\n\n".join(lines), _mb_watch_kb(g))   # the last blows too: their own message, before the results
    told = 0
    with db_lock:
        if wait:
            db.execute("UPDATE mb_games SET last_post=? WHERE id=?", (now + wait, g["id"]))
        else:
            told = db.execute("UPDATE mb_games SET posted=?, last_post=? WHERE id=? AND posted=?", (posted + len(due), now, g["id"], posted)).rowcount
        db.commit()
    if told:
        _mb_tell_fallen(g, parts, N, due)
    if not wait and posted + len(due) >= N - 1:
        g = _mb_row(g["id"])
        mb_finish(g)

MB_ROOM_LIMIT = 45   # seconds a room may last in «Комнаты» (Logic.mbRoomsRun)
MB_CLS_RU = {"knight": "Рыцарь", "mage": "Маг", "necro": "Некромант", "gladiator": "Гладиатор", "samurai": "Самурай", "shaman": "Шаман", "executioner": "Палач", "fairy": "Фея", "pistoleer": "Пистольер", "candle": "Свечник"}
_mb_font = None
def mb_card_png(cls, name):
    """The winner's card: his class standing in the steel set (a/mbcard_<class>.bin, raw 640×640 RGB),
    his nick written on the plate in the game's pixel font (a/mbfont.json), packed as PNG. None if the pieces are missing."""
    global _mb_font
    try:
        raw = bytearray(zlib.decompress(open(os.path.join(PUBLIC, "a", f"mbcard_{cls if cls in MB_CLS_RU else 'knight'}.bin"), "rb").read()))
        if _mb_font is None:
            _mb_font = json.load(open(os.path.join(PUBLIC, "a", "mbfont.json"), encoding="utf-8"))
    except Exception as e:
        log.warning("mb card: %s", e)
        return None
    W = 640
    glyphs, gh = _mb_font["g"], _mb_font["h"]
    text = "".join(ch if ch in glyphs else "?" for ch in name)[:32] or "?"
    tw = sum(len(glyphs[ch][0]) if glyphs[ch] else 4 for ch in text) + len(text) - 1
    sc = next((k for k in (4, 3, 2) if tw * k <= 500), 1)
    x0, y0 = (W - tw * sc) // 2, 585 - gh * sc // 2
    def put(x, y, col):
        if 0 <= x < W and 0 <= y < W:
            i = (y * W + x) * 3
            raw[i:i + 3] = col
    for dx, dy, col in [(o[0], o[1], (10, 7, 16)) for o in ((-1, 0), (1, 0), (0, -1), (0, 1), (1, 1))] + [(0, 0, (255, 210, 74))]:
        x = x0
        for ch in text:
            rows = glyphs[ch]
            for gy, row in enumerate(rows):
                for gx, bit in enumerate(row):
                    if bit == "1":
                        for yy in range(sc):
                            for xx in range(sc):
                                put(x + gx * sc + xx + dx * sc, y0 + gy * sc + yy + dy * sc, col)
            x += ((len(rows[0]) if rows else 4) + 1) * sc
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    rows = b"".join(b"\x00" + bytes(raw[y * W * 3:(y + 1) * W * 3]) for y in range(W))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", W, W, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))

def mb_places(proto, k):
    """The first k places: the winner, then whoever fell last."""
    parts, order = proto["fighters"], proto["order"]
    return [parts[order[len(order) - p]] for p in range(1, min(k, len(order)) + 1)]

def mb_finish(g):
    """The last blow has fallen: the prizes land once, under the lock, whatever restarts happen (status changes once)."""
    with db_lock:
        cur = _mb_row(g["id"])
        if not cur or cur["status"] != "running":
            return
        if not db.execute("UPDATE mb_games SET status='done', finished=? WHERE id=? AND status='running'", (time.time(), g["id"])).rowcount:
            return
        proto = json.loads(cur["proto"])
        top = mb_places(proto, cur["conds"].get("places", 1))
        ps = mb_prize_list(cur)
        # v271: the skips of each prize place land on the winner's account at once; places nobody took give them back
        for i, p in enumerate(ps, 1):
            k = int(p.get("sk") or 0)
            if not k:
                continue
            if i <= len(top) and top[i - 1].get("uid"):
                db.execute("UPDATE players SET skips=skips+? WHERE id=?", (k, top[i - 1]["uid"]))
                db.execute("INSERT INTO star_ledger(uid, delta, what, n, ts) VALUES(?,?,?,?,?)", (top[i - 1]["uid"], 0, "massacre-prize-skips", k, time.time()))
            else:
                mb_sk_refund(cur, k, "massacre-skips-back")
        db.commit()
    _mb_cache.pop(g["id"], None)
    _mb_results(g["id"])

def _mb_results(gid):
    """v465: the results post (the winner's card, else plain text) must go out — a refusal by Telegram (429, a hiccup)
    used to lose it forever, because the game was already «done» and mb_loop never looked at it again. A failed attempt
    leaves the «results_sent» flag unset, and mb_loop comes back to it until the post is delivered."""
    with db_lock:
        cur = _mb_row(gid)
    if not cur or cur["status"] != "done" or (cur.get("flags") or {}).get("results_sent"):
        return
    failed = False
    try:
        proto = json.loads(cur["proto"])
        N = len(proto["fighters"])
        top = mb_places(proto, cur["conds"].get("places", 1))
        ps = mb_prize_list(cur)
        w = top[0]
        # v318: who knocked out the most (monsters in «Комнаты» don't count); a tie goes to the one who stood longer
        kc, place_of = {}, {v: k for k, v in enumerate(proto.get("order") or [])}
        for r in json.loads(cur["log"] or "[]"):
            if r[2] is not None and r[2] >= 0:
                kc[r[2]] = kc.get(r[2], 0) + 1
        tk = max(kc, key=lambda i: (kc[i], place_of.get(i, -1))) if kc else None
        tn = kc.get(tk, 0) if tk is not None else 0
        rows = [f"{MB_MEDAL.get(i, f'{i}.')} {_mb_who(p)}{_mb_cls(p)}" + (f" — {mb_prize_html(ps[i - 1])}" if i <= len(ps) else "") for i, p in enumerate(top, 1)]
        cap = (f"🏆 <b>Итоги: {html_esc(cur['title'])}</b>\n\n"
               f"Последним на ногах остался {_mb_who(w)}{_mb_cls(w)}\n\n"
               + ("Призовые места:\n" if len(top) > 1 else "Приз:\n") + "\n".join(rows) + "\n\n"
               + (f"🗡 Больше всех выбил: {_mb_who(proto['fighters'][tk])}{_mb_cls(proto['fighters'][tk])} — {tn} {plural_ru(tn, 'боец', 'бойца', 'бойцов')}\n\n" if tn > 0 else "")
               + f"👥 Бойцов было {N}. "
               + ("Честный бой: исход решила сама битва, без жребия." if proto.get("mode") == "fair"
                  else "Честный бой в комнатах башни." if proto.get("mode") == "rooms"
                  else "Жребий учитывал прокачку: шанс у каждого от ×0,7 до ×1,5."))
        kb = {"inline_keyboard": [[{"text": "🎬 Реплей бойни", "url": app_link("mb_" + cur["id"])}]]}
    except Exception as e:
        log.warning("mb results build: %s", e)
        failed = True
    if not failed:
        try:
            png = mb_card_png(w["cls"], "@" + w["username"] if w.get("username") else (w.get("name") or "Победитель"))
        except Exception as e:
            log.warning("mb card: %s", e)
            png = None
        ok = False
        try:
            r = tg_multipart("sendPhoto", {"photo": ("winner.png", png, "image/png")}, chat_id=cur["chat_id"], caption=cap,
                             parse_mode="HTML", reply_markup=kb) if png else {"ok": False}
            ok = bool(r.get("ok"))
        except Exception as e:
            log.warning("mb card send: %s", e)
        if not ok:
            ok = _mb_send(cur, cap, kb) == 0.0
        if not ok:
            failed = True
    if failed:
        with db_lock:
            g2 = _mb_row(gid)
            if g2 and not (g2.get("flags") or {}).get("results_sent"):
                db.execute("UPDATE mb_games SET flags=? WHERE id=?", (json.dumps(dict(g2["flags"], res_at=time.time())), gid))
                db.commit()
        return
    with db_lock:
        g2 = _mb_row(gid)
        if g2:
            db.execute("UPDATE mb_games SET flags=? WHERE id=?", (json.dumps(dict(g2["flags"], results_sent=1)), gid))
            db.commit()
    killer = {r[1]: r[2] for r in json.loads(cur["log"] or "[]")}
    idx = {id(p): i for i, p in enumerate(proto["fighters"])}
    for i, p in enumerate(top, 1):
        k = killer.get(idx.get(id(p)))
        if p.get("uid"):
            _mb_dm_q.put((p["uid"], (f"🏆 <b>{html_esc(cur['title'])}</b>: ты победил! Последним на ногах остался именно ты."
                                     if i == 1 else f"🏅 <b>{html_esc(cur['title'])}</b>: ты занял {i} место из {N}."
                                     + (f"\nТебя вынес {_mb_who(proto['fighters'][k])}." if k is not None and k >= 0 else ""))
                          + (("\n\nТвой приз: " + mb_prize_html(ps[i - 1]) + ". "
                              + ("Пропуски уже на твоём счёте в игре." if ps[i - 1].get("sk") and ps[i - 1]["n"] == mb_sk_txt(ps[i - 1]["sk"])
                                 else "Пропуски уже на твоём счёте, остальное — организатор свяжется с тобой." if ps[i - 1].get("sk")
                                 else "Организатор свяжется с тобой.")) if i <= len(ps) else ""),
                          {"inline_keyboard": [[{"text": "🎬 Реплей бойни", "url": app_link("mb_" + cur["id"])}]]}))
    if cur["post_mid"]:
        tg_try("unpinChatMessage", chat_id=cur["chat_id"], message_id=cur["post_mid"])
    if (cur.get("flags") or {}).get("pin_mid"):       # v328: the «pinned» service line goes with the pin
        tg_try("deleteMessage", chat_id=cur["chat_id"], message_id=cur["flags"]["pin_mid"])
    tg_try("sendMessage", chat_id=cur["by_uid"], parse_mode="HTML",
           text=f"🏆 Бойня «{html_esc(cur['title'])}» окончена. Кому что отдать (пропуски бот уже начислил сам):\n"
                + "\n".join(f"{i}. {_mb_who(p)} (id {p['uid']})" + (f" — {mb_prize_html(ps[i - 1])}" if i <= len(ps) else "") for i, p in enumerate(top, 1)),
           disable_web_page_preview=True)

def mb_loop():
    while True:
        tx_end()     # v391: the last round's reads must not leave this thread's connection «idle in transaction»
        time.sleep(1)
        try:
            now = time.time()
            with db_lock:
                ids = db.execute("SELECT id, status, reg_ends, plan_at FROM mb_games WHERE status IN ('reg','running') "
                                 "OR (status='done' AND finished>?)", (now - 7200,)).fetchall()
            for gid, status, reg_ends, plan_at in ids:
                if status == "done":
                    # v465: a results post Telegram refused (429, a hiccup) is retried until it goes out
                    with db_lock:
                        g = _mb_row(gid)
                    fl = g["flags"] if g else {}
                    if not fl.get("results_sent") and now - float(fl.get("res_at") or 0) >= 20:
                        _mb_results(gid)
                    continue
                if status == "reg":
                    if now >= max(reg_ends, plan_at - MB_LEAD_IN):
                        mb_draw(gid)
                    else:
                        with db_lock:
                            g = _mb_row(gid)
                            n = _mb_count(gid)
                        if g["post_mid"] and n != g["last_n"] and now - g["last_edit"] > 20:
                            kb = {"inline_keyboard": [[{"text": "⚔️ Участвовать", "url": app_link("mb_" + gid)}]]}
                            if g["conds"].get("photo"):      # a post made by v258 with the gift's picture
                                tg_try("editMessageCaption", chat_id=g["chat_id"], message_id=g["post_mid"], caption=_mb_announce_text(g, n), parse_mode="HTML", reply_markup=kb)
                            else:
                                tg_try("editMessageText", chat_id=g["chat_id"], message_id=g["post_mid"], text=_mb_announce_text(g, n), parse_mode="HTML", reply_markup=kb)
                            with db_lock:
                                db.execute("UPDATE mb_games SET last_n=?, last_edit=? WHERE id=?", (n, now, gid))
                                db.commit()
                else:
                    with db_lock:
                        g = _mb_row(gid)
                    if not g["log"]:
                        threading.Thread(target=mb_compute, args=(gid,), daemon=True).start()   # after a restart in the middle
                        continue
                    if now >= g["start_at"]:
                        if not g["flags"].get("go"):
                            with db_lock:
                                db.execute("UPDATE mb_games SET flags=? WHERE id=?", (json.dumps(dict(g["flags"], go=1)), gid))
                                db.commit()
                            _mb_send(g, f"⚔️ <b>{html_esc(g['title'])}</b>: битва началась! Бойцов: <b>{g['n']}</b>",
                                     {"inline_keyboard": [[{"text": "📺 Смотреть трансляцию", "url": app_link("mb_" + gid)}]]})
                            continue
                        mb_progress(g)
        except Exception as e:
            log.warning("mb loop: %s", e)

def _json_default(o):
    # PostgreSQL widens SUM(bigint) to numeric, so psycopg2 hands back a Decimal and json.dumps chokes.
    # The game and the browser only need a number: whole values become int, anything else a float.
    if isinstance(o, decimal.Decimal):
        return int(o) if o == o.to_integral_value() else float(o)
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


class Handler(BaseHTTPRequestHandler):
    # v389: a client that opens a connection and then goes silent (a phone that lost its network, a half-sent request) used to hold
    # its worker and its file descriptor forever; with a fixed worker pool they piled up to the 1024-descriptor limit and the app
    # stopped answering. Every socket read now gives up after this many seconds.
    timeout = 30
    server_version = "Emberspire"

    # v385 SECURITY: one place adds the browser-side protections to every answer (pages, JSON, pictures, media).
    # The CSP keeps 'unsafe-inline' because the page carries its scripts and styles inline; images may come from any
    # https host (NFT previews from fragment.com); frame-ancestors names the Telegram web clients, which show Mini
    # Apps inside an iframe. X-Frame-Options cannot list origins, so a DENY/SAMEORIGIN there would break the app on
    # web.telegram.org — it is left out on purpose and the CSP frame-ancestors covers clickjacking instead.
    SECURITY_HEADERS = (
        ("Strict-Transport-Security", "max-age=31536000; includeSubDomains"),
        ("X-Content-Type-Options", "nosniff"),
        ("Referrer-Policy", "no-referrer"),
        ("Permissions-Policy", "geolocation=(), microphone=(), camera=(), payment=()"),
        ("Content-Security-Policy",
         "default-src 'self'; "
         "script-src 'self' 'unsafe-inline' https://telegram.org https://*.telegram.org; "
         "style-src 'self' 'unsafe-inline'; "
         "img-src 'self' data: blob: https:; "
         "media-src 'self' data: blob:; font-src 'self' data:; "
         "connect-src 'self'; frame-ancestors 'self' https://*.telegram.org https://telegram.org https://*.t.me; "
         "base-uri 'none'; form-action 'none'; object-src 'none'"),
    )

    def end_headers(self):
        for k, v in self.SECURITY_HEADERS:
            self.send_header(k, v)
        BaseHTTPRequestHandler.end_headers(self)

    def log_message(self, fmt, *args):
        pass

    def send_bytes(self, code, raw, ctype, cache="no-cache"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", cache)
        if ctype.startswith("application/json"):
            self.send_header("X-Now", str(int(time.time() * 1000)))   # v410: the game's clock (rest timers) follows the server, not the phone
        try:
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass    # the player closed the app before the answer arrived: nothing to do

    def send_media(self, raw, ctype):
        """Pictures and the title video. iPhones play a video only from a server that answers byte ranges (206)."""
        # v196: a week in the phone's cache, and after that a cheap check (304) instead of the whole video or song again
        lm = getattr(self, "_media_mtime", None)
        lms = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(lm)) if lm else None
        if lms and self.headers.get("If-Modified-Since") == lms and not self.headers.get("Range"):
            self.send_response(304)
            self.send_header("Last-Modified", lms)
            self.send_header("Cache-Control", "public, max-age=604800")
            self.end_headers()
            return
        rng = self.headers.get("Range", "")
        start, end = 0, len(raw) - 1
        partial = False
        if rng.startswith("bytes="):
            try:
                a_, b_ = rng[6:].split(",")[0].split("-")
                if a_:
                    start, end = int(a_), (int(b_) if b_ else len(raw) - 1)
                else:
                    start = max(0, len(raw) - int(b_))
                end = min(end, len(raw) - 1)
                partial = start <= end
            except ValueError:
                partial = False
            if not partial:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(raw)}")
                self.end_headers()
                return
        body = raw[start:end + 1]
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=604800")
        if lms:
            self.send_header("Last-Modified", lms)
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(raw)}")
        try:
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, code, obj):
        self.send_bytes(code, json.dumps(obj, ensure_ascii=False, default=_json_default).encode(), "application/json; charset=utf-8", "no-store")

    def signed(self):
        u, f = check_init_data(self.headers.get("X-Init-Data", ""))
        if u:
            _ONLINE[u["id"]] = time.time()     # v384: who has the game open right now (for /stats)
        return u, f

    def body(self, limit):
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n > limit:
                return None
            b = json.loads(self.rfile.read(n) or b"{}")
            return b if isinstance(b, dict) else {}
        except (ValueError, TypeError):
            return {}

    def send_nftimg(self, n):
        """The picture of a Telegram NFT gift, taken from Fragment once and kept on our server: some players' networks
        do not reach fragment.com, and a picture from the game's own address always loads."""
        n = str(n).lower()
        if not NFT_IMG_RE.match(n):
            return self.send_json(400, {"ok": False})
        data = nft_img(n)
        if not data:
            return self.send_json(404, {"ok": False})
        self.send_response(200)
        self.send_header("Content-Type", "image/webp")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=604800")
        self.end_headers()
        self.wfile.write(data)

    def _method_not_allowed(self):
        # v385: a clear answer instead of the base class' 501 HTML page for the methods we don't serve
        return self.send_json(405, {"ok": False, "reason": "method not allowed"})

    do_OPTIONS = do_PUT = do_DELETE = do_PATCH = _method_not_allowed

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        path = url.path
        if path == "/api/health":
            return self.send_json(200, {"ok": True})
        if path == "/api/time":
            return self.send_json(200, {"now": int(time.time() * 1000)})
        if path == "/api/notice":
            return self.send_json(*notice_get())
        if path == "/api/season":
            return self.send_json(*season_get())
        if path == "/api/nftimg":
            return self.send_nftimg(urllib.parse.parse_qs(url.query).get("n", [""])[0])
        if path.startswith("/api/"):
            u, f = self.signed()
            if not u:
                return self.send_json(401, {"ok": False, "reason": "not signed in"})
            # v450: a registered hero is already in the players table — don't make every read queue behind the global lock
            # only to touch «seen». Registration, «seen» and the daily activity still happen on the first contact (a player
            # not yet in _FLOOR) and on every save. Same idea as the /api/fight/go fast path in do_POST.
            if u["id"] not in _FLOOR:
                ensure_player(u)
            if path == "/api/gate":
                return self.send_json(*gate_get(u, f))
            if not gate_pass(u, f):     # v354: the game is shut — only the owner and those he let in
                return self.send_json(423, {"ok": False, "gate": 1, "reason": "ban" if is_banned(u["id"]) else "gate", "ban": 1 if is_banned(u["id"]) else 0})
            if path == "/api/leaderboard/page":
                return self.send_json(*leaderboard_page(u, urllib.parse.parse_qs(url.query)))
            if path == "/api/leaderboard":
                return self.send_json(*leaderboard(u, urllib.parse.parse_qs(url.query).get("cls", [""])[0]))
            if path == "/api/mb/state":
                return self.send_json(*mb_state(u, urllib.parse.parse_qs(url.query)))
            if path == "/api/mb/proto":
                return self.send_json(*mb_proto(u, urllib.parse.parse_qs(url.query)))
            if path == "/api/mb/mine":
                return self.send_json(*mb_mine(u))
            if path == "/api/mb/public":
                return self.send_json(*mb_public(u))
            if path == "/api/mb/chats":
                return self.send_json(*mb_chats(u, urllib.parse.parse_qs(url.query)))
            if path == "/api/ref":
                return self.send_json(*ref_info(u))
            if path == "/api/partner":
                return self.send_json(*partner_info(u))
            if path == "/api/partner/refs":
                return self.send_json(*partner_refs(u, urllib.parse.parse_qs(url.query)))
            if path == "/api/admin/partners":
                return self.send_json(*admin_partners(u))
            if path == "/api/admin/ads":
                return self.send_json(*admin_ads(u))
            if path == "/api/admin/partners2":
                return self.send_json(*admin_partners2(u))
            if path == "/api/admin/slice":
                return self.send_json(*admin_slice(u))
            if path == "/api/raid":
                return self.send_json(*raid_get(u, f, urllib.parse.parse_qs(url.query).get("ci", [""])[0]))
            if path == "/api/raid/stats":
                return self.send_json(*raid_stats(u, urllib.parse.parse_qs(url.query).get("ci", [""])[0], f))
            if path == "/api/save":
                return self.send_json(*save_get(u, urllib.parse.parse_qs(url.query)))
            if path == "/api/duel":
                return self.send_json(*duel_get(u, urllib.parse.parse_qs(url.query).get("id", [""])[0]))
            if path == "/api/duel/mine":
                return self.send_json(*duel_mine(u))
            if path == "/api/admin/ac":
                return self.send_json(*ac_admin_get(u))
            if path == "/api/gift/find":
                return self.send_json(*gift_find(u, urllib.parse.parse_qs(url.query)))
            if path == "/api/stars":
                return self.send_json(*stars_get(u))
            if path == "/api/quests":
                return self.send_json(*quests_get(u))
            if path == "/api/ny":
                return self.send_json(*ny_get(u))
            if path == "/api/nft":
                return self.send_json(*nft_mine(u))
            if path == "/api/gr":
                return self.send_json(*gr_get(u, urllib.parse.parse_qs(url.query).get("id", [""])[0]))
            if path == "/api/gr/mine":
                return self.send_json(*gr_mine(u))
            if path == "/api/gr/list":
                return self.send_json(*gr_list(u))
            if path == "/api/clan":
                return self.send_json(*clan_state(u))
            if path == "/api/clan/search":
                return self.send_json(*clan_search(u, urllib.parse.parse_qs(url.query).get("q", [""])[0]))
            if path == "/api/cw/list":
                return self.send_json(*cw_list(u))
            if path == "/api/cw/get":
                return self.send_json(*cw_get(u, urllib.parse.parse_qs(url.query).get("id", [""])[0]))
            if path == "/api/clan/get":
                return self.send_json(*clan_get(u, urllib.parse.parse_qs(url.query).get("id", [""])[0]))
            if path == "/api/admin/clans":
                return self.send_json(*clan_admin_list(u))
            if path == "/api/wb":
                return self.send_json(*wb_state(u))
            if path == "/api/wb/get":
                return self.send_json(*wb_get(u, urllib.parse.parse_qs(url.query).get("id", [""])[0]))
            if path == "/api/admin/player":
                return self.send_json(*admin_player(u, urllib.parse.parse_qs(url.query)))
            if path == "/api/admin/dash":
                return self.send_json(*dash_data(u, urllib.parse.parse_qs(url.query)))
            if path == "/api/ghost":
                return self.send_json(*ghost_find(u, urllib.parse.parse_qs(url.query).get("room", ["0"])[0]))
            return self.send_json(404, {"ok": False})
        if path in ("/stats", "/stats/"):
            return self.send_bytes(200, STATS_PAGE.encode(), "text/html; charset=utf-8", "no-store")
        if path.startswith("/cards/"):
            name = os.path.basename(path)
            full = os.path.join(CARDS, name)
            if not name.endswith(".jpg") or not os.path.isfile(full):
                return self.send_json(404, {"ok": False})
            with open(full, "rb") as fh:
                return self.send_bytes(200, fh.read(), "image/jpeg", "public, max-age=604800")
        # static files from ./public, index.html for the root
        rel = "index.html" if path in ("", "/") else "terms.html" if path in ("/terms", "/terms/") else path.lstrip("/")
        full = os.path.normpath(os.path.join(PUBLIC, rel))
        if not full.startswith(PUBLIC + os.sep) or not os.path.isfile(full):
            return self.send_json(404, {"ok": False})
        with open(full, "rb") as fh:
            raw = fh.read()
        if full.endswith((".mp4", ".jpg", ".png", ".webm", ".mp3")):
            self._media_mtime = int(os.path.getmtime(full))
            return self.send_media(raw, mimetypes.guess_type(full)[0] or "application/octet-stream")
        if full.endswith(".html"):
            # tell the game the bot and Mini App names, so invite links point to the right place
            cfg = f'<script>window.EMBER_BOT={json.dumps(BOT_USERNAME)};window.EMBER_APP={json.dumps(APP_NAME)};</script>'
            raw = raw.replace(b"<head>", b"<head>" + cfg.encode(), 1)
            if b"{{SUPPORT" in raw:
                sup = SUPPORT_URL or (f"https://t.me/{BOT_USERNAME}" if BOT_USERNAME else "#")
                raw = raw.replace(b"{{SUPPORT}}", _html.escape(sup).encode()).replace(b"{{SUPPORT_TEXT}}", _html.escape("Написать в поддержку" if SUPPORT_URL else "Написать боту").encode())
        # v196: an ETag (a phone that has this version gets a tiny 304), brotli for pages and scripts (≈20% smaller than gzip),
        # and the picture files in public/a/ (their names carry a hash) are kept by phones for a year
        etag = '"' + hashlib.md5(raw).hexdigest()[:20] + '"'
        cache = "public, max-age=31536000, immutable" if rel.startswith("a/") else "no-cache"
        if self.headers.get("If-None-Match", "") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.end_headers()
            return
        ctype = (mimetypes.guess_type(full)[0] or "application/octet-stream") + ("; charset=utf-8" if full.endswith((".html", ".js")) else "")
        enc = None
        if full.endswith((".html", ".js")) and "br" in self.headers.get("Accept-Encoding", "") and len(raw) > 2048:
            br = brotli_of(raw, etag)
            if br:
                raw, enc = br, "br"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", cache)
        self.send_header("ETag", etag)
        self.send_header("Vary", "Accept-Encoding")
        if enc:
            self.send_header("Content-Encoding", enc)
        try:
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def tg_update(self):
        """Accept an update the TypeScript bot relayed to us. This bot is the only
        getUpdates poller, so it hands us the updates we own (/boss, inline duels,
        admin/support commands, my_chat_member, Stars top-ups). The body is the raw
        Telegram update; the request is authorised with the token both containers share."""
        if not BOT_TOKEN or self.headers.get("X-TG-Forward", "") != BOT_TOKEN:
            return self.send_json(403, {"ok": False})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            upd = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception as e:
            log.warning("tg-update body: %s", e)
            return self.send_json(400, {"ok": False})
        if upd.get("_mb_message"):
            try:
                mb_count_message(upd["_mb_message"])
            except Exception:
                log.exception("massacre message counter")
                return self.send_json(503, {"ok": False})
            return self.send_json(200, {"ok": True})
        threading.Thread(target=_handle_update_safe, args=(upd,), daemon=True).start()
        return self.send_json(200, {"ok": True})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/tg-update":
            return self.tg_update()
        u, f = self.signed()
        if not u:
            return self.send_json(401, {"ok": False, "reason": "not signed in"})
        if path not in ("/api/stars/invoice", "/api/stars/skip", "/api/fight/go") and not rate_ok(u["id"], "post"):
            return self.send_json(429, {"ok": False, "reason": "slow"})
        # Known fighters are already registered. Keep signature, ban, gate and
        # fight-specific rate checks, but don't queue behind every autosave to mark seen.
        is_new = False if path == "/api/fight/go" and u["id"] in _FLOOR else ensure_player(u)
        body = self.body(600_000 if path in ("/api/share/prepare", "/api/duel/card") else 2_000_000 if path == "/api/save" else 16_384 if path == "/api/ev" else 4096)
        if body is None:
            return self.send_json(413, {"ok": False})
        if path == "/api/admin/gate":
            return self.send_json(*gate_set(u, body))
        if path == "/api/admin/ban":
            return self.send_json(*admin_ban(u, body))
        if not gate_pass(u, f):     # v354: the game is shut — only the owner and those he let in
            return self.send_json(423, {"ok": False, "gate": 1, "reason": "ban" if is_banned(u["id"]) else "gate", "ban": 1 if is_banned(u["id"]) else 0})
        routes = {
            "/api/score": lambda: submit_score(u, body),
            "/api/hello": lambda: hello(u, f, is_new, body),
            "/api/ev": lambda: ev_log(u, body),
            "/api/ref/claim": lambda: ref_claim(u),
            "/api/partner/code": lambda: partner_code(u),
            "/api/partner/enter": lambda: partner_attach_api(u, body),
            "/api/partner/withdraw": lambda: partner_withdraw(u),
            "/api/admin/partner": lambda: admin_partner_set(u, body),
            "/api/admin/ads": lambda: admin_ads_set(u, body),
            "/api/admin/partners2": lambda: admin_partner2_set(u, body),
            "/api/admin/partner/pay": lambda: admin_partner_pay(u, body),
            "/api/raid/hit": lambda: raid_hit(u, f, body),
            "/api/raid/join": lambda: raid_join(u, f, body),
            "/api/raid/claim": lambda: raid_claim(u, f, body),
            "/api/save": lambda: save_put(u, body),
            "/api/session/ping": lambda: session_ping(u, body),
            "/api/quests/channel": lambda: quest_channel(u),
            "/api/admin/notice": lambda: notice_set(u, body),
            "/api/admin/rest": lambda: rest_cfg_set(u, body),
            "/api/admin/clslock": lambda: cls_lock_set(u, body),
            "/api/admin/wipe": lambda: admin_wipe(u, body),
            "/api/admin/cwtest": lambda: admin_cwtest(u, body),
            "/api/admin/skips": lambda: admin_skips(u, body),
            "/api/admin/season": lambda: season_set(u, body),
            "/api/admin/ac": lambda: ac_admin_set(u, body),
            "/api/stars/topup": lambda: stars_topup(u, body),
            "/api/stars/invoice": lambda: stars_invoice(u, body),
            "/api/admin/stars": lambda: stars_mode(u, body),
            "/api/stars/buy": lambda: stars_buy(u, body),
            "/api/gift/send": lambda: gift_send(u, body),
            "/api/gift/take": lambda: gift_take(u, body),
            "/api/stars/skip": lambda: stars_skip(u, body),
            "/api/fight/go": lambda: fight_go(u, body),
            "/api/wheel/spin": lambda: wheel_spin(u, body),
            "/api/luck": lambda: luck_spin(u, body),
            "/api/luck/info": lambda: luck_info(u),
            "/api/quests/claim": lambda: quests_claim(u, body),
            "/api/ny/open": lambda: ny_open(u, body),
            "/api/admin/ny": lambda: admin_ny(u, body),
            "/api/nft/boss": lambda: nft_boss(u, body),
            "/api/nft/withdraw": lambda: nft_withdraw(u, body),
            "/api/notify": lambda: notify_set(u, body),
            "/api/rest": lambda: rest_set(u, body),
            "/api/share/prepare": lambda: share_prepare(u, body),
            "/api/duel/new": lambda: duel_new(u, body),
            "/api/duel/accept": lambda: duel_accept(u, body),
            "/api/duel/direct": lambda: duel_direct(u, body),
            "/api/duel/decline": lambda: duel_decline(u, body),
            "/api/duel/cancel": lambda: duel_cancel(u, body),
            "/api/ghost/fight": lambda: ghost_fight(u, body),
            "/api/duel/card": lambda: duel_card(u, body),
            "/api/gr/new": lambda: gr_new(u, body),
            "/api/gr/join": lambda: gr_join(u, body),
            "/api/gr/leave": lambda: gr_leave(u, body),
            "/api/gr/kick": lambda: gr_kick(u, body),
            "/api/gr/start": lambda: gr_start(u, body),
            "/api/gr/claim": lambda: gr_claim(u, body),
            "/api/gr/bot": lambda: gr_bot(u, body),
            "/api/gr/public": lambda: gr_public(u, body),
            "/api/cw/challenge": lambda: cw_challenge(u, body),
            "/api/cw/answer": lambda: cw_answer(u, body),
            "/api/cw/claim": lambda: cw_claim(u, body),
            "/api/clan/create": lambda: clan_create(u, body),
            "/api/clan/join": lambda: clan_join(u, body),
            "/api/clan/unapply": lambda: clan_unapply(u, body),
            "/api/clan/expand": lambda: clan_expand(u, body),
            "/api/clan/decide": lambda: clan_decide(u, body),
            "/api/clan/deputy": lambda: clan_deputy(u, body),
            "/api/clan/chat": lambda: clan_chat_set(u, body),
            "/api/clan/daily": lambda: clan_daily(u, body),
            "/api/clan/leave": lambda: clan_leave(u, body),
            "/api/clan/kick": lambda: clan_kick(u, body),
            "/api/admin/clan/del": lambda: clan_admin_del(u, body),
            "/api/wb/join": lambda: wb_join(u, body),
            "/api/wb/leave": lambda: wb_leave(u, body),
            "/api/wb/bot": lambda: wb_bot(u, body),
            "/api/wb/claim": lambda: wb_claim(u, body),
            "/api/mb/new": lambda: mb_new(u, body),
            "/api/mb/join": lambda: mb_join(u, body),
            "/api/mb/fighter": lambda: mb_fighter(u, body) if rate_ok(u["id"], "mbfighter") else (429, {"ok": False}),
            "/api/mb/cancel": lambda: mb_cancel(u, body),
            "/api/admin/mbprice": lambda: mb_price_set(u, body),
        }
        fn = routes.get(path)
        return self.send_json(*(fn() if fn else (404, {"ok": False})))

# ---------------------------------------------------------------- statistics for the owner (v193)
_ev_rate = {}
def ev_log(user, body):
    """The game sends fights on new floors in small batches: floor, boss/elite/ordinary, win, which try, the hero."""
    uid, now = user["id"], time.time()
    w = _ev_rate.get(uid)
    if not w or now - w[0] > 600:
        w = _ev_rate[uid] = [now, 0]
    stuck = body.get("stuck")
    if isinstance(stuck, dict) and w[1] < 400:
        w[1] += 20        # v443: the game found its «Сражаться» button held and let it go — the log says what held it
        log.warning("fight button %s %s: %s", stuck.get("kind") or "stuck", uid, json.dumps(stuck, ensure_ascii=False)[:700])
    evs = body.get("ev")
    if not isinstance(evs, list):
        return 400, {"ok": False}
    rows = []
    for e in evs[:20]:
        if not isinstance(e, dict) or w[1] >= 400:      # a hero can't fight more than ~40 times a minute: anything past that is noise
            break
        w[1] += 1
        kind = e.get("k") if e.get("k") in ("n", "e", "b") else "n"
        rows.append((uid, now, as_int(e.get("r"), 1, 100000), kind, 1 if e.get("w") else 0, as_int(e.get("t"), 1, 1000),
                     as_int(e.get("d"), 0, 3600), str(e.get("c") or "")[:16], as_int(e.get("l"), 1, 100000),
                     as_int(e.get("hp"), 0, 10**12), as_int(e.get("atk"), 0, 10**12), as_int(e.get("df"), 0, 10**12),
                     as_int(e.get("q"), 0, 60), 1 if e.get("a") else 0))
    if rows:
        with db_lock:
            db.executemany("INSERT INTO fight_log VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            db.commit()
    return 200, {"ok": True}

def _median(a):
    a = sorted(a)
    return 0 if not a else a[len(a) // 2] if len(a) % 2 else (a[len(a) // 2 - 1] + a[len(a) // 2]) / 2

SPEND_RU = {"skips": "Пропуск отдыха", "luck": "Удача", "reset": "Сброс умений", "path": "Сброс пути", "class": "Смена класса",
            "autofarm": "Автофарм"}
BANDS = [(1, 99, "1–99"), (100, 299, "100–299"), (300, 599, "300–599"), (600, 10**9, "600+")]
FLOOR_BUCKETS = [(0, 0, "0"), (1, 24, "1–24"), (25, 49, "25–49"), (50, 99, "50–99"), (100, 149, "100–149"), (150, 199, "150–199"),
                 (200, 299, "200–299"), (300, 399, "300–399"), (400, 599, "400–599"), (600, 999, "600–999"), (1000, 10**9, "1000+")]

def dash_data(user, q):
    """Everything the owner's statistics page shows, counted here so the page only draws."""
    if user["id"] not in ADMIN_IDS:
        return 403, {"ok": False}
    days = as_int((q.get("days") or ["30"])[0], 1, 365)
    now = time.time()
    today = int((now + AC_TZ_S) // 86400)
    d0 = today - days + 1
    t0 = d0 * 86400 - AC_TZ_S
    dayof = lambda ts: int((ts + AC_TZ_S) // 86400)
    with db_lock:
        # seen/updated are TIMESTAMP under PostgreSQL: NULLIF(seen,0) compares a timestamp with a number and fails there,
        # so "last seen" is coalesced in Python instead (0 = never seen, as in the SQLite schema)
        pl = db.execute("SELECT id, name, username, cls, room, level, first_seen, seen, updated, flagged FROM players").fetchall()
        sv = {}
        for uid, data in db.execute("SELECT uid, data FROM saves"):
            try:
                d = json.loads(data)
                sv[uid] = (int(d.get("level") or 0), int(d.get("maxCleared") or 0), str(d.get("cls") or ""))
            except (ValueError, TypeError):
                pass
        act = dict(db.execute("SELECT day, COUNT(*) FROM act WHERE day>=? GROUP BY day", (d0,)).fetchall())
        act_any = db.execute("SELECT COUNT(DISTINCT uid) FROM act WHERE day>=?", (d0,)).fetchone()[0]
        fights = db.execute("SELECT uid, room, kind, win, tries, dur, cls, ts, q, auto FROM fight_log WHERE ts>=?", (t0,)).fetchall()
        pays = db.execute("SELECT uid, n, ts FROM star_pay WHERE refunded=0").fetchall()
        spend = db.execute("SELECT uid, what, -delta, ts FROM star_ledger WHERE delta<0 AND what<>'refund' AND ts>=?", (t0,)).fetchall()
    P = {}
    for uid, name, un, cls, room, level, first, seen, upd, flagged in pl:
        lv, mc, sc = sv.get(uid, (0, 0, ""))
        P[uid] = {"name": name or "Игрок", "un": un or "", "cls": sc or cls or "", "floor": max(room or 0, mc), "level": max(level or 0, lv) or 1,
                  "first": first or 0, "seen": seen or upd or 0, "flag": 1 if flagged else 0, "paid": 0}
    for uid, n, ts in pays:
        if uid in P:
            P[uid]["paid"] += n or 0
    real = [p for p in P.values() if not p["flag"]]
    # ---- overview and day by day
    series = []
    pay_day, payers_day, new_day = {}, {}, {}
    for uid, n, ts in pays:
        d = dayof(ts)
        pay_day[d] = pay_day.get(d, 0) + (n or 0)
        payers_day.setdefault(d, set()).add(uid)
    for p in real:
        if p["first"]:
            d = dayof(p["first"])
            new_day[d] = new_day.get(d, 0) + 1
    for d in range(d0, today + 1):
        series.append({"d": d, "date": time.strftime("%d.%m", time.gmtime(d * 86400)), "act": act.get(d, 0), "new": new_day.get(d, 0),
                       "stars": pay_day.get(d, 0), "payers": len(payers_day.get(d, ()))})
    seen_in = lambda sec: sum(1 for p in real if now - p["seen"] < sec)
    paid_period = sum(n or 0 for uid, n, ts in pays if ts >= t0)
    payers_period = len({uid for uid, n, ts in pays if ts >= t0})
    payers_all = len({uid for uid, n, ts in pays})
    summary = {"total": len(real), "new_day": sum(1 for p in real if now - p["first"] < 86400),
               "new_period": sum(1 for p in real if p["first"] >= t0), "dau": seen_in(86400), "wau": seen_in(7 * 86400),
               "active_period": act_any, "started": sum(1 for p in real if p["floor"] > 0),
               "stars_period": paid_period, "payers_period": payers_period, "payers_all": payers_all,
               "stars_all": sum(n or 0 for uid, n, ts in pays), "fights": len(fights)}
    # ---- where players are, and where those who left stopped
    floors = []
    for lo, hi, lab in FLOOR_BUCKETS:
        inb = [p for p in real if lo <= p["floor"] <= hi]
        floors.append({"lab": lab, "active": sum(1 for p in inb if now - p["seen"] < 3 * 86400),
                       "gone": sum(1 for p in inb if now - p["seen"] >= 7 * 86400 and p["first"] < now - 7 * 86400),
                       "all": len(inb)})
    # ---- walls: bosses and elite floors on the way up
    per = {}
    for uid, room, kind, win, tries, dur, cls, ts, qv, auto in fights:
        if kind == "n":
            continue
        r = per.setdefault(room, {"room": room, "kind": kind, "att": 0, "wins": 0, "players": set(), "cleared": set(), "tries": [], "first": 0, "dur": [], "qw": [], "ql": []})
        r["att"] += 1
        r["players"].add(uid)
        if win:
            if uid not in r["cleared"]:
                r["cleared"].add(uid)
                r["tries"].append(tries)
                if tries == 1:
                    r["first"] += 1
            r["wins"] += 1
            r["dur"].append(dur)
            r["qw"].append(qv)
        else:
            r["ql"].append(qv)
    walls = []
    for room in sorted(per):
        r = per[room]
        np_ = len(r["players"])
        if np_ == 0:
            continue
        walls.append({"room": room, "kind": r["kind"], "players": np_, "cleared": len(r["cleared"]), "att": r["att"],
                      "win": round(100 * r["wins"] / r["att"]), "tries": round(sum(r["tries"]) / len(r["tries"]), 1) if r["tries"] else None,
                      "first": round(100 * r["first"] / len(r["cleared"])) if r["cleared"] else None,
                      "stuck": np_ - len(r["cleared"]), "dur": round(_median(r["dur"])) if r["dur"] else None,
                      "qw": round(sum(r["qw"]) / len(r["qw"]) / 10, 1) if r["qw"] else None,
                      "ql": round(sum(r["ql"]) / len(r["ql"]) / 10, 1) if r["ql"] else None})
    # the hardest floors: most losses per player who came there (any kind, at least 3 players)
    lossy = {}
    for uid, room, kind, win, tries, dur, cls, ts, qv, auto in fights:
        x = lossy.setdefault(room, [kind, set(), 0])
        x[1].add(uid)
        x[2] += 0 if win else 1
    hardest = sorted(({"room": r, "kind": v[0], "players": len(v[1]), "loss": round(v[2] / len(v[1]), 1)} for r, v in lossy.items() if len(v[1]) >= 3),
                     key=lambda x: -x["loss"])[:12]
    # ---- classes
    cl = {}
    for p in real:
        if not p["cls"]:
            continue
        c = cl.setdefault(p["cls"], {"cls": p["cls"], "ru": CLS_RU.get(p["cls"], p["cls"]), "players": 0, "active": 0, "floors": [], "band": {b[2]: [0, 0] for b in BANDS},
                                     "bw": 0, "ba": 0, "nw": 0, "na": 0, "btries": []})
        c["players"] += 1
        c["active"] += 1 if now - p["seen"] < 7 * 86400 else 0
        c["floors"].append(p["floor"])
    for uid, room, kind, win, tries, dur, cls, ts, qv, auto in fights:
        c = cl.get(cls)
        if not c:
            continue
        if kind == "b":
            c["ba"] += 1
            c["bw"] += win
            if win:
                c["btries"].append(tries)
            for lo, hi, lab in BANDS:
                if lo <= room <= hi:
                    c["band"][lab][0] += win
                    c["band"][lab][1] += 1
        else:
            c["na"] += 1
            c["nw"] += win
    classes = []
    for c in sorted(cl.values(), key=lambda c: -c["players"]):
        classes.append({"cls": c["cls"], "ru": c["ru"], "players": c["players"], "active": c["active"],
                        "floor_med": round(_median(c["floors"])), "floor_max": max(c["floors"] or [0]),
                        "boss_win": round(100 * c["bw"] / c["ba"]) if c["ba"] else None, "boss_att": c["ba"],
                        "boss_tries": round(sum(c["btries"]) / len(c["btries"]), 1) if c["btries"] else None,
                        "norm_win": round(100 * c["nw"] / c["na"]) if c["na"] else None,
                        "band": {k: (round(100 * v[0] / v[1]) if v[1] >= 5 else None) for k, v in c["band"].items()}})
    # ---- stars: what they buy, and whether right after losing
    losses = {}
    for uid, room, kind, win, tries, dur, cls, ts, qv, auto in fights:
        if not win:
            losses.setdefault(uid, []).append(ts)
    buys = {}
    after_loss = 0
    for uid, what, n, ts in spend:
        key = what.split(":")[0]
        b = buys.setdefault(key, {"what": key, "ru": SPEND_RU.get(key, key), "stars": 0, "times": 0, "people": set()})
        b["stars"] += n or 0
        b["times"] += 1
        b["people"].add(uid)
        if any(0 <= ts - t <= 600 for t in losses.get(uid, ())):
            after_loss += 1
    spend_list = sorted(({"what": b["what"], "ru": b["ru"], "stars": b["stars"], "times": b["times"], "people": len(b["people"])} for b in buys.values()),
                        key=lambda x: -x["stars"])
    payer_floor = [p["floor"] for p in real if p["paid"] > 0]
    stars = {"spend": spend_list, "after_loss": round(100 * after_loss / len(spend)) if spend else None, "buys": len(spend),
             "payer_floor_med": round(_median(payer_floor)) if payer_floor else None,
             "conv": round(100 * payers_period / act_any, 1) if act_any else None}
    # ---- people: the most recently seen first
    people = sorted(({"name": p["name"], "un": p["un"], "cls": CLS_RU.get(p["cls"], p["cls"]), "floor": p["floor"], "level": p["level"],
                      "seen": int(p["seen"]), "first": int(p["first"]), "paid": p["paid"], "flag": p["flag"]} for p in P.values()),
                    key=lambda x: -x["seen"])[:500]
    return 200, {"ok": True, "days": days, "now": int(now), "tz": AC_TZ_S, "summary": summary, "series": series, "floors": floors,
                 "walls": walls, "hardest": hardest, "classes": classes, "stars": stars, "people": people}

STATS_PAGE = r"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Статистика еБашни</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{--bg:#0f0c17;--card:#1a1526;--card2:#221b31;--line:#2e2540;--tx:#ece6f5;--mut:#9a90ad;--gold:#f2c14e;--good:#5fd38a;--bad:#ff6b6b;--warn:#ffb347;--blue:#6ab0ff;--violet:#b48cff}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--tx);font:14px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;-webkit-text-size-adjust:100%}
body{padding:12px 12px calc(24px + env(safe-area-inset-bottom))}
h1{font-size:18px;margin:2px 0 10px;display:flex;align-items:center;gap:8px}h1 small{color:var(--mut);font-weight:400;font-size:12px;margin-left:auto}
h2{font-size:15px;margin:0 0 4px}.sub{color:var(--mut);font-size:12px;margin:0 0 10px}
.bar{display:flex;gap:6px;overflow-x:auto;margin:0 -12px 10px;padding:0 12px;scrollbar-width:none}.bar::-webkit-scrollbar{display:none}
.chip{flex:none;border:1px solid var(--line);background:var(--card);color:var(--tx);border-radius:16px;padding:6px 12px;font:inherit;font-size:13px}
.chip.on{background:var(--gold);color:#1a1300;border-color:var(--gold);font-weight:600}
.per .chip{padding:4px 10px;font-size:12px}.tabs{flex-wrap:wrap;overflow:visible}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px;margin-bottom:10px}
.kpis{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;margin-bottom:10px}@media(min-width:560px){.kpis{grid-template-columns:repeat(3,1fr)}}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:10px 12px}.kpi b{display:block;font-size:22px;line-height:1.1;font-variant-numeric:tabular-nums}.kpi span{color:var(--mut);font-size:12px}
.kpi i{font-style:normal;font-size:12px;color:var(--mut)}
.note{background:var(--card2);border-left:3px solid var(--gold);border-radius:6px;padding:8px 10px;margin:8px 0 0;font-size:13px}
.note.bad{border-color:var(--bad)}.note.good{border-color:var(--good)}
svg{display:block;width:100%;height:auto}svg text{font:10px -apple-system,Roboto,sans-serif;fill:var(--mut)}
.legend{display:flex;gap:12px;flex-wrap:wrap;font-size:12px;color:var(--mut);margin-top:6px}.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}
.hb{display:grid;grid-template-columns:84px 1fr 56px;align-items:center;gap:8px;margin:5px 0;font-size:12px}
.hb .lab{color:var(--mut);text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.hb .v{font-variant-numeric:tabular-nums;color:var(--tx)}
.track{height:14px;background:var(--card2);border-radius:4px;display:flex;overflow:hidden}.track>div{height:100%}
table{width:100%;border-collapse:collapse;font-size:12px;font-variant-numeric:tabular-nums}th{color:var(--mut);font-weight:500;text-align:right;padding:4px 4px 6px;border-bottom:1px solid var(--line);white-space:nowrap}
td{text-align:right;padding:6px 4px;border-bottom:1px solid var(--line);white-space:nowrap}th:first-child,td:first-child{text-align:left}tr:last-child td{border-bottom:0}
.tw{overflow-x:auto;margin:0 -4px}
.pill{display:inline-block;min-width:38px;text-align:center;border-radius:5px;padding:1px 5px;font-weight:600}
.k-b{color:var(--bad)}.k-e{color:var(--violet)}
.tag{display:inline-block;font-size:10px;border-radius:4px;padding:0 4px;margin-left:4px;vertical-align:1px}.tag.b{background:#4a1f24;color:#ff9b9b}.tag.e{background:#2f2448;color:#cbb2ff}
input[type=search]{width:100%;background:var(--card2);border:1px solid var(--line);color:var(--tx);border-radius:10px;padding:8px 10px;font:inherit;margin-bottom:8px}
.ppl{display:flex;flex-direction:column}.pp{display:grid;grid-template-columns:1fr auto;gap:2px 8px;padding:8px 2px;border-bottom:1px solid var(--line)}
.pp .n{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.pp .m{color:var(--mut);font-size:12px}.pp .r{text-align:right;font-variant-numeric:tabular-nums}
.empty{color:var(--mut);text-align:center;padding:18px 6px}
.err{color:var(--bad);text-align:center;padding:30px 10px}
.load{color:var(--mut);text-align:center;padding:40px 10px}
.dot{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:5px;vertical-align:1px}
</style></head><body>
<h1>📊 Статистика <small id="upd"></small></h1>
<div class="bar per" id="per"></div>
<div class="bar tabs" id="tabs"></div>
<div id="v"><div class="load">Загружаем…</div></div>
<script>
const W=window.Telegram&&Telegram.WebApp;try{W.ready();W.expand();W.setHeaderColor&&W.setHeaderColor('#0f0c17');W.setBackgroundColor&&W.setBackgroundColor('#0f0c17');}catch(e){}
const $=id=>document.getElementById(id),esc=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmt=n=>n==null?'—':Number(n).toLocaleString('ru-RU');
let D=null,days=30,tab='over',q='';
try{days=+localStorage.getItem('st.days')||30;tab=localStorage.getItem('st.tab')||'over';}catch(e){}
const TABS=[['over','Обзор'],['walls','Где застревают'],['cls','Классы'],['stars','Звёзды'],['ppl','Игроки']];
function chips(){
  $('per').innerHTML=[7,30,90].map(d=>`<button class="chip${d===days?' on':''}" data-d="${d}">${d} дней</button>`).join('');
  $('tabs').innerHTML=TABS.map(([k,l])=>`<button class="chip${k===tab?' on':''}" data-t="${k}">${l}</button>`).join('');}
document.addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;
  if(b.dataset.d){days=+b.dataset.d;try{localStorage.setItem('st.days',days)}catch(x){}chips();load();}
  if(b.dataset.t){tab=b.dataset.t;try{localStorage.setItem('st.tab',tab)}catch(x){}chips();draw();}});
async function load(){
  if(!W||!W.initData){$('v').innerHTML='<div class="err">Открой страницу кнопкой «Открыть статистику» в боте — так она знает, что это ты.</div>';return;}
  $('v').innerHTML='<div class="load">Загружаем…</div>';
  try{const r=await fetch('/api/admin/dash?days='+days,{headers:{'X-Init-Data':W.initData}});
    if(r.status===403){$('v').innerHTML='<div class="err">Эта страница только для владельца игры.</div>';return;}
    if(!r.ok)throw 0;D=await r.json();$('upd').textContent='обновлено '+new Date().toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit'});draw();}
  catch(e){$('v').innerHTML='<div class="err">Не удалось загрузить. Потяни вниз или открой ещё раз.</div>';}}
function draw(){if(!D)return;const f={over,walls,cls,stars,ppl}[tab]||over;$('v').innerHTML=f();if(tab==='ppl'){const i=$('q');i.value=q;i.oninput=()=>{q=i.value;$('pl').innerHTML=pplRows();};}}
/* ---- small charts ---- */
function cols(series,keys,colors,h=150,labelEvery){
  const n=series.length,Wd=340,pad=22,bw=(Wd-pad)/n,max=Math.max(1,...series.map(s=>Math.max(...keys.map(k=>s[k]||0))));
  const step=niceStep(max),top=Math.ceil(max/step)*step;let g='';
  for(let v=0;v<=top;v+=step){const y=h-14-(h-24)*v/top;g+=`<line x1="${pad}" x2="${Wd}" y1="${y}" y2="${y}" stroke="#2e2540" stroke-width="1"/><text x="${pad-4}" y="${y+3}" text-anchor="end">${v}</text>`;}
  const per=keys.length,inner=bw*0.78/per;
  series.forEach((s,i)=>{keys.forEach((k,j)=>{const v=s[k]||0,bh=(h-24)*v/top,x=pad+i*bw+bw*0.11+j*inner,y=h-14-bh;
    if(v>0)g+=`<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${Math.max(1,inner-0.6).toFixed(1)}" height="${bh.toFixed(1)}" rx="1.5" fill="${colors[j]}"/>`;});
    const le=labelEvery||Math.ceil(n/7);if((i%le===0&&i<n-le/2)||i===n-1)g+=`<text x="${i===n-1?Wd:pad+i*bw+bw/2}" y="${h-2}" text-anchor="${i===n-1?'end':'middle'}">${s.date}</text>`;});
  return `<svg viewBox="0 0 ${Wd} ${h}">${g}</svg>`;}
function niceStep(m){const r=m/4,p=Math.pow(10,Math.floor(Math.log10(r||1))),k=r/p;return Math.max(1,(k<=1?1:k<=2?2:k<=5?5:10)*p);}
function hbars(rows){const max=Math.max(1,...rows.map(r=>r.parts.reduce((a,p)=>a+p.v,0)));
  return rows.map(r=>{const tot=r.parts.reduce((a,p)=>a+p.v,0);return `<div class="hb"><span class="lab">${esc(r.lab)}</span><div class="track">${r.parts.map(p=>p.v?`<div style="width:${100*p.v/max}%;background:${p.c}"></div>`:'').join('')}</div><span class="v">${r.txt!=null?r.txt:fmt(tot)}</span></div>`;}).join('');}
const leg=a=>`<div class="legend">${a.map(([c,t])=>`<span><i style="background:${c}"></i>${t}</span>`).join('')}</div>`;
const tone=(v,good,bad,rev)=>{if(v==null)return '';const g=rev?v<=good:v>=good,b=rev?v>=bad:v<=bad;return g?'background:#1d3b2a;color:#7fe0a3':b?'background:#4a1f24;color:#ff9b9b':'background:#3d3220;color:#ffd27a';};
const ago=t=>{if(!t)return '—';const s=D.now-t;return s<3600?Math.max(1,Math.round(s/60))+' мин назад':s<86400?Math.round(s/3600)+' ч назад':Math.round(s/86400)+' дн назад';};
const kpi=(v,l,x)=>`<div class="kpi"><b>${v}</b><span>${l}</span>${x?`<br><i>${x}</i>`:''}</div>`;
/* ---- tabs ---- */
function over(){const S=D.summary,se=D.series;
  const fl=D.floors.filter(r=>r.lab!=='0'||r.all);const worst=[...D.floors].filter(r=>r.lab!=='0').sort((a,b)=>b.gone-a.gone)[0];
  const lastAct=se.slice(-7).reduce((a,s)=>a+s.act,0),prevAct=se.slice(-14,-7).reduce((a,s)=>a+s.act,0);
  return `<div class="kpis">
    ${kpi(fmt(S.total),'игроков всего',`начали играть: ${fmt(S.started)}`)}
    ${kpi(fmt(S.new_period),'новых за '+D.days+' дн',`за сутки: ${fmt(S.new_day)}`)}
    ${kpi(fmt(S.dau),'заходили за сутки',`за неделю: ${fmt(S.wau)}`)}
    ${kpi(fmt(S.stars_period)+' ★','звёзд за '+D.days+' дн',`всего: ${fmt(S.stars_all)} ★`)}
    ${kpi(fmt(S.payers_period),'платили за '+D.days+' дн',`за всё время: ${fmt(S.payers_all)}`)}
    ${kpi(S.active_period?(Math.round(1000*S.payers_period/S.active_period)/10+'%'):'—','платящих среди активных','')}
  </div>
  <div class="card"><h2>Игроки по дням</h2><p class="sub">Сколько человек заходило и сколько пришло новых. Заходы считаются с этого обновления.</p>
    ${cols(se,['act','new'],['#6ab0ff','#f2c14e'])}${leg([['#6ab0ff','заходили'],['#f2c14e','новые']])}
    ${prevAct&&lastAct?`<div class="note ${lastAct>=prevAct?'good':'bad'}">За последние 7 дней заходов ${lastAct>=prevAct?'больше':'меньше'}, чем неделей раньше: ${fmt(lastAct)} против ${fmt(prevAct)}.</div>`:''}</div>
  <div class="card"><h2>Звёзды по дням</h2><p class="sub">Сколько звёзд купили (без возвратов).</p>${cols(se,['stars'],['#f2c14e'])}</div>
  <div class="card"><h2>На каких этажах игроки</h2><p class="sub">По самому высокому пройденному этажу. Зелёным — заходили за 3 дня, красным — не заходят неделю и дольше.</p>
    ${hbars(fl.map(r=>({lab:r.lab,parts:[{v:r.active,c:'#5fd38a'},{v:r.all-r.active-r.gone,c:'#4b4160'},{v:r.gone,c:'#ff6b6b'}],txt:fmt(r.all)})))}
    ${leg([['#5fd38a','играют'],['#4b4160','иногда'],['#ff6b6b','ушли']])}
    ${worst&&worst.gone?`<div class="note bad">Больше всего ушедших на этажах <b>${esc(worst.lab)}</b>: ${fmt(worst.gone)} чел.</div>`:''}</div>`;}
function walls(){const W2=D.walls.filter(w=>w.kind==='b'),E=D.walls.filter(w=>w.kind==='e'),H=D.hardest;
  if(!D.walls.length&&!H.length)return `<div class="card empty">Данные о боях начнут копиться после обновления игры. Загляни через день-два.</div>`;
  const row=w=>`<tr><td><b>${w.room}</b></td><td>${fmt(w.players)}</td><td>${fmt(w.cleared)}</td><td><span class="pill" style="${tone(w.stuck/w.players*100,15,40,1)}">${fmt(w.stuck)}</span></td><td><span class="pill" style="${tone(w.first,60,30)}">${w.first==null?'—':w.first+'%'}</span></td><td><span class="pill" style="${tone(w.tries,1.6,3,1)}">${w.tries==null?'—':String(w.tries).replace('.',',')}</span></td><td>${w.dur==null?'—':w.dur+'с'}</td></tr>`;
  const tbl=(rows,t)=>rows.length?`<div class="tw"><table><tr><th>Этаж</th><th>Дошли</th><th>Прошли</th><th>Застряли</th><th>С 1-й</th><th>Попыток</th><th>Бой</th></tr>${rows.map(row).join('')}</table></div>`:`<div class="empty">${t}</div>`;
  const top=[...W2].filter(w=>w.players>=3).sort((a,b)=>(b.stuck/b.players)-(a.stuck/a.players))[0];
  return `<div class="card"><h2>Самые трудные этажи</h2><p class="sub">Сколько поражений в среднем приходится на одного игрока, который туда дошёл (от 3 игроков).</p>
    ${H.length?hbars(H.map(h=>({lab:h.room+(h.kind==='b'?' 👑':h.kind==='e'?' ⚔':''),parts:[{v:h.loss,c:h.kind==='b'?'#ff6b6b':h.kind==='e'?'#b48cff':'#6ab0ff'}],txt:String(h.loss).replace('.',',')}))):'<div class="empty">Пока мало данных.</div>'}
    ${leg([['#ff6b6b','босс 👑'],['#b48cff','элита ⚔'],['#6ab0ff','обычный']])}</div>
  <div class="card"><h2>Боссы этажей</h2><p class="sub">Только первые прохождения. «Застряли» — дошли, но ещё не прошли. «Попыток» — сколько боёв нужно в среднем до победы.</p>
    ${tbl(W2,'Пока никто не дрался с боссом за этот период.')}
    ${top&&top.stuck?`<div class="note bad">Главная стена — босс <b>${top.room}</b> этажа: застряли ${fmt(top.stuck)} из ${fmt(top.players)}.</div>`:''}</div>
  <div class="card"><h2>Элитные этажи</h2>${tbl(E,'Пока нет данных.')}</div>`;}
function cls(){const C=D.classes;if(!C.length)return '<div class="card empty">Нет данных.</div>';
  const bands=Object.keys(C[0].band);
  const best=[...C].filter(c=>c.boss_att>=20).sort((a,b)=>b.boss_win-a.boss_win),hi=best[0],lo=best[best.length-1];
  return `<div class="card"><h2>Классы</h2><p class="sub">Сколько играют и как далеко зашли. «Медиана» — этаж, до которого дошла половина игроков класса.</p>
    ${hbars(C.map(c=>({lab:c.ru,parts:[{v:c.active,c:'#5fd38a'},{v:c.players-c.active,c:'#4b4160'}],txt:fmt(c.players)})))}${leg([['#5fd38a','заходили за неделю'],['#4b4160','остальные']])}
    <div class="tw" style="margin-top:10px"><table><tr><th>Класс</th><th>Медиана</th><th>Макс.</th><th>Обычные</th><th>Боссы</th><th>Попыток</th></tr>
    ${C.map(c=>`<tr><td>${esc(c.ru)}</td><td>${fmt(c.floor_med)}</td><td>${fmt(c.floor_max)}</td><td>${c.norm_win==null?'—':c.norm_win+'%'}</td><td><span class="pill" style="${tone(c.boss_win,55,35)}">${c.boss_win==null?'—':c.boss_win+'%'}</span></td><td>${c.boss_tries==null?'—':String(c.boss_tries).replace('.',',')}</td></tr>`).join('')}</table></div></div>
  <div class="card"><h2>Победы над боссами по высоте</h2><p class="sub">Доля выигранных боёв с боссами на новых этажах. Пусто — меньше 5 боёв.</p>
    <div class="tw"><table><tr><th>Класс</th>${bands.map(b=>`<th>${b}</th>`).join('')}</tr>
    ${C.map(c=>`<tr><td>${esc(c.ru)}</td>${bands.map(b=>{const v=c.band[b];return `<td><span class="pill" style="${tone(v,55,35)}">${v==null?'—':v+'%'}</span></td>`;}).join('')}</tr>`).join('')}</table></div>
    ${hi&&lo&&hi!==lo&&hi.boss_win-lo.boss_win>=15?`<div class="note">Разрыв по боссам: ${esc(hi.ru)} ${hi.boss_win}% против ${esc(lo.ru)} ${lo.boss_win}%.</div>`:''}</div>`;}
function stars(){const St=D.stars,S=D.summary,sp=St.spend;
  return `<div class="kpis">
    ${kpi(fmt(S.stars_period)+' ★','куплено за '+D.days+' дн','')}
    ${kpi(fmt(S.payers_period),'платили за '+D.days+' дн','')}
    ${kpi(St.conv==null?'—':String(St.conv).replace('.',',')+'%','платят из активных','')}
    ${kpi(St.after_loss==null?'—':St.after_loss+'%','трат сразу после поражения','в течение 10 минут')}
    ${kpi(St.payer_floor_med==null?'—':fmt(St.payer_floor_med),'медианный этаж платящих','')}
    ${kpi(fmt(St.buys),'покупок за '+D.days+' дн','')}
  </div>
  <div class="card"><h2>На что тратят звёзды</h2><p class="sub">Сколько звёзд ушло на каждую вещь за период и сколько человек покупали.</p>
    ${sp.length?hbars(sp.map(x=>({lab:x.ru.length>12?x.ru.slice(0,11)+"…":x.ru,parts:[{v:x.stars,c:'#f2c14e'}],txt:fmt(x.stars)+' ★'}))):'<div class="empty">За этот период трат не было.</div>'}
    ${sp.length?`<div class="tw" style="margin-top:8px"><table><tr><th>Что</th><th>Звёзд</th><th>Покупок</th><th>Людей</th></tr>${sp.map(x=>`<tr><td>${esc(x.ru)}</td><td>${fmt(x.stars)}</td><td>${fmt(x.times)}</td><td>${fmt(x.people)}</td></tr>`).join('')}</table></div>`:''}</div>
  <div class="card"><h2>Платящие по дням</h2>${cols(D.series,['payers'],['#b48cff'])}</div>`;}
function pplRows(){const s=q.trim().toLowerCase();const L=D.people.filter(p=>!s||(p.name+' '+p.un+' '+p.cls).toLowerCase().includes(s)).slice(0,200);
  if(!L.length)return '<div class="empty">Никого не нашли.</div>';
  return L.map(p=>{const on=D.now-p.seen<86400*3;return `<div class="pp"><div class="n"><span class="dot" style="background:${on?'#5fd38a':'#4b4160'}"></span>${esc(p.name)}${p.un?` <span class="m">@${esc(p.un)}</span>`:''}${p.flag?' <span class="tag b">флаг</span>':''}</div>
    <div class="r"><b>${fmt(p.floor)}</b> <span class="m">эт.</span></div><div class="m">${esc(p.cls||'без класса')} · ${p.level} ур. · ${ago(p.seen)}</div><div class="r m">${p.paid?`<span style="color:#f2c14e">${fmt(p.paid)} ★</span>`:''}</div></div>`;}).join('');}
function ppl(){return `<div class="card"><input id="q" type="search" placeholder="Поиск по имени или классу"><div class="ppl" id="pl">${pplRows()}</div></div>`;}
chips();load();
</script>
</body></html>
"""

# ---------------------------------------------------------------- bot: /start opens the game, inline "raid" invites a group
def tg(method, **params):
    """Bot API call. A transient network failure (a reset or a timeout on a mobile network) used to lose the call outright:
    one lost «answerPreCheckoutQuery» makes Telegram cancel a paid invoice, and the player sees the stars never arrive
    («сервер не ответил, звёзды не списаны»). Critical calls ask for retries (_tries) and a shorter deadline (_timeout,
    Telegram waits only 10 seconds for the pre-checkout answer); every other call keeps the single attempt."""
    tries = max(1, int(params.pop("_tries", 1)))
    timeout = float(params.pop("_timeout", 40))
    body = json.dumps(params).encode()
    last = None
    for i in range(tries):
        req = urllib.request.Request(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                                     data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError:
            raise                                   # Telegram answered with a real error: a retry changes nothing
        except (urllib.error.URLError, OSError) as e:
            last = e
            if i + 1 < tries:
                time.sleep(0.5 * (i + 1))
    raise last

def tg_multipart(method, files, **params):
    """Bot API call with file parts. files: {field: (filename, bytes, content_type)}."""
    boundary = "----EmberForm" + hashlib.md5(os.urandom(8)).hexdigest()
    chunks = []
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, (dict, list, bool)):
            v = json.dumps(v)
        else:
            v = str(v)
        chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    for name, (filename, raw, ctype) in files.items():
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"; filename=\"{filename}\"\r\nContent-Type: {ctype}\r\n\r\n".encode()
        )
        chunks.append(raw)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
        data=b"".join(chunks),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"ok": False, "error_code": e.code, "description": str(e)}
    except Exception as e:
        return {"ok": False, "error_code": 0, "description": str(e)}

def app_link(param=""):
    return f"https://t.me/{BOT_USERNAME}/{APP_NAME}" + (f"?startapp={param}" if param else "")

_bot_card_fid = {}
def bot_card_file_id(name):
    """Telegram often cannot fetch WEBAPP_URL/bot/*.jpg for inline photo results (same black/empty
    preview problem as share cards). Upload once to an admin chat and reuse file_id."""
    key = name + ":" + BOT_CARDS_V
    if key in _bot_card_fid:
        return _bot_card_fid[key]
    cached = _kv("bcfid:" + key)
    if isinstance(cached, str) and cached:
        _bot_card_fid[key] = cached
        return cached
    path = os.path.join(HERE, "public", "bot", name + ".jpg")
    if not os.path.isfile(path):
        return None
    chat = next(iter(ADMIN_IDS), None)
    if not chat:
        return None
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        r = tg_multipart("sendPhoto", {"photo": (name + ".jpg", raw, "image/jpeg")},
                         chat_id=chat, disable_notification=True)
        if not r.get("ok"):
            log.warning("bot_card upload %s: %s", name, r)
            return None
        msg = r.get("result") or {}
        sizes = msg.get("photo") or []
        fid = sizes[-1].get("file_id") if sizes else None
        mid = msg.get("message_id")
        if mid:
            tg_try("deleteMessage", chat_id=chat, message_id=mid)
        if fid:
            _bot_card_fid[key] = fid
            _kv("bcfid:" + key, fid)
        return fid
    except Exception as e:
        log.warning("bot_card_file_id %s: %s", name, e)
        return None

def answer_inline(q):
    """The game's «Позвать чат в игру» / «@bot raid»: invite card + way to bring a boss into a chat.
    Prefer a cached photo_file_id; never upload during the query (Telegram drops slow answers).
    Fall back to an article so the query never shows empty results."""
    qs = str(q.get("query") or "").strip()
    if qs.startswith("sh_"):          # v406: a card the game prepared (boss group, clan, duel, friend invite)
        res = _share_get(qs[3:40], (q.get("from") or {}).get("id"))
        if res:
            res = dict(res, title="Отправить карточку", description="Приглашение из еБашни")
            tg("answerInlineQuery", inline_query_id=q["id"], cache_time=0, is_personal=True, results=[res])
            return
    cap = ("🔥 <b>Зову в еБашню!</b>\nПиксельная башня, где герой сам дерётся, а ты одеваешь его и лезешь всё выше.\n\n"
           "👹 Хотите общего босса на весь чат? Добавьте бота — он покажет боссов, админ выберет, и весь чат бьёт наперегонки.")
    kb = {"inline_keyboard": [[{"text": "🎮 Играть", "url": app_link()}],
                              [{"text": "👹 Добавить бота и призвать босса", "url": startgroup_link()}]]}
    key = "invite:" + BOT_CARDS_V
    fid = _bot_card_fid.get(key)
    if not fid:
        cached = _kv("bcfid:" + key)
        if isinstance(cached, str) and cached:
            fid = _bot_card_fid[key] = cached
    if fid:
        results = [{"type": "photo", "id": "invite2", "photo_file_id": fid,
                    "title": "Позвать чат в еБашню", "description": "Приглашение в игру и босс чата",
                    "caption": cap, "parse_mode": "HTML", "reply_markup": kb}]
    else:
        results = [{"type": "article", "id": "invite2",
                    "title": "Позвать чат в еБашню", "description": "Приглашение в игру и босс чата",
                    "input_message_content": {"message_text": cap, "parse_mode": "HTML"},
                    "reply_markup": kb}]
        threading.Thread(target=lambda: bot_card_file_id("invite"), daemon=True).start()
    try:
        tg("answerInlineQuery", inline_query_id=q["id"], cache_time=10, is_personal=False, results=results)
    except Exception as e:
        log.warning("inline photo answer: %s", e)
        tg("answerInlineQuery", inline_query_id=q["id"], cache_time=5, is_personal=False, results=[{
            "type": "article", "id": "invite2",
            "title": "Позвать чат в еБашню", "description": "Приглашение в игру и босс чата",
            "input_message_content": {"message_text": cap, "parse_mode": "HTML"},
            "reply_markup": kb}])

CLS_RU = {"knight": "Рыцарь", "gunner": "Стрелок", "necro": "Некромант", "assassin": "Ассасин", "gladiator": "Гладиатор", "mage": "Маг",
          "samurai": "Самурай", "duelist": "Дуэлянт", "berserker": "Берсерк", "ranger": "Следопыт", "paladin": "Паладин", "monk": "Монах",
          "shaman": "Шаман", "orc": "Орк", "vampire": "Вампир", "executioner": "Палач", "fairy": "Фея", "pistoleer": "Пистольер", "candle": "Свечник"}

_ONLINE = {}       # v384: uid -> the time of his last request. An open game asks the server every few seconds.

def online_now(sec=120):
    """How many have the game open: a request within the last «sec» seconds. Old entries are dropped as it counts."""
    now = time.time()
    for k, t in list(_ONLINE.items()):
        if now - t > 3600:
            _ONLINE.pop(k, None)
    return sum(1 for t in list(_ONLINE.values()) if now - t <= sec)

def stats_command(msg):
    """/статистика (or /stats) in a private chat with the bot, admins only: mini-app totals and who is where.
    "/статистика все" lists everybody, otherwise the 50 seen most recently."""
    chat = msg["chat"]["id"]
    if (msg.get("from") or {}).get("id") not in ADMIN_IDS:
        tg("sendMessage", chat_id=chat, text="⛔ Эта статистика доступна только администраторам.")
        return
    full = "все" in (msg.get("text") or "").lower() or "all" in (msg.get("text") or "").lower()
    now = time.time()
    with db_lock:
        # seen/updated are TIMESTAMP under PostgreSQL, where COALESCE(NULLIF(seen, 0), updated, 0) mixes a timestamp
        # with a number and fails; the same order is applied in Python below instead
        rows = db.execute("SELECT id, name, username, cls, room, level, seen, updated FROM players").fetchall()
        lv = {}
        for uid, data in db.execute("SELECT uid, data FROM saves"):
            try:
                d = json.loads(data)
                lv[uid] = (int(d.get("level") or 0), int(d.get("maxCleared") or 0), str(d.get("cls") or ""))
            except (ValueError, TypeError):
                pass
        nft_ln = nft_stats_line()
        can_pm = db.execute("SELECT COUNT(*) FROM players WHERE can_pm=1").fetchone()[0]
    def last(r):
        return r[6] or r[7] or 0
    rows.sort(key=last, reverse=True)      # most recently seen first (SQLite and PostgreSQL alike)
    total = len(rows)
    d1 = sum(1 for r in rows if now - last(r) < 86400)
    d7 = sum(1 for r in rows if now - last(r) < 7 * 86400)
    played = sum(1 for r in rows if (r[4] or 0) > 0 or (lv.get(r[0], (0, 0))[1] > 0))
    when = lambda t: time.strftime("%d.%m %H:%M", time.gmtime(t + AC_TZ * 3600)) if t else "—"
    if not full and WEBAPP_URL:
        # v193: a short line and a button; everything else lives on the statistics page
        return tg("sendMessage", chat_id=chat, parse_mode="HTML",
                  text=(f"🎮 <b>Статистика мини-аппа</b>\n🟢 Онлайн сейчас: <b>{online_now(120)}</b> · за 15 мин: <b>{online_now(900)}</b> · за час: <b>{online_now(3600)}</b>\n"
                        f"Игроков: <b>{total}</b> · за сутки: <b>{d1}</b> · за неделю: <b>{d7}</b>\n"
                        f"Личные сообщения доступны: <b>{can_pm}</b>\n"
                        f"Графики, стены, классы и звёзды — на странице."),
                  reply_markup={"inline_keyboard": [[{"text": "📊 Открыть статистику", "web_app": {"url": WEBAPP_URL + "stats"}}],
                                                    [{"text": "Список текстом", "callback_data": "stats_all"}]]})
    head = (f"🎮 Статистика мини-аппа\n\n🟢 Онлайн сейчас: {online_now(120)} · за 15 мин: {online_now(900)} · за час: {online_now(3600)}\nВсего игроков: {total}\nХоть раз прошли этаж: {played}\n"
            f"Заходили за сутки: {d1}\nЗаходили за неделю: {d7}\nЛичные сообщения доступны: {can_pm}\n{nft_ln}\n\n"
            + ("Все игроки" if full else f"Последние {min(50, total)} по времени входа") + " (этаж · ур. · вход):")
    lines = []
    for r in (rows if full else rows[:50]):
        uid, name, un, cls, room, level, seen, upd = r
        sl, sf, sc = lv.get(uid, (0, 0, ""))
        who = html_esc(name or "Игрок") + (f" @{html_esc(un)}" if un else "")
        cl = CLS_RU.get(sc or cls or "", "")
        lines.append(f"{who}{' · ' + cl if cl else ''} — эт. {max(room or 0, sf)} · ур. {max(level or 0, sl) or 1} · {when(seen or upd)}")
    if not full and total > 50:
        lines.append("\nВесь список: /статистика все")
    # Telegram takes up to 4096 characters per message
    chunks, cur = [], head
    for ln in lines:
        if len(cur) + len(ln) + 1 > 3900:
            chunks.append(cur)
            cur = ""
        cur += "\n" + ln
    chunks.append(cur)
    for c in chunks:
        tg("sendMessage", chat_id=chat, text=c, parse_mode="HTML", disable_web_page_preview=True)

# ---------- /рассылка: the owner writes once, every player who allowed the bot gets it with a button into the game ----------
BC_BUTTON = "Зайти в еБашню!"
bc_running = threading.Event()

def tg_try(method, **params):
    """Like tg(), but Telegram's refusals come back as a dict instead of an exception (403 blocked, 429 slow down, 400 bad)."""
    try:
        return tg(method, **params)
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"ok": False, "error_code": e.code, "description": str(e)}
    except Exception as e:
        return {"ok": False, "error_code": 0, "description": str(e)}

def bc_markup():
    return {"inline_keyboard": [[{"text": BC_BUTTON, "web_app": {"url": WEBAPP_URL}}]]} if WEBAPP_URL else \
           {"inline_keyboard": [[{"text": BC_BUTTON, "url": app_link()}]]}

def bc_send(job, chat_id):
    """One copy of the post: a reply-to post is copied as it is (photo, video, formatting), plain text keeps its formatting."""
    if job.get("copy"):
        extra = {"caption": job["caption"], "caption_entities": job.get("caption_entities") or []} if "caption" in job else {}
        return tg_try("copyMessage", chat_id=chat_id, from_chat_id=job["from"], message_id=job["copy"], reply_markup=bc_markup(), **extra)
    return tg_try("sendMessage", chat_id=chat_id, text=job["text"], entities=job.get("entities") or [],
                  disable_web_page_preview=True, reply_markup=bc_markup())

def bc_targets():
    with db_lock:
        # Mini-app players who allowed PMs plus users who started the main bot.
        # UNION deduplicates people who exist in both games.
        try:
            rows = db.execute("""SELECT id FROM players WHERE can_pm=1
                                 UNION
                                 SELECT telegram_id AS id FROM users
                                 WHERE last_start_at IS NOT NULL AND is_active=TRUE
                                 ORDER BY id""").fetchall()
        except Exception as e:
            # Standalone SQLite installs may not have the main bot's users table.
            log.info("main-bot users unavailable for broadcast; using mini-app players only: %s", e)
            rows = db.execute("SELECT id FROM players WHERE can_pm=1 ORDER BY id").fetchall()
        return [int(r[0]) for r in rows]

def bc_mark_unreachable(uid):
    """Exclude a blocked user from future broadcasts until they start the bot again."""
    with db_lock:
        try:
            db.execute("UPDATE users SET is_active=FALSE WHERE telegram_id=?", (uid,))
        except Exception:
            # The main bot's users table is absent in standalone SQLite mode.
            db.rollback()
        db.execute("UPDATE players SET can_pm=0 WHERE id=?", (uid,))
        db.commit()

def bc_is_unreachable(result):
    if result.get("error_code") == 403:
        return True
    if result.get("error_code") != 400:
        return False
    description = (result.get("description") or "").lower()
    return any(phrase in description for phrase in (
        "chat not found", "user is deactivated", "bot was blocked", "blocked by the user",
        "can't initiate conversation", "cannot initiate conversation",
    ))

def terms_command(msg, cmd):
    """/terms: the rules page; /paysupport: what to do when a purchase went wrong (required for bots that take Stars)."""
    chat_id, url = msg["chat"]["id"], terms_url()
    sup = SUPPORT_URL
    rows = []
    if url:
        rows.append([{"text": "Условия и конфиденциальность", "url": url}])
    if sup:
        rows.append([{"text": "Написать в поддержку", "url": sup}])
    if cmd == "/terms":
        text = ("<b>еБашня · условия</b>\n\n"
                "Игра 18+: в ней есть мат и грубый юмор.\n"
                "Всё в игре, включая звёзды на игровом балансе, — внутриигровые ценности без денежной стоимости.\n"
                "Читы и мультиаккаунты запрещены: за них откатываем прогресс или блокируем.\n"
                "Храним только твой Telegram ID, имя и прогресс — для сохранений, рейтинга и дуэлей. Никому не передаём.\n\n"
                "Полный текст — по кнопке ниже. Играя, ты принимаешь эти условия.")
    else:
        text = ("<b>Помощь с оплатой</b>\n\n"
                "Оплатил звёздами, а покупка не пришла за час? Напиши нам и приложи:\n"
                "• дату и время оплаты\n• сумму в звёздах\n• свой ник в игре\n\n"
                "Проверим и начислим покупку или вернём звёзды через Telegram. Уже полученные и потраченные покупки не возвращаются.\n"
                "Поддержка Telegram и магазинов приложений по этим покупкам не помогает — только мы."
                + ("" if sup else "\n\nПиши прямо сюда, в этот чат."))
    tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", disable_web_page_preview=True,
       **({"reply_markup": {"inline_keyboard": rows}} if rows else {}))

def broadcast_command(msg):
    """/рассылка (or /broadcast), owner only, in the bot's private chat.
       «/рассылка текст» sends that text; a reply «/рассылка» to any message (photo, video, formatted text) sends that message.
       The bot first shows exactly how it will look, then asks to confirm."""
    me = (msg.get("from") or {}).get("id")
    if me not in ADMIN_IDS:
        return
    chat = msg["chat"]["id"]
    media = not msg.get("text") and any(k in msg for k in ("photo", "video", "animation", "document", "audio", "voice", "video_note"))
    text = msg.get("text") or msg.get("caption") or ""
    cut = len(text.split()[0]) if text.split() else 0
    body = text[cut:]
    lead = len(body) - len(body.lstrip())
    body = body.strip()
    rep_msg = msg.get("reply_to_message")
    # Telegram counts formatting offsets in UTF-16 units
    u16 = lambda x: len(x.encode("utf-16-le")) // 2
    shift = u16(text[:cut + lead])
    def shifted(lst):
        out = []
        for e in lst or []:
            if e.get("type") == "bot_command" and e.get("offset") == 0:
                continue
            e = dict(e)
            e["offset"] -= shift
            if e["offset"] >= 0:
                out.append(e)
        return out
    if media:
        # a photo or video sent with the caption «/рассылка текст»: that file goes out, the caption without the command
        job = {"copy": msg["message_id"], "from": chat, "caption": body, "caption_entities": shifted(msg.get("caption_entities"))}
    elif rep_msg:
        job = {"copy": rep_msg["message_id"], "from": chat}
    elif body:
        ents = []
        for e in msg.get("entities") or []:
            if e.get("type") == "bot_command" and e.get("offset") == 0:
                continue
            e = dict(e)
            e["offset"] -= shift
            if e["offset"] >= 0:
                ents.append(e)
        job = {"text": body, "entities": ents}
    else:
        tg("sendMessage", chat_id=chat, parse_mode="HTML", text=
           "<b>Рассылка всем пользователям</b>\n\n"
           "• <code>/рассылка текст</code> — разослать текст (жирный, курсив и ссылки сохранятся)\n"
           "• фото, видео или гифка с подписью <code>/рассылка текст</code> — разошлю файл с этой подписью\n"
           "• или ответь командой <code>/рассылка</code> на любое своё сообщение — с картинкой, видео, чем угодно\n\n"
           "В аудиторию входят игроки мини-аппа и пользователи, которые запускали основной бот.\n"
           f"Под каждым сообщением будет кнопка «{BC_BUTTON}». Сначала покажу, как это будет выглядеть, и спрошу подтверждение.")
        return
    if bc_running.is_set():
        tg("sendMessage", chat_id=chat, text="Предыдущая рассылка ещё идёт — дождись отчёта.")
        return
    n = len(bc_targets())
    tg("sendMessage", chat_id=chat, text="Вот так увидят игроки:")
    pv = bc_send(job, chat)
    if not pv.get("ok"):
        tg("sendMessage", chat_id=chat, text=f"Telegram не принял сообщение: {pv.get('description', '?')}")
        return
    key = "bc:" + hashlib.sha1(f"{chat}:{time.time()}".encode()).hexdigest()[:10]
    with db_lock:
        db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (key, json.dumps(job)))
        db.commit()
    tg("sendMessage", chat_id=chat, text=f"Отправить это {n} {plural_ru(n, 'игроку', 'игрокам', 'игрокам')}?\n"
       "(игроки мини-аппа и те, кто запускал основной бот; заблокировавшие бота исключаются)",
       reply_markup={"inline_keyboard": [[{"text": f"✅ Отправить всем ({n})", "callback_data": key + ":go"},
                                          {"text": "Отмена", "callback_data": key + ":no"}]]})

def plural_ru(n, one, few, many):
    n = abs(n) % 100
    return few if 2 <= n % 10 <= 4 and not 12 <= n <= 14 else one if n % 10 == 1 and n != 11 else many

def broadcast_callback(cq):
    me = (cq.get("from") or {}).get("id")
    data = cq.get("data") or ""
    m = cq.get("message") or {}
    if me not in ADMIN_IDS or not data.startswith("bc:"):
        tg_try("answerCallbackQuery", callback_query_id=cq["id"])
        return
    key, _, act = data.rpartition(":")
    with db_lock:
        row = db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        db.execute("DELETE FROM kv WHERE k=?", (key,))
        db.commit()
    chat, mid = m.get("chat", {}).get("id"), m.get("message_id")
    if not row:
        tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Эта рассылка уже отправлена или отменена")
        return
    if act != "go":
        tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Отменено")
        tg_try("editMessageText", chat_id=chat, message_id=mid, text="Рассылка отменена.")
        return
    if bc_running.is_set():
        tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Предыдущая рассылка ещё идёт")
        return
    tg_try("answerCallbackQuery", callback_query_id=cq["id"], text="Поехали")
    job = json.loads(row[0])
    bc_running.set()
    threading.Thread(target=broadcast_run, args=(job, chat, mid), daemon=True).start()

def broadcast_run(job, chat, mid):
    """About 20 messages a second (Telegram allows 30); those who blocked the bot are marked and skipped next time."""
    try:
        ids = bc_targets()
        ok = blocked = failed = 0
        t0 = time.time()
        tg_try("editMessageText", chat_id=chat, message_id=mid, text=f"Рассылка идёт: 0 из {len(ids)}…")
        for i, uid in enumerate(ids, 1):
            for _ in range(3):
                r = bc_send(job, uid)
                if r.get("ok"):
                    ok += 1
                    break
                code = r.get("error_code")
                if code == 429:
                    time.sleep(int((r.get("parameters") or {}).get("retry_after", 3)) + 1)
                    continue
                if bc_is_unreachable(r):
                    blocked += 1
                    bc_mark_unreachable(uid)
                else:
                    failed += 1
                break
            else:
                failed += 1
            time.sleep(0.05)
            if i % 200 == 0:
                tg_try("editMessageText", chat_id=chat, message_id=mid, text=f"Рассылка идёт: {i} из {len(ids)}…")
        took = int(time.time() - t0)
        tg_try("editMessageText", chat_id=chat, message_id=mid, text=
               f"Рассылка готова за {took // 60} мин {took % 60} с.\n"
               f"Доставлено: {ok}\nЗаблокировали бота или недоступны: {blocked}\nДругие ошибки: {failed}")
        log.info("broadcast: %s ok, %s blocked, %s failed", ok, blocked, failed)
    except Exception as e:
        log.warning("broadcast: %s", e)
        tg_try("sendMessage", chat_id=chat, text=f"Рассылка оборвалась: {e}")
    finally:
        bc_running.clear()

def _handle_update_safe(upd):
    """Runs a relayed update off the HTTP thread; a bad update must not kill the request."""
    try:
        handle_update(upd)
    except Exception as e:
        log.warning("forwarded update: %s", e)

def handle_update(upd):
    """Process a single Telegram update.
    Called by bot_loop when this process is the getUpdates poller, and by the
    /api/tg-update endpoint when the TypeScript bot polls and relays the updates
    this bot owns (/boss, inline duels, admin/support commands, my_chat_member,
    Stars top-ups)."""
    if upd.get("message"):
        try:
            mb_count_message(upd["message"])
        except Exception:
            log.exception("massacre message counter")
    if upd.get("_start_count"):
        # v455: the TypeScript bot answers a private «/start <метка>» itself and only hands us a copy to count the link
        # (an ad tag, or a friend's/partner's/duel link that opened the bot chat). No reply from here — that would be a second greeting.
        msg = upd.get("message") or {}
        fr, text = msg.get("from"), (msg.get("text") or "")
        if not fr or msg.get("chat", {}).get("type") != "private" or not text.startswith("/start"):
            return
        pay = (text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else "")[:64]
        if not pay:
            return
        was_new = ensure_player(fr)
        if pay.startswith(("ref_", "duel_", "p_")):
            hello(fr, {"start_param": pay}, was_new, {})
        else:
            ad_hit(fr["id"], pay, was_new)
        return
    if upd.get("pre_checkout_query"):
        try:
            stars_precheckout(upd["pre_checkout_query"])
        except Exception as e:
            log.warning("pre-checkout: %s", e)
        return
    if (upd.get("message") or {}).get("pinned_message") and mb_pin_seen(upd["message"]):
        return
    if (upd.get("message") or {}).get("successful_payment"):
        try:
            stars_paid(upd["message"])
        except Exception as e:
            log.warning("payment: %s", e)
        return
    cq = upd.get("callback_query")
    if cq:
        try:
            if (cq.get("data") or "").startswith("bs:"):
                boss_callback(cq)
                return
            if (cq.get("data") or "").startswith("wp:cl:"):
                clan_callback(cq)
                return
            if (cq.get("data") or "").startswith("wp:"):
                wipe_callback(cq)
                return
            if (cq.get("data") or "").startswith("nf:"):
                nft_callback(cq)
                return
            if (cq.get("data") or "").startswith("grm:"):
                gr_mute_callback(cq)
                return
            if (cq.get("data") or "") == "stats_all":
                tg_try("answerCallbackQuery", callback_query_id=cq["id"])
                m = cq.get("message") or {}
                stats_command({"chat": m.get("chat") or {"id": cq["from"]["id"]}, "from": cq["from"], "text": "/статистика все"})
                return
            broadcast_callback(cq)
        except Exception as e:
            log.warning("callback: %s", e)
        return
    cir = upd.get("chosen_inline_result")
    if cir:
        rid, imid = str(cir.get("result_id", "")), cir.get("inline_message_id")
        if rid.startswith("duel_") and imid:
            with db_lock:
                k = "dmsg:" + rid[5:]
                old = db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
                lst = (json.loads(old[0]) if old else [])[-9:] + [imid]
                db.execute("INSERT OR REPLACE INTO kv(k, v) VALUES(?,?)", (k, json.dumps(lst)))
                db.commit()
        return
    if upd.get("inline_query"):
        try:
            answer_inline(upd["inline_query"])
        except Exception as e:
            log.warning("inline answer: %s", e)
        return
    if upd.get("my_chat_member"):
        try:
            _bot_chat_note(upd["my_chat_member"])     # v415: chats a player made the bot an admin of (for his clan)
        except Exception as e:
            log.warning("bot chat note: %s", e)
        try:
            bot_rights(upd["my_chat_member"])
        except Exception as e:
            log.warning("my_chat_member: %s", e)
        return
    msg = upd.get("message") or {}
    if any((u.get("username") or "").lower() == (BOT_USERNAME or "").lower() for u in msg.get("new_chat_members") or []) \
            and msg.get("chat", {}).get("type") in ("group", "supergroup"):
        bot_joined(msg)
        return
    text = msg.get("text") or ""
    first = text.split()[0] if text.split() else ""
    if msg.get("chat", {}).get("type") in ("group", "supergroup"):
        try:
            mb_count_msg(msg)          # v264: remembers the groups the bot is in (a massacre is started there from the game)
        except Exception as e:
            log.warning("mb count: %s", e)
        if first.split("@")[0].lower() in ("/massacre", "/бойня") and ("@" not in first or first.split("@", 1)[1].lower() == (BOT_USERNAME or "").lower()):
            try:
                mb_command(msg)
            except Exception as e:
                log.warning("/massacre: %s", e)
            return
    if first.split("@")[0].lower() == "/start" and msg.get("chat", {}).get("type") in ("group", "supergroup"):
        # plain /start@bot after adding the bot (or /start boss|raid): show the boss panel
        try:
            boss_command(dict(msg, text="/boss " + " ".join(text.split()[1:])))
        except Exception as e:
            log.warning("/start in group: %s", e)
        return
    # v222: «@bot raid Андре» / «@bot босс» typed as a plain message (not picked from the inline card) calls the panel too
    tw = text.lower().split()
    if BOT_USERNAME and tw and tw[0] == "@" + BOT_USERNAME.lower() and len(tw) > 1 and tw[1] in ("raid", "boss", "рейд", "босс") \
            and msg.get("chat", {}).get("type") in ("group", "supergroup"):
        try:
            boss_command(dict(msg, text=" ".join(["/boss"] + text.split()[2:])))
        except Exception as e:
            log.warning("@bot boss: %s", e)
        return
    if first.split("@")[0].lower() == "/boss" and ("@" not in first or first.split("@", 1)[1].lower() == (BOT_USERNAME or "").lower()) \
            and msg.get("chat", {}).get("type") in ("group", "supergroup"):
        try:
            boss_command(msg)
        except Exception as e:
            log.warning("/boss: %s", e)
        return
    cmd = (text.split()[0] if text.split() else "").split("@")[0].lower()
    if not text and msg.get("caption"):
        cap = msg["caption"].split()
        if cap and cap[0].split("@")[0].lower() in ("/рассылка", "/broadcast"):
            cmd = cap[0].split("@")[0].lower()
    if cmd in ("/рассылка", "/broadcast") and msg.get("chat", {}).get("type") == "private":
        try:
            broadcast_command(msg)
        except Exception as e:
            log.warning("/broadcast: %s", e)
        return
    if cmd in ("/сброс", "/wipe") and msg.get("chat", {}).get("type") == "private":
        try:
            wipe_command(msg)
        except Exception as e:
            log.warning("/wipe: %s", e)
        return
    if cmd in ("/refund", "/возврат") and msg.get("chat", {}).get("type") == "private":
        try:
            refund_command(msg)
        except Exception as e:
            log.warning("/refund: %s", e)
        return
    if cmd in ("/terms", "/paysupport", "/support") and msg.get("chat", {}).get("type") == "private":
        try:
            terms_command(msg, cmd)
        except Exception as e:
            log.warning("/terms: %s", e)
        return
    if cmd in ("/nft", "/нфт") and msg.get("chat", {}).get("type") == "private":
        try:
            nft_command(msg)
        except Exception as e:
            log.warning("/nft: %s", e)
        return
    if cmd in ("/статистика", "/stats", "/кланы", "/clans") and msg.get("chat", {}).get("type") == "private" \
            and (cmd in ("/кланы", "/clans") or (text.split() + ["", ""])[1].lower() in ("кланы", "clans")):
        try:
            clans_command(msg)
        except Exception as e:
            log.warning("/clans: %s", e)
        return
    if cmd in ("/статистика", "/stats") and msg.get("chat", {}).get("type") == "private":
        try:
            stats_command(msg)
        except Exception as e:
            log.warning("/stats: %s", e)
        return
    if text.startswith("/start") and msg.get("chat", {}).get("type") == "private" and msg.get("from"):
        fr = msg["from"]
        was_new = ensure_player(fr)
        # v405: /start <payload> — an ad link counts here; a friend's link that fell into the bot chat (an old Telegram, or
        # t.me/<bot>?start=ref_<id>) still makes him the inviter, the same way the game would
        pay = (text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else "")[:64]
        if pay:
            try:
                if pay.startswith(("ref_", "duel_", "p_")):
                    hello(fr, {"start_param": pay}, was_new, {})
                else:
                    ad_hit(fr["id"], pay, was_new)
            except Exception as e:
                log.warning("/start %s: %s", pay, e)
        with db_lock:
            db.execute("UPDATE players SET can_pm=1, notify=CASE WHEN notify_off=1 THEN notify ELSE 1 END WHERE id=?", (fr["id"],))
            db.commit()
    if (msg.get("text") or "").startswith("/start") and msg.get("chat", {}).get("type") == "private":
        tg("sendMessage", chat_id=msg["chat"]["id"],
           text="Ебашня ждёт. Выбери героя и поднимайся всё выше: на каждом десятом этаже элита, на каждом пятидесятом — босс.",
           reply_markup={"inline_keyboard": [[{"text": "Войти в башню", "web_app": {"url": WEBAPP_URL}}]]})

def bot_loop():
    global BOT_USERNAME, BOT_ID
    if not WEBAPP_URL:
        log.warning("WEBAPP_URL is empty: the bot will not offer the game button")
    for _ in range(10):
        try:
            me = tg("getMe")["result"]
            BOT_USERNAME, BOT_ID = me["username"], me["id"]
            break
        except Exception as e:
            log.warning("getMe: %s", e)
            time.sleep(5)
    log.info("bot @%s, Mini App link %s", BOT_USERNAME, app_link())
    check_channel_access()
    threading.Thread(target=lambda: bot_card_file_id("invite"), daemon=True).start()
    try:
        tg("setChatMenuButton", menu_button={"type": "web_app", "text": "Играть", "web_app": {"url": WEBAPP_URL}})
    except Exception as e:
        log.warning("could not set the menu button: %s", e)
    # the «/» menu in private chats: Telegram asks every bot that takes Stars for /terms and /paysupport
    try:
        tg("setMyCommands", scope={"type": "all_private_chats"}, commands=[
            {"command": "start", "description": "Войти в башню"},
            {"command": "terms", "description": "Условия и конфиденциальность (18+)"},
            {"command": "paysupport", "description": "Помощь с оплатой звёздами"}])
    except Exception as e:
        log.warning("could not set private commands: %s", e)
    # the owners see their own commands in the «/» menu of their chat with the bot
    for a_id in ADMIN_IDS:
        try:
            tg("setMyCommands", scope={"type": "chat", "chat_id": a_id}, commands=[
                {"command": "start", "description": "Войти в башню"},
                {"command": "nft", "description": "NFT: кому что выпало, заявки, настройки"},
                {"command": "stats", "description": "Статистика игроков"},
                {"command": "broadcast", "description": "Рассылка всем игрокам"},
                {"command": "wipe", "description": "Сброс игрока"},
                {"command": "refund", "description": "Покупки звёзд и возврат"},
                {"command": "terms", "description": "Условия и конфиденциальность (18+)"}])
        except Exception as e:
            log.info("could not set owner commands for %s: %s", a_id, e)
    # the «/» menu in groups: admins see /boss there and a tap sends «/boss@bot», which always reaches this bot
    try:
        tg("setMyCommands", scope={"type": "all_chat_administrators"}, commands=[
            {"command": "boss", "description": "Призвать босса в чат"},
            {"command": "massacre", "description": "Массовая бойня: как создать розыгрыш"}])
    except Exception as e:
        log.warning("could not set group commands: %s", e)
    offset = 0
    while True:
        try:
            res = tg("getUpdates", offset=offset, timeout=30, allowed_updates=["message", "my_chat_member", "inline_query", "chosen_inline_result", "callback_query", "pre_checkout_query"])
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    handle_update(upd)
                except Exception as e:
                    log.warning("update %s: %s", upd.get("update_id"), e)
        except Exception as e:
            log.warning("bot polling: %s", e)
            time.sleep(5)

def events_loop():
    """Events that ran out of time get their closing post."""
    while True:
        tx_end()     # v391: the last round's reads must not leave this thread's connection «idle in transaction»
        time.sleep(60)
        try:
            with db_lock:
                due = [r[0] for r in db.execute("SELECT ci FROM raid_events WHERE closed=0 AND ends<?", (time.time(),)).fetchall()]
            for ci in due:
                close_event(ci)
            season_close()
        except Exception as e:
            log.warning("events loop: %s", e)

def housekeeping_loop():
    while True:
        tx_end()     # v391: the last round's reads must not leave this thread's connection «idle in transaction»
        try:
            cards_cleanup()
            old = week_id() - 4
            with db_lock:
                db.execute("DELETE FROM raids WHERE week<? AND week>=0", (old,))
                db.execute("DELETE FROM raid_hits WHERE week<? AND week>=0", (old,))
                db.execute("DELETE FROM raid_tries WHERE day<?", (day_id() - 7,))
                db.execute("DELETE FROM raid_tries_c WHERE day<?", (day_id() - 7,))
                db.execute("DELETE FROM mb_seen WHERE ts<?", (int(time.time()) - 3 * 86400,))
                db.execute("DELETE FROM fight_log WHERE ts<?", (time.time() - 120 * 86400,))
                db.execute("DELETE FROM act WHERE day<?", (day_id() - 400,))
                db.commit()
        except Exception as e:
            log.warning("housekeeping: %s", e)
        tx_end()     # v392: close the round's reads before the long sleep
        time.sleep(6 * 3600)


# v447: fight permits into memory and their writer (see _FTK) — here, once everything they use is defined
_ftk_load()
threading.Thread(target=_ftk_writer, daemon=True, name="ftk-writer").start()

if __name__ == "__main__":
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is not set (see emberspire.env.example)")
    if os.environ.get("EMBER_NO_BOT") != "1":
        threading.Thread(target=bot_loop, daemon=True).start()
    else:
        # The TypeScript bot polls; learn the @username for app links without polling.
        try:
            _me = tg("getMe")["result"]
            BOT_USERNAME, BOT_ID = _me["username"], _me["id"]
        except Exception as e:
            log.warning("getMe: %s", e)
        check_channel_access()
    # These loops never call getUpdates, so they must run in both modes: with
    # EMBER_NO_BOT the reminders, channel checks and event closings still happen.
    _mig354()
    _mig_ref466()
    threading.Thread(target=reminder_loop, daemon=True).start()
    threading.Thread(target=chan_loop, daemon=True).start()
    threading.Thread(target=wb_loop, daemon=True).start()
    threading.Thread(target=events_loop, daemon=True).start()
    threading.Thread(target=mb_loop, daemon=True).start()
    threading.Thread(target=housekeeping_loop, daemon=True).start()
    def _br_warm():
        """v196: ask ourselves for the game page and its picture files, so the brotli copies are ready before the first player comes."""
        time.sleep(2)
        paths = ["/"] + ["/a/" + n for n in (os.listdir(os.path.join(PUBLIC, "a")) if os.path.isdir(os.path.join(PUBLIC, "a")) else []) if n.endswith(".js")]
        for _ in range(2):
            for pth in paths:
                try:
                    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{PORT}{pth}", headers={"Accept-Encoding": "br"}), timeout=90).read()
                except Exception as e:
                    log.info("brotli warm %s: %s", pth, e)
            time.sleep(15)
    threading.Thread(target=_br_warm, daemon=True).start()
    threading.Thread(target=ac_loop, daemon=True).start()
    threading.Thread(target=ac_scan, daemon=True).start()
    threading.Thread(target=ac_digest_loop, daemon=True).start()
    log.info("Emberspire on 127.0.0.1:%s, game folder %s", PORT, PUBLIC)
    # v231: the standard backlog is 5 waiting connections — under a burst (a few hundred players at once) the rest were
    # refused and Caddy answered 502. 256 waiting connections, and request threads never hold the process at exit.
    class _Server(ThreadingHTTPServer):
        request_queue_size = 256
        daemon_threads = True
    _Server(("127.0.0.1", PORT), Handler).serve_forever()
