import os, time, threading, logging
from datetime import datetime, date
from typing import Optional
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from kiteconnect import KiteConnect

logging.basicConfig(level=logging.INFO)
app = FastAPI(title="NIFTY SENSEX WRITING PRO")
API_KEY = os.getenv("KITE_API_KEY", "").strip()
API_SECRET = os.getenv("KITE_API_SECRET", "").strip()
APP_BASE_URL = os.getenv("APP_BASE_URL", "").strip().rstrip("/")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
_state = {"access_token": None, "user": None, "instruments": {}, "last": {}, "last_updated": None}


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
    today = date.today()
    if _state["instruments"].get("loaded_on") == today.isoformat():
        return
    k = kite_client()
    data = {}
    for exch, wanted in [("NFO", "NIFTY"), ("BFO", "SENSEX")]:
        try:
            rows = k.instruments(exch)
            data[wanted] = [r for r in rows if r.get("name") == wanted and r.get("instrument_type") in ("CE", "PE") and r.get("expiry")]
        except Exception:
            logging.exception("Instrument download failed for %s", exch)
            data[wanted] = []
    data["loaded_on"] = today.isoformat()
    _state["instruments"] = data


def current_expiry(rows):
    today = date.today()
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


@app.get("/api/chain")
def chain(symbol: str = "NIFTY"):
    if symbol not in ("NIFTY", "SENSEX"):
        raise HTTPException(400, "Unsupported index.")
    ensure_instruments()
    rows = _state["instruments"].get(symbol, [])
    if not rows:
        raise HTTPException(502, f"No {symbol} option instruments returned by Zerodha. Check exchange segment/API access.")
    expiry = current_expiry(rows)
    if not expiry:
        raise HTTPException(404, "No upcoming expiry is available from Zerodha.")
    selected = [r for r in rows if expiry_text(r["expiry"]) == expiry]
    k = kite_client()
    keys = [f'{r["exchange"]}:{r["tradingsymbol"]}' for r in selected]
    quotes = {}
    for start in range(0, len(keys), 400):
        try:
            quotes.update(k.quote(keys[start:start + 400]))
        except Exception as e:
            logging.exception("Quote fetch failed")
            raise HTTPException(502, f"Zerodha quote error: {str(e)}")

    now = time.time()
    grouped = {}
    candidates = []
    volumes = []
    for r in selected:
        key = f'{r["exchange"]}:{r["tradingsymbol"]}'
        q = quotes.get(key, {})
        strike = float(r.get("strike") or 0)
        side = r["instrument_type"]
        item = grouped.setdefault(str(strike), {"strike": strike, "CE": None, "PE": None})
        prev = _state["last"].get(key)
        oi = int(q.get("oi") or 0)
        ltp = float(q.get("last_price") or 0)
        volume = int(q.get("volume") or 0)
        doi = oi - prev["oi"] if prev else None
        dp = ltp - prev["ltp"] if prev else None
        pct = (dp / prev["ltp"] * 100) if prev and prev["ltp"] > 0 else None
        item[side] = {"ltp": ltp, "oi": oi, "volume": volume, "doi": doi,
                      "premium_change": round(dp, 2) if dp is not None else None,
                      "premium_change_pct": round(pct, 2) if pct is not None else None}
        if pct is not None and dp is not None and dp > 0 and ltp > 0:
            candidates.append({"strike": strike, "side": side, "ltp": ltp, "oi": oi,
                               "doi": doi, "volume": volume, "change": dp, "pct": pct})
            volumes.append(volume)
        _state["last"][key] = {"oi": oi, "ltp": ltp, "at": now}

    # Transparent rule-based signal ranking; this is not an AI price guarantee.
    max_vol = max(volumes) if volumes else 0
    for c in candidates:
        momentum = min(45, max(0, c["pct"]) * 5)
        oi_support = 20 if c["doi"] is not None and c["doi"] > 0 else (12 if c["doi"] is not None and c["doi"] < 0 else 0)
        volume_support = (15 * c["volume"] / max_vol) if max_vol else 0
        change_support = min(20, max(0, c["change"]) * 2)
        c["strength"] = int(min(100, round(momentum + oi_support + volume_support + change_support)))

    best = max(candidates, key=lambda x: x["strength"], default=None)
    if best and best["strength"] >= 45:
        agent = {"action": "WATCH", "symbol": symbol, "strike": best["strike"], "option": best["side"],
                 "ltp": best["ltp"], "strength": best["strength"], "premium_change": best["change"],
                 "premium_change_pct": best["pct"], "reason": "Premium is rising; OI and volume are used as supporting checks.",
                 "risk": "Wait for price confirmation. Signal can reverse quickly."}
    else:
        agent = {"action": "WAIT", "reason": "No sufficiently strong rising-premium setup yet.",
                 "risk": "No trade signal. Wait for the next data refresh."}

    _state["last_updated"] = datetime.now().isoformat(timespec="seconds")
    chain_rows = sorted(grouped.values(), key=lambda x: x["strike"])
    return {"symbol": symbol, "expiry": expiry, "rows": chain_rows, "agent": agent,
            "updated": _state["last_updated"],
            "note": "First refresh is only a baseline. Signal strength is a rule-based score, not the probability of profit."}


