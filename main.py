import os, time, threading, logging, math, sqlite3, json, base64, secrets
from contextlib import contextmanager
from datetime import datetime, date, timedelta, time as dt_time
from zoneinfo import ZoneInfo
from typing import Optional
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from kiteconnect import KiteConnect

logging.basicConfig(level=logging.INFO)
app = FastAPI(title="NIFTY SENSEX WRITING PRO")


@app.middleware("http")
async def require_password(request, call_next):
    if request.url.path != "/health":
        password = os.getenv("DASHBOARD_PASSWORD", "")
        if not password:
            return Response("Set DASHBOARD_PASSWORD in Render Environment.", 503)
        try:
            given = base64.b64decode(request.headers.get("authorization", "")[6:]).decode().split(":", 1)[1]
        except Exception:
            given = ""
        if not secrets.compare_digest(given.encode(), password.encode()):
            return Response("Login required", 401, {"WWW-Authenticate": "Basic"})
    return await call_next(request)
API_KEY = os.getenv("KITE_API_KEY", "").strip()
API_SECRET = os.getenv("KITE_API_SECRET", "").strip()
APP_BASE_URL = os.getenv("APP_BASE_URL", "").strip().rstrip("/")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
_state = {"access_token": None, "user": None, "instruments": {}, "last": {}, "last_updated": None, "market_cache": {}}
_IST = ZoneInfo("Asia/Kolkata")
_DB_PATH = os.getenv("SIGNAL_DB_PATH", "signals.db")


