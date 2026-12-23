import os, time, threading, logging, math
from datetime import datetime, date, timedelta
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
_state = {"access_token": None, "user": None, "instruments": {}, "last": {}, "last_updated": None, "market_cache": {}}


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



def _ema(values, period):
    if len(values) < period: return None
    alpha = 2 / (period + 1); value = sum(values[:period]) / period
    for x in values[period:]: value = alpha*x + (1-alpha)*value
    return value

def _technical_analysis(candles):
    # Internal-only indicator calculation; chart/indicator series are not rendered.
    if len(candles) < 35: return {"ready": False, "reason": "Not enough candles"}
    closes=[float(c['close']) for c in candles]; highs=[float(c['high']) for c in candles]; lows=[float(c['low']) for c in candles]
    vols=[float(c.get('volume') or 0) for c in candles]
    ema9=_ema(closes,9); ema20=_ema(closes,20); ema50=_ema(closes, min(50,len(closes)))
    gains=[]; losses=[]
    for a,b in zip(closes[-15:-1],closes[-14:]):
        d=b-a; gains.append(max(d,0)); losses.append(max(-d,0))
    avg_gain=sum(gains)/14; avg_loss=sum(losses)/14
    rsi=100 if avg_loss==0 else 100-(100/(1+avg_gain/avg_loss))
    ema12=_ema(closes,12); ema26=_ema(closes,26); macd=(ema12-ema26) if ema12 is not None and ema26 is not None else 0
    # MACD signal approximated from the latest close-derived EMA spread series.
    spreads=[]
    for i in range(26,len(closes)+1):
        a=_ema(closes[:i],12); b=_ema(closes[:i],26)
        if a is not None and b is not None: spreads.append(a-b)
    sig=_ema(spreads,9) if len(spreads)>=9 else macd
    typical=[(candles[i]['high']+candles[i]['low']+candles[i]['close'])/3 for i in range(len(candles))]
    totalv=sum(vols[-20:]); vwap=(sum(typical[-20+i]*vols[-20+i] for i in range(20))/totalv) if totalv else closes[-1]
    tr=[]
    for i in range(1,len(candles)):
        tr.append(max(highs[i]-lows[i],abs(highs[i]-closes[i-1]),abs(lows[i]-closes[i-1])))
    atr=sum(tr[-14:])/min(14,len(tr)) if tr else 0
    recent=closes[-20:]; mean=sum(recent)/len(recent); sd=(sum((x-mean)**2 for x in recent)/len(recent))**0.5
    upper=mean+2*sd; lower=mean-2*sd
    last=closes[-1]; prev=closes[-2]
    # Trend quality: EMA stack + VWAP + MACD + recent market structure.
    ema_bull=ema9>ema20>ema50; ema_bear=ema9<ema20<ema50
    hh=highs[-1]>max(highs[-6:-1]); ll=lows[-1]<min(lows[-6:-1])
    trend='BULLISH' if last>vwap and ema_bull and macd>sig and rsi>=50 else 'BEARISH' if last<vwap and ema_bear and macd<sig and rsi<=50 else 'SIDEWAYS'
    breakout='UP' if last>max(highs[-6:-1]) else 'DOWN' if last<min(lows[-6:-1]) else 'NONE'
    # Recent pivot-derived demand/supply areas (approximate zones, not institutional order flow).
    piv_l=[lows[i] for i in range(2,len(lows)-2) if lows[i]<=min(lows[i-2:i+3])]
    piv_h=[highs[i] for i in range(2,len(highs)-2) if highs[i]>=max(highs[i-2:i+3])]
    demand=max((v for v in piv_l if v<=last),default=min(lows[-12:]))
    supply=min((v for v in piv_h if v>=last),default=max(highs[-12:]))
    demand_near=abs(last-demand)<=max(atr*0.45,1); supply_near=abs(supply-last)<=max(atr*0.45,1)
    avgvol=sum(vols[-20:])/20
    return {"ready":True,"last":last,"previous":prev,"ema9":ema9,"ema20":ema20,"ema50":ema50,"ema_bull":ema_bull,"ema_bear":ema_bear,"rsi":rsi,"macd":macd,"macd_signal":sig,"vwap":vwap,"atr":atr,"bb_upper":upper,"bb_lower":lower,"trend":trend,"breakout":breakout,"demand":round(demand,2),"supply":round(supply,2),"demand_near":demand_near,"supply_near":supply_near,"volume":vols[-1],"avg_volume":avgvol,"volume_ratio":(vols[-1]/avgvol if avgvol else 0),"candle_direction":"UP" if last>prev else "DOWN" if last<prev else "FLAT"}

