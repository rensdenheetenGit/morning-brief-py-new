# Morning Brief (Python / Flask + yfinance)

A daily dashboard. For each stock and coin it shows the moving-average trend
signal, a fundamentals grade (Strong/Fair/Weak), and how close the price sits to
its 1/5/10-year low — plus the morning's Yahoo headlines.

All data is pulled server-side with **yfinance**, so there is **no API key and no
daily request limit**. That's the fix for the Alpha Vantage "only works once"
problem.

## Run locally

```bash
pip install -r requirements.txt
python app.py
```
Open http://localhost:5000

## Deploy on Render (from GitHub)

Put these at the repo ROOT (not in a subfolder):
  app.py, requirements.txt, render.yaml, README.md, templates/index.html

Then on render.com → New → **Web Service** (or Blueprint, since render.yaml is
included). Settings if doing it manually:
  - Runtime: Python
  - Build Command: pip install -r requirements.txt
  - Start Command: gunicorn app:app --timeout 300 --workers 1
  - Instance: Free

First load takes ~1 minute (it pulls .info fundamentals for each ticker), then
results are cached for 5 minutes so refreshes are quick.

## Editing your watchlist

Use the "Watchlist" panel in the page (saved in your browser), or change
DEFAULT_STOCKS / DEFAULT_COINS at the top of app.py. Crypto is entered as BTC,
ETH — the app appends -USD for Yahoo automatically.

## Honest notes

- yfinance scrapes Yahoo unofficially; it can rate-limit a cloud IP, so an
  occasional refresh may come back thin — retry, or raise CACHE_TTL.
- Data is ~15 min delayed; signals are end-of-day. Prices are split/dividend
  adjusted (auto_adjust=True).
- A near-low flag is a fact, not a recommendation. Not financial advice.
