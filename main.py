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
    # Basic last-candle pattern recognition used internally by the agent.
    c0, c1 = candles[-2], candles[-1]
    o0,h0,l0,cl0 = [float(c0[k]) for k in ('open','high','low','close')]
    o1,h1,l1,cl1 = [float(c1[k]) for k in ('open','high','low','close')]
    body=abs(cl1-o1); candle_range=max(h1-l1,1e-9); upper_wick=h1-max(o1,cl1); lower_wick=min(o1,cl1)-l1
    if cl1>o1 and cl0<o0 and o1<=cl0 and cl1>=o0: candle_pattern='BULLISH ENGULFING'
    elif cl1<o1 and cl0>o0 and o1>=cl0 and cl1<=o0: candle_pattern='BEARISH ENGULFING'
    elif body/candle_range<0.10: candle_pattern='DOJI / INDECISION'
    elif lower_wick>=body*2 and upper_wick<=body*0.8: candle_pattern='HAMMER-LIKE REJECTION'
    elif upper_wick>=body*2 and lower_wick<=body*0.8: candle_pattern='SHOOTING-STAR-LIKE REJECTION'
    else: candle_pattern='BULLISH CANDLE' if cl1>o1 else 'BEARISH CANDLE' if cl1<o1 else 'NEUTRAL CANDLE'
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
    return {"ready":True,"last":last,"previous":prev,"ema9":ema9,"ema20":ema20,"ema50":ema50,"ema_bull":ema_bull,"ema_bear":ema_bear,"rsi":rsi,"macd":macd,"macd_signal":sig,"vwap":vwap,"atr":atr,"bb_upper":upper,"bb_lower":lower,"trend":trend,"breakout":breakout,"demand":round(demand,2),"supply":round(supply,2),"demand_near":demand_near,"supply_near":supply_near,"volume":vols[-1],"avg_volume":avgvol,"volume_ratio":(vols[-1]/avgvol if avgvol else 0),"candle_direction":"UP" if last>prev else "DOWN" if last<prev else "FLAT","candle_pattern":candle_pattern}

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
    # Independent option-side signals. Writing/unwinding is inferred from changes
    # between quote polls; the first poll is only a baseline.
    for x in observations:
        if x["ltp"]<=0 or x["pct"] is None: continue
        side=x["side"]
        aligned=(multi_bull and side=="CE") or (multi_bear and side=="PE")
        opposite=(multi_bear and side=="CE") or (multi_bull and side=="PE")
        unwinding=x["doi"] is not None and x["doi"]<0 and x["pct"]>0
        writing=x["doi"] is not None and x["doi"]>0 and x["pct"]<=0.15
        vol_ratio=(x["volume"]/maxvol) if maxvol else 0
        oi_base=max(x["oi"]-(x["doi"] or 0),1)
        doi_pct=abs(x["doi"] or 0)/oi_base*100
        x["doi_pct"]=round(doi_pct,3)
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

    # Agent 1: independent index direction / price-action reader.
    if multi_bull and (ta.get("breakout")=="UP" or ta.get("candle_direction")=="UP"):
        agent1_side="CE"; agent1_reason="5m/15m bullish trend and price action agree."
    elif multi_bear and (ta.get("breakout")=="DOWN" or ta.get("candle_direction")=="DOWN"):
        agent1_side="PE"; agent1_reason="5m/15m bearish trend and price action agree."
    else:
        agent1_side=None; agent1_reason="5m/15m trend or price-action confirmation is mixed."

    # Agent 2: independent option premium + volume + market-depth confirmation.
    def momentum_candidate(x):
        if not x: return False
        return bool(x.get("pct") is not None and x["pct"]>=0.35 and x.get("volume",0)>0 and
                    (x.get("unwinding") or (x.get("doi") is not None and x["doi"]<=0)) and
                    x.get("buy_qty",0)>=x.get("sell_qty",0)*0.75)
    ce_mom=best_ce if momentum_candidate(best_ce) else None
    pe_mom=best_pe if momentum_candidate(best_pe) else None
    if ce_mom and (not pe_mom or ce_mom["strength"]>=pe_mom["strength"]+5):
        agent2_side="CE"; agent2_reason=f"CE premium +{ce_mom['pct']}% with volume/depth support and OI not building."
    elif pe_mom and (not ce_mom or pe_mom["strength"]>=ce_mom["strength"]+5):
        agent2_side="PE"; agent2_reason=f"PE premium +{pe_mom['pct']}% with volume/depth support and OI not building."
    else:
        agent2_side=None; agent2_reason="CE/PE premium momentum is not clearly separated with volume and OI confirmation."

    # Agent 3: both-side writing/unwinding specialist.
    ce_unwinds=sorted([x for x in ranked if x["side"]=="CE" and x.get("unwinding")],key=lambda x:x["unwind_score"],reverse=True)
    pe_unwinds=sorted([x for x in ranked if x["side"]=="PE" and x.get("unwinding")],key=lambda x:x["unwind_score"],reverse=True)
    ce_write_pressure=sum(x.get("writing_score",0) for x in ranked if x["side"]=="CE")
    pe_write_pressure=sum(x.get("writing_score",0) for x in ranked if x["side"]=="PE")
    ce_unwind_pressure=sum(x.get("unwind_score",0) for x in ce_unwinds)
    pe_unwind_pressure=sum(x.get("unwind_score",0) for x in pe_unwinds)
    expiry_date=date.fromisoformat(expiry)
    expiry_weekday=expiry_date.strftime("%A")
    expiry_focus=(expiry_date==date.today())
    expected_expiry_day="Tuesday" if symbol=="NIFTY" else "Thursday"
    expiry_schedule_note=("Expected weekday matches" if expiry_weekday==expected_expiry_day else f"Actual Zerodha expiry is {expiry_weekday}; using exchange instrument calendar")
    expiry_edge=1.05 if expiry_focus else 1.10
    if ce_unwinds and ce_unwind_pressure>pe_unwind_pressure*expiry_edge:
        agent3_side="CE"; agent3_reason=f"Call-side short covering/unwinding is stronger; top CE unwinding strike {ce_unwinds[0]['strike']}."
    elif pe_unwinds and pe_unwind_pressure>ce_unwind_pressure*expiry_edge:
        agent3_side="PE"; agent3_reason=f"Put-side short covering/unwinding is stronger; top PE unwinding strike {pe_unwinds[0]['strike']}."
    else:
        agent3_side=None; agent3_reason="CE vs PE writing/unwinding pressure has no clear confirmed winner yet."

    # Expiry-day mode increases visibility/weight of writing data, but does not bypass confirmation.
    consensus=[agent1_side,agent2_side,agent3_side]
    agreed=consensus[0] if consensus[0] and consensus.count(consensus[0])==3 else None
    selected_option=best_ce if agreed=="CE" else best_pe if agreed=="PE" else None
    if agreed and selected_option and selected_option.get("strength",0)>=55:
        agent={"action":"BUY CE" if agreed=="CE" else "BUY PE","strike":selected_option["strike"],"option":agreed,"ltp":selected_option["ltp"],"strength":selected_option["strength"],
               "premium_change":selected_option["dp"],"premium_change_pct":selected_option["pct"],"volume":selected_option["volume"],"doi":selected_option["doi"],
               "reason":"तीनों Agents एक ही दिशा पर सहमत हैं। " + agent3_reason,
               "risk":"BUY-only analysis. Levels are indicative premium-based risk levels; verify live spread/liquidity before entry. No guaranteed move.",
               "entry":round(float(selected_option["ltp"]),2),
               "stop_loss":round(float(selected_option["ltp"])*0.80,2),
               "target1":round(float(selected_option["ltp"])*1.30,2),
               "target2":round(float(selected_option["ltp"])*1.50,2),
               "risk_model":"Indicative plan: 20% premium stop; targets +30% and +50%. Recalculate from live fill; not a guaranteed technical level."}
    else:
        agent={"action":"WAIT – NO TRADE","reason":"तीनों Agents की एक ही दिशा में सहमति और पर्याप्त option confirmation अभी नहीं मिला।",
               "risk":"किसी एक Agent के signal पर trade न लें। Premium, volume, OI unwinding aur index price-action ka dobara confirmation wait karein."}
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
        "agent1":{"name":"Market Direction Agent","side":agent1_side or "WAIT","reason":agent1_reason},
        "agent2":{"name":"Premium Momentum Agent","side":agent2_side or "WAIT","reason":agent2_reason},
        "agent3":{"name":"CE/PE Writing Specialist","side":agent3_side or "WAIT","reason":agent3_reason,
                  "top_call_writing":[{"strike":x["strike"],"oi_change":x["doi"],"premium_change_pct":x["pct"],"strength":x["writing_score"]} for x in fresh_ce],
                  "top_put_writing":[{"strike":x["strike"],"oi_change":x["doi"],"premium_change_pct":x["pct"],"strength":x["writing_score"]} for x in fresh_pe],
                  "top_call_unwinding":[{"strike":x["strike"],"oi_change":x["doi"],"premium_change_pct":x["pct"],"strength":x["unwind_score"]} for x in ce_unwinds[:3]],
                  "top_put_unwinding":[{"strike":x["strike"],"oi_change":x["doi"],"premium_change_pct":x["pct"],"strength":x["unwind_score"]} for x in pe_unwinds[:3]],
                  "call_writing_pressure":ce_write_pressure,"put_writing_pressure":pe_write_pressure,
                  "call_unwinding_pressure":ce_unwind_pressure,"put_unwinding_pressure":pe_unwind_pressure},
        "consensus":"BUY CE" if agreed=="CE" else "BUY PE" if agreed=="PE" else "WAIT – NO TRADE",
        "expiry_focus":expiry_focus,"expiry_weekday":expiry_weekday,"expiry_schedule_note":expiry_schedule_note}
    agent["details"] = [
        f"Agent 1 – Market Direction: {agent1_side or 'WAIT'}; {agent1_reason}",
        f"Agent 2 – Premium Momentum: {agent2_side or 'WAIT'}; {agent2_reason}",
        f"Agent 3 – CE/PE Writing: {agent3_side or 'WAIT'}; {agent3_reason}",
        f"Expiry analysis: {expiry_weekday}; expiry-day special focus {'ON' if expiry_focus else 'OFF'}. {expiry_schedule_note}. App uses the actual nearest expiry date from Zerodha instruments.",
        f"Top fresh Call Writing strikes: {[(x['strike'],x['writing_score']) for x in fresh_ce] or 'not confirmed yet'}; Top fresh Put Writing strikes: {[(x['strike'],x['writing_score']) for x in fresh_pe] or 'not confirmed yet'}.",
        f"Top Call Unwinding: {[(x['strike'],x['unwind_score']) for x in ce_unwinds[:3]] or 'not confirmed yet'}; Top Put Unwinding: {[(x['strike'],x['unwind_score']) for x in pe_unwinds[:3]] or 'not confirmed yet'}.",
        f"Writing pressure: CE {ce_write_pressure}; PE {pe_write_pressure}. Unwinding pressure: CE {ce_unwind_pressure}; PE {pe_unwind_pressure}.",
        f"5m trend: {trend}; 15m trend: {trend15}; demand {ta.get('demand','N/A')}; supply {ta.get('supply','N/A')}; breakout {ta.get('breakout','N/A')}.",
        f"RSI {round(ta.get('rsi'),2) if ta.get('rsi') is not None else 'N/A'}; MACD vs signal {'bullish' if ta.get('macd') is not None and ta.get('macd_signal') is not None and ta.get('macd')>ta.get('macd_signal') else 'bearish/neutral'}; VWAP {'above' if ta.get('last') and ta.get('vwap') and ta.get('last')>ta.get('vwap') else 'below/unknown'}; candle 5m {ta.get('candle_pattern','N/A')}; 15m {ta15.get('candle_pattern','N/A')}; India VIX {round(vix,2) if vix is not None else 'unavailable'}.",
        f"Full current-expiry option chain scanned: {len(grouped)} strikes. OI changes are measured between server polls; first poll is baseline.",
        (f"Selected {selected_option['side']} {selected_option['strike']}: premium {selected_option['ltp']}, change {selected_option['pct']}%, OI change {selected_option['doi']}, volume {selected_option['volume']}." if selected_option and agreed else "No BUY recommendation: all three agents did not agree or option strength was insufficient.")
    ]
    agent["scanned_strikes"]=len(grouped); agent["displayed_strikes"]=len(visible_strikes)
    chain_rows=[row for row in all_chain_rows if row["strike"] in visible_strikes]
    _state["last_updated"]=datetime.now().isoformat(timespec="seconds")
    return {"symbol":symbol,"expiry":expiry,"spot":spot,"atm":atm,"step":step,"visible_strikes":len(chain_rows),"rows":chain_rows,"agent":agent,
            "top_ce_writing":sorted(top_ce,reverse=True)[:3],"top_pe_writing":sorted(top_pe,reverse=True)[:3],"fresh_ce_writing":fresh_ce,"fresh_pe_writing":fresh_pe,"quick_move_watch":quick_watch,
            "writing_summary":{"call_pressure":ce_write_pressure,"put_pressure":pe_write_pressure,"call_unwinding":ce_unwind_pressure,"put_unwinding":pe_unwind_pressure,"expiry_focus":expiry_focus,"expiry_weekday":expiry_weekday,"expiry_schedule_note":expiry_schedule_note},
            "market_context":{"trend_5m":trend,"trend_15m":trend15,"demand":ta.get("demand"),"supply":ta.get("supply"),"demand_near":ta.get("demand_near"),"supply_near":ta.get("supply_near"),"breakout":ta.get("breakout"),"rsi_5m":ta.get("rsi"),"macd_5m":ta.get("macd"),"macd_signal_5m":ta.get("macd_signal"),"ema9_5m":ta.get("ema9"),"ema20_5m":ta.get("ema20"),"ema50_5m":ta.get("ema50"),"vwap_5m":ta.get("vwap"),"atr_5m":ta.get("atr"),"bb_upper_5m":ta.get("bb_upper"),"bb_lower_5m":ta.get("bb_lower"),"volume_ratio_5m":ta.get("volume_ratio"),"india_vix":vix},
            "candles":{"5m":market_ctx.get("candles5",[]),"15m":market_ctx.get("candles15",[])},"updated":_state["last_updated"],
            "analysis_status":{"candles_loaded":market_ctx.get("candles",0),"indicators_ready":bool(ta.get("ready")),"india_vix_available":bool(vix),"greeks_iv_calculated":sum(1 for row in grouped.values() for side in ("CE","PE") if row.get(side) and row[side].get("iv") is not None)},
            "note":"Three independent rule-based agents analyze hidden index/option data. Final BUY requires unanimous CE/PE agreement. Writing/unwinding is inferred from changes between quote polls, not confirmed exchange classification; premium rise also requires price/volume confirmation. Strength is not probability or guaranteed accuracy. No orders are placed."}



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
<div class="bar"><select id="symbol" onchange="loadChain()"><option>NIFTY</option><option>SENSEX</option></select><button class="primary" onclick="loadChain()">↻ Refresh</button><button onclick="installApp()">＋ Install App</button></div>
<div class="spotbox"><div class="tile"><span>LIVE INDEX PRICE</span><b id="spot">—</b></div><div class="tile"><span>ATM STRIKE PRICE</span><b id="atm">—</b></div></div>
<div class="section">📍 केवल ATM के 5 ऊपर और 5 नीचे Strike</div><div class="muted">CE और PE का मौजूदा premium दिखेगा। बाकी पूरा डेटा Agent अंदर analyse करेगा।</div>
<div class="tablewrap"><table><thead><tr><th>STRIKE</th><th>CE PREMIUM</th><th>PE PREMIUM</th></tr></thead><tbody id="strikes"><tr><td colspan="3">Zerodha data का इंतजार…</td></tr></tbody></table></div>
<div class="legend">रंग: 🔴 Writing बन रही है · 🟢 Writing कटने/Unwinding के संकेत · ⚪ स्पष्ट संकेत नहीं</div><div class="section">🤖 तीनों Agents की सहमति और सलाह</div><div id="agent" class="agent"><small>BUY-ONLY MARKET AGENT</small><div class="signal yellow">WAIT – NO TRADE</div><p>Live data का इंतजार है।</p></div>
<div id="status" class="status">Zerodha से connect करें।</div>
<div class="notice">महत्वपूर्ण: Agent सभी उपलब्ध current-expiry strikes और hidden market data scan करता है। Screen पर spot, ATM ±5 strikes और CE/PE premiums दिखते हैं। तीन Agents की unanimous सहमति के बिना BUY नहीं दिखेगा। OI writing/unwinding अनुमान है, पक्का exchange classification नहीं। Greeks/IV model estimates हैं। Strength score profit की probability या accuracy नहीं है। यह dashboard order place नहीं करता।</div>
</main><script>
let deferredPrompt=null;window.addEventListener('beforeinstallprompt',e=>{e.preventDefault();deferredPrompt=e});function connect(){location.href='/login'}
async function loadStatus(){try{let s=await(await fetch('/api/status')).json();document.getElementById('login').textContent=s.logged_in?'Zerodha connected: '+(s.user||'OK'):'Not connected';if(s.logged_in)loadChain()}catch(e){document.getElementById('login').textContent='Server not ready'}}
function fmt(v){return v===null||v===undefined?'—':Number(v).toLocaleString('en-IN',{maximumFractionDigits:2})}
function safe(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function loadChain(){let sym=document.getElementById('symbol').value;document.getElementById('status').textContent='Agent full option-chain + trend + indicators scan कर रहा है…';try{let res=await fetch('/api/chain?symbol='+sym),d=await res.json();if(!res.ok)throw Error(d.detail||'Live data load नहीं हुआ');document.getElementById('spot').textContent=fmt(d.spot);document.getElementById('atm').textContent=fmt(d.atm);let rows=d.rows||[];document.getElementById('strikes').innerHTML=rows.map(r=>{let ce=r.CE||{},pe=r.PE||{};let cls=o=>o.signal_color==='red'?'premium-red':o.signal_color==='green'?'premium-green':'premium-neutral';return `<tr class="${Number(r.strike)===Number(d.atm)?'atm':''}"><td><b>${fmt(r.strike)}</b></td><td><span class="${cls(ce)}">₹${fmt(ce.ltp)}</span></td><td><span class="${cls(pe)}">₹${fmt(pe.ltp)}</span></td></tr>`}).join('')||'<tr><td colspan="3">Strike data unavailable</td></tr>';
let a=d.agent||{},box=document.getElementById('agent');let buy=a.action==='BUY CE'||a.action==='BUY PE';let mc=d.market_context||{};let trend=mc.trend_5m||'UNCERTAIN';let trend15=mc.trend_15m||'UNCERTAIN';box.className='agent'+(buy?' go':'');box.innerHTML=`<small>BUY-ONLY SIGNAL · ${sym} · ${safe(d.expiry||'')}</small><div class="signal ${buy?'green':'yellow'}">${buy?'🟢':'⏸'} ${safe(a.action||'WAIT – NO TRADE')}</div>${buy?`<p><b>Option:</b> ${fmt(a.strike)} ${safe(a.option||'')} &nbsp; <b>Entry premium:</b> ₹${fmt(a.entry??a.ltp)}</p><div class="spotbox"><div class="tile"><span>STOP LOSS</span><b>₹${fmt(a.stop_loss)}</b></div><div class="tile"><span>TARGET 1</span><b>₹${fmt(a.target1)}</b></div><div class="tile"><span>TARGET 2</span><b>₹${fmt(a.target2)}</b></div><div class="tile"><span>RISK PLAN</span><b style="font-size:14px">20% SL · +30% / +50%</b></div></div><p class="muted">${safe(a.risk_model||'Indicative premium-based levels. Verify live fill and spread.')}</p>`:''}<div class="detail"><b>Market Trend</b><p>5 मिनट: <b>${safe(trend)}</b> &nbsp; | &nbsp; 15 मिनट: <b>${safe(trend15)}</b></p><b>Signal का सार</b><p>${safe(a.reason||'तीनों analysis checks में एक दिशा की पर्याप्त पुष्टि नहीं मिली।')}</p><b>जोखिम सूचना</b><p>${safe(a.risk||'Confirmation आने तक trade न लें।')}</p></div>`;
document.getElementById('status').textContent=`${sym} · ${d.expiry} · Agent ने ${a.scanned_strikes||'—'} strikes scan किए; screen पर ${d.visible_strikes} strikes · Updated ${d.updated?new Date(d.updated).toLocaleTimeString():'—'} · ${d.note||''}`;
}catch(e){document.getElementById('status').textContent=e.message}}
async function installApp(){if(deferredPrompt){deferredPrompt.prompt();deferredPrompt=null}else alert('Chrome menu (⋮) → Add to Home screen / Install app')}
loadStatus();setInterval(()=>{if(document.getElementById('login').textContent.startsWith('Zerodha connected'))loadChain()},15000);
</script></body></html>"""

@app.get("/manifest.json")
def manifest():
    return JSONResponse({"name": "NIFTY SENSEX WRITING PRO", "short_name": "Writing Pro", "start_url": "/", "display": "standalone", "background_color": "#071426", "theme_color": "#071426", "icons": []})
