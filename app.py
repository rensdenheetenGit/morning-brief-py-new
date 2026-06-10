# -*- coding: utf-8 -*-
"""
Morning Brief — Flask backend (full market universe).

All data comes from yfinance server-side: no API key, no daily limit. For every
stock/coin it computes the moving-average trend, a fundamentals grade, and how
far the price sits above its 1/5/10-year low, then groups everything by market.

Prices are batch-downloaded and cached (PRICE_TTL); the slow .info fundamentals
loop is cached separately and refreshed hourly (FUND_TTL).

Run:
    pip install flask yfinance pandas
    python app.py
"""

import os
import math
import time
import threading

import pandas as pd
import yfinance as yf
from flask import Flask, jsonify, render_template, request

# ----------------------------------------------------------------------
# Universe
# ----------------------------------------------------------------------
MARKETS = {
    "Indices": {
        "AEX": "^AEX", "S&P 500": "^GSPC", "Nasdaq Composite": "^IXIC",
        "Dow Jones": "^DJI", "DAX": "^GDAXI", "FTSE 100": "^FTSE",
    },
    "European ETFs - EUR": {
        "MSCI World UCITS": "EUNL.DE", "S&P 500 UCITS": "SXR8.DE",
        "Nasdaq100 UCITS": "SXRV.DE", "FTSE All World UCITS": "VWCE.DE",
    },
    "Dutch Stocks - EUR": {
        "ASML": "ASML.AS", "Adyen": "ADYEN.AS", "Prosus": "PRX.AS",
        "ING": "INGA.AS", "ABN AMRO": "ABN.AS", "Philips": "PHIA.AS",
        "Heineken": "HEIA.AS", "Wolters Kluwer": "WKL.AS",
        "Akzo Nobel": "AKZA.AS", "KPN": "KPN.AS", "Shell": "SHELL.AS",
        "Unilever": "UNA.AS",
    },
    "German Stocks - EUR": {
        "BMW": "BMW.DE", "Adidas": "ADS.DE", "Mercedes-Benz": "MBG.DE",
        "Volkswagen": "VOW3.DE", "Volkswagen Pref": "VOW.DE", "BASF": "BAS.DE",
    },
    "US Quality Stocks - USD": {
        "Apple": "AAPL", "Microsoft": "MSFT", "Amazon": "AMZN",
        "Alphabet A": "GOOGL", "Alphabet C": "GOOG", "Visa": "V",
        "Mastercard": "MA", "Costco": "COST", "Berkshire Hathaway B": "BRK-B",
        "Procter & Gamble": "PG", "McCormick": "MKC", "Nike": "NKE",
    },
    "US Semiconductors - USD": {
        "NVIDIA": "NVDA", "AMD": "AMD", "Intel": "INTC", "NXP": "NXPI",
        "Applied Materials": "AMAT", "Lam Research": "LRCX", "KLA": "KLAC",
    },
    "European Semiconductors - EUR": {"ASML": "ASML.AS"},
    "US Energy - USD": {
        "Chevron": "CVX", "Exxon Mobil": "XOM", "BP": "BP",
        "TotalEnergies ADR": "TTE",
    },
    "European Energy - EUR": {"Shell": "SHELL.AS"},
    "Crypto - USD": {
        "Bitcoin": "BTC-USD", "Ethereum": "ETH-USD", "Cardano": "ADA-USD",
    },
}

FAST_DEF, SLOW_DEF = 20, 50
PRICE_TTL = 600     # prices/news reused for 10 min
FUND_TTL = 3600     # fundamentals refreshed hourly (slow .info loop)
NEWS_FROM = ["AAPL", "MSFT", "NVDA", "AMZN", "ASML.AS", "SHELL.AS"]


def kind_for(cat):
    if "Crypto" in cat:
        return "coin"
    if cat == "Indices":
        return "index"
    if "ETF" in cat:
        return "etf"
    return "stock"


# flat lookups
SYMBOLS, STOCK_SYMBOLS = [], []
_seen = set()
for _cat, _items in MARKETS.items():
    for _name, _sym in _items.items():
        if _sym not in _seen:
            _seen.add(_sym)
            SYMBOLS.append(_sym)
            if kind_for(_cat) == "stock":
                STOCK_SYMBOLS.append(_sym)

# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def _num(v):
    try:
        v = float(v)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def r2(x):
    x = _num(x)
    return round(x, 2) if x is not None else None


