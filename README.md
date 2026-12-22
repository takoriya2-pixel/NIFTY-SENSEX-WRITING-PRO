# NIFTY SENSEX WRITING PRO

Mobile-friendly, analysis-only option-chain dashboard for NIFTY and SENSEX using Zerodha Kite Connect.

## Render settings
- Language/runtime: Python 3
- Build Command: `pip install -r requirements.txt`
- Start Command: `uvicorn main:app --host 0.0.0.0 --port $PORT`
- Health check: `/health`

## Environment variables
Add these in Render → Environment:
- `KITE_API_KEY` = your Kite API key
- `KITE_API_SECRET` = your Kite API secret
- `APP_BASE_URL` = full deployed Render URL, e.g. `https://your-service.onrender.com`
- `TELEGRAM_BOT_TOKEN` = optional
- `TELEGRAM_CHAT_ID` = optional

Never put secrets in GitHub or frontend code.

## Zerodha redirect URL
After Render creates the service and gives you its URL, set the Developer Console Redirect URL to:
`https://YOUR-SERVICE.onrender.com/zerodha/callback`
Then set `APP_BASE_URL` to `https://YOUR-SERVICE.onrender.com` in Render and redeploy.

## Features in this starter version
- Zerodha Kite login callback and daily session flow
- NIFTY (NFO) and SENSEX (BFO) expiry selection
- Strike-wise CE/PE OI, LTP, volume
- PCR and estimated Max Pain
- Top OI strikes
- Observed OI/premium changes between dashboard polls
- Mobile-friendly PWA-style interface

## Important limitations
- First refresh is the baseline; observed change in OI is measured between server polls, not official exchange day change.
- "Likely writing" is a heuristic: OI rising while premium falls. It is not a confirmed trade-side classification.
- This starter does not place orders.
- Access tokens expire daily. Log in again when required.
- The server stores the current access token in memory; a Render restart requires a fresh login.
- Telegram credentials are included as optional environment variables but automatic signal alerts are not yet wired into this starter.
- Zerodha market-data access requires the appropriate Kite Connect plan and exchange/instrument availability.