def _bs_price(S,K,T,r,sigma,kind):
    if min(S,K,T,sigma)<=0: return 0
    d1=(math.log(S/K)+(r+0.5*sigma*sigma)*T)/(sigma*math.sqrt(T)); d2=d1-sigma*math.sqrt(T)
    N=lambda x: 0.5*(1+math.erf(x/math.sqrt(2)))
    if kind=='CE': return S*N(d1)-K*math.exp(-r*T)*N(d2)
    return K*math.exp(-r*T)*N(-d2)-S*N(-d1)

def _greeks_iv(premium, spot, strike, expiry, kind):
    days=max((datetime.fromisoformat(expiry).date()-date.today()).days,0); T=max(days/365,1/3650); r=.06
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

def _get_hidden_market_context(k, index_key, spot):
    cached = _state["market_cache"].get(index_key)
    if cached and time.time() - cached["at"] < 60:
        return cached["data"]
    ctx={"ta":{"ready":False},"ta15":{"ready":False},"vix":None,"candles":0,"candles5":[],"candles15":[]}
    try:
        q=k.quote([index_key]).get(index_key,{})
        token=q.get('instrument_token')
        if token:
            end=datetime.now(); start=end-timedelta(days=5)
            candles=k.historical_data(token,start,end,'5minute',continuous=False, oi=False)
            ctx['ta']=_technical_analysis(candles); ctx['candles']=len(candles); ctx['candles5']=_chart_candles(candles,60)
            candles15=k.historical_data(token,start,end,'15minute',continuous=False, oi=False)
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
    market_ctx = _get_hidden_market_context(k, index_key, spot)
    ta = market_ctx.get("ta", {})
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
        greeks=_greeks_iv(ltp,spot,strike,expiry,side)
        item[side]={"symbol":r["tradingsymbol"],"ltp":ltp,"oi":oi,"volume":vol,"doi":doi,
                    "premium_change":round(dp,2) if dp is not None else None,"premium_change_pct":round(pct,2) if pct is not None else None,
                    "buy_qty":buy_qty,"sell_qty":sell_qty,"depth_bias":"BUYERS" if buy_qty>sell_qty else "SELLERS" if sell_qty>buy_qty else "BALANCED", **greeks}
        if side=="CE": top_ce.append((oi,strike,doi))
        else: top_pe.append((oi,strike,doi))
        if prev and pct is not None:
            observations.append({"strike":strike,"side":side,"ltp":ltp,"oi":oi,"doi":doi,"volume":vol,"pct":pct,"dp":dp or 0,"buy_qty":buy_qty,"sell_qty":sell_qty})
        _state["last"][key]={"oi":oi,"ltp":ltp,"at":now}
    maxvol=max((x["volume"] for x in observations),default=1)
    vix=market_ctx.get("vix"); ta15=market_ctx.get("ta15",{})
    trend=ta.get("trend","SIDEWAYS"); trend15=ta15.get("trend","SIDEWAYS")
    multi_bull=trend=="BULLISH" and trend15=="BULLISH"
    multi_bear=trend=="BEARISH" and trend15=="BEARISH"
    fresh_ce=[]; fresh_pe=[]; quick_watch=[]; ranked=[]
    for x in observations:
        if x["ltp"]<=0 or x["pct"] is None: continue
        side=x["side"]
        aligned=(multi_bull and side=="CE") or (multi_bear and side=="PE")
        opposite=(multi_bear and side=="CE") or (multi_bull and side=="PE")
        unwinding=x["doi"] is not None and x["doi"]<0 and x["pct"]>0
        writing=x["doi"] is not None and x["doi"]>0 and x["pct"]<0
        vol_ratio=(x["volume"]/maxvol) if maxvol else 0
        if writing: (fresh_ce if side=="CE" else fresh_pe).append(x)
        # Fast premium move watch: short-covering + strong premium/volume expansion.
        quick=x["pct"]>=0.7 and vol_ratio>=0.45 and (unwinding or (x["pct"]>=1.5 and x["doi"] is not None and x["doi"]<=0))
        if quick: quick_watch.append({**x,"aligned":aligned,"quick_score":int(min(100,35+min(30,x["pct"]*8)+(20 if unwinding else 0)+(15 if aligned else 0)+(10 if vol_ratio>=.65 else 0)))})
        score=0
        if x["pct"]>0: score+=min(20,x["pct"]*4)
        if vol_ratio>=.65: score+=12
        if unwinding: score+=20
        if aligned: score+=25
        if (ta.get("breakout")=="UP" and side=="CE" and trend=="BULLISH") or (ta.get("breakout")=="DOWN" and side=="PE" and trend=="BEARISH"): score+=10
        if ta.get("ready") and ta.get("volume_ratio",0)>=1.3 and ((ta.get("candle_direction")=="UP" and side=="CE") or (ta.get("candle_direction")=="DOWN" and side=="PE")): score+=7
        if x["buy_qty"]>x["sell_qty"]: score+=4
        elif x["sell_qty"]>x["buy_qty"]: score-=5
        if writing: score-=20
        if opposite: score-=25
        if x["pct"]<0.25: score-=12
        greeks=_greeks_iv(x["ltp"],spot,x["strike"],expiry,side); delta=greeks.get("delta")
        if delta is not None and ((side=="CE" and .35<=delta<=.75) or (side=="PE" and -.75<=delta<=-.35)): score+=4
        if greeks.get("iv") is not None and greeks["iv"]>80: score-=8
        if vix is not None and vix>25: score-=5
        x["strength"]=max(0,min(100,int(round(score))))
        x["unwinding"]=unwinding; x["writing"]=writing; x["trend_aligned"]=aligned; x["greeks"]=greeks
        ranked.append(x)
    # Rank fresh writers by OI build, then traded volume.
    fresh_ce=sorted(fresh_ce,key=lambda x:(x["doi"] or 0,x["volume"]),reverse=True)[:3]
    fresh_pe=sorted(fresh_pe,key=lambda x:(x["doi"] or 0,x["volume"]),reverse=True)[:3]
    quick_watch=sorted(quick_watch,key=lambda x:x["quick_score"],reverse=True)[:5]
    best=max(ranked,key=lambda x:x["strength"],default=None)
    # Conservative gating: both 5m and 15m trends must agree; avoid counter-trend trades.
    if best and best["strength"]>=78 and best.get("trend_aligned") and best.get("unwinding") and ((best["side"]=="CE" and multi_bull) or (best["side"]=="PE" and multi_bear)):
        direction_ok=(ta.get("breakout")==("UP" if best["side"]=="CE" else "DOWN") or (best["side"]=="CE" and ta.get("demand_near") and ta.get("candle_direction")=="UP") or (best["side"]=="PE" and ta.get("supply_near") and ta.get("candle_direction")=="DOWN"))
        if direction_ok:
            agent={"action":"BUY CE" if best["side"]=="CE" else "BUY PE","strike":best["strike"],"option":best["side"],"ltp":best["ltp"],"strength":best["strength"],
                   "premium_change":best["dp"],"premium_change_pct":best["pct"],"volume":best["volume"],"doi":best["doi"],
                   "reason":f"5m + 15m trend {trend}/{trend15} aligned; OI unwinding with rising premium; demand/supply and price-action confirmation present.",
                   "risk":"Entry tabhi consider karein jab live price breakout/pullback confirmation de. Premium spike, wide spread ya SL hit par trade avoid/exit karein."}
        else:
            agent={"action":"WAIT – NO TRADE","reason":"Trend aligned hai, lekin fresh price-action confirmation (breakout ya demand/supply reaction) nahi mila.","risk":"Chase na karein; next candle confirmation ka wait karein."}
    else:
        why=[]
        if not (multi_bull or multi_bear): why.append("5m aur 15m trend ek direction me nahi hain")
        if not best or best["strength"]<78: why.append("option momentum/OI confluence kamzor hai")
        if best and not best.get("unwinding"): why.append("premium rise ke saath OI unwinding confirm nahi hui")
        agent={"action":"WAIT – NO TRADE","reason":"; ".join(why) or "Demand/supply ya trend confirmation abhi clear nahi hai.",
               "risk":"No-trade bhi valid signal hai. Pehle 5m/15m trend, index demand/supply reaction aur option OI unwinding + premium-volume rise align hone dein."}
    chain_rows=sorted(grouped.values(),key=lambda x:x["strike"])
    _state["last_updated"]=datetime.now().isoformat(timespec="seconds")
    return {"symbol":symbol,"expiry":expiry,"spot":spot,"atm":atm,"step":step,"visible_strikes":len(chain_rows),"rows":chain_rows,"agent":agent,
            "top_ce_writing":sorted(top_ce,reverse=True)[:3],"top_pe_writing":sorted(top_pe,reverse=True)[:3],"fresh_ce_writing":fresh_ce,"fresh_pe_writing":fresh_pe,"quick_move_watch":quick_watch,"market_context":{"trend_5m":trend,"trend_15m":trend15,"demand":ta.get("demand"),"supply":ta.get("supply"),"demand_near":ta.get("demand_near"),"supply_near":ta.get("supply_near"),"breakout":ta.get("breakout"),"rsi_5m":ta.get("rsi"),"macd_5m":ta.get("macd"),"macd_signal_5m":ta.get("macd_signal"),"ema9_5m":ta.get("ema9"),"ema20_5m":ta.get("ema20"),"ema50_5m":ta.get("ema50"),"vwap_5m":ta.get("vwap"),"atr_5m":ta.get("atr"),"bb_upper_5m":ta.get("bb_upper"),"bb_lower_5m":ta.get("bb_lower"),"volume_ratio_5m":ta.get("volume_ratio"),"india_vix":vix},"candles":{"5m":market_ctx.get("candles5",[]),"15m":market_ctx.get("candles15",[])},"updated":_state["last_updated"],
            "analysis_status":{"candles_loaded":market_ctx.get("candles",0),"indicators_ready":bool(ta.get("ready")),"india_vix_available":bool(vix),"greeks_iv_calculated":sum(1 for row in grouped.values() for side in ("CE","PE") if row.get(side) and row[side].get("iv") is not None)},
            "note":"Only ATM ±15 strikes are shown. Candlestick charts and 5m indicator summaries are displayed when available. Greeks/IV are model estimates. Writing is inferred, not confirmed. Strength is not probability or guaranteed accuracy. First poll is baseline. Fresh writing/quick-move watch starts only after at least two polls. Highest total OI and fresh writing are shown separately. Trend and demand/supply zones are technical estimates, not guaranteed institutional levels."}