def classify(closes, fast, slow):
    if len(closes) < slow + 2:
        return "na"
    f = closes.rolling(fast).mean()
    s = closes.rolling(slow).mean()
    ft, st, fy, sy = f.iloc[-1], s.iloc[-1], f.iloc[-2], s.iloc[-2]
    if pd.isna(ft) or pd.isna(st) or pd.isna(fy) or pd.isna(sy):
        return "na"
    if fy <= sy and ft > st:
        return "golden"
    if fy >= sy and ft < st:
        return "death"
    if ft > st:
        return "uptrend"
    return "downtrend"


def low_stats(closes):
    price = float(closes.iloc[-1])
    now, first = closes.index[-1], closes.index[0]
    out = []
    for label, yrs in (("1Y", 1), ("5Y", 5), ("10Y", 10)):
        cutoff = now - pd.DateOffset(years=yrs)
        if first > cutoff + pd.Timedelta(days=60):
            out.append({"label": label, "na": True})
            continue
        w = closes[closes.index >= cutoff]
        if len(w) < 10:
            out.append({"label": label, "na": True})
            continue
        mn = float(w.min())
        pa = price / mn - 1 if mn > 0 else None
        out.append({
            "label": label, "na": False,
            "pctAbove": r2(pa * 100) if pa is not None else None,
            "atLow": pa is not None and pa <= 0.02,
            "nearLow": pa is not None and pa <= 0.08,
        })
    return out


def low_headline(lows):
    hits = [l for l in lows if not l.get("na") and l.get("nearLow")]
    if not hits:
        return None
    longest = hits[-1]
    return {
        "key": "atlow" if longest.get("atLow") else "nearlow",
        "label": ("At " if longest.get("atLow") else "Near ") + longest["label"] + " low",
    }


def grade_fundamentals(info):
    pe = _num(info.get("trailingPE"))
    peg = _num(info.get("pegRatio")) or _num(info.get("trailingPegRatio"))
    margin = _num(info.get("profitMargins"))
    roe = _num(info.get("returnOnEquity"))
    revg = _num(info.get("revenueGrowth"))
    epsg = _num(info.get("earningsGrowth"))
    metrics = [
        {"label": "P/E", "fmt": "—" if pe is None else f"{pe:.1f}", "good": None if pe is None else (0 < pe < 30)},
        {"label": "PEG", "fmt": "—" if peg is None else f"{peg:.2f}", "good": None if peg is None else (0 < peg < 2)},
        {"label": "Margin", "fmt": "—" if margin is None else f"{margin*100:.0f}%", "good": None if margin is None else margin > 0.10},
        {"label": "ROE", "fmt": "—" if roe is None else f"{roe*100:.0f}%", "good": None if roe is None else roe > 0.15},
        {"label": "Rev growth", "fmt": "—" if revg is None else f"{revg*100:.0f}%", "good": None if revg is None else revg > 0.05},
        {"label": "EPS growth", "fmt": "—" if epsg is None else f"{epsg*100:.0f}%", "good": None if epsg is None else epsg > 0},
    ]
    appl = [m for m in metrics if m["good"] is not None]
    passed = sum(1 for m in appl if m["good"])
    ratio = passed / len(appl) if appl else 0
    grade = "na" if not appl else "strong" if ratio >= 0.66 else "fair" if ratio >= 0.4 else "weak"
    return {"grade": grade, "metrics": metrics}


def combine(signal, grade):
    up = signal in ("golden", "uptrend")
    down = signal in ("downtrend", "death")
    if grade == "strong":
        if down:
            return {"key": "sale", "label": "\u2605 Quality on sale"}
        if up:
            return {"key": "agree", "label": "Trend + quality agree"}
    if grade == "weak":
        if up:
            return {"key": "hype", "label": "Momentum only — careful"}
        if down:
            return {"key": "avoid2", "label": "Weak & falling"}
    return None


SIGTAG = {"golden": "BUY", "uptrend": "HOLD", "death": "SELL", "downtrend": "WAIT", "na": "—"}
ORDER = {"golden": 0, "uptrend": 1, "death": 2, "downtrend": 3, "na": 4}


def sig_line(signal, fast, slow):
    return {
        "golden": f"Golden cross today — {fast}d crossed above {slow}d.",
        "uptrend": f"Uptrend — {fast}d sits above {slow}d.",
        "death": f"Death cross — {fast}d dropped below {slow}d.",
        "downtrend": f"Downtrend — {fast}d below {slow}d.",
        "na": "Not enough price history.",
    }.get(signal, "")


