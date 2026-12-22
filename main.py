import os, time, threading, logging
from datetime import datetime, date
from typing import Optional
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from kiteconnect import KiteConnect

logging.basicConfig(level=logging.INFO)
app = FastAPI(title="NIFTY SENSEX WRITING PRO")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

API_KEY = os.getenv("KITE_API_KEY", "").strip()
API_SECRET = os.getenv("KITE_API_SECRET", "").strip()
APP_BASE_URL = os.getenv("APP_BASE_URL", "").strip().rstrip("/")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

_state = {"access_token": None, "user": None, "instruments": {}, "last": {}, "last_updated": None}
_lock = threading.Lock()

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

def ensure_instruments():
    today = date.today()
    if _state["instruments"].get("loaded_on") == today.isoformat():
        return
    k = kite_client()
    data = {}
    for exch, wanted in [("NFO", "NIFTY"), ("BFO", "SENSEX")]:
        try:
            rows = k.instruments(exch)
            rows = [r for r in rows if r.get("name") == wanted and r.get("instrument_type") in ("CE","PE") and r.get("expiry")]
            data[wanted] = rows
        except Exception as e:
            logging.exception("Instrument download failed for %s", exch)
            data[wanted] = []
    data["loaded_on"] = today.isoformat()
    _state["instruments"] = data

def send_telegram(message):
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return
    try:
        import requests
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                      json={"chat_id": TELEGRAM_CHAT_ID, "text": message}, timeout=8)
    except Exception:
        logging.exception("Telegram send failed")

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
    if status == " ಇಲ್ಲ" or not request_token:
        return HTMLResponse("<h3>Zerodha login was not completed. Return to dashboard and try again.</h3>", status_code=400)
    if not API_KEY or not API_SECRET:
        raise HTTPException(503, "Kite API credentials are not configured.")
    try:
        k = KiteConnect(api_key=API_KEY)
        session = k.generate_session(request_token, api_secret=API_SECRET)
        _state["access_token"] = session["access_token"]
        _state["user"] = session.get("user_name") or session.get("user_id")
        _state["instruments"] = {}
        return RedirectResponse("/")
    except Exception as e:
        logging.exception("Kite login failed")
        return HTMLResponse(f"<h3>Login failed.</h3><p>{str(e)}</p><p>Return to dashboard and retry.</p>", status_code=400)

@app.get("/api/status")
def api_status():
    return {"logged_in": bool(_state["access_token"]), "user": _state["user"], "updated": _state["last_updated"]}

@app.get("/api/expiries")
def expiries(symbol: str = "NIFTY"):
    if symbol not in ("NIFTY", "SENSEX"):
        raise HTTPException(400, "Unsupported index.")
    ensure_instruments()
    exps = sorted({r["expiry"].isoformat() if hasattr(r["expiry"], "isoformat") else str(r["expiry"])[:10]
                   for r in _state["instruments"].get(symbol, [])})
    return {"symbol": symbol, "expiries": exps}