@app.post("/api/logout")
def logout():
    _state["access_token"] = None
    _state["user"] = None
    _state["last"] = {}
    return {"ok": True}


HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#111827"><link rel="manifest" href="/manifest.json"><title>NIFTY SENSEX WRITING PRO</title>
<style>
:root{--bg:#090f1f;--panel:#141e35;--panel2:#1b2947;--line:#2d4168;--text:#f4f7ff;--muted:#a8b6d4;--green:#36e0a1;--red:#ff647c;--cyan:#49d8ff;--gold:#ffd166;--purple:#b99aff}*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at top left,#182c53 0,#090f1f 48%);color:var(--text);font:14px system-ui,Arial}header{padding:18px 15px;background:linear-gradient(110deg,#172d55,#34205c,#123d56);border-bottom:1px solid #40547b;position:sticky;top:0;z-index:4}h1{font-size:20px;margin:0 0 4px;letter-spacing:.3px}small,.muted{color:var(--muted)}main{padding:13px;max-width:1100px;margin:auto}.bar{display:flex;gap:9px;flex-wrap:wrap;margin:11px 0;align-items:center}.bar select{flex:1;min-width:120px}button,select{background:#24385e;color:white;border:1px solid #536b99;border-radius:10px;padding:11px;font-size:14px}button{cursor:pointer}.primary{background:linear-gradient(110deg,#087fc4,#7048d7);border:0;font-weight:700}.pill{padding:7px 10px;border-radius:20px;background:#25385c}.agent{border:1px solid #45608b;border-radius:18px;padding:17px;background:linear-gradient(135deg,#18365a,#35245e 65%,#153b50);margin:14px 0;box-shadow:0 10px 30px #0005}.agent.wait{background:linear-gradient(135deg,#3c321b,#28233a);border-color:#927b3d}.agent.go{background:linear-gradient(135deg,#104b43,#17365a);border-color:#32c99a}.signal{font-size:27px;font-weight:900;margin:8px 0}.green{color:var(--green)}.yellow{color:var(--gold)}.muted{line-height:1.5}.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}.mini{background:linear-gradient(145deg,#1a2a49,#111b31);border:1px solid var(--line);border-radius:13px;padding:12px}.mini span{display:block;color:var(--muted);font-size:12px}.mini strong{display:block;font-size:19px;margin-top:4px}.section{font-weight:800;margin:20px 0 9px;font-size:16px}.tablewrap{overflow:auto;border:1px solid var(--line);border-radius:12px}table{border-collapse:collapse;width:100%;min-width:420px;background:#101a30}th,td{padding:9px 7px;border-bottom:1px solid #26395e;text-align:center;white-space:nowrap}th{background:#24375c;color:#eaf2ff;position:sticky;top:0}.ce{color:#ff9bad}.pe{color:#65edbd}.atm{background:#263b62;font-weight:900}.writer{display:flex;gap:8px;flex-wrap:wrap}.tag{background:#27385a;border:1px solid #425b88;padding:9px 11px;border-radius:10px}.writegrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.writecard{border-radius:14px;padding:13px;border:1px solid;font-size:13px;line-height:1.6}.writecard.cecard{background:linear-gradient(145deg,#421d31,#25182b);border-color:#ff647c}.writecard.pecard{background:linear-gradient(145deg,#123d39,#142b35);border-color:#36e0a1}.writecard h3{margin:0 0 8px;font-size:15px}.writeitem{padding:8px 0;border-top:1px solid #ffffff25}.writeitem b{font-size:15px}.empty{opacity:.75}.chartbox{background:linear-gradient(145deg,#142440,#10192d);border:1px solid var(--line);border-radius:14px;padding:10px;margin:9px 0}.chartbox canvas{width:100%;height:230px;display:block}.charttitle{font-weight:800;margin:2px 0 8px}.metricgrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}.metric{background:#1b2947;border:1px solid #34496e;border-radius:10px;padding:9px}.metric span{display:block;color:var(--muted);font-size:11px}.metric b{font-size:16px}.greektable{width:100%;min-width:0}.greektable th,.greektable td{padding:8px 4px;font-size:12px}.chartlegend{color:var(--muted);font-size:11px;margin-top:5px}
.notice{background:#342c1c;border:1px solid #8a7138;color:#ffe6a3;border-radius:12px;padding:12px;line-height:1.55;margin-top:16px}.foot{font-size:12px;color:var(--muted);margin:12px 0}@media(min-width:650px){.grid{grid-template-columns:repeat(4,minmax(0,1fr))}}
</style></head><body><header><h1>⚡ NIFTY SENSEX WRITING PRO</h1><small>BUY-ONLY Options Agent • Zerodha Kite Connect</small></header><main>
<div class="bar"><button class="primary" onclick="connect()">🔐 Connect Zerodha</button><span id="login" class="pill">Checking login…</span></div>
<div class="bar"><select id="symbol" onchange="loadChain()"><option>NIFTY</option><option>SENSEX</option></select><button class="primary" onclick="loadChain()">↻ Refresh Live Data</button><button onclick="installApp()">＋ Install App</button></div>
<div id="agent" class="agent wait"><small>🤖 BUY-ONLY MARKET AGENT</small><div class="signal yellow">WAIT – NO TRADE</div><div>Live data load hone ka intezar hai.</div></div>
<div class="grid"><div class="mini"><span>INDEX SPOT</span><strong id="spot">—</strong></div><div class="mini"><span>ATM STRIKE</span><strong id="atm">—</strong></div><div class="mini"><span>CURRENT EXPIRY</span><strong id="expiry">—</strong></div><div class="mini"><span>VISIBLE STRIKES</span><strong id="count">31</strong></div></div>
<div id="status" class="muted" style="margin:12px 0">Connect Zerodha to load market data.</div>
<div class="section">📌 Highest Total OI Concentration (Top 3) — यह कुल जमा OI है, आज की fresh writing नहीं</div><div class="writer"><div class="tag">CE OI: <b id="cewriters">—</b></div><div class="tag">PE OI: <b id="pewriters">—</b></div></div>
<div class="section">🧭 Trend & Demand / Supply (Hidden candle scan)</div><div class="writer"><div class="tag" id="trend5">5m: —</div><div class="tag" id="trend15">15m: —</div><div class="tag" id="demand">Demand: —</div><div class="tag" id="supply">Supply: —</div></div><div class="section">📈 Live Candlestick Charts</div><div class="chartbox"><div class="charttitle">NIFTY / SENSEX · 5 मिनट</div><canvas id="chart5" width="900" height="300"></canvas><div class="chartlegend">Green = bullish candle · Red = bearish candle · Latest 60 available candles</div></div><div class="chartbox"><div class="charttitle">NIFTY / SENSEX · 15 मिनट</div><canvas id="chart15" width="900" height="300"></canvas><div class="chartlegend">OHLC candle view from Zerodha historical data</div></div><div class="section">🧮 Indicator Summary (5m)</div><div class="metricgrid"><div class="metric"><span>RSI (14)</span><b id="rsi">—</b></div><div class="metric"><span>MACD / Signal</span><b id="macd">—</b></div><div class="metric"><span>EMA 9 / 20 / 50</span><b id="emas">—</b></div><div class="metric"><span>VWAP</span><b id="vwap">—</b></div><div class="metric"><span>ATR (14)</span><b id="atr">—</b></div><div class="metric"><span>India VIX</span><b id="vix">—</b></div></div><div class="section">⚙️ ATM Option Greeks & IV (Model Estimate)</div><div class="tablewrap"><table class="greektable"><thead><tr><th>Side</th><th>Premium</th><th>Delta</th><th>Gamma</th><th>Theta</th><th>Vega</th><th>IV %</th></tr></thead><tbody id="greeksbody"><tr><td colspan="7">Data loading…</td></tr></tbody></table></div><div class="section">🚨 सबसे ज्यादा Fresh Option Writing — अलग निगरानी</div><div class="muted">यहाँ उन strikes को दिखाया जाएगा जहाँ पिछले दो live polls के बीच OI बढ़ा और premium गिरा।</div><div class="writegrid" style="margin-top:9px"><div class="writecard cecard"><h3>🔴 CALL WRITING (CE)</h3><div id="freshce">डेटा का इंतजार…</div></div><div class="writecard pecard"><h3>🟢 PUT WRITING (PE)</h3><div id="freshpe">डेटा का इंतजार…</div></div></div><div class="section">🚀 Quick Premium Rise Watch (संभावित, guaranteed नहीं)</div><div id="quickwatch" class="writer"><span class="tag">—</span></div><div class="section">📊 Option Chain — ATM ± 15 Strikes Only</div><div class="tablewrap"><table><thead><tr><th>CE LTP</th><th>CE OI</th><th>CE ΔOI*</th><th>STRIKE</th><th>PE ΔOI*</th><th>PE OI</th><th>PE LTP</th></tr></thead><tbody id="tbody"><tr><td colspan="7">No data yet</td></tr></tbody></table></div>
<div class="foot">* ΔOI is change since this server's previous poll, not official day change. First refresh establishes baseline.</div>
<div class="notice"><b>⚠️ Risk & data note:</b> BUY CE / BUY PE / WAIT only. Signal strength is a rule-based score, not 90–95% accuracy or probability of profit. Option writing is inferred from OI, premium and volume; it is not confirmed trader identity. Zerodha quote/depth availability and market hours affect results. Dashboard does not place orders. Check chart, liquidity and stop-loss before any trade.</div>
</main><script>
let deferredPrompt=null;window.addEventListener('beforeinstallprompt',e=>{e.preventDefault();deferredPrompt=e});function connect(){location.href='/login'}
async function loadStatus(){try{let s=await(await fetch('/api/status')).json();document.getElementById('login').textContent=s.logged_in?'Zerodha connected: '+(s.user||'OK'):'Not connected';if(s.logged_in)loadChain()}catch(e){document.getElementById('login').textContent='Server not ready'}}
function drawCandles(id, candles){const c=document.getElementById(id),ctx=c.getContext('2d');ctx.clearRect(0,0,c.width,c.height);if(!candles||candles.length<2){ctx.fillStyle='#a8b6d4';ctx.font='16px system-ui';ctx.fillText('Candlestick data unavailable',20,40);return}const pad=35,w=c.width-pad*2,h=c.height-45,hi=Math.max(...candles.map(x=>x.high)),lo=Math.min(...candles.map(x=>x.low)),range=(hi-lo)||1;ctx.strokeStyle='#34496e';ctx.lineWidth=1;for(let j=0;j<5;j++){let y=12+j*h/4;ctx.beginPath();ctx.moveTo(pad,y);ctx.lineTo(c.width-pad,y);ctx.stroke();ctx.fillStyle='#a8b6d4';ctx.font='11px system-ui';ctx.fillText((hi-j*range/4).toFixed(1),2,y+4)}const slot=w/candles.length,bw=Math.max(3,slot*.58);candles.forEach((x,i)=>{let xx=pad+i*slot+slot/2,yo=12+(hi-x.open)/range*h,yc=12+(hi-x.close)/range*h,yh=12+(hi-x.high)/range*h,yl=12+(hi-x.low)/range*h;let up=x.close>=x.open;ctx.strokeStyle=up?'#36e0a1':'#ff647c';ctx.fillStyle=ctx.strokeStyle;ctx.beginPath();ctx.moveTo(xx,yh);ctx.lineTo(xx,yl);ctx.stroke();ctx.fillRect(xx-bw/2,Math.min(yo,yc),bw,Math.max(1,Math.abs(yc-yo)))})}
function setText(id,v){document.getElementById(id).textContent=(v===null||v===undefined)?'—':fmt(v)}
async function loadChain(){let sym=document.getElementById('symbol').value;document.getElementById('status').textContent='Fetching live index and option quotes…';try{let res=await fetch('/api/chain?symbol='+sym),d=await res.json();if(!res.ok)throw Error(d.detail||'Could not load option chain');document.getElementById('spot').textContent=d.spot?fmt(d.spot):'—';document.getElementById('atm').textContent=fmt(d.atm);document.getElementById('expiry').textContent=d.expiry;document.getElementById('count').textContent=d.visible_strikes;document.getElementById('cewriters').textContent=(d.top_ce_writing||[]).map(x=>fmt(x[1])).join(', ')||'—';document.getElementById('pewriters').textContent=(d.top_pe_writing||[]).map(x=>fmt(x[1])).join(', ')||'—';let mc=d.market_context||{};document.getElementById('trend5').textContent='5m Trend: '+(mc.trend_5m||'—');document.getElementById('trend15').textContent='15m Trend: '+(mc.trend_15m||'—');document.getElementById('demand').textContent='Demand: '+fmt(mc.demand);document.getElementById('supply').textContent='Supply: '+fmt(mc.supply);drawCandles('chart5',d.candles?.['5m']||[]);drawCandles('chart15',d.candles?.['15m']||[]);setText('rsi',mc.rsi_5m);setText('vwap',mc.vwap_5m);setText('atr',mc.atr_5m);setText('vix',mc.india_vix);document.getElementById('macd').textContent=(mc.macd_5m==null?'—':fmt(mc.macd_5m)+' / '+fmt(mc.macd_signal_5m));document.getElementById('emas').textContent=mc.ema9_5m==null?'—':fmt(mc.ema9_5m)+' / '+fmt(mc.ema20_5m)+' / '+fmt(mc.ema50_5m);let atmrow=(d.rows||[]).find(r=>Number(r.strike)===Number(d.atm));let gr=[];for(let side of ['CE','PE']){let o=atmrow?.[side];if(o)gr.push(`<tr><td class="${side==='CE'?'ce':'pe'}"><b>${side}</b></td><td>${fmt(o.ltp)}</td><td>${fmt(o.delta)}</td><td>${fmt(o.gamma)}</td><td>${fmt(o.theta)}</td><td>${fmt(o.vega)}</td><td>${fmt(o.iv)}</td></tr>`)}document.getElementById('greeksbody').innerHTML=gr.join('')||'<tr><td colspan="7">ATM Greeks/IV unavailable</td></tr>';const writeHtml=(arr)=>arr.length?arr.map((x,i)=>`<div class="writeitem"><b>${i+1}. ${fmt(x.strike)} CE/PE</b><br>OI बढ़ा: +${fmt(x.doi)}<br>Premium: ₹${fmt(x.ltp)} (${fmt(x.pct)}%)<br>Volume: ${fmt(x.volume)}</div>`).join(''):'<div class="empty">अभी fresh writing confirm नहीं हुई। दो या अधिक polls के बाद data देखें।</div>';document.getElementById('freshce').innerHTML=writeHtml(d.fresh_ce_writing||[]);document.getElementById('freshpe').innerHTML=writeHtml(d.fresh_pe_writing||[]);document.getElementById('quickwatch').innerHTML=(d.quick_move_watch||[]).map(x=>`<span class="tag">${x.side} ${fmt(x.strike)} · +${fmt(x.pct)}% · Score ${x.quick_score}</span>`).join('')||'<span class="tag">No strong setup</span>';let a=d.agent||{},box=document.getElementById('agent');if(a.action==='BUY CE'||a.action==='BUY PE'){box.className='agent go';box.innerHTML=`<small>🤖 BUY-ONLY AGENT • ${sym}</small><div class="signal green">🟢 ${a.action} — ${fmt(a.strike)}</div><div>Current Premium: <b>₹${fmt(a.ltp)}</b> &nbsp; | &nbsp; Strength: <b>${a.strength}/100</b></div><p>Premium change: +₹${fmt(a.premium_change)} (${fmt(a.premium_change_pct)}%) · Volume: ${fmt(a.volume)}</p><p>${a.reason}</p><p class="muted">${a.risk}</p>`}else{box.className='agent wait';box.innerHTML=`<small>🤖 BUY-ONLY AGENT • ${sym}</small><div class="signal yellow">⏸ WAIT – NO TRADE</div><p>${a.reason||'No confirmed setup.'}</p><p class="muted">${a.risk||''}</p>`}document.getElementById('tbody').innerHTML=d.rows.map(r=>`<tr class="${Number(r.strike)===Number(d.atm)?'atm':''}"><td class="ce">${fmt(r.CE?.ltp)}</td><td>${fmt(r.CE?.oi)}</td><td>${fmt(r.CE?.doi)}</td><td><b>${fmt(r.strike)}</b></td><td>${fmt(r.PE?.doi)}</td><td>${fmt(r.PE?.oi)}</td><td class="pe">${fmt(r.PE?.ltp)}</td></tr>`).join('');document.getElementById('status').textContent=`${sym} • ${d.expiry} • ${d.visible_strikes} strikes • Charts: ${d.candles?.['5m']?.length||0} 5m / ${d.candles?.['15m']?.length||0} 15m • Greeks/IV: ${d.analysis_status?.greeks_iv_calculated||0} • India VIX: ${d.analysis_status?.india_vix_available?'OK':'Unavailable'} • Updated ${new Date(d.updated).toLocaleTimeString()} • ${d.note}`}catch(e){document.getElementById('status').textContent=e.message}}
function fmt(v){return v===null||v===undefined?'—':Number(v).toLocaleString('en-IN',{maximumFractionDigits:2})}async function installApp(){if(deferredPrompt){deferredPrompt.prompt();deferredPrompt=null}else alert('Chrome menu (⋮) → Add to Home screen / Install app')}
loadStatus();setInterval(()=>{if(document.getElementById('login').textContent.startsWith('Zerodha connected'))loadChain()},15000);
</script></body></html>"""

@app.get("/manifest.json")
def manifest():
    return JSONResponse({"name": "NIFTY SENSEX WRITING PRO", "short_name": "Writing Pro", "start_url": "/", "display": "standalone", "background_color": "#071426", "theme_color": "#071426", "icons": []})