def parse_news_item(it):
    try:
        if isinstance(it.get("content"), dict):
            c = it["content"]
            url = ((c.get("canonicalUrl") or {}).get("url")
                   or (c.get("clickThroughUrl") or {}).get("url"))
            pub = c.get("pubDate")
            ts = pd.to_datetime(pub).timestamp() * 1000 if pub else None
            return {"title": c.get("title"), "source": (c.get("provider") or {}).get("displayName"),
                    "url": url, "time": ts}
        ts = it.get("providerPublishTime")
        return {"title": it.get("title"), "source": it.get("publisher"),
                "url": it.get("link"), "time": ts * 1000 if ts else None}
    except Exception:
        return None


# ----------------------------------------------------------------------
# Caches: prices (batch), fundamentals (hourly), news
# ----------------------------------------------------------------------
_prices = {"data": None, "ts": 0}
_funds = {"data": None, "ts": 0}
_news = {"data": None, "ts": 0}
_brief = {}
_lock = threading.Lock()


def get_prices(force=False):
    if force or _prices["data"] is None or time.time() - _prices["ts"] > PRICE_TTL:
        closes = {}
        try:
            data = yf.download(SYMBOLS, period="10y", interval="1d", auto_adjust=True,
                               group_by="ticker", progress=False, threads=True)
            for sym in SYMBOLS:
                try:
                    s = (data[sym]["Close"] if isinstance(data.columns, pd.MultiIndex) else data["Close"]).dropna()
                    if len(s) >= 5:
                        closes[sym] = s
                except Exception:
                    pass
        except Exception:
            pass
        _prices["data"] = closes
        _prices["ts"] = time.time()
    return _prices["data"]


def get_fundamentals(force=False):
    if force or _funds["data"] is None or time.time() - _funds["ts"] > FUND_TTL:
        out = {}
        for sym in STOCK_SYMBOLS:
            try:
                info = yf.Ticker(sym).info or {}
                out[sym] = grade_fundamentals(info)
            except Exception:
                out[sym] = {"grade": "na", "metrics": []}
        _funds["data"] = out
        _funds["ts"] = time.time()
    return _funds["data"]


def get_news(force=False):
    if force or _news["data"] is None or time.time() - _news["ts"] > PRICE_TTL:
        items = []
        for sym in NEWS_FROM:
            try:
                for it in (yf.Ticker(sym).news or [])[:5]:
                    p = parse_news_item(it)
                    if p and p.get("title"):
                        items.append(p)
            except Exception:
                pass
        seen, ded = set(), []
        for n in sorted(items, key=lambda x: x.get("time") or 0, reverse=True):
            k = n.get("url") or n.get("title")
            if k and k not in seen:
                seen.add(k)
                ded.append(n)
        _news["data"] = ded[:12]
        _news["ts"] = time.time()
    return _news["data"]


def disp_ticker(sym, kind):
    return sym.replace("-USD", "") if kind == "coin" else sym


# ----------------------------------------------------------------------
# Build the grouped brief
# ----------------------------------------------------------------------
def build_brief(fast, slow):
    closes_map = get_prices()
    funds = get_fundamentals()

    markets_out, counts = [], {"fresh": 0, "sale": 0, "low": 0}
    for cat, items in MARKETS.items():
        kind = kind_for(cat)
        assets = []
        for name, sym in items.items():
            closes = closes_map.get(sym)
            if closes is None or len(closes) < 5:
                assets.append({"kind": kind, "ticker": disp_ticker(sym, kind), "sym": sym,
                               "name": name, "signal": "na", "note": "no data"})
                continue
            signal = classify(closes, fast, slow)
            price = float(closes.iloc[-1])
            prev = float(closes.iloc[-2]) if len(closes) > 1 else price
            lows = low_stats(closes)
            fund = funds.get(sym) if kind == "stock" else None
            flags = []
            if fund and fund["grade"] != "na":
                cb = combine(signal, fund["grade"])
                if cb:
                    flags.append(cb)
            lh = low_headline(lows)
            if lh:
                flags.append(lh)
            if signal == "golden":
                counts["fresh"] += 1
            if any(f["key"] == "sale" for f in flags):
                counts["sale"] += 1
            if any(f["key"] in ("nearlow", "atlow") for f in flags):
                counts["low"] += 1
            assets.append({
                "kind": kind, "ticker": disp_ticker(sym, kind), "sym": sym, "name": name,
                "price": r2(price), "change": round(price / prev - 1, 4) if prev else 0,
                "signal": signal, "sigtag": SIGTAG.get(signal, "—"),
                "sigline": sig_line(signal, fast, slow),
                "spark": [round(float(v), 2) for v in closes.tail(32).tolist()],
                "fund": fund, "lows": lows, "flags": flags,
            })
        assets.sort(key=lambda a: ORDER.get(a.get("signal"), 5))
        markets_out.append({"name": cat, "assets": assets})

    return {
        "generated_at": time.strftime("%Y-%m-%d %H:%M", time.localtime()),
        "fast": fast, "slow": slow,
        "markets": markets_out,
        "news": get_news(),
        "counts": counts,
    }