@app.post("/api/logout")
def logout():
    _state["access_token"] = None
    _state["user"] = None
    _state["last"] = {}
    return {"ok": True}


HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#071426"><link rel="manifest" href="/manifest.json"><title>NIFTY SENSEX WRITING PRO</title>
<style>
:root{--bg:#071426;--card:#10233d;--line:#25415f;--txt:#eaf2ff;--muted:#9db1ca;--green:#32d296;--red:#ff6b78;--blue:#5bb8ff}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:14px system-ui,Arial}header{padding:17px 14px;background:#0b1b31;border-bottom:1px solid var(--line);position:sticky;top:0;z-index:3}h1{font-size:19px;margin:0 0 4px}small,.muted{color:var(--muted)}main{padding:12px;max-width:900px;margin:auto}.bar{display:flex;gap:9px;flex-wrap:wrap;margin:10px 0;align-items:center}.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;margin:12px 0}.card b{font-size:20px}.button,button,select{background:#173453;color:white;border:1px solid #42617e;border-radius:9px;padding:11px;font-size:14px}button{cursor:pointer}.primary{background:#1268a8;border:0}.pill{padding:6px 9px;border-radius:20px;background:#243d59}.agent{border:1px solid var(--line);border-radius:16px;padding:17px;background:linear-gradient(140deg,#102c47,#10233d);margin:14px 0}.agent.wait{border-color:#8a7130}.agent.go{border-color:#248d69}.signal{font-size:25px;font-weight:800;margin:7px 0}.green{color:var(--green)}.yellow{color:#ffdc78}.muted{line-height:1.5}.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}.mini{background:#0b1b31;border:1px solid var(--line);border-radius:10px;padding:10px}.mini span{display:block;color:var(--muted);font-size:12px}.mini strong{display:block;font-size:18px;margin-top:3px}.tablewrap{overflow:auto;border:1px solid var(--line);border-radius:10px}table{border-collapse:collapse;width:100%;min-width:360px;background:#0d1e34}th,td{padding:10px;border-bottom:1px solid var(--line);text-align:center}th{background:#18314d}.ce{color:#ffaaaa}.pe{color:#6ce2b1}.notice{background:#332b17;border:1px solid #806b30;color:#ffe6a3;border-radius:10px;padding:11px;line-height:1.5}.section{font-weight:700;margin:18px 0 8px}@media(min-width:600px){.grid{grid-template-columns:repeat(4,minmax(0,1fr))}}
</style></head><body><header><h1>📊 NIFTY SENSEX WRITING PRO</h1><small>Simple options signal • Zerodha Kite Connect</small></header><main>
<div class="bar"><button class="primary" onclick="connect()">Connect Zerodha</button><span id="login" class="pill">Checking login…</span></div>
<div class="bar"><select id="symbol" onchange="loadChain()"><option>NIFTY</option><option>SENSEX</option></select><span id="expiry" class="pill">Current expiry: —</span><button class="primary" onclick="loadChain()">Refresh</button><button onclick="installApp()">Install App</button></div>
<div id="agent" class="agent wait"><small>AI OPTIONS AGENT</small><div class="signal yellow">WAIT – NO TRADE</div><div>Data load hone ka intezar hai.</div></div>
<div class="grid"><div class="mini"><span>Index</span><strong id="idx">NIFTY</strong></div><div class="mini"><span>Current expiry</span><strong id="exp2">—</strong></div><div class="mini"><span>Selected strike</span><strong id="strike">—</strong></div><div class="mini"><span>Option premium</span><strong id="premium">—</strong></div></div>
<div id="status" class="muted" style="margin:10px 0">Connect Zerodha to load market data.</div>
<div class="section">Current Expiry – Strike Prices</div><div class="tablewrap"><table><thead><tr><th>CE LTP</th><th>STRIKE</th><th>PE LTP</th></tr></thead><tbody id="tbody"><tr><td colspan="3">No data yet</td></tr></tbody></table></div>
<p class="muted">Agent rising option premium, OI change and volume ko compare karta hai. First refresh baseline hai; doosre refresh ke baad signal ban sakta hai.</p>
<div class="notice"><b>Risk:</b> Ye rule-based market analysis hai, guaranteed prediction nahi. Strength score profit ki probability nahi hai. Entry se pehle chart, liquidity aur stop-loss check karein. Dashboard koi trade place nahi karta.</div>
</main><script>
let deferredPrompt=null;window.addEventListener('beforeinstallprompt',e=>{e.preventDefault();deferredPrompt=e});function connect(){location.href='/login'}
async function loadStatus(){try{let s=await(await fetch('/api/status')).json();document.getElementById('login').textContent=s.logged_in?'Zerodha connected: '+(s.user||'OK'):'Not connected';if(s.logged_in)loadChain()}catch(e){document.getElementById('login').textContent='Server not ready'}}
async function loadChain(){let sym=document.getElementById('symbol').value;document.getElementById('status').textContent='Loading current expiry data…';try{let res=await fetch('/api/chain?symbol='+sym),d=await res.json();if(!res.ok)throw Error(d.detail||'Could not load option chain');document.getElementById('idx').textContent=sym;document.getElementById('exp2').textContent=d.expiry;document.getElementById('expiry').textContent='Current expiry: '+d.expiry;let a=d.agent||{};let box=document.getElementById('agent');if(a.action==='WATCH'){box.className='agent go';box.innerHTML=`<small>AI OPTIONS AGENT • ${sym}</small><div class="signal green">🟢 ${a.strike} ${a.option}</div><b>WATCH – premium rising</b><p>Current premium: ₹${fmt(a.ltp)} | Change: +₹${fmt(a.premium_change)} (${fmt(a.premium_change_pct)}%)</p><p>Signal strength: ${a.strength}/100</p><p>${a.reason}</p><p class="muted">${a.risk}</p>`;document.getElementById('strike').textContent=a.strike+' '+a.option;document.getElementById('premium').textContent='₹'+fmt(a.ltp)}else{box.className='agent wait';box.innerHTML=`<small>AI OPTIONS AGENT • ${sym}</small><div class="signal yellow">⚠️ WAIT – NO TRADE</div><p>${a.reason||'No clear setup.'}</p><p class="muted">${a.risk||''}</p>`;document.getElementById('strike').textContent='—';document.getElementById('premium').textContent='—'}document.getElementById('tbody').innerHTML=d.rows.map(r=>`<tr><td class="ce">${fmt(r.CE?.ltp)}</td><td><b>${fmt(r.strike)}</b></td><td class="pe">${fmt(r.PE?.ltp)}</td></tr>`).join('');document.getElementById('status').textContent='Updated '+new Date(d.updated).toLocaleTimeString()+' • '+d.note}catch(e){document.getElementById('status').textContent=e.message}}
function fmt(v){return v===null||v===undefined?'—':Number(v).toLocaleString('en-IN',{maximumFractionDigits:2})}async function installApp(){if(deferredPrompt){deferredPrompt.prompt();deferredPrompt=null}else alert('Chrome menu (⋮) → Add to Home screen / Install app')}
loadStatus();setInterval(()=>{if(document.getElementById('login').textContent.startsWith('Zerodha connected'))loadChain()},15000);
</script></body></html>"""


@app.get("/manifest.json")
def manifest():
    return JSONResponse({"name": "NIFTY SENSEX WRITING PRO", "short_name": "Writing Pro", "start_url": "/", "display": "standalone", "background_color": "#071426", "theme_color": "#071426", "icons": []})