@contextmanager
def _db():
    conn = sqlite3.connect(_DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _init_db():
    with _db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, market_date TEXT NOT NULL,
            symbol TEXT NOT NULL, expiry TEXT NOT NULL, action TEXT NOT NULL, option_symbol TEXT NOT NULL,
            strike REAL NOT NULL, entry REAL NOT NULL, stop_loss REAL NOT NULL, target1 REAL NOT NULL,
            target2 REAL NOT NULL, high_water REAL NOT NULL, trailing_stop REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN', exit_price REAL, exit_reason TEXT,
            agent_scores TEXT NOT NULL, confidence INTEGER NOT NULL,
            UNIQUE(market_date, symbol, expiry, action, option_symbol)
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_signals_date ON signals(market_date)")


_init_db()


def _track_signal(symbol, expiry, agent):
    """Persist one paper signal per contract/day and update outcomes from subsequent live quotes."""
    with _db() as conn:
        # Update open paper trades from current live premium; trail to entry after T1.
        open_rows = conn.execute("SELECT * FROM signals WHERE status IN ('OPEN','TARGET_1') AND symbol=?", (symbol,)).fetchall()
        for row in open_rows:
            try:
                if row['market_date'] < _market_today().isoformat():
                    conn.execute("UPDATE signals SET status='UNTRACKED' WHERE id=?", (row['id'],))
                    continue
                quote = kite_client().ltp([row['option_symbol']]).get(row['option_symbol'], {})
                ltp = float(quote.get('last_price') or 0)
                if ltp <= 0:
                    continue
                entry = float(row['entry']); high = max(float(row['high_water']), ltp)
                trail = float(row['trailing_stop'])
                if row['status'] == 'TARGET_1':
                    trail = max(trail, entry)  # protect at least breakeven after T1
                else:
                    risk = max(entry - float(row['stop_loss']), entry * .01)
                    trail = max(trail, high - risk)
                reason = None
                if _market_now().time() >= dt_time(15, 29):
                    reason = 'SQUARE_OFF'
                elif ltp <= trail:
                    reason = 'TRAILING_STOP' if trail > float(row['stop_loss']) else 'STOP_LOSS'
                elif ltp >= float(row['target2']):
                    reason = 'TARGET_2'
                elif ltp >= float(row['target1']) and row['status'] == 'OPEN':
                    conn.execute("UPDATE signals SET high_water=?, trailing_stop=?, status='TARGET_1' WHERE id=?", (high, max(trail, entry), row['id']))
                    continue
                if reason:
                    conn.execute("UPDATE signals SET high_water=?, trailing_stop=?, status=?, exit_price=?, exit_reason=? WHERE id=?",
                                 (high, trail, reason, ltp, reason, row['id']))
                else:
                    conn.execute("UPDATE signals SET high_water=?, trailing_stop=? WHERE id=?", (high, trail, row['id']))
            except Exception:
                logging.exception('Paper signal outcome update failed')
        if agent.get('action') not in ('BUY CE', 'BUY PE') or not agent.get('option_symbol'):
            return
        conn.execute("""INSERT OR IGNORE INTO signals
            (created_at,market_date,symbol,expiry,action,option_symbol,strike,entry,stop_loss,target1,target2,high_water,trailing_stop,agent_scores,confidence)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (_market_now().isoformat(timespec='seconds'), _market_today().isoformat(), symbol, expiry,
             agent['action'], agent['option_symbol'], float(agent['strike']), float(agent['entry']),
             float(agent['stop_loss']), float(agent['target1']), float(agent['target2']), float(agent['entry']), float(agent['stop_loss']),
             json.dumps(agent.get('agent_scores', {})), int(agent.get('strength', 0))))


def _performance_summary():
    with _db() as conn:
        rows = conn.execute("SELECT status, COUNT(*) AS n FROM signals GROUP BY status").fetchall()
        by_status = {r['status']: r['n'] for r in rows}
        recent = conn.execute("SELECT id,created_at,symbol,action,strike,entry,stop_loss,target1,target2,status,exit_price,exit_reason,confidence,agent_scores FROM signals ORDER BY id DESC LIMIT 50").fetchall()
        total = sum(by_status.values())
        closed = sum(v for k,v in by_status.items() if k not in ('OPEN','TARGET_1'))
        cost = float(os.getenv("COST_PCT", "1.0"))
        pnl = [(r[0] - r[1]) / r[1] * 100 - cost for r in conn.execute("SELECT exit_price, entry FROM signals WHERE exit_price IS NOT NULL")]
        closed = len(pnl)
        wins = sum(x > 0 for x in pnl)
        avg = round(sum(pnl) / closed, 2) if closed else 'N/A'
        agent_rows = conn.execute("SELECT agent_scores, status FROM signals WHERE status NOT IN ('OPEN','TARGET_1')").fetchall()
        agent_stats = {"market": {"signals": 0, "positive": 0}, "momentum": {"signals": 0, "positive": 0}, "writing": {"signals": 0, "positive": 0}}
        for row in agent_rows:
            try:
                scores = json.loads(row["agent_scores"] or "{}")
            except (TypeError, ValueError):
                scores = {}
            positive = row["status"] in ("TARGET_2", "TRAILING_STOP", "SQUARE_OFF")
            for key, label in (("market", "market"), ("momentum", "momentum"), ("writing", "writing")):
                if label in scores:
                    agent_stats[key]["signals"] += 1
                    agent_stats[key]["positive"] += int(positive)
        for item in agent_stats.values():
            item["observed_hit_rate_pct"] = round(item["positive"] / item["signals"] * 100, 1) if item["signals"] else None
        return {"total": total, "agent_stats": agent_stats, "open": by_status.get('OPEN',0), "target1": by_status.get('TARGET_1',0),
                "target2": by_status.get('TARGET_2',0), "stop_loss": by_status.get('STOP_LOSS',0) + by_status.get('TRAILING_STOP',0),
                "trailing_stop": by_status.get('TRAILING_STOP',0),
                "closed": closed, "observed_win_rate_pct": round(wins/closed*100,1) if closed else None,
                "recent": [dict(r) for r in recent],
                "method_note": f"Average net P&L per closed trade: {avg}% (assumed cost {cost}%). " + "Live paper tracking from quote polls only; not historical backtesting. Agent hit rates are observational breakdowns of signals where that agent score was recorded, not causal proof. Poll gaps/slippage can change real fills and outcomes."}


def _market_now():
    return datetime.now(_IST)

def _market_today():
    return _market_now().date()

def _closed_candles(candles, interval_minutes):
    """Keep only candles whose interval has fully elapsed in India market time."""
    now = _market_now()
    result = []
    for candle in candles:
        stamp = candle.get("date")
        if not isinstance(stamp, datetime):
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=_IST)
        if stamp + timedelta(minutes=interval_minutes) <= now:
            result.append(candle)
    return result


def kite_client(require_login=True):
    if not API_KEY:
        raise HTTPException(503, "KITE_API_KEY environment variable is not set.")
    token = _state["access_token"]
    if require_login and not token:
        raise HTTPException(401, "Zerodha login required. Tap Connect Zerodha.")
    k = KiteConnect(api_key=API_KEY)
    if token:
        k.set_access_token(token)
    return k


def expiry_text(value):
    return value.isoformat() if hasattr(value, "isoformat") else str(value)[:10]


def ensure_instruments():
    today = _market_today()
    if _state["instruments"].get("loaded_on") == today.isoformat():
        return
    k = kite_client()
    data = {}
    for exch, wanted in [("NFO", "NIFTY"), ("BFO", "SENSEX")]:
        try:
            rows = k.instruments(exch)
            futs = sorted((r for r in rows if r.get("name") == wanted and r.get("instrument_type") == "FUT" and expiry_text(r.get("expiry")) >= today.isoformat()), key=lambda r: expiry_text(r["expiry"]))
            data[wanted + "_FUT"] = futs[0]["instrument_token"] if futs else None
            data[wanted] = [r for r in rows if r.get("name") == wanted and r.get("instrument_type") in ("CE", "PE") and r.get("expiry")]
        except Exception:
            logging.exception("Instrument download failed for %s", exch)
            data[wanted] = []
    data["loaded_on"] = today.isoformat()
    _state["instruments"] = data



def _ema(values, period):
    """EMA with a true period; return None until enough observations exist."""
    if len(values) < period:
        return None
    alpha = 2 / (period + 1)
    value = sum(values[:period]) / period
    for x in values[period:]:
        value = alpha * x + (1 - alpha) * value
    return value


def _wilder_rsi(closes, period=14):
    if len(closes) < period + 1:
        return None
    changes = [b - a for a, b in zip(closes[:-1], closes[1:])]
    gains = [max(x, 0.0) for x in changes]
    losses = [max(-x, 0.0) for x in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for gain, loss in zip(gains[period:], losses[period:]):
        avg_gain = ((period - 1) * avg_gain + gain) / period
        avg_loss = ((period - 1) * avg_loss + loss) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def _fvg(candles, atr):
    """Fair value gaps of the latest session, and whether the last closed candle retested one."""
    day = lambda c: str(c.get("date"))[:10]
    zones = []
    for i in range(2, len(candles)):
        a, c = candles[i-2], candles[i]
        if day(a) != day(candles[-1]):
            continue
        if c["low"] - a["high"] > atr * 0.1:
            side, bottom, top = "CE", a["high"], c["low"]
        elif a["low"] - c["high"] > atr * 0.1:
            side, bottom, top = "PE", c["high"], a["low"]
        else:
            continue
        # A gap stops counting once a later candle closes right through it.
        if any(x["close"] < bottom if side == "CE" else x["close"] > top for x in candles[i+1:]):
            continue
        zones.append({"side": side, "bottom": round(bottom, 2), "top": round(top, 2), "index": i})
    last, signal = candles[-1], None
    for z in reversed(zones):
        if z["index"] == len(candles) - 1:
            continue
        if z["side"] == "CE" and last["low"] <= z["top"] < last["close"] and last["close"] > last["open"]:
            signal = "CE"
        elif z["side"] == "PE" and last["high"] >= z["bottom"] > last["close"] and last["close"] < last["open"]:
            signal = "PE"
        if signal:
            break
    latest = {s: next((z for z in reversed(zones) if z["side"] == s), None) for s in ("CE", "PE")}
    return latest, signal


def _technical_analysis(candles):
    """Closed-candle technical context used internally by the market agent."""
    if len(candles) < 50:
        return {"ready": False, "reason": "At least 50 candles are required for EMA50"}
    try:
        closes = [float(c['close']) for c in candles]
        highs = [float(c['high']) for c in candles]
        lows = [float(c['low']) for c in candles]
        opens = [float(c['open']) for c in candles]
        vols = [float(c.get('volume') or 0) for c in candles]
        if any(not math.isfinite(v) for v in closes + highs + lows + opens + vols):
            return {"ready": False, "reason": "Invalid candle values"}
        ema9, ema20, ema50 = _ema(closes, 9), _ema(closes, 20), _ema(closes, 50)
        rsi = _wilder_rsi(closes, 14)
        ema12, ema26 = _ema(closes, 12), _ema(closes, 26)
        spreads = []
        for i in range(26, len(closes) + 1):
            a, b = _ema(closes[:i], 12), _ema(closes[:i], 26)
            if a is not None and b is not None:
                spreads.append(a - b)
        macd = spreads[-1] if spreads else None
        sig = _ema(spreads, 9) if len(spreads) >= 9 else None

        # Session VWAP: use candles from the date of the latest candle only.
        last_dt = candles[-1].get('date')
        last_day = last_dt.date() if hasattr(last_dt, 'date') else str(last_dt)[:10]
        session = []
        for c in candles:
            dt = c.get('date')
            day = dt.date() if hasattr(dt, 'date') else str(dt)[:10]
            if day == last_day:
                session.append(c)
        session_vol = sum(float(c.get('volume') or 0) for c in session)
        if session_vol:
            vwap = sum(((float(c['high']) + float(c['low']) + float(c['close'])) / 3) * float(c.get('volume') or 0) for c in session) / session_vol
        else:
            vwap = closes[-1]

        tr = []
        for i in range(1, len(candles)):
            tr.append(max(highs[i] - lows[i], abs(highs[i] - closes[i-1]), abs(lows[i] - closes[i-1])))
        atr = sum(tr[-14:]) / min(14, len(tr)) if tr else 0.0
        recent = closes[-20:]
        mean = sum(recent) / len(recent)
        sd = (sum((x - mean) ** 2 for x in recent) / len(recent)) ** 0.5
        upper, lower = mean + 2 * sd, mean - 2 * sd

        o1, h1, l1, c1 = opens[-1], highs[-1], lows[-1], closes[-1]
        o0, c0 = opens[-2], closes[-2]
        body = abs(c1 - o1)
        candle_range = max(h1 - l1, 1e-9)
        upper_wick, lower_wick = h1 - max(o1, c1), min(o1, c1) - l1
        if c1 > o1 and c0 < o0 and o1 <= c0 and c1 >= o0:
            candle_pattern = 'BULLISH ENGULFING'
        elif c1 < o1 and c0 > o0 and o1 >= c0 and c1 <= o0:
            candle_pattern = 'BEARISH ENGULFING'
        elif body / candle_range < 0.10:
            candle_pattern = 'DOJI / INDECISION'
        elif body > 0 and lower_wick >= body * 2 and upper_wick <= body * 0.8:
            candle_pattern = 'HAMMER-LIKE REJECTION'
        elif body > 0 and upper_wick >= body * 2 and lower_wick <= body * 0.8:
            candle_pattern = 'SHOOTING-STAR-LIKE REJECTION'
        else:
            candle_pattern = 'BULLISH CANDLE' if c1 > o1 else 'BEARISH CANDLE' if c1 < o1 else 'NEUTRAL CANDLE'

        ema_bull = ema9 > ema20 > ema50
        ema_bear = ema9 < ema20 < ema50
        prev_high = max(highs[-6:-1])
        prev_low = min(lows[-6:-1])
        breakout = 'UP' if c1 > prev_high else 'DOWN' if c1 < prev_low else 'NONE'
        trend = 'BULLISH' if c1 > vwap and ema_bull and macd is not None and sig is not None and macd > sig and rsi is not None and rsi >= 52 else 'BEARISH' if c1 < vwap and ema_bear and macd is not None and sig is not None and macd < sig and rsi is not None and rsi <= 48 else 'SIDEWAYS'
        piv_l = [lows[i] for i in range(2, len(lows)-2) if lows[i] <= min(lows[i-2:i+3])]
        piv_h = [highs[i] for i in range(2, len(highs)-2) if highs[i] >= max(highs[i-2:i+3])]
        demand = max((v for v in piv_l if v <= c1), default=min(lows[-12:]))
        supply = min((v for v in piv_h if v >= c1), default=max(highs[-12:]))
        demand_near = abs(c1-demand) <= max(atr * 0.45, 1)
        supply_near = abs(supply-c1) <= max(atr * 0.45, 1)
        avgvol = sum(vols[-20:]) / 20
        volume_ratio = vols[-1] / avgvol if avgvol else 0
        # Wick rejection and breakout follow-through filters.
        bullish_rejection = lower_wick >= max(body * 1.5, candle_range * .35) and c1 >= l1 + candle_range * .60
        bearish_rejection = upper_wick >= max(body * 1.5, candle_range * .35) and c1 <= l1 + candle_range * .40
        false_breakout = (h1 > prev_high and c1 <= prev_high) or (l1 < prev_low and c1 >= prev_low)
        fvg_zones, fvg_side = _fvg(candles, atr)
        return {"fvg": fvg_zones, "fvg_side": fvg_side, "ready": True, "last": c1, "previous": closes[-2], "ema9": ema9, "ema20": ema20, "ema50": ema50,
                "ema_bull": ema_bull, "ema_bear": ema_bear, "rsi": rsi, "macd": macd, "macd_signal": sig,
                "vwap": vwap, "atr": atr, "bb_upper": upper, "bb_lower": lower, "trend": trend,
                "breakout": breakout, "demand": round(demand, 2), "supply": round(supply, 2),
                "demand_near": demand_near, "supply_near": supply_near, "volume": vols[-1],
                "avg_volume": avgvol, "volume_ratio": volume_ratio,
                "volume_spike": volume_ratio >= 1.5, "bullish_rejection": bullish_rejection,
                "bearish_rejection": bearish_rejection, "false_breakout": false_breakout,
                "candle_body_pct": round(body / candle_range * 100, 1),
                "upper_wick_pct": round(upper_wick / candle_range * 100, 1),
                "lower_wick_pct": round(lower_wick / candle_range * 100, 1),
                "candle_direction": "UP" if c1 > o1 else "DOWN" if c1 < o1 else "FLAT",
                "candle_pattern": candle_pattern}
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        logging.exception("Technical analysis failed")
        return {"ready": False, "reason": "Candle data could not be analysed"}

def _bs_price(S,K,T,r,sigma,kind):
    if min(S,K,T,sigma)<=0: return 0
    d1=(math.log(S/K)+(r+0.5*sigma*sigma)*T)/(sigma*math.sqrt(T)); d2=d1-sigma*math.sqrt(T)
    N=lambda x: 0.5*(1+math.erf(x/math.sqrt(2)))
    if kind=='CE': return S*N(d1)-K*math.exp(-r*T)*N(d2)
    return K*math.exp(-r*T)*N(-d2)-S*N(-d1)

def _greeks_iv(premium, spot, strike, expiry, kind):
    expiry_day = date.fromisoformat(expiry)
    expiry_close = datetime.combine(expiry_day, dt_time(15, 30), tzinfo=_IST)
    seconds_left = max((expiry_close - _market_now()).total_seconds(), 60)
    T = seconds_left / (365.0 * 24 * 60 * 60); r=.06
    intrinsic=max(0,spot-strike) if kind=='CE' else max(0,strike-spot)
    if premium<=0 or spot<=0 or strike<=0 or premium<intrinsic: return {"iv":None,"delta":None,"gamma":None,"theta":None,"vega":None}
    lo,hi=.01,4.0
    try:
        for _ in range(45):
            mid=(lo+hi)/2
            if _bs_price(spot,strike,T,r,mid,kind)>premium: hi=mid
            else: lo=mid
        iv=(lo+hi)/2; root=math.sqrt(T); d1=(math.log(spot/strike)+(r+.5*iv*iv)*T)/(iv*root); d2=d1-iv*root
        N=lambda x:.5*(1+math.erf(x/math.sqrt(2))); pdf=lambda x:math.exp(-x*x/2)/math.sqrt(2*math.pi)
        delta=N(d1) if kind=='CE' else N(d1)-1; gamma=pdf(d1)/(spot*iv*root); vega=spot*pdf(d1)*root/100
        theta=(-(spot*pdf(d1)*iv)/(2*root) - r*strike*math.exp(-r*T)*N(d2 if kind=='CE' else -d2)) / 365
        return {"iv":iv*100,"delta":delta,"gamma":gamma,"theta":theta,"vega":vega}
    except Exception: return {"iv":None,"delta":None,"gamma":None,"theta":None,"vega":None}

def _with_futures_volume(k, index_key, candles, start, end, interval):
    """Index candles carry no volume, so copy it from the near-month future."""
    name = "SENSEX" if "SENSEX" in index_key else "NIFTY"
    token = _state["instruments"].get(name + "_FUT")
    if not token:
        return candles
    vols = {c["date"]: c.get("volume") or 0 for c in k.historical_data(token, start, end, interval)}
    return [{**c, "volume": vols.get(c["date"], 0)} for c in candles]

def _get_hidden_market_context(k, index_key, spot):
    cached = _state["market_cache"].get(index_key)
    if cached and time.time() - cached["at"] < 30:
        return cached["data"]
    ctx={"ta":{"ready":False},"ta15":{"ready":False},"vix":None,"candles":0,"candles5":[],"candles15":[]}
    try:
        q=k.quote([index_key]).get(index_key,{})
        token=q.get('instrument_token')
        if token:
            end=_market_now(); start=end-timedelta(days=20)
            candles_raw=k.historical_data(token,start,end,'5minute',continuous=False, oi=False)
            candles_raw=_with_futures_volume(k, index_key, candles_raw, start, end, '5minute')
            candles=_closed_candles(candles_raw, 5)
            ctx['ta']=_technical_analysis(candles); ctx['candles']=len(candles); ctx['candles5']=_chart_candles(candles,60)
            candles15_raw=k.historical_data(token,start,end,'15minute',continuous=False, oi=False)
            candles15_raw=_with_futures_volume(k, index_key, candles15_raw, start, end, '15minute')
            candles15=_closed_candles(candles15_raw, 15)
            ctx['ta15']=_technical_analysis(candles15); ctx['candles15']=_chart_candles(candles15,60)
    except Exception:
        logging.exception('Index candle/indicator analysis unavailable')
    try:
        v=k.quote(['NSE:INDIA VIX']).get('NSE:INDIA VIX',{})
        ctx['vix']=float(v.get('last_price') or 0) or None
    except Exception:
        logging.exception('India VIX quote unavailable')
    _state["market_cache"][index_key] = {"at": time.time(), "data": ctx}
    return ctx

def _chart_candles(candles, limit=60):
    """Return a compact, JSON-safe OHLC series for the browser candlestick renderer."""
    out=[]
    for c in candles[-limit:]:
        dt=c.get("date")
        out.append({"time": dt.isoformat() if hasattr(dt, "isoformat") else str(dt),
                    "open": float(c.get("open") or 0), "high": float(c.get("high") or 0),
                    "low": float(c.get("low") or 0), "close": float(c.get("close") or 0),
                    "volume": int(c.get("volume") or 0)})
    return out

def current_expiry(rows):
    today = _market_today()
    dates = sorted({expiry_text(r["expiry"]) for r in rows if expiry_text(r["expiry"]) >= today.isoformat()})
    return dates[0] if dates else None


@app.get("/", response_class=HTMLResponse)
def home():
    return HTMLResponse(HTML)


@app.get("/health")
def health():
    return {"ok": True, "app": "NIFTY SENSEX WRITING PRO", "logged_in": bool(_state["access_token"])}


@app.get("/login")
def login():
    if not API_KEY:
        raise HTTPException(503, "Add KITE_API_KEY in Render Environment Variables first.")
    if not APP_BASE_URL:
        raise HTTPException(503, "Add APP_BASE_URL in Render Environment Variables first.")
    return RedirectResponse(f"https://kite.zerodha.com/connect/login?v=3&api_key={API_KEY}")


@app.get("/zerodha/callback")
def zerodha_callback(request_token: Optional[str] = None, status: Optional[str] = None):
    if status == "error" or not request_token:
        return HTMLResponse("<h3>Zerodha login was not completed. Return to dashboard and try again.</h3>", status_code=400)
    if not API_KEY or not API_SECRET:
        raise HTTPException(503, "Kite API credentials are not configured.")
    try:
        k = KiteConnect(api_key=API_KEY)
        session = k.generate_session(request_token, api_secret=API_SECRET)
        _state["access_token"] = session["access_token"]
        _state["user"] = session.get("user_name") or session.get("user_id")
        _state["instruments"] = {}
        _state["last"] = {}
        return RedirectResponse("/")
    except Exception:
        logging.exception("Kite login failed")
        return HTMLResponse("<h3>Login failed. Return to dashboard and retry.</h3>", status_code=400)


@app.get("/api/status")
def api_status():
    return {"logged_in": bool(_state["access_token"]), "user": _state["user"], "updated": _state["last_updated"]}


@app.get("/api/expiries")
def expiries(symbol: str = "NIFTY"):
    if symbol not in ("NIFTY", "SENSEX"):
        raise HTTPException(400, "Unsupported index.")
    ensure_instruments()
    rows = _state["instruments"].get(symbol, [])
    exp = current_expiry(rows)
    return {"symbol": symbol, "current_expiry": exp}


def market_score(ta, ta15, side):
    if not ta.get("ready") or not ta15.get("ready"):
        return 0, ["5m/15m candle history incomplete"]
    bullish = side == "CE"
    score, reasons = 0, []
    t5, t15 = ta.get("trend"), ta15.get("trend")
    if t5 == ("BULLISH" if bullish else "BEARISH"):
        score += 20; reasons.append("5m trend aligned")
    if t15 == ("BULLISH" if bullish else "BEARISH"):
        score += 20; reasons.append("15m trend aligned")
    if ta.get("ema_bull" if bullish else "ema_bear"):
        score += 15; reasons.append("EMA9/20/50 aligned")
    rsi = ta.get("rsi")
    if rsi is not None and ((bullish and 52 <= rsi <= 72) or (not bullish and 28 <= rsi <= 48)):
        score += 10; reasons.append("RSI momentum supportive")
    macd, macd_signal = ta.get("macd"), ta.get("macd_signal")
    if macd is not None and macd_signal is not None and ((bullish and macd > macd_signal) or (not bullish and macd < macd_signal)):
        score += 10; reasons.append("MACD aligned")
    last, vwap = ta.get("last"), ta.get("vwap")
    if last is not None and vwap is not None and ((bullish and last > vwap) or (not bullish and last < vwap)):
        score += 10; reasons.append("price on correct side of session VWAP")
    if ta.get("breakout") == ("UP" if bullish else "DOWN"):
        score += 7; reasons.append("5-candle breakout confirmed")
    if ta.get("candle_direction") == ("UP" if bullish else "DOWN"):
        score += 3; reasons.append("latest candle direction aligned")
    if (ta.get("volume_ratio") or 0) >= 1.15:
        score += 5; reasons.append("5m volume above recent average")
    # Avoid chasing directly into nearby opposing pivot zone.
    if (not bullish and ta.get("demand_near")) or (bullish and ta.get("supply_near")):
        score = max(0, score - 8); reasons.append("near opposing support/resistance zone")
    return min(100, score), reasons

def _early_alert(candles5, candles15, ta, grouped, atm, step, now):
    """Early heads-up only: not a BUY signal and not recorded in performance."""
    if not candles5 or not ta.get("ready") or not dt_time(9, 30) <= now.time() < dt_time(15, 30):
        return None
    last = candles5[-1]
    start = datetime.fromisoformat(last["time"])
    # Skip stale data: the 5m candle must be today's and recently closed.
    if start.date() != now.date() or now - start > timedelta(minutes=11):
        return None
    # Latest 15m candle of today that had closed before this 5m candle began.
    prior = [c for c in candles15
             if datetime.fromisoformat(c["time"]).date() == start.date()
             and datetime.fromisoformat(c["time"]) + timedelta(minutes=15) <= start]
    if not prior:
        return None
    ref, close, vwap = prior[-1], last["close"], ta.get("vwap")
    if vwap is None:
        return None
    if close < ref["low"] and close < vwap:
        side, level = "PE", ref["low"]
    elif close > ref["high"] and close > vwap:
        side, level = "CE", ref["high"]
    else:
        return None
    # OI change (3-5 min) at ATM +/- 3 strikes must support the direction.
    doi = {"CE": 0, "PE": 0}
    seen = set()
    for row in grouped.values():
        if abs(row["strike"] - atm) > step * 3:
            continue
        for s_ in ("CE", "PE"):
            d = (row.get(s_) or {}).get("doi")
            if d is not None:
                doi[s_] += d
                seen.add(s_)
    other = "CE" if side == "PE" else "PE"
    if len(seen) < 2 or doi[other] <= doi[side]:
        return None
    return {"side": side, "level": level, "close": close, "at": now.strftime("%H:%M:%S")}


_chain_lock = threading.Lock()

@app.get("/api/chain")
def chain(symbol: str = "NIFTY"):
    with _chain_lock:
        return _chain(symbol)

def _chain(symbol):
    if symbol not in ("NIFTY", "SENSEX"):
        raise HTTPException(400, "Unsupported index.")
    ensure_instruments()
    rows = _state["instruments"].get(symbol, [])
    if not rows:
        raise HTTPException(502, f"No {symbol} option instruments returned by Zerodha. Check exchange/API access.")
    expiry = current_expiry(rows)
    if not expiry:
        raise HTTPException(404, "No upcoming expiry available.")
    selected = [r for r in rows if expiry_text(r["expiry"]) == expiry]
    k = kite_client()
    index_key = "NSE:NIFTY 50" if symbol == "NIFTY" else "BSE:SENSEX"
    try:
        iq = k.quote([index_key]).get(index_key, {})
        spot = float(iq.get("last_price") or 0)
    except Exception:
        spot = 0.0
    market_ctx = _get_hidden_market_context(k, index_key, spot)
    ta = market_ctx.get("ta", {})
    strikes = sorted({float(r.get("strike") or 0) for r in selected})
    if not strikes:
        raise HTTPException(404, "No strikes found for current expiry.")
    step = min((b-a for a,b in zip(strikes, strikes[1:]) if b>a), default=50 if symbol == "NIFTY" else 100)
    atm = min(strikes, key=lambda x: abs(x-spot)) if spot else strikes[len(strikes)//2]
    atm_index = strikes.index(atm)
    visible_strikes = set(strikes[max(0, atm_index-5):atm_index+6])
    # Keep ALL current-expiry strikes for internal agent analysis; only ATM +/- 5 are returned to the screen.
    keys = [f'{r["exchange"]}:{r["tradingsymbol"]}' for r in selected]
    quotes = {}
    for start_i in range(0, len(keys), 400):
        try:
            quotes.update(k.quote(keys[start_i:start_i+400]))
        except Exception as e:
            logging.exception("Quote fetch failed")
            raise HTTPException(502, f"Zerodha quote error: {str(e)}")
    now = time.time(); grouped = {}; observations=[]; top_ce=[]; top_pe=[]
    for r in selected:
        key=f'{r["exchange"]}:{r["tradingsymbol"]}'; q=quotes.get(key,{})
        strike=float(r.get("strike") or 0); side=r["instrument_type"]
        item=grouped.setdefault(str(strike), {"strike":strike,"CE":None,"PE":None})
        hist=[h for h in _state["last"].get(key, []) if now - h["at"] <= 300 and h["market_date"] == _market_today().isoformat()]
        prev=next((h for h in reversed(hist) if now - h["at"] >= 180), None); oi=int(q.get("oi") or 0); ltp=float(q.get("last_price") or 0); vol=int(q.get("volume") or 0)
        same_session = prev is not None
        doi=oi-prev["oi"] if same_session else None; dp=ltp-prev["ltp"] if same_session else None
        volume_delta = max(0, vol - prev.get("volume", vol)) if same_session and vol >= prev.get("volume", 0) else None
        pct=(dp/prev["ltp"]*100) if dp is not None and prev and prev["ltp"]>0 else None
        depth=q.get("depth") or {}; buy_qty=sum(x.get("quantity",0) for x in depth.get("buy",[])); sell_qty=sum(x.get("quantity",0) for x in depth.get("sell",[]))
        greeks=_greeks_iv(ltp,spot,strike,expiry,side)
        buy_levels = depth.get("buy", [])
        sell_levels = depth.get("sell", [])
        best_bid = float(buy_levels[0].get("price") or 0) if buy_levels else 0
        best_ask = float(sell_levels[0].get("price") or 0) if sell_levels else 0
        spread_pct = ((best_ask - best_bid) / ltp * 100) if ltp > 0 and best_ask > 0 and best_bid > 0 and best_ask >= best_bid else None
        item[side]={"symbol":r["tradingsymbol"],"ltp":ltp,"oi":oi,"volume":vol,"doi":doi,
                    "premium_change":round(dp,2) if dp is not None else None,"premium_change_pct":round(pct,2) if pct is not None else None,
                    "buy_qty":buy_qty,"sell_qty":sell_qty,"spread_pct":spread_pct,
                    "depth_bias":"BUYERS" if buy_qty>sell_qty else "SELLERS" if sell_qty>buy_qty else "BALANCED", **greeks}
        if side=="CE": top_ce.append((oi,strike,doi))
        else: top_pe.append((oi,strike,doi))
        if prev and pct is not None:
            observations.append({"strike":strike,"side":side,"ltp":ltp,"oi":oi,"doi":doi,"volume":vol,"volume_delta":volume_delta,"pct":pct,"dp":dp or 0,"buy_qty":buy_qty,"sell_qty":sell_qty,"spread_pct":spread_pct})
        _state["last"][key]=hist+[{"oi":oi,"ltp":ltp,"volume":vol,"at":now,"market_date":_market_today().isoformat()}]
    maxvol_by_side = {side: max((x.get("volume_delta") or 0 for x in observations if x["side"] == side), default=0) for side in ("CE", "PE")}
    vix=market_ctx.get("vix"); ta15=market_ctx.get("ta15",{})
    trend=ta.get("trend","SIDEWAYS"); trend15=ta15.get("trend","SIDEWAYS")
    multi_bull=trend=="BULLISH" and trend15=="BULLISH"
    multi_bear=trend=="BEARISH" and trend15=="BEARISH"
    fresh_ce=[]; fresh_pe=[]; quick_watch=[]; ranked=[]
    # Independent option-side signals. Writing/unwinding is inferred from changes
    # between quote polls; the first poll is only a baseline.
    for x in observations:
        if x["ltp"]<=0 or x["pct"] is None: continue
        side=x["side"]
        aligned=(multi_bull and side=="CE") or (multi_bear and side=="PE")
        opposite=(multi_bear and side=="CE") or (multi_bull and side=="PE")
        oi_base=max(x["oi"]-(x["doi"] or 0),1)
        doi_pct=abs(x["doi"] or 0)/oi_base*100
        oi_move_valid = x["doi"] is not None and abs(x["doi"]) >= max(50, oi_base * 0.0003)
        unwinding=oi_move_valid and x["doi"]<0 and x["pct"]>=0.15
        writing=oi_move_valid and x["doi"]>0 and x["pct"]<=-0.15
        side_max_volume_delta=maxvol_by_side.get(side, 0)
        vol_ratio=(x.get("volume_delta") or 0)/side_max_volume_delta if side_max_volume_delta else 0
        x["doi_pct"]=round(doi_pct,3)
        x["volume_activity_ratio"]=round(vol_ratio,3)
        x["writing_score"]=min(100,int(doi_pct*18 + min(vol_ratio,1)*15 + (10 if x["pct"]<0 else 0))) if writing else 0
        x["unwind_score"]=min(100,int(doi_pct*20 + min(max(x["pct"],0),5)*8 + min(vol_ratio,1)*15)) if unwinding else 0
        if writing: (fresh_ce if side=="CE" else fresh_pe).append(x)
        quick=x["pct"]>=0.7 and vol_ratio>=0.25 and (unwinding or (x["pct"]>=1.5 and x["doi"] is not None and x["doi"]<=0))
        if quick: quick_watch.append({**x,"aligned":aligned,"quick_score":int(min(100,35+min(30,x["pct"]*8)+(20 if unwinding else 0)+(15 if aligned else 0)+(10 if vol_ratio>=.65 else 0)))})
        score=0
        if x["pct"]>0: score+=min(20,x["pct"]*4)
        if vol_ratio>=.25: score+=10
        if unwinding: score+=25
        if aligned: score+=25
        if (ta.get("breakout")=="UP" and side=="CE" and trend=="BULLISH") or (ta.get("breakout")=="DOWN" and side=="PE" and trend=="BEARISH"): score+=10
        if ta.get("ready") and ta.get("volume_ratio",0)>=1.15 and ((ta.get("candle_direction")=="UP" and side=="CE") or (ta.get("candle_direction")=="DOWN" and side=="PE")): score+=7
        if x["buy_qty"]>x["sell_qty"]: score+=4
        elif x["sell_qty"]>x["buy_qty"]: score-=5
        if writing: score-=18
        if opposite: score-=25
        if x["pct"]<0.15: score-=10
        greeks=_greeks_iv(x["ltp"],spot,x["strike"],expiry,side); delta=greeks.get("delta")
        if delta is not None and ((side=="CE" and .30<=delta<=.80) or (side=="PE" and -.80<=delta<=-.30)): score+=4
        if greeks.get("iv") is not None and greeks["iv"]>100: score-=8
        if vix is not None and vix>25: score-=5
        x["strength"]=max(0,min(100,int(round(score))))
        x["unwinding"]=unwinding; x["writing"]=writing; x["trend_aligned"]=aligned; x["greeks"]=greeks
        ranked.append(x)
    fresh_ce=sorted(fresh_ce,key=lambda x:(x["writing_score"],x["doi"] or 0,x["volume"]),reverse=True)[:3]
    fresh_pe=sorted(fresh_pe,key=lambda x:(x["writing_score"],x["doi"] or 0,x["volume"]),reverse=True)[:3]
    quick_watch=sorted(quick_watch,key=lambda x:x["quick_score"],reverse=True)[:5]
    best_ce=max((x for x in ranked if x["side"]=="CE"),key=lambda x:x["strength"],default=None)
    best_pe=max((x for x in ranked if x["side"]=="PE"),key=lambda x:x["strength"],default=None)
    best=max(ranked,key=lambda x:x["strength"],default=None)

    # Balanced three-agent engine. Scores are rule scores, not probabilities.
    expiry_date = date.fromisoformat(expiry)
    expiry_focus = expiry_date == _market_today()
    expiry_weekday = expiry_date.strftime("%A")
    expiry_schedule_note = "Using the actual nearest expiry date returned by Zerodha instruments; no weekday is hard-coded."
    expiry_multiplier = 1.20 if expiry_focus else 1.0

    # Agent 1: score bullish and bearish index evidence separately.
    agent1_ce_score, agent1_ce_reasons = market_score(ta, ta15, "CE")
    agent1_pe_score, agent1_pe_reasons = market_score(ta, ta15, "PE")
    if agent1_ce_score >= 60 and agent1_ce_score >= agent1_pe_score + 8:
        agent1_side, agent1_score, agent1_reason = "CE", agent1_ce_score, ", ".join(agent1_ce_reasons)
    elif agent1_pe_score >= 60 and agent1_pe_score >= agent1_ce_score + 8:
        agent1_side, agent1_score, agent1_reason = "PE", agent1_pe_score, ", ".join(agent1_pe_reasons)
    else:
        agent1_side, agent1_score = None, max(agent1_ce_score, agent1_pe_score)
        agent1_reason = f"Mixed index evidence (CE {agent1_ce_score}/100, PE {agent1_pe_score}/100)."

    # Agent 2: score all option candidates, not just the old highest-strength row.
    def momentum_score(x, side):
        if not x or x.get("pct") is None or x.get("ltp", 0) <= 0:
            return 0
        # A candidate without a valid, reasonably tight best bid/ask is not tradeable.
        spread_check = x.get("spread_pct")
        if spread_check is None or spread_check > 2.0:
            return 0
        score = 0
        pct = x.get("pct", 0)
        if pct >= 0.35: score += min(20, int(pct * 5))
        elif pct > 0: score += 4
        if x.get("volume_delta") is not None:
            vr = x.get("volume_activity_ratio", 0)
            score += 15 if vr >= .65 else 10 if vr >= .35 else 5 if vr >= .15 else 0
        doi_pct = x.get("doi_pct", 0)
        if x.get("unwinding"):
            score += 15
        elif x.get("doi") is not None and x["doi"] <= 0:
            score += 10
        elif x.get("writing"):
            score -= 12
        if x.get("buy_qty", 0) + x.get("sell_qty", 0) > 0:
            ratio = x.get("buy_qty", 0) / max(x.get("sell_qty", 0), 1)
            score += 15 if ratio >= 1.5 else 10 if ratio >= 1.15 else 5 if ratio >= 1 else 0
        if x.get("greeks", {}).get("delta") is not None:
            delta = x["greeks"]["delta"]
            if (side == "CE" and .30 <= delta <= .80) or (side == "PE" and -.80 <= delta <= -.30):
                score += 10
        if (side == "CE" and agent1_side == "CE") or (side == "PE" and agent1_side == "PE"):
            score += 15
        if (side == "CE" and agent1_side == "PE") or (side == "PE" and agent1_side == "CE"):
            score -= 15
        spread = x.get("spread_pct")
        if spread is not None:
            score += 10 if spread <= .5 else 5 if spread <= 1 else -10 if spread > 2 else 0
        else:
            score -= 5  # Missing best bid/ask depth reduces confidence.
        if vix is not None and vix > 25:
            score -= 5
        return max(0, min(100, int(score)))

    for x in ranked:
        x["momentum_score"] = momentum_score(x, x["side"])
    # Keep the recommended contract reasonably close to ATM; distant illiquid wings
    # may still appear in the full-chain writing scan but cannot become the trade pick.
    candidate_rows = [x for x in ranked if abs(x["strike"] - atm) <= step * 8]
    best_ce = max((x for x in candidate_rows if x["side"] == "CE"), key=lambda x: x.get("momentum_score", 0), default=None)
    best_pe = max((x for x in candidate_rows if x["side"] == "PE"), key=lambda x: x.get("momentum_score", 0), default=None)
    ce_mom = best_ce if best_ce and best_ce.get("momentum_score", 0) >= 60 else None
    pe_mom = best_pe if best_pe and best_pe.get("momentum_score", 0) >= 60 else None
    if ce_mom and (not pe_mom or ce_mom["momentum_score"] >= pe_mom["momentum_score"] + 8):
        agent2_side, agent2_score = "CE", ce_mom["momentum_score"]
        agent2_reason = f"CE premium +{ce_mom['pct']}%, momentum score {agent2_score}/100."
    elif pe_mom and (not ce_mom or pe_mom["momentum_score"] >= ce_mom["momentum_score"] + 8):
        agent2_side, agent2_score = "PE", pe_mom["momentum_score"]
        agent2_reason = f"PE premium +{pe_mom['pct']}%, momentum score {agent2_score}/100."
    else:
        agent2_side, agent2_score = None, max(best_ce.get("momentum_score", 0) if best_ce else 0, best_pe.get("momentum_score", 0) if best_pe else 0)
        agent2_reason = f"CE/PE momentum is not clearly separated (CE {best_ce.get('momentum_score',0) if best_ce else 0}, PE {best_pe.get('momentum_score',0) if best_pe else 0})."

    # Agent 3: distance-weighted option writing/unwinding pressure around ATM.
    ce_unwinds = sorted([x for x in ranked if x["side"] == "CE" and x.get("unwinding")], key=lambda x: x["unwind_score"], reverse=True)
    pe_unwinds = sorted([x for x in ranked if x["side"] == "PE" and x.get("unwinding")], key=lambda x: x["unwind_score"], reverse=True)
    ce_write_pressure = sum(x.get("writing_score", 0) for x in ranked if x["side"] == "CE")
    pe_write_pressure = sum(x.get("writing_score", 0) for x in ranked if x["side"] == "PE")
    ce_unwind_pressure = sum(x.get("unwind_score", 0) for x in ce_unwinds)
    pe_unwind_pressure = sum(x.get("unwind_score", 0) for x in pe_unwinds)
    near_rows = [x for x in ranked if abs(x["strike"] - atm) <= step * 8]
    def weighted_pressure(side, kind):
        total = 0.0
        for x in near_rows:
            if x["side"] != side:
                continue
            raw = x.get("writing_score" if kind == "writing" else "unwind_score", 0)
            distance_weight = max(.20, 1 - abs(x["strike"] - atm) / max(step * 10, 1))
            total += raw * distance_weight
        return total
    # Bullish: PE writing + CE unwinding. Bearish: CE writing + PE unwinding.
    bull_pressure = weighted_pressure("PE", "writing") + weighted_pressure("CE", "unwind")
    bear_pressure = weighted_pressure("CE", "writing") + weighted_pressure("PE", "unwind")
    if expiry_focus:
        bull_pressure *= expiry_multiplier
        bear_pressure *= expiry_multiplier
    pressure_total = max(bull_pressure, bear_pressure)
    agent3_score = min(100, int(pressure_total / 2.0))
    if pressure_total >= 60 and bull_pressure >= bear_pressure * 1.15:
        agent3_side, agent3_score = "CE", min(100, int(bull_pressure / 2.0))
        agent3_reason = "PE writing / CE unwinding pressure supports bullish direction."
    elif pressure_total >= 60 and bear_pressure >= bull_pressure * 1.15:
        agent3_side, agent3_score = "PE", min(100, int(bear_pressure / 2.0))
        agent3_reason = "CE writing / PE unwinding pressure supports bearish direction."
    else:
        agent3_side = None
        agent3_reason = f"Writing/unwinding pressure has no clear winner (bullish {int(bull_pressure)}, bearish {int(bear_pressure)})."

    # Balanced consensus: all three agents must agree and each must clear its floor.
    consensus = [agent1_side, agent2_side, agent3_side]
    agreed = consensus[0] if consensus[0] and consensus.count(consensus[0]) == 3 else None
    selected_option = best_ce if agreed == "CE" else best_pe if agreed == "PE" else None
    if agreed and selected_option:
        selected_score = selected_option.get("momentum_score", 0)
        scores = [agent1_score, agent2_score, agent3_score, selected_score]
        combined_score = int(round(sum(scores) / len(scores)))
    else:
        selected_score, combined_score = 0, 0
    # Strict confirmation gate: missing data is a WAIT, never an inferred BUY.
    selected_ta = ta
    selected_ta15 = ta15
    expected_candle = "UP" if agreed == "CE" else "DOWN"
    candle_ok = bool(selected_ta.get("ready") and selected_ta15.get("ready") and
                     selected_ta.get("candle_direction") == expected_candle and
                     selected_ta15.get("candle_direction") == expected_candle and
                     not (selected_ta.get("bearish_rejection") if agreed == "CE" else selected_ta.get("bullish_rejection")) and
                     not selected_ta.get("false_breakout"))
    volume_ok = bool(selected_ta.get("volume_ratio", 0) >= 1.0 and selected_ta15.get("volume_ratio", 0) >= 0.8 and
                     selected_option and selected_option.get("volume_delta") is not None and
                     selected_option.get("volume_activity_ratio", 0) >= 0.15)
    oi_ok = bool(selected_option and (selected_option.get("unwinding") or
                  (selected_option.get("doi") is not None and selected_option.get("doi") < 0 and selected_option.get("pct", 0) >= .35)))
    premium_ok = bool(selected_option and selected_option.get("pct", 0) >= .35 and selected_option.get("spread_pct") is not None and selected_option.get("spread_pct") <= 2.0)
    volatility_ok = bool(vix is not None and vix <= 30 and ta.get("atr", 0) and ta.get("atr") > 0)
    confirmations = {"trend_5m_15m": bool(multi_bull if agreed == "CE" else multi_bear),
                     "candle_5m_15m": candle_ok, "volume": volume_ok, "oi": oi_ok,
                     "premium_and_spread": premium_ok, "volatility": volatility_ok}
    now_ist = _market_now()
    confirmations["trading_time"] = now_ist.weekday() < 5 and dt_time(9, 30) <= now_ist.time() < dt_time(15, 30)
    if not agreed:
        confirmations["trend_5m_15m"] = multi_bull or multi_bear
        confirmations["candle_5m_15m"] = False
    all_confirmations = all(confirmations.values())
    volume_detail = {"r5": ta.get("volume_ratio"), "r15": ta15.get("volume_ratio"),
                     "option": selected_option.get("volume_activity_ratio") if selected_option and selected_option.get("volume_delta") is not None else None}
    if (agreed and selected_option and agent1_score >= 60 and agent2_score >= 60 and
            agent3_score >= 60 and selected_score >= 60 and combined_score >= 70 and all_confirmations):
        entry_price = float(selected_option["ltp"])
        delta_abs = abs(float((selected_option.get("greeks") or {}).get("delta") or .5))
        premium_atr = max(entry_price * .08, float(ta.get("atr") or 0) * delta_abs * .8)
        vix_factor = min(1.5, max(.85, float(vix) / 18.0))
        risk_per_unit = min(entry_price * .35, max(entry_price * .08, premium_atr * 1.2 * vix_factor))
        dynamic_sl = round(max(entry_price * .50, entry_price - risk_per_unit), 2)
        risk_amount = max(entry_price - dynamic_sl, entry_price * .01)
        dynamic_t1 = round(entry_price + risk_amount * 1.5, 2)
        dynamic_t2 = round(entry_price + risk_amount * 2.5, 2)
        agent = {"action": "BUY CE" if agreed == "CE" else "BUY PE", "strike": selected_option["strike"],
                 "option": agreed, "ltp": selected_option["ltp"], "strength": combined_score,
                 "agent_scores": {"market": agent1_score, "momentum": agent2_score, "writing": agent3_score, "option": selected_score},
                 "premium_change": selected_option["dp"], "premium_change_pct": selected_option["pct"],
                 "volume": selected_option["volume"], "doi": selected_option["doi"],
                 "option_symbol": f"{('NFO' if symbol == 'NIFTY' else 'BFO')}:{selected_option['symbol']}",
                 "confirmations": confirmations,
                 "reason": "तीनों Agents और सभी छह market-quality confirmations मिले। " + agent3_reason,
                 "risk": "Rule-based confirmation only. Verify live spread, liquidity and current market conditions; no guaranteed move.",
                 "entry": round(float(selected_option["ltp"]), 2),
                 "stop_loss": dynamic_sl, "target1": dynamic_t1, "target2": dynamic_t2,
                 "trailing_stop_initial": dynamic_sl,
                 "risk_model": f"ATR/Delta/VIX-based indicative plan; risk ₹{risk_amount:.2f} per premium unit, T1 1.5R, T2 2.5R. Trail only after price advances; recalculate from actual fill."}
        iv = (selected_option.get("greeks") or {}).get("iv")
        if iv and vix and iv > vix * 1.5:
            agent["risk"] = f"⚠️ Premium mehenga ho sakta hai (IV {iv:.0f}, VIX {vix:.1f}). " + agent["risk"]
    else:
        agent = {"action": "WAIT – NO TRADE", "strength": combined_score,
                 "agent_scores": {"market": agent1_score, "momentum": agent2_score, "writing": agent3_score, "option": selected_score},
                 "reason": f"Index: {agent1_side or 'WAIT'} {agent1_score} · Momentum: {agent2_side or 'WAIT'} {agent2_score} · Writing: {agent3_side or 'WAIT'} {agent3_score}. सारी शर्तें पूरी नहीं हुईं।",
                 "confirmations": confirmations,
                 "missing_confirmations": [k for k,v in confirmations.items() if not v],
                 "risk": "Confirmation आने तक WAIT; scores probability of profit नहीं हैं."}

    all_chain_rows=sorted(grouped.values(),key=lambda x:x["strike"])
    # Color state for visible strike premiums: writing pressure / unwinding / neutral.
    for row in all_chain_rows:
        for side in ("CE","PE"):
            opt=row.get(side)
            if not opt: continue
            key=f"{opt['symbol'].split(':')[0]}:{opt['symbol']}" if ':' not in opt['symbol'] else opt['symbol']
            # Find the corresponding analysis record by strike and side.
            match=next((x for x in ranked if x["strike"]==row["strike"] and x["side"]==side),None)
            opt["signal_color"]="green" if match and match.get("unwinding") else "red" if match and match.get("writing") else "neutral"
            opt["writing_strength"]=match.get("writing_score",0) if match else 0
            opt["unwinding_strength"]=match.get("unwind_score",0) if match else 0
    agent["agents"]={
        "agent1":{"name":"Market Direction Agent","side":agent1_side or "WAIT","score":agent1_score,"reason":agent1_reason},
        "agent2":{"name":"Premium Momentum Agent","side":agent2_side or "WAIT","score":agent2_score,"reason":agent2_reason},
        "agent3":{"name":"CE/PE Writing Specialist","side":agent3_side or "WAIT","score":agent3_score,"reason":agent3_reason,
                  "top_call_writing":[{"strike":x["strike"],"oi_change":x["doi"],"premium_change_pct":x["pct"],"strength":x["writing_score"]} for x in fresh_ce],
                  "top_put_writing":[{"strike":x["strike"],"oi_change":x["doi"],"premium_change_pct":x["pct"],"strength":x["writing_score"]} for x in fresh_pe],
                  "top_call_unwinding":[{"strike":x["strike"],"oi_change":x["doi"],"premium_change_pct":x["pct"],"strength":x["unwind_score"]} for x in ce_unwinds[:3]],
                  "top_put_unwinding":[{"strike":x["strike"],"oi_change":x["doi"],"premium_change_pct":x["pct"],"strength":x["unwind_score"]} for x in pe_unwinds[:3]],
                  "call_writing_pressure":ce_write_pressure,"put_writing_pressure":pe_write_pressure,
                  "call_unwinding_pressure":ce_unwind_pressure,"put_unwinding_pressure":pe_unwind_pressure},
        "consensus":"BUY CE" if agreed=="CE" else "BUY PE" if agreed=="PE" else "WAIT – NO TRADE",
        "expiry_focus":expiry_focus,"expiry_mode":"ADAPTIVE","expiry_multiplier":expiry_multiplier,
        "expiry_weekday":expiry_weekday,"expiry_schedule_note":expiry_schedule_note}
    agent["confidence_label"] = "Rule-based confidence /100 — not probability of profit"
    agent["confidence_components"] = {"market_agent": agent1_score, "momentum_agent": agent2_score,
                                       "writing_agent": agent3_score, "option_strength": selected_score,
                                       "all_confirmations_passed": all_confirmations}
    _track_signal(symbol, expiry, agent)
    early = None
    if agent["action"].startswith("WAIT"):
        early = _early_alert(market_ctx.get("candles5", []), market_ctx.get("candles15", []), ta, grouped, atm, step, _market_now())
    agent["details"] = [
        f"Agent 1 – Market Direction: {agent1_side or 'WAIT'}; {agent1_reason}",
        f"Agent 2 – Premium Momentum: {agent2_side or 'WAIT'}; {agent2_reason}",
        f"Agent 3 – CE/PE Writing: {agent3_side or 'WAIT'}; {agent3_reason}",
        f"Expiry analysis: {expiry_weekday}; expiry-day special focus {'ON' if expiry_focus else 'OFF'}. {expiry_schedule_note}. App uses the actual nearest expiry date from Zerodha instruments.",
        f"Top fresh Call Writing strikes: {[(x['strike'],x['writing_score']) for x in fresh_ce] or 'not confirmed yet'}; Top fresh Put Writing strikes: {[(x['strike'],x['writing_score']) for x in fresh_pe] or 'not confirmed yet'}.",
        f"Top Call Unwinding: {[(x['strike'],x['unwind_score']) for x in ce_unwinds[:3]] or 'not confirmed yet'}; Top Put Unwinding: {[(x['strike'],x['unwind_score']) for x in pe_unwinds[:3]] or 'not confirmed yet'}.",
        f"Writing pressure: CE {ce_write_pressure}; PE {pe_write_pressure}. Unwinding pressure: CE {ce_unwind_pressure}; PE {pe_unwind_pressure}.",
        f"Agent scores: market {agent1_score}/100, momentum {agent2_score}/100, writing {agent3_score}/100; adaptive expiry multiplier {expiry_multiplier}.",
        f"5m trend: {trend}; 15m trend: {trend15}; demand {ta.get('demand','N/A')}; supply {ta.get('supply','N/A')}; breakout {ta.get('breakout','N/A')}.",
        f"RSI {round(ta.get('rsi'),2) if ta.get('rsi') is not None else 'N/A'}; MACD vs signal {'bullish' if ta.get('macd') is not None and ta.get('macd_signal') is not None and ta.get('macd')>ta.get('macd_signal') else 'bearish/neutral'}; VWAP {'above' if ta.get('last') and ta.get('vwap') and ta.get('last')>ta.get('vwap') else 'below/unknown'}; candle 5m {ta.get('candle_pattern','N/A')}; 15m {ta15.get('candle_pattern','N/A')}; India VIX {round(vix,2) if vix is not None else 'unavailable'}.",
        f"Full current-expiry option chain scanned: {len(grouped)} strikes. OI changes are measured between server polls; first poll is baseline.",
        (f"Selected {selected_option['side']} {selected_option['strike']}: premium {selected_option['ltp']}, change {selected_option['pct']}%, OI change {selected_option['doi']}, volume {selected_option['volume']}." if selected_option and agreed else "No BUY recommendation: all three agents did not agree or option strength was insufficient.")
    ]
    t_now = _market_now()
    store = _state.setdefault("unwind", {})
    if (ce_unwinds or pe_unwinds) and dt_time(9, 15) <= t_now.time() <= dt_time(15, 30):
        pick = lambda rows: [{"strike": x["strike"], "ltp": x["ltp"], "pct": round(x["pct"], 2), "doi": x["doi"]} for x in rows[:5]]
        store[symbol] = {"at": t_now.strftime("%d-%m %H:%M:%S"), "expiry": expiry, "ce": pick(ce_unwinds), "pe": pick(pe_unwinds)}
    agent["scanned_strikes"]=len(grouped); agent["displayed_strikes"]=len(visible_strikes)
    chain_rows=[row for row in all_chain_rows if row["strike"] in visible_strikes]
    _state["last_updated"]=_market_now().isoformat(timespec="seconds")
    writers = {}
    for side, top in (("CE", top_ce), ("PE", top_pe)):
        writers[side] = []
        near = lambda k: abs(k - spot) <= 500
        picked = [t[1] for t in sorted(top, key=lambda t: t[0], reverse=True) if near(t[1])][:3]
        picked += [v["strike"] for v in grouped.values() if abs(v["strike"] - atm) <= step * 2 and v.get(side)]
        for strike in sorted(set(picked)):
            row = next((v for v in grouped.values() if v["strike"] == strike), None)
            opt = row.get(side) if row else None
            if not opt:
                continue
            oi, doi = opt["oi"], opt["doi"]
            writers[side].append({"strike": strike, "oi": oi, "doi": doi, "ltp": opt["ltp"], "dp": opt["premium_change"]})
    return {"writers":writers,"volume_detail":volume_detail,"early_alert":early,"unwind":store.get(symbol),"symbol":symbol,"expiry":expiry,"spot":spot,"atm":atm,"step":step,"visible_strikes":len(chain_rows),"rows":chain_rows,"agent":agent,
            "top_ce_writing":sorted(top_ce,reverse=True)[:3],"top_pe_writing":sorted(top_pe,reverse=True)[:3],"fresh_ce_writing":fresh_ce,"fresh_pe_writing":fresh_pe,"quick_move_watch":quick_watch,
            "writing_summary":{"call_pressure":ce_write_pressure,"put_pressure":pe_write_pressure,"call_unwinding":ce_unwind_pressure,"put_unwinding":pe_unwind_pressure,"expiry_focus":expiry_focus,"expiry_weekday":expiry_weekday,"expiry_schedule_note":expiry_schedule_note},
            "market_context":{"fvg":ta.get("fvg"),"fvg_side":ta.get("fvg_side"),"trend_5m":trend,"trend_15m":trend15,"demand":ta.get("demand"),"supply":ta.get("supply"),"demand_near":ta.get("demand_near"),"supply_near":ta.get("supply_near"),"breakout":ta.get("breakout"),"rsi_5m":ta.get("rsi"),"macd_5m":ta.get("macd"),"macd_signal_5m":ta.get("macd_signal"),"ema9_5m":ta.get("ema9"),"ema20_5m":ta.get("ema20"),"ema50_5m":ta.get("ema50"),"vwap_5m":ta.get("vwap"),"atr_5m":ta.get("atr"),"bb_upper_5m":ta.get("bb_upper"),"bb_lower_5m":ta.get("bb_lower"),"volume_ratio_5m":ta.get("volume_ratio"),"volume_ratio_15m":ta15.get("volume_ratio"),
                            "volume_spike_5m":ta.get("volume_spike"),"volume_spike_15m":ta15.get("volume_spike"),
                            "candle_pattern_5m":ta.get("candle_pattern"),"candle_pattern_15m":ta15.get("candle_pattern"),
                            "false_breakout_5m":ta.get("false_breakout"),"bullish_rejection_5m":ta.get("bullish_rejection"),
                            "bearish_rejection_5m":ta.get("bearish_rejection"),"atr_15m":ta15.get("atr"),"india_vix":vix},
            "candles":{"5m":market_ctx.get("candles5",[]),"15m":market_ctx.get("candles15",[])},"updated":_state["last_updated"],
            "analysis_status":{"candles_loaded":market_ctx.get("candles",0),"indicators_ready":bool(ta.get("ready")),"india_vix_available":bool(vix),"greeks_iv_calculated":sum(1 for row in grouped.values() for side in ("CE","PE") if row.get(side) and row[side].get("iv") is not None)},
            "note":"Three rule-based agents use balanced scoring and unanimous direction agreement. Expiry-day writing/unwinding pressure receives adaptive weighting. OI writing/unwinding is inferred from changes between quote polls, not confirmed exchange classification; first poll is a baseline. Scores are not probability or guaranteed accuracy. No orders are placed."}



@app.get("/api/performance")
def performance():
    return _performance_summary()


@app.post("/api/logout")
def logout():
    _state["access_token"] = None
    _state["user"] = None
    _state["last"] = {}
    return {"ok": True}


HTML = r"""<!doctype html><html lang="hi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#101a30"><link rel="manifest" href="/manifest.json"><title>NIFTY SENSEX WRITING PRO</title>
<style>
:root{--bg:#09101f;--panel:#15223b;--line:#30466d;--text:#f5f7ff;--muted:#a9b8d5;--green:#38e0a2;--red:#ff657d;--gold:#ffd166;--blue:#53cfff}*{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at top left,#1b3157,#09101f 55%);color:var(--text);font:15px system-ui,Arial}header{padding:17px;background:linear-gradient(110deg,#17365d,#34205c,#104352);position:sticky;top:0;z-index:2}h1{font-size:20px;margin:0 0 3px}main{max-width:850px;margin:auto;padding:13px}.bar{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}button,select{border:1px solid #536b99;border-radius:10px;padding:11px;background:#25395f;color:white;font-size:14px}.primary{background:linear-gradient(110deg,#087fc4,#7048d7);border:0;font-weight:800}.pill{padding:8px 10px;border-radius:20px;background:#243858;color:#dce8ff}.agent{border:1px solid #8a7138;border-radius:17px;padding:16px;background:linear-gradient(140deg,#3c321b,#25243c);margin:14px 0;box-shadow:0 10px 28px #0005}.agent.go{background:linear-gradient(140deg,#104b43,#17365a);border-color:#38e0a2}.signal{font-size:27px;font-weight:900;margin:9px 0}.green{color:var(--green)}.yellow{color:var(--gold)}.muted{color:var(--muted);line-height:1.55}.spotbox{display:grid;grid-template-columns:1fr 1fr;gap:9px}.tile{background:#172641;border:1px solid var(--line);border-radius:13px;padding:13px}.tile span{display:block;color:var(--muted);font-size:12px}.tile b{font-size:23px}.section{font-size:16px;font-weight:850;margin:19px 0 9px}.tablewrap{overflow-x:auto;border:1px solid var(--line);border-radius:12px}table{width:100%;border-collapse:collapse;background:#111d33}th,td{text-align:center;padding:11px 7px;border-bottom:1px solid #293d60;white-space:nowrap}th{background:#24385d}.premium-red{background:#542632;color:#ffdce2;font-weight:900;border-radius:7px}.premium-green{background:#14523f;color:#c9ffeb;font-weight:900;border-radius:7px}.premium-neutral{color:#e7edff}.agentmini{background:#15233c;border:1px solid #30466d;border-radius:12px;padding:11px;margin:8px 0}.agentmini b{color:#ffd166}.legend{font-size:12px;color:var(--muted);margin:8px 0}.ce{color:#ff9bad}.pe{color:#66edbd}.atm{background:#293e65;font-weight:900}.detail{background:#15233c;border:1px solid #30466d;border-radius:12px;padding:12px;margin-top:10px;line-height:1.55}.detail ul{padding-left:20px;margin:7px 0}.status{font-size:12px;color:var(--muted);margin:12px 0}.notice{background:#342c1c;border:1px solid #8a7138;color:#ffe6a3;border-radius:12px;padding:11px;font-size:12px;line-height:1.5;margin-top:15px}@media(min-width:600px){.spotbox{grid-template-columns:1fr 1fr}}
</style></head><body><header><h1>⚡ NIFTY SENSEX WRITING PRO</h1><small>BUY-ONLY Market Agent · Hidden full-data analysis</small></header><main>
<div class="bar"><button class="primary" onclick="connect()">🔐 Connect Zerodha</button><span id="login" class="pill">Login status…</span></div>
<div class="bar"><select id="symbol" onchange="loadChain()"><option>NIFTY</option><option>SENSEX</option></select><button class="primary" onclick="loadChain()">↻ Refresh</button><a href="/report" style="color:#53cfff">📒 Daily report</a><button onclick="installApp()">＋ Install App</button></div>
<div class="section">🤖 आपकी BUY सलाह</div><div id="agent" class="agent"><small>BUY-ONLY MARKET AGENT</small><div class="signal yellow">WAIT – NO TRADE</div><p>Live data का इंतजार है।</p></div>
<div class="section">🧱 सबसे ज्यादा Writing वाले Strike</div><div id="walls" class="detail">Data का इंतजार…</div>
<div class="section">🔥 Writing कट रही है (Unwinding)</div><div id="unwind" class="detail">Market time में data का इंतजार…</div>
<div class="spotbox"><div class="tile"><span>LIVE INDEX PRICE</span><b id="spot">—</b></div><div class="tile"><span>ATM STRIKE PRICE</span><b id="atm">—</b></div></div>
<div class="section">🧪 Confirmation और Confidence</div><div id="confirmations" class="detail">Live analysis का इंतजार…</div>
<div class="section">📊 Signal Performance / Paper Backtest</div><div id="performance" class="detail">अभी कोई recorded signal नहीं।</div>
<div class="section">📍 केवल ATM के 5 ऊपर और 5 नीचे Strike</div><div class="muted">CE और PE का मौजूदा premium दिखेगा। बाकी पूरा डेटा Agent अंदर analyse करेगा।</div>
<div class="tablewrap"><table><thead><tr><th>STRIKE</th><th>CE PREMIUM</th><th>PE PREMIUM</th></tr></thead><tbody id="strikes"><tr><td colspan="3">Zerodha data का इंतजार…</td></tr></tbody></table></div>
<div class="legend">रंग: 🔴 Writing बन रही है · 🟢 Writing कटने/Unwinding के संकेत · ⚪ स्पष्ट संकेत नहीं</div>
<div id="status" class="status">Zerodha से connect करें।</div>
<div class="notice">महत्वपूर्ण: Agent सभी उपलब्ध current-expiry strikes और hidden market data scan करता है। Screen पर spot, ATM ±5 strikes और CE/PE premiums दिखते हैं। तीन Agents और trend/candle/volume/OI/premium/volatility confirmations के बिना BUY नहीं दिखेगा। Dynamic risk levels ATR/Delta/VIX estimates हैं। OI writing/unwinding अनुमान है, पक्का exchange classification नहीं। Performance panel live paper-signal tracking है, historical backtest नहीं; observed hit rate भविष्य की accuracy की गारंटी नहीं। यह dashboard order place नहीं करता।</div>
</main><script>
let deferredPrompt=null;window.addEventListener('beforeinstallprompt',e=>{e.preventDefault();deferredPrompt=e});function connect(){location.href='/login'}
async function pickExpiryIndex(){try{let today=new Date().toLocaleDateString('en-CA',{timeZone:'Asia/Kolkata'});for(let n of ['SENSEX','NIFTY']){let e=await(await fetch('/api/expiries?symbol='+n)).json();if(e.current_expiry===today){let sel=document.getElementById('symbol');sel.value=n;for(let o of sel.options)o.disabled=o.value!==n;return}}}catch(e){}}
async function loadStatus(){try{let s=await(await fetch('/api/status')).json();document.getElementById('login').textContent=s.logged_in?'Zerodha connected: '+(s.user||'OK'):'Not connected';if(s.logged_in){await pickExpiryIndex();loadChain()}}catch(e){document.getElementById('login').textContent='Server not ready'}}
function fmt(v){return v===null||v===undefined?'—':Number(v).toLocaleString('en-IN',{maximumFractionDigits:2})}
function volLines(v){let line=(n,x,m)=>`${n}: <b>${x===null||x===undefined?'—':fmt(x)}</b> (कम से कम ${m}) ${x===null||x===undefined?'':x>=m?'✅':'❌'}`;return `<p><b>Volume के numbers</b><br>${line('5 मिनट',v.r5,1)}<br>${line('15 मिनट',v.r15,0.8)}<br>${line('चुना हुआ option',v.option,0.15)}</p>`}
function safe(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function loadChain(){let sym=document.getElementById('symbol').value;document.getElementById('status').textContent='Agent full option-chain + trend + indicators scan कर रहा है…';try{let res=await fetch('/api/chain?symbol='+sym),d=await res.json();if(!res.ok)throw Error(d.detail||'Live data load नहीं हुआ');document.getElementById('spot').textContent=fmt(d.spot);document.getElementById('atm').textContent=fmt(d.atm);let rows=d.rows||[];let top=(t,l,k)=>`<p><b>${t} (कुल OI)</b><br>${(l||[]).map(x=>`${fmt(x[1])} ${k} · OI ${fmt(x[0])} · बदलाव ${fmt(x[2])}`).join('<br>')||'—'}</p>`,fresh=(t,l,k)=>`<p><b>${t} (पिछले 3–5 मिनट)</b><br>${(l||[]).map(x=>`${fmt(x.strike)} ${k} · ₹${fmt(x.ltp)} · OI +${fmt(x.doi)}`).join('<br>')||'अभी कोई नहीं'}</p>`;document.getElementById('walls').innerHTML=top('CALL writing',d.top_ce_writing,'CE')+top('PUT writing',d.top_pe_writing,'PE')+fresh('नई CALL writing',d.fresh_ce_writing,'CE')+fresh('नई PUT writing',d.fresh_pe_writing,'PE');let u=d.unwind;let list=(t,l,k)=>`<p><b>${t}</b><br>${l.map(x=>`${fmt(x.strike)} ${k} · ₹${fmt(x.ltp)} · premium +${fmt(x.pct)}% · OI ${fmt(x.doi)}`).join('<br>')||'अभी कोई नहीं'}</p>`;document.getElementById('unwind').innerHTML=u&&u.expiry===d.expiry?`<small>आखिरी संकेत: ${safe(u.at)} (पिछले 3–5 मिनट का बदलाव)</small>${list('CALL writing कट रही',u.ce,'CE')}${list('PUT writing कट रही',u.pe,'PE')}`:'अभी कोई unwinding संकेत नहीं';document.getElementById('strikes').innerHTML=rows.map(r=>{let ce=r.CE||{},pe=r.PE||{};let cls=o=>o.signal_color==='red'?'premium-red':o.signal_color==='green'?'premium-green':'premium-neutral';return `<tr class="${Number(r.strike)===Number(d.atm)?'atm':''}"><td><b>${fmt(r.strike)}</b></td><td><span class="${cls(ce)}">₹${fmt(ce.ltp)}</span></td><td><span class="${cls(pe)}">₹${fmt(pe.ltp)}</span></td></tr>`}).join('')||'<tr><td colspan="3">Strike data unavailable</td></tr>';
let a=d.agent||{},box=document.getElementById('agent');let buy=a.action==='BUY CE'||a.action==='BUY PE';
let cf=a.confirmations||{};document.getElementById('confirmations').innerHTML=`<b>Confidence: ${fmt(a.strength||0)}/100</b><p class="muted">${safe(a.confidence_label||'Rule-based score; not win probability')}</p><div>${Object.entries(cf).map(([k,v])=>`<span class="pill">${safe(k.replaceAll('_',' '))}: ${v?'✅ PASS':'⏸ WAIT'}</span>`).join(' ')||'Confirmation data unavailable'}</div><p class="muted">Missing: ${safe((a.missing_confirmations||[]).join(', ')||'None')}</p>${volLines(d.volume_detail||{})}`;
loadPerformance();let mc=d.market_context||{};let trend=mc.trend_5m||'UNCERTAIN';let trend15=mc.trend_15m||'UNCERTAIN';box.className='agent'+(buy?' go':'');box.innerHTML=`<small>BUY-ONLY SIGNAL · ${sym} · ${safe(d.expiry||'')}</small><div class="signal ${buy?'green':'yellow'}">${buy?'🟢':'⏸'} ${safe(a.action||'WAIT – NO TRADE')}</div>${buy?`<p><b>Option:</b> ${fmt(a.strike)} ${safe(a.option||'')} &nbsp; <b>Entry premium:</b> ₹${fmt(a.entry??a.ltp)}</p><div class="spotbox"><div class="tile"><span>STOP LOSS</span><b>₹${fmt(a.stop_loss)}</b></div><div class="tile"><span>TARGET 1</span><b>₹${fmt(a.target1)}</b></div><div class="tile"><span>TARGET 2</span><b>₹${fmt(a.target2)}</b></div><div class="tile"><span>RISK PLAN</span><b style="font-size:14px">ATR + Delta + VIX</b></div></div><p class="muted">${safe(a.risk_model||'Indicative premium-based levels. Verify live fill and spread.')}</p>`:''}${!buy&&d.early_alert?`<div class="detail"><b class="yellow">⚠️ EARLY ALERT: ${safe(d.early_alert.side)} की तरफ़</b><p>5 मिनट close ${fmt(d.early_alert.close)}, level ${fmt(d.early_alert.level)} टूटा (${safe(d.early_alert.at)})। यह BUY signal नहीं है, false हो सकता है।</p></div>`:''}<div class="detail"><b>Market Trend</b><p>5 मिनट: <b>${safe(trend)}</b> &nbsp; | &nbsp; 15 मिनट: <b>${safe(trend15)}</b></p><b>FVG (5 मिनट)</b><p>Bullish zone: ${mc.fvg&&mc.fvg.CE?fmt(mc.fvg.CE.bottom)+' – '+fmt(mc.fvg.CE.top):'कोई नहीं'}<br>Bearish zone: ${mc.fvg&&mc.fvg.PE?fmt(mc.fvg.PE.bottom)+' – '+fmt(mc.fvg.PE.top):'कोई नहीं'}<br>Retest: <b>${mc.fvg_side?safe(mc.fvg_side)+' की तरफ़':'अभी नहीं'}</b></p><b>Signal का सार</b><p>${safe(a.reason||'तीनों analysis checks में एक दिशा की पर्याप्त पुष्टि नहीं मिली।')}</p><b>जोखिम सूचना</b><p>${safe(a.risk||'Confirmation आने तक trade न लें।')}</p></div>`;
document.getElementById('status').textContent=`${sym} · ${d.expiry} · Agent ने ${a.scanned_strikes||'—'} strikes scan किए; screen पर ${d.visible_strikes} strikes · Updated ${d.updated?new Date(d.updated).toLocaleTimeString():'—'} · ${d.note||''}`;
}catch(e){document.getElementById('status').textContent=e.message}}
async function loadPerformance(){try{let p=await(await fetch('/api/performance')).json();document.getElementById('performance').innerHTML=`<b>Total recorded:</b> ${p.total} · <b>Open:</b> ${p.open}<br><b>Target 1:</b> ${p.target1} · <b>Target 2:</b> ${p.target2} · <b>Stop Loss:</b> ${p.stop_loss}<br><b>Observed hit rate:</b> ${p.observed_win_rate_pct===null?'Not enough closed records':p.observed_win_rate_pct+'%'}<p class="muted">${safe(p.method_note||'')}</p><b>Agent-wise observed results</b><p>${Object.entries(p.agent_stats||{}).map(([k,v])=>`${safe(k)}: ${v.signals} closed · ${v.observed_hit_rate_pct===null?'N/A':v.observed_hit_rate_pct+'%'}`).join(' | ')}</p><div class="tablewrap"><table><thead><tr><th>Date</th><th>Signal</th><th>Strike</th><th>Status</th><th>Confidence</th></tr></thead><tbody>${(p.recent||[]).map(x=>`<tr><td>${safe(x.created_at)}</td><td>${safe(x.symbol+' '+x.action)}</td><td>${fmt(x.strike)}</td><td>${safe(x.status)}</td><td>${fmt(x.confidence)}</td></tr>`).join('')}</tbody></table></div>`}catch(e){document.getElementById('performance').textContent='Performance data unavailable'}}
async function installApp(){if(deferredPrompt){deferredPrompt.prompt();deferredPrompt=null}else alert('Chrome menu (⋮) → Add to Home screen / Install app')}
let chainBusy=false;
const REFRESH_INTERVAL_MS=10000;
async function safeRefresh(){if(chainBusy)return;chainBusy=true;try{if(document.getElementById('login').textContent.startsWith('Zerodha connected'))await loadChain()}finally{chainBusy=false}}
loadStatus();setInterval(safeRefresh,REFRESH_INTERVAL_MS);
</script></body></html>"""

import sys, extras
extras.setup(app, sys.modules[__name__])

@app.get("/manifest.json")
def manifest():
    return JSONResponse({"name": "NIFTY SENSEX WRITING PRO", "short_name": "Writing Pro", "start_url": "/", "display": "standalone", "background_color": "#071426", "theme_color": "#071426", "icons": []})