def get_brief(fast, slow, force=False):
    with _lock:
        if force:
            get_prices(force=True)
            get_news(force=True)
            get_fundamentals(force=True)
        key = (fast, slow)
        entry = _brief.get(key)
        if not force and entry and (time.time() - entry["ts"] < PRICE_TTL):
            return entry["data"]
        data = build_brief(fast, slow)
        _brief[key] = {"data": data, "ts": time.time()}
        return data


# ----------------------------------------------------------------------
# Per-stock detail (chart series + key fundamentals)
# ----------------------------------------------------------------------
_detail = {}
CUR_SYM = {"USD": "$", "EUR": "\u20ac", "GBP": "\u00a3", "JPY": "\u00a5", "CHF": "CHF "}


def cur_sym(c):
    return CUR_SYM.get(c, (c + " ") if c else "")


def _money(x, cur=""):
    x = _num(x)
    if x is None:
        return "—"
    a = abs(x)
    s = cur_sym(cur)
    if a >= 1e12:
        return f"{s}{x/1e12:.2f}T"
    if a >= 1e9:
        return f"{s}{x/1e9:.1f}B"
    if a >= 1e6:
        return f"{s}{x/1e6:.1f}M"
    return f"{s}{x:,.0f}"


def build_detail(sym):
    closes = get_prices().get(sym)
    daily = []
    if closes is not None:
        daily = [[int(t.timestamp() * 1000), round(float(v), 4)] for t, v in closes.items()]

    intraday = []
    try:
        h = yf.Ticker(sym).history(period="5d", interval="30m")
        intraday = [[int(t.timestamp() * 1000), round(float(v), 4)] for t, v in h["Close"].dropna().items()]
    except Exception:
        pass

    info = {}
    try:
        info = yf.Ticker(sym).info or {}
    except Exception:
        pass
    cur = info.get("currency") or ""

    pe = _num(info.get("trailingPE"))
    eps = _num(info.get("trailingEps"))
    dy = _num(info.get("dividendYield"))
    margin = _num(info.get("profitMargins"))
    roe = _num(info.get("returnOnEquity"))
    dy_disp = None if dy is None else (dy if dy > 1 else dy * 100)  # yfinance returns frac or pct
    fundamentals = [
        {"label": "Market cap", "value": _money(info.get("marketCap"), cur)},
        {"label": "P/E (TTM)", "value": "—" if pe is None else f"{pe:.2f}\u00d7"},
        {"label": "EPS (TTM)", "value": "—" if eps is None else f"{cur_sym(cur)}{eps:.2f}"},
        {"label": "Dividend yield", "value": "—" if dy_disp is None else f"{dy_disp:.2f}%"},
        {"label": "Profit margin", "value": "—" if margin is None else f"{margin*100:.1f}%"},
        {"label": "ROE", "value": "—" if roe is None else f"{roe*100:.1f}%"},
    ]

    name = info.get("shortName") or sym
    price = daily[-1][1] if daily else None
    prev = daily[-2][1] if len(daily) > 1 else price
    change = (price / prev - 1) if (price and prev) else 0
    return {
        "sym": sym, "name": name, "currency": cur,
        "price": price, "change": round(change, 4),
        "daily": daily, "intraday": intraday, "fundamentals": fundamentals,
    }


def get_detail(sym, force=False):
    with _lock:
        e = _detail.get(sym)
        if not force and e and (time.time() - e["ts"] < PRICE_TTL):
            return e["data"]
        d = build_detail(sym)
        _detail[sym] = {"data": d, "ts": time.time()}
        return d


# ----------------------------------------------------------------------
# Flask
# ----------------------------------------------------------------------
app = Flask(__name__)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/stock")
def api_stock():
    sym = request.args.get("sym", "")
    if sym not in SYMBOLS:
        return jsonify({"error": "unknown symbol"}), 404
    return jsonify(get_detail(sym))


@app.route("/api/data")
def api_data():
    try:
        fast = max(2, min(int(request.args.get("fast", FAST_DEF)), 200))
        slow = max(3, min(int(request.args.get("slow", SLOW_DEF)), 400))
    except ValueError:
        fast, slow = FAST_DEF, SLOW_DEF
    if fast >= slow:
        slow = fast + 10
    force = request.args.get("force") == "1"
    return jsonify(get_brief(fast, slow, force=force))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
