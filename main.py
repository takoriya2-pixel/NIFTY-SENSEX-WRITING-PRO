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
    strikes = sorted({float(r.get("strike") or 0) for r in selected})
    if not strikes:
        raise HTTPException(404, "No strikes found for current expiry.")
    step = min((b-a for a,b in zip(strikes, strikes[1:]) if b>a), default=50 if symbol == "NIFTY" else 100)
    atm = min(strikes, key=lambda x: abs(x-spot)) if spot else strikes[len(strikes)//2]
    atm_index = strikes.index(atm)
    visible_strikes = set(strikes[max(0, atm_index-15):atm_index+16])
    selected = [r for r in selected if float(r.get("strike") or 0) in visible_strikes]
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
        prev=_state["last"].get(key); oi=int(q.get("oi") or 0); ltp=float(q.get("last_price") or 0); vol=int(q.get("volume") or 0)
        doi=oi-prev["oi"] if prev else None; dp=ltp-prev["ltp"] if prev else None
        pct=(dp/prev["ltp"]*100) if prev and prev["ltp"]>0 else None
        depth=q.get("depth") or {}; buy_qty=sum(x.get("quantity",0) for x in depth.get("buy",[])); sell_qty=sum(x.get("quantity",0) for x in depth.get("sell",[]))
        item[side]={"symbol":r["tradingsymbol"],"ltp":ltp,"oi":oi,"volume":vol,"doi":doi,
                    "premium_change":round(dp,2) if dp is not None else None,"premium_change_pct":round(pct,2) if pct is not None else None,
                    "buy_qty":buy_qty,"sell_qty":sell_qty,"depth_bias":"BUYERS" if buy_qty>sell_qty else "SELLERS" if sell_qty>buy_qty else "BALANCED"}
        if side=="CE": top_ce.append((oi,strike,doi))
        else: top_pe.append((oi,strike,doi))
        if prev and pct is not None:
            observations.append({"strike":strike,"side":side,"ltp":ltp,"oi":oi,"doi":doi,"volume":vol,"pct":pct,"dp":dp or 0,"buy_qty":buy_qty,"sell_qty":sell_qty})
        _state["last"][key]={"oi":oi,"ltp":ltp,"at":now}
    maxvol=max((x["volume"] for x in observations),default=1)
    # Buy-only setup: premium momentum + relative volume + evidence of writer covering / bullish buildup.
    ranked=[]
    for x in observations:
        if x["ltp"]<=0 or x["pct"]<=0 or x["dp"]<=0: continue
        vol_score=min(20,20*x["volume"]/maxvol)
        cover_score=25 if x["doi"] is not None and x["doi"]<0 else 12 if x["doi"] is not None and x["doi"]>0 else 0
        depth_score=10 if x["buy_qty"]>x["sell_qty"] else 0
        momentum_score=min(45,max(0,x["pct"])*8)
        score=int(min(100,round(momentum_score+vol_score+cover_score+depth_score)))
        x["strength"]=score; ranked.append(x)
    best=max(ranked,key=lambda x:x["strength"],default=None)
    if best and best["strength"]>=70:
        agent={"action":"BUY CE" if best["side"]=="CE" else "BUY PE","strike":best["strike"],"option":best["side"],"ltp":best["ltp"],"strength":best["strength"],
               "premium_change":best["dp"],"premium_change_pct":best["pct"],"volume":best["volume"],"doi":best["doi"],
               "reason":"Premium momentum and relative volume are strong; OI change and market depth are supporting checks.",
               "risk":"Entry only after confirming index trend and candle breakout. Use a predefined stop-loss; signal can reverse."}
    else:
        agent={"action":"WAIT – NO TRADE","reason":"No setup has crossed the strict buy-only strength threshold. Wait for premium breakout with volume confirmation.","risk":"Do not force a trade. First refresh is a baseline; compare after the next refresh."}
    chain_rows=sorted(grouped.values(),key=lambda x:x["strike"])
    _state["last_updated"]=datetime.now().isoformat(timespec="seconds")
    return {"symbol":symbol,"expiry":expiry,"spot":spot,"atm":atm,"step":step,"visible_strikes":len(chain_rows),"rows":chain_rows,"agent":agent,
            "top_ce_writing":sorted(top_ce,reverse=True)[:3],"top_pe_writing":sorted(top_pe,reverse=True)[:3],"updated":_state["last_updated"],
            "note":"Only ATM ±15 strikes are shown. Writing is inferred from OI/price changes; signal strength is a score, NOT probability or guaranteed accuracy. First poll is baseline."}


@app.post("/api/logout")
def logout():
    _state["access_token"] = None
    _state["user"] = None
    _state["last"] = {}
    return {"ok": True}


HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#111827"><link rel="manifest" href="/manifest.json"><title>NIFTY SENSEX WRITING PRO</title>
<style>
:root{--bg:#090f1f;--panel:#141e35;--panel2:#1b2947;--line:#2d4168;--text:#f4f7ff;--muted:#a8b6d4;--green:#36e0a1;--red:#ff647c;--cyan:#49d8ff;--gold:#ffd166;--purple:#b99aff}*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at top left,#182c53 0,#090f1f 48%);color:var(--text);font:14px system-ui,Arial}header{padding:18px 15px;background:linear-gradient(110deg,#172d55,#34205c,#123d56);border-bottom:1px solid #40547b;position:sticky;top:0;z-index:4}h1{font-size:20px;margin:0 0 4px;letter-spacing:.3px}small,.muted{color:var(--muted)}main{padding:13px;max-width:1100px;margin:auto}.bar{display:flex;gap:9px;flex-wrap:wrap;margin:11px 0;align-items:center}.bar select{flex:1;min-width:120px}button,select{background:#24385e;color:white;border:1px solid #536b99;border-radius:10px;padding:11px;font-size:14px}button{cursor:pointer}.primary{background:linear-gradient(110deg,#087fc4,#7048d7);border:0;font-weight:700}.pill{padding:7px 10px;border-radius:20px;background:#25385c}.agent{border:1px solid #45608b;border-radius:18px;padding:17px;background:linear-gradient(135deg,#18365a,#35245e 65%,#153b50);margin:14px 0;box-shadow:0 10px 30px #0005}.agent.wait{background:linear-gradient(135deg,#3c321b,#28233a);border-color:#927b3d}.agent.go{background:linear-gradient(135deg,#104b43,#17365a);border-color:#32c99a}.signal{font-size:27px;font-weight:900;margin:8px 0}.green{color:var(--green)}.yellow{color:var(--gold)}.muted{line-height:1.5}.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}.mini{background:linear-gradient(145deg,#1a2a49,#111b31);border:1px solid var(--line);border-radius:13px;padding:12px}.mini span{display:block;color:var(--muted);font-size:12px}.mini strong{display:block;font-size:19px;margin-top:4px}.section{font-weight:800;margin:20px 0 9px;font-size:16px}.tablewrap{overflow:auto;border:1px solid var(--line);border-radius:12px}table{border-collapse:collapse;width:100%;min-width:420px;background:#101a30}th,td{padding:9px 7px;border-bottom:1px solid #26395e;text-align:center;white-space:nowrap}th{background:#24375c;color:#eaf2ff;position:sticky;top:0}.ce{color:#ff9bad}.pe{color:#65edbd}.atm{background:#263b62;font-weight:900}.writer{display:flex;gap:8px;flex-wrap:wrap}.tag{background:#27385a;border:1px solid #425b88;padding:9px 11px;border-radius:10px}.notice{background:#342c1c;border:1px solid #8a7138;color:#ffe6a3;border-radius:12px;padding:12px;line-height:1.55;margin-top:16px}.foot{font-size:12px;color:var(--muted);margin:12px 0}@media(min-width:650px){.grid{grid-template-columns:repeat(4,minmax(0,1fr))}}
</style></head><body><header><h1>⚡ NIFTY SENSEX WRITING PRO</h1><small>BUY-ONLY Options Agent • Zerodha Kite Connect</small></header><main>
<div class="bar"><button class="primary" onclick="connect()">🔐 Connect Zerodha</button><span id="login" class="pill">Checking login…</span></div>
<div class="bar"><select id="symbol" onchange="loadChain()"><option>NIFTY</option><option>SENSEX</option></select><button class="primary" onclick="loadChain()">↻ Refresh Live Data</button><button onclick="installApp()">＋ Install App</button></div>
<div id="agent" class="agent wait"><small>🤖 BUY-ONLY MARKET AGENT</small><div class="signal yellow">WAIT – NO TRADE</div><div>Live data load hone ka intezar hai.</div></div>
<div class="grid"><div class="mini"><span>INDEX SPOT</span><strong id="spot">—</strong></div><div class="mini"><span>ATM STRIKE</span><strong id="atm">—</strong></div><div class="mini"><span>CURRENT EXPIRY</span><strong id="expiry">—</strong></div><div class="mini"><span>VISIBLE STRIKES</span><strong id="count">31</strong></div></div>
<div id="status" class="muted" style="margin:12px 0">Connect Zerodha to load market data.</div>
<div class="section">🔥 Highest OI Concentration Zones (Top 3)</div><div class="writer"><div class="tag">CE OI: <b id="cewriters">—</b></div><div class="tag">PE OI: <b id="pewriters">—</b></div></div>
<div class="section">📊 Option Chain — ATM ± 15 Strikes Only</div><div class="tablewrap"><table><thead><tr><th>CE LTP</th><th>CE OI</th><th>CE ΔOI*</th><th>STRIKE</th><th>PE ΔOI*</th><th>PE OI</th><th>PE LTP</th></tr></thead><tbody id="tbody"><tr><td colspan="7">No data yet</td></tr></tbody></table></div>
<div class="foot">* ΔOI is change since this server's previous poll, not official day change. First refresh establishes baseline.</div>
<div class="notice"><b>⚠️ Risk & data note:</b> BUY CE / BUY PE / WAIT only. Signal strength is a rule-based score, not 90–95% accuracy or probability of profit. Option writing is inferred from OI, premium and volume; it is not confirmed trader identity. Zerodha quote/depth availability and market hours affect results. Dashboard does not place orders. Check chart, liquidity and stop-loss before any trade.</div>
</main><script>
let deferredPrompt=null;window.addEventListener('beforeinstallprompt',e=>{e.preventDefault();deferredPrompt=e});function connect(){location.href='/login'}
async function loadStatus(){try{let s=await(await fetch('/api/status')).json();document.getElementById('login').textContent=s.logged_in?'Zerodha connected: '+(s.user||'OK'):'Not connected';if(s.logged_in)loadChain()}catch(e){document.getElementById('login').textContent='Server not ready'}}
async function loadChain(){let sym=document.getElementById('symbol').value;document.getElementById('status').textContent='Fetching live index and option quotes…';try{let res=await fetch('/api/chain?symbol='+sym),d=await res.json();if(!res.ok)throw Error(d.detail||'Could not load option chain');document.getElementById('spot').textContent=d.spot?fmt(d.spot):'—';document.getElementById('atm').textContent=fmt(d.atm);document.getElementById('expiry').textContent=d.expiry;document.getElementById('count').textContent=d.visible_strikes;document.getElementById('cewriters').textContent=(d.top_ce_writing||[]).map(x=>fmt(x[1])).join(', ')||'—';document.getElementById('pewriters').textContent=(d.top_pe_writing||[]).map(x=>fmt(x[1])).join(', ')||'—';let a=d.agent||{},box=document.getElementById('agent');if(a.action==='BUY CE'||a.action==='BUY PE'){box.className='agent go';box.innerHTML=`<small>🤖 BUY-ONLY AGENT • ${sym}</small><div class="signal green">🟢 ${a.action} — ${fmt(a.strike)}</div><div>Current Premium: <b>₹${fmt(a.ltp)}</b> &nbsp; | &nbsp; Strength: <b>${a.strength}/100</b></div><p>Premium change: +₹${fmt(a.premium_change)} (${fmt(a.premium_change_pct)}%) · Volume: ${fmt(a.volume)}</p><p>${a.reason}</p><p class="muted">${a.risk}</p>`}else{box.className='agent wait';box.innerHTML=`<small>🤖 BUY-ONLY AGENT • ${sym}</small><div class="signal yellow">⏸ WAIT – NO TRADE</div><p>${a.reason||'No confirmed setup.'}</p><p class="muted">${a.risk||''}</p>`}document.getElementById('tbody').innerHTML=d.rows.map(r=>`<tr class="${Number(r.strike)===Number(d.atm)?'atm':''}"><td class="ce">${fmt(r.CE?.ltp)}</td><td>${fmt(r.CE?.oi)}</td><td>${fmt(r.CE?.doi)}</td><td><b>${fmt(r.strike)}</b></td><td>${fmt(r.PE?.doi)}</td><td>${fmt(r.PE?.oi)}</td><td class="pe">${fmt(r.PE?.ltp)}</td></tr>`).join('');document.getElementById('status').textContent=`${sym} • ${d.expiry} • ${d.visible_strikes} strikes • Updated ${new Date(d.updated).toLocaleTimeString()} • ${d.note}`}catch(e){document.getElementById('status').textContent=e.message}}
function fmt(v){return v===null||v===undefined?'—':Number(v).toLocaleString('en-IN',{maximumFractionDigits:2})}async function installApp(){if(deferredPrompt){deferredPrompt.prompt();deferredPrompt=null}else alert('Chrome menu (⋮) → Add to Home screen / Install app')}
loadStatus();setInterval(()=>{if(document.getElementById('login').textContent.startsWith('Zerodha connected'))loadChain()},15000);
</script></body></html>"""

@app.get("/manifest.json")
def manifest():
    return JSONResponse({"name": "NIFTY SENSEX WRITING PRO", "short_name": "Writing Pro", "start_url": "/", "display": "standalone", "background_color": "#071426", "theme_color": "#071426", "icons": []})
