"""Daily data recording, reports, Telegram reminders and a 365-day direction backtest."""
import json, logging, threading, time, html
from datetime import timedelta, datetime, time as dt_time
import requests
from fastapi.responses import HTMLResponse, RedirectResponse

m = None
job = {"running": False, "msg": "Abhi nahi chalaya"}
KEYS = {"NIFTY": "NSE:NIFTY 50", "SENSEX": "BSE:SENSEX"}

def init():
    with m._db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS obs(ts TEXT, day TEXT, symbol TEXT, spot REAL, data TEXT)")
        c.execute("CREATE INDEX IF NOT EXISTS obs_i ON obs(symbol, ts)")
        c.execute("CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT)")

def put(k, v):
    with m._db() as c: c.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, v))

def get(k):
    with m._db() as c:
        r = c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return r[0] if r else None

def send(text):
    if not (m.TELEGRAM_BOT_TOKEN and m.TELEGRAM_CHAT_ID): return False
    try:
        return requests.post(f"https://api.telegram.org/bot{m.TELEGRAM_BOT_TOKEN}/sendMessage",
                             data={"chat_id": m.TELEGRAM_CHAT_ID, "text": text}, timeout=10).ok
    except Exception:
        logging.warning("Telegram send failed")  # do not log the URL: it has the token
        return False

def once(key, text):
    if not get(key) and send(text): put(key, "1")

def record(symbol, d):
    a = d["agent"]; ag = a["agents"]; now = m._market_now()
    data = {"a1": ag["agent1"]["side"], "a2": ag["agent2"]["side"], "a3": ag["agent3"]["side"],
            "missing": a.get("missing_confirmations", []), "action": a["action"],
            "expiry": ag["expiry_focus"]}
    with m._db() as c:
        c.execute("INSERT INTO obs VALUES(?,?,?,?,?)", (now.isoformat(timespec="seconds"), now.date().isoformat(), symbol, d["spot"], json.dumps(data)))
    if a["action"].startswith("BUY"):
        once(f"sig:{now.date()}:{a['option_symbol']}", f"{symbol} {a['action']} {a['strike']}\nEntry {a['entry']} SL {a['stop_loss']} T1 {a['target1']} T2 {a['target2']}\nPaper signal")

def stats():
    """Did the index move the predicted way 15 minutes later? One sample per 15 minutes per group."""
    with m._db() as c:
        rows = c.execute("SELECT ts,day,symbol,spot,data FROM obs ORDER BY symbol,ts").fetchall()
    out, last, j = {}, {}, 0
    for i, r in enumerate(rows):
        t = datetime.fromisoformat(r["ts"]); j = max(j, i + 1)
        while j < len(rows) and rows[j]["symbol"] == r["symbol"] and datetime.fromisoformat(rows[j]["ts"]) < t + timedelta(minutes=15): j += 1
        if j >= len(rows): continue
        f = rows[j]
        if f["symbol"] != r["symbol"] or f["day"] != r["day"] or datetime.fromisoformat(f["ts"]) > t + timedelta(minutes=18): continue
        d = json.loads(r["data"]); groups = [(f"Agent {n}", d[f"a{n}"]) for n in (1, 2, 3)]
        side = d["a1"]
        if side in ("CE", "PE") and d["a2"] == side and d["a3"] == side:
            tag = "expiry" if d["expiry"] else "normal"
            groups += [(f"Sab agree: {side}", side), (f"Sab agree: {t.hour}:00 baje", side), (f"Sab agree: {tag} day", side)]
            groups += [(f"Roka gaya: {x}", side) for x in d["missing"]]
        for name, s in groups:
            if s not in ("CE", "PE"): continue
            k = (r["symbol"], name, s)
            if k in last and t - last[k] < timedelta(minutes=15): continue
            last[k] = t
            g = out.setdefault(name, [0, 0]); g[0] += 1
            g[1] += int((f["spot"] - r["spot"]) * (1 if s == "CE" else -1) > 0)
    return out

def history(k, token, interval, start, end):
    rows = []
    while start < end:
        stop = min(start + timedelta(days=90), end)
        rows += k.historical_data(token, start, stop, interval)
        start = stop + timedelta(seconds=1); time.sleep(.4)
    return [{**c, "volume": 1} for c in rows]  # index has no volume: equal weights

def backtest():
    try:
        k = m.kite_client(); end = m._market_now(); result = {}
        for sym, key in KEYS.items():
            job["msg"] = f"{sym} chal raha hai"
            token = k.quote([key])[key]["instrument_token"]
            start = end - timedelta(days=365)
            five = history(k, token, "5minute", start, end); fifteen = history(k, token, "15minute", start, end)
            n = j = 0; months = {}; prev = None
            for i in range(120, len(five) - 6):
                now = five[i]["date"] + timedelta(minutes=5)
                while j < len(fifteen) and fifteen[j]["date"] + timedelta(minutes=15) <= now: j += 1
                if not dt_time(9, 30) <= now.time() < dt_time(15, 0): prev = None; continue
                ta = m._technical_analysis(five[i-119:i+1]); ta15 = m._technical_analysis(fifteen[max(0, j-120):j])
                ce = m.market_score(ta, ta15, "CE")[0]; pe = m.market_score(ta, ta15, "PE")[0]
                side = "CE" if ce >= 60 and ce >= pe + 8 else "PE" if pe >= 60 and pe >= ce + 8 else None
                if side and side != prev and five[i+6]["date"].date() == five[i]["date"].date():
                    move = (five[i+6]["close"] - five[i]["close"]) * (1 if side == "CE" else -1)
                    x = months.setdefault(now.strftime("%Y-%m"), [0, 0, 0.0])
                    x[0] += 1; x[1] += int(move > 0); x[2] += move
                prev = side
            result[sym] = months
        put("backtest", json.dumps(result)); job["msg"] = f"Poora hua {end:%d-%m-%Y %H:%M}"
    except Exception as e:
        logging.exception("Backtest failed"); job["msg"] = f"Fail: {e}"
    finally:
        job["running"] = False