@app.get("/api/chain")
def chain(symbol: str = "NIFTY", expiry: str = ""):
    if symbol not in ("NIFTY", "SENSEX"):
        raise HTTPException(400, "Unsupported index.")
    ensure_instruments()
    rows = _state["instruments"].get(symbol, [])
    if not rows:
        raise HTTPException(502, f"No {symbol} option instruments returned by Zerodha. Check exchange segment/API access.")
    available = sorted({r["expiry"].isoformat() if hasattr(r["expiry"], "isoformat") else str(r["expiry"])[:10] for r in rows})
    if not expiry:
        expiry = available[0] if available else ""
    selected = [r for r in rows if (r["expiry"].isoformat() if hasattr(r["expiry"], "isoformat") else str(r["expiry"])[:10]) == expiry]
    if not selected:
        raise HTTPException(404, "No contracts found for selected expiry.")
    k = kite_client()
    keys = [f'{r["exchange"]}:{r["tradingsymbol"]}' for r in selected]
    quotes = {}
    for start in range(0, len(keys), 400):
        try:
            quotes.update(k.quote(keys[start:start+400]))
        except Exception as e:
            logging.exception("Quote fetch failed")
            raise HTTPException(502, f"Zerodha quote error: {str(e)}")
    now = time.time()
    result = {}
    for r in selected:
        key = f'{r["exchange"]}:{r["tradingsymbol"]}'
        q = quotes.get(key, {})
        strike = float(r.get("strike") or 0)
        side = r["instrument_type"]
        item = result.setdefault(str(strike), {"strike": strike, "CE": None, "PE": None})
        prev = _state["last"].get(key)
        oi = int(q.get("oi") or 0)
        ltp = float(q.get("last_price") or 0)
        prev_oi = prev["oi"] if prev else None
        prev_ltp = prev["ltp"] if prev else None
        doi = (oi - prev_oi) if prev_oi is not None else None
        premium_change = (ltp - prev_ltp) if prev_ltp is not None else None
        # This is observed change since this server's previous poll, not official day change.
        likely = "—"
        if doi is not None and premium_change is not None:
            if doi > 0 and premium_change < 0: likely = "Likely writing"
            elif doi < 0 and premium_change > 0: likely = "Likely short covering"
            elif doi > 0 and premium_change > 0: likely = "Long build-up"
            elif doi < 0 and premium_change < 0: likely = "Long unwinding"
            else: likely = "Mixed / flat"
        item[side] = {
            "symbol": r["tradingsymbol"], "ltp": ltp, "oi": oi,
            "volume": int(q.get("volume") or 0), "change_oi_since_poll": doi,
            "premium_change_since_poll": round(premium_change, 2) if premium_change is not None else None,
            "oi_day_high": int(q.get("oi_day_high") or 0),
            "oi_day_low": int(q.get("oi_day_low") or 0),
            "signal": likely
        }
        _state["last"][key] = {"oi": oi, "ltp": ltp, "at": now}
    _state["last_updated"] = datetime.now().isoformat(timespec="seconds")
    chain_rows = sorted(result.values(), key=lambda x: x["strike"])
    ce_rank = sorted([x for x in chain_rows if x["CE"]], key=lambda x: x["CE"]["oi"], reverse=True)
    pe_rank = sorted([x for x in chain_rows if x["PE"]], key=lambda x: x["PE"]["oi"], reverse=True)
    ce_total = sum(x["CE"]["oi"] for x in chain_rows if x["CE"])
    pe_total = sum(x["PE"]["oi"] for x in chain_rows if x["PE"])
    pcr = round(pe_total / ce_total, 2) if ce_total else None
    max_pain = None
    if chain_rows:
        strikes = [x["strike"] for x in chain_rows]
        pain = []
        for settle in strikes:
            total = 0
            for x in chain_rows:
                if x["CE"]: total += max(0, settle-x["strike"]) * x["CE"]["oi"]
                if x["PE"]: total += max(0, x["strike"]-settle) * x["PE"]["oi"]
            pain.append((total, settle))
        max_pain = min(pain)[1]
    return {"symbol": symbol, "expiry": expiry, "available_expiries": available,
            "rows": chain_rows, "pcr": pcr, "max_pain": max_pain,
            "top_ce_oi": ce_rank[:5], "top_pe_oi": pe_rank[:5],
            "note": "Change in OI and premium are measured from this server's previous poll. First poll is a baseline. Signals are estimates, not confirmed writing."}

@app.post("/api/logout")
def logout():
    _state["access_token"] = None
    _state["user"] = None
    _state["last"] = {}
    return {"ok": True}

HTML = r"""
<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#071426"><link rel="manifest" href="/manifest.json"><title>NIFTY SENSEX WRITING PRO</title>
<style>
:root{--bg:#071426;--card:#10233d;--line:#25415f;--txt:#eaf2ff;--muted:#9db1ca;--green:#32d296;--red:#ff6b78;--blue:#5bb8ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:14px system-ui,Arial}header{padding:18px 14px;background:#0b1b31;border-bottom:1px solid var(--line);position:sticky;top:0;z-index:3}h1{font-size:19px;margin:0 0 5px}small,.muted{color:var(--muted)}main{padding:12px;max-width:1200px;margin:auto}.bar,.cards{display:flex;gap:9px;flex-wrap:wrap;margin:10px 0}.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px;flex:1;min-width:125px}.card b{display:block;font-size:20px;margin-top:5px}button,select{background:#173453;color:white;border:1px solid #42617e;border-radius:8px;padding:10px;font-size:14px}button{cursor:pointer}.primary{background:#1268a8;border:0}.green{color:var(--green)}.red{color:var(--red)}.tablewrap{overflow:auto;border:1px solid var(--line);border-radius:10px}table{border-collapse:collapse;width:100%;min-width:850px;background:#0d1e34}th,td{padding:9px 8px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}th{background:#18314d;position:sticky;top:0}th:nth-child(3),td:nth-child(3){text-align:center}.ce{color:#ff9a9a}.pe{color:#6ce2b1}.section{margin:18px 0 8px;font-weight:700}.notice{background:#332b17;border:1px solid #806b30;color:#ffe6a3;border-radius:10px;padding:11px;line-height:1.5}.status{margin-left:auto}.pill{padding:5px 8px;border-radius:20px;background:#243d59}
</style></head><body>
<header><h1>📊 NIFTY SENSEX WRITING PRO</h1><small>Live option-chain analysis • Zerodha Kite Connect</small></header>
<main>
<div class="bar"><button class="primary" onclick="connect()">Connect Zerodha</button><span id="login" class="pill">Checking login…</span></div>
<div class="bar"><select id="symbol" onchange="loadExpiries()"><option>NIFTY</option><option>SENSEX</option></select><select id="expiry"></select><button class="primary" onclick="loadChain()">Refresh Chain</button><button onclick="installApp()">Install App</button></div>
<div class="cards"><div class="card">PCR<b id="pcr">—</b></div><div class="card">Max Pain<b id="pain">—</b></div><div class="card">Top CE OI<b id="topce">—</b></div><div class="card">Top PE OI<b id="toppe">—</b></div></div>
<div id="status" class="muted">Connect Zerodha to load live market data.</div>
<div class="section">Option Chain</div>
<div class="tablewrap"><table><thead><tr><th>CE OI</th><th>CE Δ OI*</th><th>CE Signal</th><th>CE LTP</th><th>STRIKE</th><th>PE LTP</th><th>PE Signal</th><th>PE Δ OI*</th><th>PE OI</th></tr></thead><tbody id="tbody"><tr><td colspan="9" style="text-align:center">No data yet</td></tr></tbody></table></div>
<p class="muted">* Δ OI and premium change are measured between dashboard refreshes after the first baseline. OI alone does not prove writing.</p>
<div class="notice"><b>Important:</b> This dashboard is analysis-only. It does not place trades. First refresh establishes a baseline; refresh again to calculate observed changes. Market data depends on an active paid Kite Connect subscription and valid daily login.</div>
</main>
<script>
let deferredPrompt=null;window.addEventListener('beforeinstallprompt',e=>{e.preventDefault();deferredPrompt=e});
function connect(){location.href='/login'}
async function loadStatus(){try{let s=await (await fetch('/api/status')).json();document.getElementById('login').textContent=s.logged_in?'Zerodha connected: '+(s.user||'OK'):'Not connected';if(s.logged_in)loadExpiries()}catch(e){document.getElementById('login').textContent='Server not ready'}}
async function loadExpiries(){let sym=document.getElementById('symbol').value;try{let d=await (await fetch('/api/expiries?symbol='+sym)).json();if(!d.expiries)throw Error(d.detail||'No expiry data');let el=document.getElementById('expiry');el.innerHTML=d.expiries.map(x=>`<option value="${x}">${x}</option>`).join('');loadChain()}catch(e){document.getElementById('status').textContent=e.message}}
async function loadChain(){let sym=document.getElementById('symbol').value, exp=document.getElementById('expiry').value;if(!exp)return;document.getElementById('status').textContent='Loading live quotes…';try{let res=await fetch(`/api/chain?symbol=${sym}&expiry=${exp}`),d=await res.json();if(!res.ok)throw Error(d.detail||'Could not load chain');document.getElementById('pcr').textContent=d.pcr??'—';document.getElementById('pain').textContent=d.max_pain??'—';document.getElementById('topce').textContent=d.top_ce_oi[0]?.strike??'—';document.getElementById('toppe').textContent=d.top_pe_oi[0]?.strike??'—';document.getElementById('tbody').innerHTML=d.rows.map(r=>{let c=r.CE||{},p=r.PE||{};return `<tr><td class="ce">${fmt(c.oi)}</td><td>${fmt(c.change_oi_since_poll)}</td><td>${c.signal||'—'}</td><td>${fmt(c.ltp)}</td><td><b>${r.strike}</b></td><td>${fmt(p.ltp)}</td><td>${p.signal||'—'}</td><td>${fmt(p.change_oi_since_poll)}</td><td class="pe">${fmt(p.oi)}</td></tr>`}).join('');document.getElementById('status').textContent=`${sym} • Expiry ${d.expiry} • Updated ${new Date().toLocaleTimeString()} • ${d.note}`}catch(e){document.getElementById('status').textContent=e.message}}
function fmt(v){return v===null||v===undefined?'—':Number(v).toLocaleString('en-IN')}
async function installApp(){if(deferredPrompt){deferredPrompt.prompt();deferredPrompt=null}else alert('Chrome menu (⋮) → Add to Home screen / Install app')}
loadStatus();setInterval(()=>{if(document.getElementById('login').textContent.startsWith('Zerodha connected'))loadChain()},15000);
</script></body></html>
"""

@app.get("/manifest.json")
def manifest():
    return JSONResponse({"name":"NIFTY SENSEX WRITING PRO","short_name":"Writing Pro","start_url":"/","display":"standalone","background_color":"#071426","theme_color":"#071426","icons":[]})