def summary(day):
    with m._db() as c:
        n = c.execute("SELECT COUNT(*) FROM obs WHERE day=?", (day,)).fetchone()[0]
        s = c.execute("SELECT status,entry,exit_price FROM signals WHERE market_date=?", (day,)).fetchall()
    done = [(x["exit_price"] - x["entry"]) / x["entry"] * 100 for x in s if x["exit_price"] is not None]
    return f"{day}: {n} readings, {len(s)} signals, {len(done)} closed, {sum(p > 0 for p in done)} profit, total {sum(done):.1f}% (cost se pehle)"

def loop():
    saved = {}
    while True:
        try:
            now = m._market_now(); t = now.time(); day = now.date().isoformat()
            if now.weekday() < 5:
                logged = bool(m._state["access_token"])
                if dt_time(9, 0) <= t < dt_time(15, 0) and not logged:
                    once("login:" + day, f"Reminder: Zerodha login karein {m.APP_BASE_URL}")
                if dt_time(9, 15) <= t <= dt_time(15, 30) and logged:
                    for sym in KEYS:
                        try:
                            d = m.chain(sym)
                            if time.time() - saved.get(sym, 0) >= 60: record(sym, d); saved[sym] = time.time()
                        except Exception:
                            logging.exception("Collector failed for %s", sym)
                if t >= dt_time(15, 35):
                    once("sum:" + day, summary(day))
                    with m._db() as c: c.execute("DELETE FROM obs WHERE day<?", ((now.date() - timedelta(days=365)).isoformat(),))
        except Exception:
            logging.exception("Background loop error")
        time.sleep(20)

def table(head, rows):
    cells = lambda r, t: "".join(f"<{t}>{html.escape(str(x))}</{t}>" for x in r)
    return f"<table border=1 cellpadding=5><tr>{cells(head,'th')}</tr>" + "".join(f"<tr>{cells(r,'td')}</tr>" for r in rows) + "</table>"

def breakdown():
    with m._db() as c:
        rows = c.execute("SELECT * FROM signals").fetchall()
    out = {}
    for r in rows:
        hour = datetime.fromisoformat(r["created_at"]).hour
        day = "Expiry day" if r["market_date"] == r["expiry"] else "Normal day"
        for name in ("Sab", r["action"], f"{hour}:00 baje", day):
            g = out.setdefault(name, [0, 0, 0, 0, 0, 0])
            g[0] += 1
            g[1] += int(r["high_water"] >= r["target1"])
            g[2] += int(r["status"] == "TARGET_2")
            g[3] += int(r["exit_price"] is not None and r["exit_price"] <= r["stop_loss"])
            if r["exit_price"] is not None:
                g[4] += 1
                g[5] += int(r["exit_price"] > r["entry"])
    return [[k, *v] for k, v in sorted(out.items())]

def report():
    with m._db() as c:
        days = [r[0] for r in c.execute("SELECT DISTINCT day FROM obs ORDER BY day DESC LIMIT 30")]
    bt = json.loads(get("backtest") or "{}")
    body = "<h2>Roz ka record</h2>" + ("".join(f"<p>{summary(d)}</p>" for d in days) or "<p>Abhi data nahi</p>")
    body += "<h2>BUY signals ka hisaab</h2>" + table(["Group", "Signals", "T1 hit", "T2 hit", "SL", "Closed", "Profit"], breakdown())
    body += "<h2>15 minute baad direction sahi (%)</h2>" + table(["Group", "Samples", "Sahi %"], [(k, v[0], round(v[1] * 100 / v[0], 1)) for k, v in sorted(stats().items())])
    body += f"<h2>365 din backtest (sirf Agent 1, 30 min)</h2><p>{html.escape(job['msg'])}</p><form method=post action=/backtest><button>Backtest chalayein</button></form>"
    for sym, months in bt.items():
        body += f"<h3>{sym}</h3>" + table(["Mahina", "Signals", "Sahi %", "Avg index points"], [(k, v[0], round(v[1] * 100 / v[0], 1), round(v[2] / v[0], 1)) for k, v in sorted(months.items())])
    return HTMLResponse("<meta name=viewport content='width=device-width,initial-scale=1'><body style='font-family:sans-serif'><a href=/>← Dashboard</a>" + body)

def start_backtest():
    if not job["running"]:
        job.update(running=True, msg="Shuru hua, kuch minute baad page reload karein")
        threading.Thread(target=backtest, daemon=True).start()
    return RedirectResponse("/report", 303)

def setup(app, module):
    global m
    m = module; init()
    app.get("/report")(report); app.post("/backtest")(start_backtest)
    threading.Thread(target=loop, daemon=True).start()
