#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MAK ALPHA  |  Fundamental Rebalance Dashboard
MAK Capital - Growing Wealth Together
Mandarr A Kashikar

What it does (fully automatic, run once a day after market close):
  1. Downloads the full NSE equity list and EOD prices
  2. Keeps every stock with market cap above Rs 500 crore (re-checked daily on EOD price)
  3. Pulls / refreshes fundamentals (cached, refreshed every REFRESH_DAYS)
  4. Scores every stock 0-100 on Quality, Growth, Cash-flow, Valuation and Ownership
     (separate parameter sets for BFSI and Cyclicals, as per MAK rules)
  5. Applies hard "kill filters", ranks the survivors
  6. Builds Top 5 / Top 10 / Top 20 model portfolios with WEEKLY and MONTHLY rebalancing
     (hysteresis keep-zone, sector cap) and tells you what to BUY / SELL / HOLD
  7. Writes a MAK-branded HTML dashboard + Excel file

Run:   py mak_alpha_dashboard.py              (full daily run)
       py mak_alpha_dashboard.py --no-fetch   (re-score from cache only, quick)
       py mak_alpha_dashboard.py --force-rebalance
       py mak_alpha_dashboard.py --demo       (synthetic data, to preview the layout)
"""
import os, sys, re, json, math, time, base64, argparse, random, datetime as dt
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import pandas as pd

BASE = os.path.dirname(os.path.abspath(__file__))

# =====================================================================================
#  CONFIG  - every rule you may want to tune lives here
# =====================================================================================
MIN_MCAP_CR = 500            # universe floor (Rs crore), re-checked daily on EOD price
MIN_AVG_TURNOVER_CR = 0.25   # avg daily traded value (Rs crore, 60 days) - liquidity filter
G_SEC_YIELD = 0.065          # 10-yr G-Sec yield used for earnings-yield spread (update when it moves)
REFRESH_DAYS = 21            # re-fetch fundamentals of a stock after this many days
LIGHT_REFRESH_DAYS = 45      # re-check small stocks (below floor) this often
FETCH_WORKERS = 4            # parallel fundamentals downloads (keep low - Yahoo throttles)
PRICE_CHUNK = 150            # tickers per price download call
MIN_COVERAGE = 0.70          # need at least 70% of the score weights available, else "insufficient data"
MIN_YEARS = 3                # at least 3 years of annual results

PORTFOLIO_SIZES = [5, 10, 15, 20, 25]          # number of stocks per model - change freely
FREQUENCIES = ["weekly", "monthly", "quarterly"]  # also available: "fortnightly"
MAX_PER_SECTOR_FRACTION = 0.20   # max stocks of one sector = ceil(N x 0.20)
GROWTH_MAX_FRACTION = 0.30       # the Growth (new-age) track may fill at most 30% of the slots (Top 5 -> 1 stock)

# Growth / new-age track: a standard-business stock is judged on this track instead when its sales grow fast
# AND it is expensive on PE or has had a loss recently - generic ROCE / PE / profit rules do not suit it.
GROWTH_TRIGGER_REV_CAGR = 0.25   # sales CAGR at least 25%
GROWTH_TRIGGER_PE = 40.0         # ... and PE above 40 (or no PE, or a loss-making year in the data)
GROWTH_MIN_REV_CAGR = 0.25       # kill filter: sales growth must stay at least this
GROWTH_PEG_MAX = 2.0             # valuation passes if PEG is below this ...
GROWTH_EVS_G_MAX = 0.30          # ... or EV/Sales divided by sales-growth-% is below this (for loss-makers)
GROWTH_DE_MAX = 0.5              # debt/equity up to this, or net cash
GROWTH_MIN_RUNWAY_YEARS = 2.0    # loss-makers need cash for at least this many years of cash burn

# Trading rules of the model portfolios
INITIAL_CAPITAL = 2500000    # Rs per model portfolio (your Rs 25 lakh model size)
COST_PCT_PER_SIDE = 0.001    # 0.1% brokerage + charges + slippage on every buy and every sell
STOP_LOSS_PCT = 0.20         # exit when the EOD close is 20% below the entry price
EXIT_ON_FILTER_FAIL = True   # exit when a holding fails any kill-filter (incl. ASM / GSM / 2-5% band)
ENTRY_MIN_SCORE = 65.0       # a stock must score at least this to be BOUGHT (exit stays at EXIT_MIN_SCORE = a buffer)
EXIT_MIN_SCORE = 50.0        # exit when the score falls below this
EXIT_RANK_MULT = 2.0         # exit when rank slips beyond N x this (Top 10 -> beyond rank 20)
COOLDOWN_DAYS = 90           # no re-entry for 90 days after an exit
START_IMMEDIATELY = True     # True: first run buys the initial portfolio at once; False: wait for next rebalance day
BENCHMARK_TICKER = "^CRSLDX" # Nifty 500 (Yahoo) - for comparison in the performance table
BENCHMARK_NAME = "Nifty 500"

# Hard kill-filters (a stock failing any of these is not eligible for the portfolio)
# peg_max          : PEG (PE / profit CAGR) must be below this
# rev_cagr_min ... : sales / profit / EPS growth (CAGR over the available years) must be at least this
# latest_growth    : sales, profit and EPS must also be UP in the latest year versus the year before
# cfo_never_neg    : operating cash flow must not be negative in ANY year of the data
# cfo_rising       : operating cash flow must be higher than the oldest year, with at most one down-year
# piotroski_min    : Piotroski F-score from your Screener export must be at least this (7 = "above 6");
#                    skipped when no Screener file is loaded; not applied to banks/NBFCs (the F-score does not suit them)
# (a metric that cannot be computed from the data is skipped, never counted as a fail)
FILTERS = {
    "standard": dict(roce_avg=0.15, de_max=1.0, int_cov=4.0, cfo_pat=0.80, pledge_max=10.0, no_loss_years=True,
                     peg_max=2.0, rev_cagr_min=0.10, pat_cagr_min=0.12, eps_cagr_min=0.10,
                     latest_growth=True, cfo_never_neg=True, cfo_rising=True, piotroski_min=7),
    "cyclical": dict(roce_avg=0.10, de_max=1.0, int_cov=3.0, cfo_pat=0.65, pledge_max=10.0, no_loss_years=False,
                     peg_max=2.0, rev_cagr_min=0.05, pat_cagr_min=0.08, eps_cagr_min=0.05,
                     latest_growth=False, cfo_never_neg=True, cfo_rising=False, piotroski_min=7),
    "growth":   dict(pledge_max=5.0, piotroski_min=5, no_loss_years=False),   # + the specific checks in growth_checks()
    "bfsi":     dict(roe_avg=0.12, pledge_max=10.0, no_loss_years=True,
                     peg_max=2.0, rev_cagr_min=0.10, pat_cagr_min=0.12, eps_cagr_min=0.10,
                     latest_growth=True, cfo_never_neg=False, cfo_rising=False),   # cash-flow rules do not suit banks / NBFCs
}

# Exchange surveillance filters (NSE): stocks under these are never eligible
EXCLUDE_ASM = True            # Additional Surveillance Measure - any stage, long-term or short-term
EXCLUDE_GSM = True            # Graded Surveillance Measure - any stage
SURV_EXCLUDE_BANDS = {2, 5}   # circuit / price band in % - stocks on a 2% or 5% band are excluded
SURV_STALE_DAYS = 3           # warn on the dashboard if the lists are older than this
SURV_DIR = os.path.join(BASE, "surveillance")   # optional manual drop-in: asm.csv, gsm.csv, bands.csv

# Yahoo sector / industry keywords that move a stock into the cyclical track
CYCLICAL_SECTORS = {"basic materials", "energy"}
CYCLICAL_KEYWORDS = ["steel", "aluminum", "copper", "cement", "chemical", "auto", "sugar", "textile",
                     "shipping", "marine", "metals", "mining", "oil", "coal", "paper", "building materials",
                     "construction", "airlines", "real estate", "fertilizer", "agricultural inputs"]

# Score rules per track:  (bucket, metric, weight, value_for_0_points, value_for_full_points)
# (if the "0 point" value is above the "full" value the metric is "lower is better")
BUCKETS = ["Quality", "Growth", "Cash", "Valuation", "Ownership"]
RULES = {
    "standard": [
        ("Quality", "roce_avg", 12, 0.10, 0.30), ("Quality", "roe_avg", 6, 0.08, 0.25),
        ("Quality", "de", 6, 1.0, 0.0), ("Quality", "int_cov", 6, 1.5, 10.0),
        ("Growth", "rev_cagr", 8, 0.0, 0.20), ("Growth", "pat_cagr", 12, 0.0, 0.25), ("Growth", "pat_yoy", 5, 0.0, 0.25),
        ("Cash", "cfo_pat", 12, 0.50, 1.10), ("Cash", "fcf_pat", 8, 0.0, 0.80),
        ("Valuation", "peg", 8, 2.0, 0.8), ("Valuation", "ey_spread", 6, 0.0, 0.04), ("Valuation", "ev_ebitda", 6, 25.0, 8.0),
        ("Ownership", "promoter", 3, 20.0, 60.0), ("Ownership", "pledge", 2, 25.0, 0.0),
    ],
    "growth": [
        ("Quality", "op_margin", 10, -0.10, 0.20), ("Quality", "de", 6, 1.0, 0.0), ("Quality", "piotroski", 6, 3.0, 8.0),
        ("Growth", "rev_cagr", 18, 0.15, 0.50), ("Growth", "rev_yoy", 8, 0.0, 0.50), ("Growth", "margin_delta", 8, 0.0, 0.10),
        ("Cash", "cfo_margin", 10, -0.10, 0.15),
        ("Valuation", "peg", 8, 2.0, 0.8), ("Valuation", "evs_g", 12, 0.30, 0.08),
        ("Ownership", "promoter", 3, 20.0, 60.0), ("Ownership", "pledge", 2, 25.0, 0.0),
    ],
    "bfsi": [
        ("Quality", "roe_avg", 25, 0.08, 0.20), ("Quality", "roa_latest", 10, 0.005, 0.02),
        ("Growth", "pat_cagr", 15, 0.0, 0.25), ("Growth", "rev_cagr", 5, 0.0, 0.20), ("Growth", "pat_yoy", 5, 0.0, 0.25),
        ("Valuation", "pb", 15, 4.0, 1.2), ("Valuation", "pe", 10, 30.0, 10.0), ("Valuation", "ey_spread", 5, 0.0, 0.04),
        ("Ownership", "promoter", 5, 20.0, 60.0), ("Ownership", "pledge", 5, 25.0, 0.0),
    ],
    "cyclical": [
        ("Quality", "roce_avg", 15, 0.06, 0.25), ("Quality", "de", 8, 1.2, 0.0), ("Quality", "int_cov", 7, 1.5, 10.0),
        ("Growth", "rev_cagr", 8, 0.0, 0.20), ("Growth", "pat_cagr", 5, 0.0, 0.25),
        ("Cash", "cfo_pat", 14, 0.50, 1.10), ("Cash", "fcf_pat", 6, 0.0, 0.80),
        ("Valuation", "ev_ebitda", 12, 14.0, 4.0), ("Valuation", "pb", 8, 3.5, 1.0), ("Valuation", "pe", 5, 30.0, 8.0),
        ("Valuation", "ey_spread", 5, 0.0, 0.04),
        ("Ownership", "promoter", 4, 20.0, 60.0), ("Ownership", "pledge", 3, 25.0, 0.0),
    ],
}

# Folders
CACHE_DIR = os.path.join(BASE, "cache")
STATE_DIR = os.path.join(BASE, "state")
OUT_DIR = os.path.join(BASE, "output")
SCREENER_DIR = os.path.join(BASE, "screener_export")   # optional: drop Screener.in exports (.csv/.xlsx) here
UNIVERSE_FALLBACK = os.path.join(BASE, "universe.txt")  # optional: one NSE symbol per line

NSE_LIST_URL = "https://archives.nseindia.com/content/equities/EQUITY_L.csv"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}


# =====================================================================================
#  small helpers
# =====================================================================================
def f(x):
    """float or None (NaN / inf / garbage -> None)"""
    try:
        v = float(x)
        return None if (math.isnan(v) or math.isinf(v)) else v
    except Exception:
        return None


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def pad(lst, n=5):
    lst = list(lst or [])[:n]
    return lst + [None] * (n - len(lst))


def clamp01(x):
    return max(0.0, min(1.0, x))


def lin(x, zero, full):
    return clamp01((x - zero) / (full - zero))


def safe_div(a, b):
    if a is None or b is None or b == 0:
        return None
    return a / b


def mean_ok(vals):
    v = [x for x in vals if x is not None]
    return sum(v) / len(v) if v else None


def cagr(series):
    """series newest-first. CAGR between newest and oldest valid positive points (needs >= 2 years gap)."""
    s = [(i, x) for i, x in enumerate(series) if x is not None]
    if len(s) < 3:
        return None
    (i0, v0), (i1, v1) = s[0], s[-1]
    gap = i1 - i0
    if gap < 2 or v0 <= 0 or v1 <= 0:
        return None
    return (v0 / v1) ** (1.0 / gap) - 1


def get_row(df, *labels):
    """Pull a line item from a Yahoo statement DataFrame as newest-first list of floats."""
    if df is None or getattr(df, "empty", True):
        return []
    cols = sorted(df.columns, reverse=True)
    idx = {}
    for i in df.index:
        idx.setdefault(str(i).strip().lower(), i)
    for lab in labels:
        k = idx.get(lab.lower())
        if k is not None:
            row = df.loc[k]
            if isinstance(row, pd.DataFrame):
                row = row.iloc[0]
            return [f(row[c]) for c in cols]
    return []


# =====================================================================================
#  1. universe + prices
# =====================================================================================
def load_universe():
    import requests
    try:
        r = requests.get(NSE_LIST_URL, headers=HEADERS, timeout=40)
        r.raise_for_status()
        from io import StringIO
        df = pd.read_csv(StringIO(r.text))
        df.columns = [c.strip() for c in df.columns]
        df = df[df["SERIES"].str.strip().isin(["EQ", "BE"])]
        syms = sorted(set(df["SYMBOL"].str.strip()))
        names = dict(zip(df["SYMBOL"].str.strip(), df["NAME OF COMPANY"].str.strip()))
        log(f"NSE list: {len(syms)} equity symbols")
        return syms, names
    except Exception as e:
        log("Could not download the NSE list:", e)
        if os.path.exists(UNIVERSE_FALLBACK):
            syms = [x.strip().upper() for x in open(UNIVERSE_FALLBACK) if x.strip()]
            log(f"Using universe.txt: {len(syms)} symbols")
            return syms, {}
        raise SystemExit("No universe available. Check internet or create universe.txt (one NSE symbol per line).")


def download_prices(symbols, yf):
    """Returns {sym: dict(last, date, ret1y, turnover_cr)}"""
    out = {}
    tickers = [s + ".NS" for s in symbols]
    for i in range(0, len(tickers), PRICE_CHUNK):
        chunk = tickers[i:i + PRICE_CHUNK]
        for attempt in range(3):
            try:
                data = yf.download(chunk, period="14mo", interval="1d", group_by="ticker",
                                   auto_adjust=False, threads=True, progress=False)
                break
            except Exception as e:
                log("price download retry", attempt + 1, e)
                time.sleep(3 * (attempt + 1))
                data = None
        if data is None or len(data) == 0:
            continue
        for t in chunk:
            try:
                d = data[t] if len(chunk) > 1 else data
                d = d.dropna(subset=["Close"])
                if len(d) < 5:
                    continue
                close, vol = d["Close"], d["Volume"]
                last = float(close.iloc[-1])
                first = float(close.iloc[max(0, len(close) - 250)])
                turn = float((close.iloc[-60:] * vol.iloc[-60:]).mean()) / 1e7
                out[t[:-3]] = dict(last=last, date=str(d.index[-1].date()),
                                   ret1y=(last / first - 1) if first else None, turnover_cr=turn)
            except Exception:
                continue
        log(f"prices: {min(i + PRICE_CHUNK, len(tickers))}/{len(tickers)}")
    return out


# =====================================================================================
#  2. fundamentals (cached raw statements)
# =====================================================================================
def fetch_symbol(sym, yf, name_hint=""):
    """Download info + annual statements for one stock and keep RAW arrays (newest first)."""
    t = yf.Ticker(sym + ".NS")
    info = {}
    for attempt in range(3):
        try:
            info = t.info or {}
            if info:
                break
        except Exception:
            time.sleep(2 * (attempt + 1))
    rec = dict(sym=sym, name=info.get("longName") or info.get("shortName") or name_hint or sym,
               sector=info.get("sector") or "", industry=info.get("industry") or "",
               shares=f(info.get("sharesOutstanding")) or f(info.get("impliedSharesOutstanding")),
               mcap_cr=(f(info.get("marketCap")) or 0) / 1e7,
               eps=f(info.get("trailingEps")), pe_info=f(info.get("trailingPE")),
               pb_info=f(info.get("priceToBook")),
               insiders=f(info.get("heldPercentInsiders")),
               fetched=str(dt.date.today()), heavy=False, bad=False)
    if not info or not rec["shares"]:
        rec["bad"] = True
        return rec
    if rec["mcap_cr"] < MIN_MCAP_CR * 0.7:
        return rec  # light record - below the floor, no statements needed
    try:
        fin, bs, cf = t.financials, t.balance_sheet, t.cashflow
    except Exception:
        rec["bad"] = True
        return rec
    ni = get_row(fin, "Net Income", "Net Income Common Stockholders")
    rec["series"] = dict(
        revenue=get_row(fin, "Total Revenue", "Operating Revenue"),
        ebit=get_row(fin, "EBIT", "Operating Income"),
        ebitda=get_row(fin, "EBITDA", "Normalized EBITDA"),
        ni=ni,
        eps=get_row(fin, "Diluted EPS", "Basic EPS"),
        interest=get_row(fin, "Interest Expense", "Interest Expense Non Operating"),
        assets=get_row(bs, "Total Assets"),
        cur_liab=get_row(bs, "Current Liabilities", "Total Current Liabilities"),
        equity=get_row(bs, "Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest"),
        debt=get_row(bs, "Total Debt"),
        cash=get_row(bs, "Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents"),
        cfo=get_row(cf, "Operating Cash Flow", "Cash Flow From Continuing Operating Activities"),
        capex=get_row(cf, "Capital Expenditure"),
        fcf=get_row(cf, "Free Cash Flow"),
    )
    rec["heavy"] = len([x for x in ni if x is not None]) >= 2
    return rec


def needs_fetch(rec, mcap_now, today):
    if rec is None:
        return True
    age = (today - dt.date.fromisoformat(rec["fetched"])).days
    if rec.get("bad"):
        return age >= 7
    if not rec.get("heavy"):
        return (mcap_now is not None and mcap_now >= MIN_MCAP_CR * 0.9) or age >= LIGHT_REFRESH_DAYS
    return age >= REFRESH_DAYS


def refresh_cache(symbols, prices, names, cache, yf, today, limit=None):
    todo = []
    for s in symbols:
        if s not in prices:
            continue
        rec = cache.get(s)
        mnow = None
        if rec and rec.get("shares"):
            mnow = prices[s]["last"] * rec["shares"] / 1e7
        if needs_fetch(rec, mnow, today):
            todo.append(s)
    if limit:
        todo = todo[:limit]
    log(f"fundamentals to fetch/refresh: {len(todo)} stocks (cached: {len(cache)})")
    if not todo:
        return
    done = 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as ex:
        futs = {ex.submit(fetch_symbol, s, yf, names.get(s, "")): s for s in todo}
        for fu in as_completed(futs):
            s = futs[fu]
            try:
                cache[s] = fu.result()
            except Exception as e:
                cache[s] = dict(sym=s, name=names.get(s, s), bad=True, heavy=False, fetched=str(today),
                                sector="", industry="", shares=None, mcap_cr=0)
            done += 1
            if done % 50 == 0:
                save_json(os.path.join(CACHE_DIR, "fundamentals.json"), cache)
                rate = done / (time.time() - t0)
                log(f"  fetched {done}/{len(todo)}  (~{(len(todo) - done) / max(rate, 1e-6) / 60:.0f} min left)")
    save_json(os.path.join(CACHE_DIR, "fundamentals.json"), cache)


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default



# =====================================================================================
#  2b. exchange surveillance: ASM / GSM / price bands (2% and 5%)
# =====================================================================================
def _nse_session():
    import requests
    sess = requests.Session()
    sess.headers.update(HEADERS)
    sess.headers["Accept"] = "application/json,text/csv,*/*"
    try:
        sess.get("https://www.nseindia.com", timeout=20)   # NSE API needs a session cookie first
    except Exception:
        pass
    return sess


def _walk_symbols(obj, out):
    if isinstance(obj, dict):
        low = {str(k).lower(): v for k, v in obj.items()}
        if isinstance(low.get("symbol"), str):
            out.add(low["symbol"].strip().upper())
        for v in obj.values():
            _walk_symbols(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk_symbols(v, out)


def _csv_from(sess, url):
    from io import StringIO
    r = sess.get(url, timeout=30)
    if r.status_code != 200 or len(r.text) < 300:
        return None
    return pd.read_csv(StringIO(r.text))


def _recent_weekdays(today, n=7):
    d, out = today, []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= dt.timedelta(days=1)
    return out


def _flag_col(series):
    """RegInd columns use 100 for 'not under'. Any other numeric stage = under the measure."""
    v = pd.to_numeric(series, errors="coerce")
    return v.notna() & (v != 100)


def fetch_reg_ind(sess, today):
    """NSE surveillance indicator file -> (asm_set, gsm_set, date) or None."""
    for d in _recent_weekdays(today):
        for pat in ("https://nsearchives.nseindia.com/content/cm/REG1_IND{x}.csv",
                    "https://nsearchives.nseindia.com/content/cm/REG_IND{x}.csv"):
            try:
                df = _csv_from(sess, pat.format(x=d.strftime("%d%m%y")))
            except Exception:
                df = None
            if df is None:
                continue
            df.columns = [str(c).strip().lower() for c in df.columns]
            sc = [c for c in df.columns if "symbol" in c]
            gc = [c for c in df.columns if ("gsm" in c or "graded" in c) and "asm" not in c and "additional" not in c]
            ac = [c for c in df.columns if "asm" in c or "additional" in c]
            if not sc or not (gc or ac):
                continue
            sym = df[sc[0]].astype(str).str.strip().str.upper()
            asm = set(sym[pd.concat([_flag_col(df[c]) for c in ac], axis=1).any(axis=1)]) if ac else set()
            gsm = set(sym[pd.concat([_flag_col(df[c]) for c in gc], axis=1).any(axis=1)]) if gc else set()
            n = max(len(df), 1)
            if len(asm) / n > 0.20 or len(gsm) / n > 0.20:      # implausible -> wrong column meaning, do not trust
                log("  surveillance file parsed but looks implausible - ignored")
                continue
            return asm, gsm, d
    return None


def fetch_asm_gsm_api(sess):
    res = {}
    for key in ("asm", "gsm"):
        try:
            r = sess.get(f"https://www.nseindia.com/api/report{key.upper()}", timeout=30,
                         headers={"Referer": f"https://www.nseindia.com/reports/{key}"})
            r.raise_for_status()
            out = set()
            _walk_symbols(r.json(), out)
            if out:
                res[key] = out
        except Exception as e:
            log(f"  {key.upper()} API not reachable ({type(e).__name__})")
    return res


def fetch_bands(sess, today):
    """NSE complete price-band list -> ({symbol: band_pct}, date) or None."""
    for d in _recent_weekdays(today):
        try:
            df = _csv_from(sess, f"https://nsearchives.nseindia.com/content/equities/sec_list_{d.strftime('%d%m%Y')}.csv")
        except Exception:
            df = None
        if df is None:
            continue
        df.columns = [str(c).strip().lower() for c in df.columns]
        sc = [c for c in df.columns if "symbol" in c]
        bc = [c for c in df.columns if "band" in c]
        if not sc or not bc or len(df) < 500:
            continue
        band = pd.to_numeric(df[bc[0]].astype(str).str.extract(r"(\d+(?:\.\d+)?)")[0], errors="coerce")
        sym = df[sc[0]].astype(str).str.strip().str.upper()
        return {s_: float(b) for s_, b in zip(sym, band) if pd.notna(b)}, d
    return None


def _manual_list(name):
    p = os.path.join(SURV_DIR, name)
    if not os.path.exists(p):
        return None, None
    try:
        df = pd.read_csv(p)
        df.columns = [str(c).strip().lower() for c in df.columns]
        sc = [c for c in df.columns if "symbol" in c or "nse code" in c]
        if not sc:
            log(f"  {name}: needs a 'Symbol' column - skipped")
            return None, None
        return df, sc[0]
    except Exception as e:
        log("  could not read", name, e)
        return None, None


def load_surveillance(today, offline=False):
    """Fetch today's lists (cached; the last good list is reused if NSE is unreachable)."""
    path = os.path.join(CACHE_DIR, "surveillance.json")
    c = load_json(path, {})
    if not offline:
        try:
            sess = _nse_session()
            got = fetch_reg_ind(sess, today)
            if got:
                c["asm"] = dict(symbols=sorted(got[0]), asof=str(got[2]), src="NSE surveillance file")
                c["gsm"] = dict(symbols=sorted(got[1]), asof=str(got[2]), src="NSE surveillance file")
            else:
                api = fetch_asm_gsm_api(sess)
                for k, v in api.items():
                    c[k] = dict(symbols=sorted(v), asof=str(today), src="NSE report API")
            b = fetch_bands(sess, today)
            if b:
                c["bands"] = dict(map=b[0], asof=str(b[1]), src="NSE price-band list")
            save_json(path, c)
        except Exception as e:
            log("surveillance refresh failed:", e)
    asm = set(c.get("asm", {}).get("symbols", []))
    gsm = set(c.get("gsm", {}).get("symbols", []))
    bands = dict(c.get("bands", {}).get("map", {}))
    asof = {k: c.get(k, {}).get("asof") for k in ("asm", "gsm", "bands")}
    # manual drop-in files (union for ASM/GSM, override for bands)
    for key, target in (("asm.csv", asm), ("gsm.csv", gsm)):
        df, col = _manual_list(key)
        if df is not None:
            target.update(df[col].astype(str).str.strip().str.upper())
            asof[key[:3]] = asof.get(key[:3]) or str(dt.date.fromtimestamp(os.path.getmtime(os.path.join(SURV_DIR, key))))
    df, col = _manual_list("bands.csv")
    if df is not None:
        bc = [x for x in df.columns if "band" in x]
        if bc:
            for s_, v in zip(df[col].astype(str).str.strip().str.upper(), pd.to_numeric(df[bc[0]], errors="coerce")):
                if pd.notna(v):
                    bands[s_] = float(v)
            asof["bands"] = asof.get("bands") or str(dt.date.fromtimestamp(os.path.getmtime(os.path.join(SURV_DIR, "bands.csv"))))
    status = {}
    for k in ("asm", "gsm", "bands"):
        a = asof.get(k)
        if not a:
            status[k] = dict(state="missing", asof=None)
        else:
            age = (today - dt.date.fromisoformat(a)).days
            status[k] = dict(state="ok" if age <= SURV_STALE_DAYS else "stale", asof=a)
    log("surveillance lists:", {k: (v["state"], v["asof"]) for k, v in status.items()},
        f"| ASM {len(asm)}, GSM {len(gsm)}, bands {len(bands)}")
    return dict(asm=asm, gsm=gsm, bands=bands, status=status)


def surv_tags(sym, surv):
    tags = []
    if EXCLUDE_ASM and sym in surv["asm"]:
        tags.append("ASM")
    if EXCLUDE_GSM and sym in surv["gsm"]:
        tags.append("GSM")
    b = surv["bands"].get(sym)
    if b is not None and int(b) in SURV_EXCLUDE_BANDS:
        tags.append(f"{int(b)}% band")
    return tags


SURV_TEXT = {"ASM": "Under ASM (Additional Surveillance Measure)", "GSM": "Under GSM (Graded Surveillance Measure)",
             "2% band": "Price band restricted to 2%", "5% band": "Price band restricted to 5%"}

# =====================================================================================
#  optional Screener.in export (fills pledge, long-term averages, etc.)
# =====================================================================================
SCREENER_ALIASES = {
    "nse code": "symbol", "symbol": "symbol",
    "average return on capital employed 10years": "roce_avg", "average return on capital employed 5years": "roce_avg5",
    "average return on capital employed 3years": "roce_avg3", "return on capital employed": "roce_latest",
    "average return on equity 10years": "roe_avg", "average return on equity 5years": "roe_avg5",
    "average return on equity 3years": "roe_avg3",
    "debt to equity": "de", "interest coverage ratio": "int_cov",
    "pledged percentage": "pledge", "promoter holding": "promoter",
    "sales growth 5years": "rev_cagr", "sales growth 3years": "rev_cagr3",
    "profit growth 5years": "pat_cagr", "profit growth 3years": "pat_cagr3",
    "peg ratio": "peg_s", "piotroski score": "piotroski", "piotroski f-score": "piotroski", "piotroski": "piotroski",
}
PCT_KEYS = {"roce_avg", "roce_avg5", "roce_avg3", "roce_latest", "roe_avg", "roe_avg5", "roe_avg3",
            "rev_cagr", "rev_cagr3", "pat_cagr", "pat_cagr3"}


def _file_date_ts(path):
    """Date of a Screener export: a date in the file name (2026-12-01 or 20261201) wins over the modified
    time - on GitHub every file looks 'new' after a checkout, so name the file with its date."""
    name = os.path.basename(path)
    m = re.search(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})", name)
    if m:
        try:
            return time.mktime(dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).timetuple())
        except Exception:
            pass
    return os.path.getmtime(path)


def import_screener_downloads():
    """Auto-import: look in the Downloads folder for a fresh Screener.in export (any .xlsx/.csv with an
    'NSE Code' column, saved in the last 45 days) and copy it into screener_export/ if it is newer
    than what is already there. You only click Export on Screener; this does the rest."""
    try:
        import shutil, time
        dl = os.path.join(os.path.expanduser("~"), "Downloads")
        if not os.path.isdir(dl):
            return
        os.makedirs(SCREENER_DIR, exist_ok=True)
        have = [os.path.getmtime(os.path.join(SCREENER_DIR, x)) for x in os.listdir(SCREENER_DIR)
                if x.lower().endswith((".csv", ".xlsx", ".xls"))]
        newest_have = max(have) if have else 0
        cands = []
        for x in os.listdir(dl):
            fp = os.path.join(dl, x)
            if not x.lower().endswith((".csv", ".xlsx", ".xls")) or x.startswith("~$"):
                continue
            m = os.path.getmtime(fp)
            if m > newest_have and time.time() - m < 45 * 86400:
                cands.append((m, fp))
        for m, fp in sorted(cands, reverse=True):
            try:
                head = pd.read_csv(fp, nrows=3) if fp.lower().endswith(".csv") else pd.read_excel(fp, nrows=3)
                names = [str(c).strip().lower() for c in head.columns]
            except Exception:
                continue
            if "nse code" in names and len(names) >= 5:
                dest = os.path.join(SCREENER_DIR, "screener_" + time.strftime("%Y%m%d", time.localtime(m))
                                    + os.path.splitext(fp)[1].lower())
                shutil.copy2(fp, dest)
                log("Screener export found in Downloads and imported:", os.path.basename(fp))
                return
    except Exception as e:
        log("Screener auto-import skipped:", e)


def load_screener():
    """Returns {SYMBOL: {metric: value}} from any .csv/.xlsx in screener_export/ (newest file wins)."""
    import_screener_downloads()
    out = {}
    if not os.path.isdir(SCREENER_DIR):
        return out
    files = sorted([os.path.join(SCREENER_DIR, x) for x in os.listdir(SCREENER_DIR)
                    if x.lower().endswith((".csv", ".xlsx", ".xls"))], key=_file_date_ts)
    for p in files:
        try:
            df = pd.read_csv(p) if p.lower().endswith(".csv") else pd.read_excel(p)
        except Exception as e:
            log("could not read", p, e)
            continue
        cols = {c: SCREENER_ALIASES.get(str(c).strip().lower()) for c in df.columns}
        if "symbol" not in cols.values():
            log(f"  {os.path.basename(p)}: no 'NSE Code' column - add it to the Screener export. Skipped.")
            continue
        symcol = [c for c, v in cols.items() if v == "symbol"][0]
        for _, row in df.iterrows():
            s = str(row[symcol]).strip().upper()
            if not s or s == "NAN":
                continue
            d = out.setdefault(s, {})
            for c, key in cols.items():
                if key and key != "symbol":
                    v = f(row[c])
                    if v is not None:
                        d[key] = v / 100.0 if key in PCT_KEYS else v
    log(f"Screener exports merged for {len(out)} symbols")
    return out


# =====================================================================================
#  3. derive metrics, score, filter
# =====================================================================================
def classify(sector, industry):
    s, i = (sector or "").lower(), (industry or "").lower()
    if s == "financial services":
        return "bfsi"
    if s in CYCLICAL_SECTORS or any(k in i for k in CYCLICAL_KEYWORDS):
        return "cyclical"
    return "standard"


def derive(rec, price, mcap_cr, screener=None):
    sr = rec.get("series") or {}
    g = {k: pad(sr.get(k)) for k in ["revenue", "ebit", "ebitda", "ni", "eps", "interest", "assets", "cur_liab",
                                       "equity", "debt", "cash", "cfo", "capex", "fcf"]}
    ni = g["ni"]
    years = len([x for x in ni if x is not None])
    roce_i = [safe_div(g["ebit"][i], (g["assets"][i] - g["cur_liab"][i]) if g["assets"][i] is not None and g["cur_liab"][i] is not None else None) for i in range(5)]
    roe_i = [safe_div(ni[i], g["equity"][i]) if (g["equity"][i] or 0) > 0 else None for i in range(5)]
    m = {"years": years, "ni_positive_all": all((x or 0) > 0 for x in ni if x is not None) if years else None}
    m["roce_avg"] = mean_ok(roce_i)
    m["roe_avg"] = mean_ok(roe_i)
    m["roa_latest"] = safe_div(ni[0], g["assets"][0])
    eq0 = g["equity"][0]
    m["de"] = safe_div(g["debt"][0], eq0) if (eq0 or 0) > 0 and g["debt"][0] is not None else None
    ic = safe_div(g["ebit"][0], abs(g["interest"][0])) if g["interest"][0] not in (None, 0) else None
    if ic is None and g["debt"][0] is not None and g["assets"][0]:
        ic = 50.0 if g["debt"][0] / g["assets"][0] < 0.02 else None
    m["int_cov"] = None if ic is None else min(ic, 50.0)
    m["rev_cagr"] = cagr(g["revenue"])
    pc = cagr(ni)
    m["pat_cagr"] = pc
    m["pat_yoy"] = None if (ni[1] is None or ni[0] is None or ni[1] <= 0) else max(-1.0, min(1.5, ni[0] / ni[1] - 1))
    m["eps_cagr"] = cagr(g["eps"])
    m["rev_yoy"] = None if (g["revenue"][0] is None or g["revenue"][1] in (None, 0) or g["revenue"][1] < 0) else g["revenue"][0] / g["revenue"][1] - 1
    m["eps_yoy"] = None if (g["eps"][0] is None or g["eps"][1] is None or g["eps"][1] <= 0) else g["eps"][0] / g["eps"][1] - 1
    cv = [x for x in g["cfo"] if x is not None]            # newest first
    if len(cv) >= 3:
        m["cfo_never_neg"] = 0.0 if any(x < 0 for x in cv) else 1.0
        downs = sum(1 for a, b in zip(cv[:-1], cv[1:]) if a < b)          # a = newer year, b = older year
        m["cfo_rising"] = 1.0 if (cv[0] > cv[-1] and downs <= 1) else 0.0
    else:
        m["cfo_never_neg"], m["cfo_rising"] = None, None
    pairs = [(c, n) for c, n in zip(g["cfo"], ni) if c is not None and n is not None]
    m["cfo_pat"] = safe_div(sum(c for c, _ in pairs), sum(n for _, n in pairs)) if pairs and sum(n for _, n in pairs) > 0 else None
    fcf_i = []
    for i in range(5):
        if g["fcf"][i] is not None:
            fcf_i.append(g["fcf"][i])
        elif g["cfo"][i] is not None and g["capex"][i] is not None:
            fcf_i.append(g["cfo"][i] + g["capex"][i])
        else:
            fcf_i.append(None)
    fp = [(a, n) for a, n in zip(fcf_i, ni) if a is not None and n is not None]
    m["fcf_pat"] = safe_div(sum(a for a, _ in fp), sum(n for _, n in fp)) if fp and sum(n for _, n in fp) > 0 else None
    # ---- growth-track metrics (margins, runway, EV/Sales vs growth)
    rv = g["revenue"]
    mg = [safe_div(g["ebit"][i], rv[i]) if (rv[i] or 0) > 0 else None for i in range(5)]
    mgv = [x for x in mg if x is not None]                                  # newest first
    m["op_margin"] = mgv[0] if mgv else None
    m["margin_delta"] = (mgv[0] - mgv[-1]) if len(mgv) >= 2 else None
    m["margin_up"] = None if m["margin_delta"] is None else (1.0 if m["margin_delta"] > 0 else 0.0)
    m["ni_improving"] = None if (ni[0] is None or ni[1] is None) else (1.0 if ni[0] > ni[1] else 0.0)
    c0, d0 = g["cash"][0], g["debt"][0]
    m["net_cash"] = None if (c0 is None or d0 is None) else (1.0 if c0 >= d0 else 0.0)
    cf0 = g["cfo"][0]
    m["cfo_margin"] = safe_div(cf0, rv[0]) if (rv[0] or 0) > 0 else None
    cvv = [x for x in g["cfo"] if x is not None]
    m["cfo_improving"] = None if len(cvv) < 2 else (1.0 if cvv[0] > cvv[-1] else 0.0)
    burn = None
    if g["fcf"][0] is not None or (cf0 is not None and g["capex"][0] is not None):
        fc = g["fcf"][0] if g["fcf"][0] is not None else cf0 + g["capex"][0]
        burn = max(0.0, -fc)
    m["runway"] = None if (c0 is None or burn is None) else (99.0 if burn == 0 else min(99.0, c0 / burn))
    # ---- valuation on today's EOD price
    shares = rec.get("shares")
    eps = rec.get("eps")
    pe = (price / eps) if (eps and eps > 0) else (mcap_cr * 1e7 / ni[0] if (ni[0] or 0) > 0 else None)
    m["pe"] = pe if (pe and 0 < pe < 1000) else None
    pb = mcap_cr * 1e7 / eq0 if (eq0 or 0) > 0 else rec.get("pb_info")
    m["pb"] = pb if (pb and pb > 0) else None
    ev = None
    if g["debt"][0] is not None or g["cash"][0] is not None:
        ev = mcap_cr * 1e7 + (g["debt"][0] or 0) - (g["cash"][0] or 0)
    ebitda0 = g["ebitda"][0] if g["ebitda"][0] else g["ebit"][0]
    m["ev_ebitda"] = safe_div(ev, ebitda0) if (ebitda0 or 0) > 0 and ev else None
    evs = safe_div(ev, rv[0]) if (rv[0] or 0) > 0 and ev else None
    m["ev_sales"] = evs
    if m["pe"]:
        m["ey_spread"] = 1.0 / m["pe"] - G_SEC_YIELD
        gr = min(pc, 0.35) if pc is not None else None
        m["peg"] = (m["pe"] / (gr * 100)) if (gr is not None and gr > 0.02) else (9.9 if gr is not None else None)
    else:
        m["ey_spread"], m["peg"] = None, None
    ins = rec.get("insiders")
    m["promoter"] = ins * 100 if ins is not None else None
    m["pledge"] = None
    # ---- Screener overrides (long-term averages, pledge, promoter)
    if screener:
        m["piotroski"] = screener.get("piotroski") if screener else None
        for key in ["roce_avg", "roe_avg", "de", "int_cov", "pledge", "promoter", "rev_cagr", "pat_cagr"]:   # eps growth stays on Yahoo data
            v = screener.get(key)
            if v is None and key == "roce_avg":
                v = screener.get("roce_avg5", screener.get("roce_avg3"))
            if v is None and key == "roe_avg":
                v = screener.get("roe_avg5", screener.get("roe_avg3"))
            if v is None and key == "rev_cagr":
                v = screener.get("rev_cagr3")
            if v is None and key == "pat_cagr":
                v = screener.get("pat_cagr3")
            if v is not None:
                m[key] = min(v, 50.0) if key == "int_cov" else v
    rc = m.get("rev_cagr")
    m["evs_g"] = (m["ev_sales"] / (rc * 100)) if (m.get("ev_sales") and rc is not None and rc > 0.02) else None
    # Screener's own PEG is used when it is available and Yahoo-based PEG could not be worked out
    if screener and screener.get("peg_s") is not None and (m.get("peg") is None or m["peg"] >= 9):
        m["peg"] = screener["peg_s"] if screener["peg_s"] > 0 else m.get("peg")
    return m


def pick_track(base, m):
    """A standard-business stock with fast sales growth AND (high PE, no PE, or a recent loss) is judged on the
    Growth (new-age) track. Banks/NBFCs and cyclicals keep their own tracks."""
    if base != "standard":
        return base
    rc, pe = m.get("rev_cagr"), m.get("pe")
    if rc is not None and rc >= GROWTH_TRIGGER_REV_CAGR and (pe is None or pe > GROWTH_TRIGGER_PE or m.get("ni_positive_all") is False):
        return "growth"
    return base


def growth_checks(m):
    why = []
    rc = m.get("rev_cagr")
    if rc is not None and rc < GROWTH_MIN_REV_CAGR:
        why.append(f"Sales growth {rc * 100:.1f}% < {GROWTH_MIN_REV_CAGR * 100:.0f}%")
    if m.get("rev_yoy") is not None and m["rev_yoy"] <= 0:
        why.append("Sales fell in the latest year")
    if m.get("ni_improving") == 0.0:
        why.append("Profit not improving in the latest year")
    if m.get("margin_up") == 0.0:
        why.append("Operating margin not improving")
    if m.get("cfo_improving") == 0.0:
        why.append("Operating cash flow not improving")
    if m.get("de") is not None and m["de"] > GROWTH_DE_MAX and m.get("net_cash") != 1.0:
        why.append(f"Debt/Equity {m['de']:.2f} > {GROWTH_DE_MAX} and no net cash")
    if m.get("runway") is not None and m["runway"] < GROWTH_MIN_RUNWAY_YEARS:
        why.append(f"Cash runway {m['runway']:.1f} years < {GROWTH_MIN_RUNWAY_YEARS:.0f}")
    peg, evg = m.get("peg"), m.get("evs_g")
    peg_ok = peg is not None and peg < GROWTH_PEG_MAX
    evg_ok = evg is not None and evg < GROWTH_EVS_G_MAX
    if (peg is not None or evg is not None) and not (peg_ok or evg_ok):
        why.append("Too expensive for its growth (PEG " + ("n/a" if peg is None or peg >= 9 else f"{peg:.2f}") +
                   ", EV/Sales per growth-% " + ("n/a" if evg is None else f"{evg:.2f}") + ")")
    return why


def score_stock(m, track):
    rules = RULES[track]
    tot_w = sum(r[2] for r in rules)
    avail_w, pts = 0.0, 0.0
    bsum = {b: [0.0, 0.0, 0.0] for b in BUCKETS}   # earned, available, full-weight
    for b, key, w, zero, full in rules:
        bsum[b][2] += w
        v = m.get(key)
        if v is None:
            continue
        p = w * lin(v, zero, full)
        pts += p
        avail_w += w
        bsum[b][0] += p
        bsum[b][1] += w
    total = 100.0 * pts / avail_w if avail_w else 0.0
    coverage = avail_w / tot_w if tot_w else 0.0
    bars = [None if bsum[b][1] == 0 else round(bsum[b][0] / bsum[b][1], 3) for b in BUCKETS]
    weights = [bsum[b][2] for b in BUCKETS]
    return round(total, 1), round(coverage, 2), bars, weights


def hard_filters(m, track, mcap_cr, turnover_cr, coverage):
    why = []
    flt = FILTERS[track]
    if mcap_cr < MIN_MCAP_CR:
        why.append(f"Market cap below Rs {MIN_MCAP_CR} cr")
    if turnover_cr is not None and turnover_cr < MIN_AVG_TURNOVER_CR:
        why.append(f"Illiquid (avg traded value Rs {turnover_cr:.2f} cr/day)")
    if coverage < MIN_COVERAGE or m["years"] < MIN_YEARS:
        why.append("Insufficient fundamental data")
        return why
    if flt.get("no_loss_years") and m.get("ni_positive_all") is False:
        why.append("Loss-making year in last results")
    if track == "cyclical" and m.get("ni_positive_all") is False and (m.get("pat_yoy") is not None and m["pat_yoy"] < -0.5):
        why.append("Profit collapsed more than 50% in latest year")
    if "roce_avg" in flt and m.get("roce_avg") is not None and m["roce_avg"] < flt["roce_avg"]:
        why.append(f"Avg ROCE {m['roce_avg'] * 100:.1f}% < {flt['roce_avg'] * 100:.0f}%")
    if "roe_avg" in flt and m.get("roe_avg") is not None and m["roe_avg"] < flt["roe_avg"]:
        why.append(f"Avg ROE {m['roe_avg'] * 100:.1f}% < {flt['roe_avg'] * 100:.0f}%")
    if "de_max" in flt and m.get("de") is not None and m["de"] > flt["de_max"]:
        why.append(f"Debt/Equity {m['de']:.2f} > {flt['de_max']}")
    if "int_cov" in flt and m.get("int_cov") is not None and m["int_cov"] < flt["int_cov"]:
        why.append(f"Interest cover {m['int_cov']:.1f}x < {flt['int_cov']}x")
    if "cfo_pat" in flt and m.get("cfo_pat") is not None and m["cfo_pat"] < flt["cfo_pat"]:
        why.append(f"CFO/PAT {m['cfo_pat']:.2f} < {flt['cfo_pat']}")
    if "pledge_max" in flt and m.get("pledge") is not None and m["pledge"] > flt["pledge_max"]:
        why.append(f"Promoter pledge {m['pledge']:.1f}% > {flt['pledge_max']:.0f}%")
    # ---- valuation vs growth, growth, cash-flow quality
    if "peg_max" in flt and m.get("peg") is not None and m["peg"] >= flt["peg_max"]:
        why.append("PEG not computable (profit growth too low)" if m["peg"] >= 9 else f"PEG {m['peg']:.2f} not below {flt['peg_max']}")
    for key, lab in (("rev_cagr", "Sales"), ("pat_cagr", "Profit"), ("eps_cagr", "EPS")):
        lim = flt.get(key + "_min")
        if lim is not None and m.get(key) is not None and m[key] < lim:
            why.append(f"{lab} growth {m[key] * 100:.1f}% < {lim * 100:.0f}%")
    if flt.get("latest_growth"):
        for key, lab in (("rev_yoy", "Sales"), ("pat_yoy", "Profit"), ("eps_yoy", "EPS")):
            if m.get(key) is not None and m[key] <= 0:
                why.append(f"{lab} fell in the latest year")
    if flt.get("piotroski_min") is not None and m.get("piotroski") is not None and m["piotroski"] < flt["piotroski_min"]:
        why.append(f"Piotroski score {m['piotroski']:.0f} not above {flt['piotroski_min'] - 1}")
    if flt.get("cfo_never_neg") and m.get("cfo_never_neg") == 0.0:
        why.append("Operating cash flow negative in a past year")
    if flt.get("cfo_rising") and m.get("cfo_rising") == 0.0:
        why.append("Operating cash flow not rising")
    if track == "growth":
        why += growth_checks(m)
    return why


def build_table(symbols, prices, cache, screener, surv):
    rows = []
    for s in symbols:
        rec, pr = cache.get(s), prices.get(s)
        if not rec or not pr or rec.get("bad") or not rec.get("shares"):
            continue
        mcap = pr["last"] * rec["shares"] / 1e7
        if mcap < MIN_MCAP_CR:
            continue
        base = classify(rec.get("sector"), rec.get("industry"))
        if not rec.get("heavy"):
            continue
        m = derive(rec, pr["last"], mcap, screener.get(s))
        track = pick_track(base, m)
        sc, cov, bars, wts = score_stock(m, track)
        why = hard_filters(m, track, mcap, pr.get("turnover_cr"), cov)
        sv = surv_tags(s, surv)
        why = [SURV_TEXT[t] for t in sv] + why        # surveillance reasons shown first
        notes = []
        if track == "bfsi":
            notes.append("BFSI: confirm GNPA / NNPA / CAR manually")
        if track == "cyclical":
            notes.append("Cyclical: judge on through-cycle ROCE, EV/EBITDA, P/B")
        if track == "growth":
            notes.append("Growth / new-age: judged on growth-adjusted valuation, margins, cash runway")
        if m.get("pledge") is None:
            notes.append("pledge n/a")
        rows.append(dict(s=s, n=rec.get("name") or s, sec=rec.get("sector") or "Unclassified", tr=track,
                         mc=round(mcap, 1), p=round(pr["last"], 2), r1y=pr.get("ret1y"), sc=sc, cov=cov,
                         b=bars, bw=wts, m={k: (None if v is None or isinstance(v, bool) else round(v, 4)) for k, v in m.items() if k not in ("years", "ni_positive_all")},
                         yrs=m["years"], el=(len(why) == 0), fr=why, notes=notes, sv=sv))
    df = pd.DataFrame(rows)
    if df.empty:
        return rows
    el = df[df.el].sort_values("sc", ascending=False)
    rank = {s: i + 1 for i, s in enumerate(el.s)}
    for r in rows:
        r["rk"] = rank.get(r["s"])
    rows.sort(key=lambda r: (r["rk"] is None, r["rk"] or 0, -r["sc"]))
    return rows


# =====================================================================================
#  4. model portfolios
#     ENTRY only on rebalance days  |  EXIT any day (criteria or stop-loss)  |  Rs P&L + drawdown
# =====================================================================================
def month_key(d):
    return (d.year, d.month)


def quarter_key(d):
    return (d.year, (d.month - 1) // 3)


def is_due(freq, last, today):
    if last is None:
        return True
    if freq == "weekly":
        # Monday rebalance: the first run of each new calendar week (Monday, or the next trading day if Monday was a holiday)
        return today.isocalendar()[:2] != last.isocalendar()[:2]
    if freq == "fortnightly":
        return (today - last).days >= 14
    if freq == "quarterly":
        return quarter_key(today) != quarter_key(last)
    return month_key(today) != month_key(last)          # monthly


def next_date(freq, last):
    if last is None:
        return None
    if freq == "weekly":
        return last + dt.timedelta(days=7 - last.weekday())     # the coming Monday
    if freq == "fortnightly":
        return last + dt.timedelta(days=14)
    if freq == "quarterly":
        y, q = quarter_key(last)
        y, q = y + (q + 1) // 4, (q + 1) % 4
        return dt.date(y, q * 3 + 1, 1)
    y, mth = (last.year + (last.month // 12), (last.month % 12) + 1)
    return dt.date(y, mth, 1)


def new_model(date):
    return dict(start=str(date), capital=float(INITIAL_CAPITAL), cash=float(INITIAL_CAPITAL), last_rebalance=None,
                holdings={}, realised=0.0, peak=float(INITIAL_CAPITAL), maxdd_abs=0.0, maxdd_pct=0.0, maxdd_date=None,
                closed=[], events=[], cooldown={}, nav=[], bench0=None)


def _data_only_failure(r):
    return bool(r["fr"]) and all(x.startswith("Insufficient fundamental data") for x in r["fr"])


def exit_reason(h, r, N):
    """Returns the exit reason for one holding today, or None. Checked on EVERY run, not just rebalance days."""
    if r is None:
        return None
    px, ep = r["p"], h["entry_price"]
    if px <= ep * (1 - STOP_LOSS_PCT):
        return f"Stop-loss {STOP_LOSS_PCT * 100:.0f}% hit (entry {ep:,.2f} -> {px:,.2f})"
    if EXIT_ON_FILTER_FAIL and not r["el"] and not _data_only_failure(r):
        return "Exit criteria: " + "; ".join(r["fr"][:2])
    if r["sc"] < EXIT_MIN_SCORE and not _data_only_failure(r):
        return f"Exit criteria: score fell to {r['sc']:.1f} (below {EXIT_MIN_SCORE:.0f})"
    if r["rk"] and r["rk"] > N * EXIT_RANK_MULT:
        return f"Exit criteria: rank slipped to #{r['rk']} (beyond #{int(N * EXIT_RANK_MULT)})"
    return None


def process_model(st, N, freq, by_sym, ranked, sector_of, date, bench, force=False):
    """Run one day for one model portfolio. Mutates st. Returns list of today's events."""
    today_events = []
    voided = 0
    # ---- 1. exits (every day)
    for sym in list(st["holdings"].keys()):
        h = st["holdings"][sym]
        r = by_sym.get(sym)
        why = exit_reason(h, r, N)
        if why and h["entry_date"] == str(date) and not why.startswith("Stop-loss"):
            # Bought earlier TODAY and the data of today's later run says it should not be held (for example the
            # first run used Yahoo data only, a later run also had the Screener file). Today's EOD portfolio is
            # defined by today's final data, so the buy is cancelled at no cost - it is not a trade.
            st["cash"] += h["cost"]
            st["events"] = [e for e in st["events"] if not (e["d"] == str(date) and e["s"] == sym and e["a"] == "BUY")]
            today_events.append(dict(d=str(date), s=sym, a="VOID", p=h["entry_price"], q=h["qty"], pnl=0.0,
                                     why="Buy cancelled same day (data updated): " + why, n=(r or {}).get("n", sym)))
            del st["holdings"][sym]
            voided += 1
        elif why:
            px = r["p"]
            proceeds = h["qty"] * px * (1 - COST_PCT_PER_SIDE)
            pnl = proceeds - h["cost"]
            st["cash"] += proceeds
            st["realised"] += pnl
            ev = dict(d=str(date), s=sym, a="EXIT", p=round(px, 2), q=h["qty"], pnl=round(pnl, 2),
                      pct=round(pnl / h["cost"], 4) if h["cost"] else None, why=why,
                      n=(r or {}).get("n", sym), ep=h["entry_price"], ed=h["entry_date"])
            st["closed"].append(ev)
            st["cooldown"][sym] = str(date)
            today_events.append(ev)
            del st["holdings"][sym]
        elif r is not None:
            h["last_px"] = r["p"]
    # ---- 2. entries (rebalance days only)
    last = dt.date.fromisoformat(st["last_rebalance"]) if st["last_rebalance"] else None
    if force or voided or is_due(freq, last, date):
        if last is None and not START_IMMEDIATELY:
            st["last_rebalance"] = str(date)               # sit in cash until the next rebalance day
        else:
            cap = max(1, math.ceil(N * MAX_PER_SECTOR_FRACTION))
            gcap = max(1, int(N * GROWTH_MAX_FRACTION))
            gcnt = sum(1 for sy in st["holdings"] if (by_sym.get(sy) or {}).get("tr") == "growth")
            cnt = {}
            for s in st["holdings"]:
                k = sector_of.get(s) or s
                cnt[k] = cnt.get(k, 0) + 1
            value = st["cash"] + sum(h["qty"] * h.get("last_px", h["entry_price"]) for h in st["holdings"].values())
            slot = value / N
            for sym in ranked:
                if len(st["holdings"]) >= N:
                    break
                if sym in st["holdings"]:
                    continue
                cd = st["cooldown"].get(sym)
                if cd and (date - dt.date.fromisoformat(cd)).days < COOLDOWN_DAYS:
                    continue
                k = sector_of.get(sym) or sym
                if k == "Unclassified":
                    k = sym
                if cnt.get(k, 0) >= cap:
                    continue
                r = by_sym[sym]
                if r["sc"] < ENTRY_MIN_SCORE:
                    break                                   # ranked list is sorted by score: nobody below qualifies
                if r.get("tr") == "growth" and gcnt >= gcap:
                    continue                                # growth sleeve is full
                px = r["p"]
                amt = min(slot, st["cash"])
                qty = int(amt // (px * (1 + COST_PCT_PER_SIDE)))
                if qty < 1:
                    continue
                cost = qty * px * (1 + COST_PCT_PER_SIDE)
                st["cash"] -= cost
                st["holdings"][sym] = dict(qty=qty, entry_price=px, entry_date=str(date), cost=cost, last_px=px)
                if r.get("tr") == "growth":
                    gcnt += 1
                cnt[k] = cnt.get(k, 0) + 1
                ev = dict(d=str(date), s=sym, a="BUY", p=round(px, 2), q=qty, why=f"Rebalance day: rank #{r['rk']}, score {r['sc']}",
                          n=r["n"])
                today_events.append(ev)
            st["last_rebalance"] = str(date)
    # ---- 3. mark to market, drawdown
    val = st["cash"] + sum(h["qty"] * h.get("last_px", h["entry_price"]) for h in st["holdings"].values())
    st["peak"] = max(st["peak"], val)
    dd_abs = st["peak"] - val
    dd_pct = dd_abs / st["peak"] if st["peak"] else 0.0
    if dd_pct > st["maxdd_pct"]:
        st["maxdd_pct"], st["maxdd_abs"], st["maxdd_date"] = dd_pct, dd_abs, str(date)
    if bench is not None and st["bench0"] is None:
        st["bench0"] = bench
    rec = [str(date), round(val, 2), bench]
    if st["nav"] and st["nav"][-1][0] == str(date):
        st["nav"][-1] = rec
    else:
        st["nav"].append(rec)
    if today_events:
        st["events"] = (st["events"] + [e for e in today_events if e["a"] != "VOID"])[-120:]
    return today_events


def summarise_model(key, N, freq, st, by_sym, date, bench_name):
    holdings, tot_cost, tot_val = [], 0.0, 0.0
    for s, h in st["holdings"].items():
        r = by_sym.get(s)
        px = h.get("last_px", h["entry_price"])
        val = h["qty"] * px
        tot_cost += h["cost"]
        tot_val += val
        review = ""
        if r is None:
            review = "No data today - check the stock"
        elif not r["el"]:
            review = "Fails filter now: " + "; ".join(r["fr"][:2])
        holdings.append(dict(s=s, n=(r or {}).get("n", s), sec=(r or {}).get("sec", ""), q=h["qty"], ep=h["entry_price"],
                             ed=h["entry_date"], px=px, cost=round(h["cost"], 2), val=round(val, 2),
                             pnl=round(val - h["cost"], 2), pct=round(val / h["cost"] - 1, 4) if h["cost"] else None,
                             sl=round(h["entry_price"] * (1 - STOP_LOSS_PCT), 2), rk=(r or {}).get("rk"),
                             sc=(r or {}).get("sc"), review=review))
    value = st["cash"] + tot_val
    peak = st["peak"]
    dd_abs = peak - value
    last = dt.date.fromisoformat(st["last_rebalance"]) if st["last_rebalance"] else None
    nd = next_date(freq, last)
    bench_pct = None
    if st["bench0"] and st["nav"] and st["nav"][-1][2]:
        bench_pct = st["nav"][-1][2] / st["bench0"] - 1
    wins = [c for c in st["closed"] if (c.get("pnl") or 0) > 0]
    holdings.sort(key=lambda x: -(x["val"] or 0))
    for h in holdings:
        h["w"] = round(100 * h["val"] / value, 2) if value else 0
    return dict(N=N, freq=freq, start=st["start"], last=st["last_rebalance"], next=str(nd) if nd else None,
                vac=N - len(holdings), capital=st["capital"], cash=round(st["cash"], 2), value=round(value, 2),
                ret_abs=round(value - st["capital"], 2), ret_pct=round(value / st["capital"] - 1, 5),
                realised=round(st["realised"], 2), unrealised=round(tot_val - tot_cost, 2),
                peak=round(peak, 2), dd_abs=round(dd_abs, 2), dd_pct=round(dd_abs / peak, 5) if peak else 0,
                maxdd_abs=round(st["maxdd_abs"], 2), maxdd_pct=round(st["maxdd_pct"], 5), maxdd_date=st["maxdd_date"],
                bench_pct=None if bench_pct is None else round(bench_pct, 5), trades=len(st["closed"]),
                win_rate=round(len(wins) / len(st["closed"]), 3) if st["closed"] else None,
                holdings=holdings, events=st["events"][-40:][::-1], closed=st["closed"][-60:][::-1],
                nav=st["nav"][-800:])


def run_portfolios(rows, date, state, bench, force=False):
    by_sym = {r["s"]: r for r in rows}
    ranked = [r["s"] for r in rows if r["rk"]]
    sector_of = {r["s"]: r["sec"] for r in rows}
    out, logs = {}, []
    for N in PORTFOLIO_SIZES:
        for freq in FREQUENCIES:
            key = f"N{N}_{freq}"
            st = state.setdefault(key, new_model(date))
            evs = process_model(st, N, freq, by_sym, ranked, sector_of, date, bench, force)
            for e in evs:
                logs.append([e["d"], key, e["a"], e["s"], e["p"], e["q"], e.get("pnl"), e["why"]])
            out[key] = summarise_model(key, N, freq, st, by_sym, date, "")
            out[key]["due_today"] = any(e["a"] == "BUY" for e in evs)
    return out, logs


# =====================================================================================
#  5. outputs
# =====================================================================================
def perf_frame(portfolios):
    out = []
    for key, p in portfolios.items():
        out.append(dict(Model=f"Top {p['N']} - {p['freq']}", Stocks=p["N"], Rebalance=p["freq"], Start=p["start"],
                        Capital_Rs=p["capital"], Value_Rs=p["value"], Return_Rs=p["ret_abs"], Return_pct=round(100 * p["ret_pct"], 2),
                        Realised_Rs=p["realised"], Unrealised_Rs=p["unrealised"], Peak_Rs=p["peak"],
                        Current_DD_Rs=p["dd_abs"], Current_DD_pct=round(100 * p["dd_pct"], 2),
                        Max_DD_Rs=p["maxdd_abs"], Max_DD_pct=round(100 * p["maxdd_pct"], 2), Max_DD_Date=p["maxdd_date"],
                        Benchmark_Return_pct=None if p["bench_pct"] is None else round(100 * p["bench_pct"], 2),
                        Closed_Trades=p["trades"], Win_Rate_pct=None if p["win_rate"] is None else round(100 * p["win_rate"], 1),
                        Holdings=len(p["holdings"]), Cash_Rs=p["cash"]))
    return pd.DataFrame(out)


def write_excel(path, rows, portfolios, meta):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    flat = []
    for r in rows:
        d = dict(Rank=r["rk"], Symbol=r["s"], Company=r["n"], Sector=r["sec"], Track=r["tr"],
                 MCap_Cr=r["mc"], CMP=r["p"], Score=r["sc"], DataCoverage=r["cov"],
                 Eligible="YES" if r["el"] else "NO", Surveillance=", ".join(r["sv"]), Why_Not="; ".join(r["fr"]), Notes="; ".join(r["notes"]))
        for k, v in r["m"].items():
            d[k] = v
        for i, b in enumerate(BUCKETS):
            d[b + "_pct"] = None if r["b"][i] is None else round(100 * r["b"][i])
        flat.append(d)
    df = pd.DataFrame(flat)
    hold, closed, acts = [], [], []
    for key, p in portfolios.items():
        model = f"Top {p['N']} - {p['freq']}"
        for h in p["holdings"]:
            hold.append(dict(Model=model, Symbol=h["s"], Company=h["n"], Sector=h["sec"], Qty=h["q"], EntryDate=h["ed"],
                             EntryPrice=h["ep"], CMP=h["px"], Invested_Rs=h["cost"], Value_Rs=h["val"], PnL_Rs=h["pnl"],
                             PnL_pct=None if h["pct"] is None else round(100 * h["pct"], 2), StopLossPrice=h["sl"],
                             Weight_pct=h["w"], Rank=h["rk"], Score=h["sc"], Review=h["review"]))
        for c in p["closed"]:
            closed.append(dict(Model=model, Symbol=c["s"], Company=c.get("n"), Qty=c["q"], EntryDate=c.get("ed"), EntryPrice=c.get("ep"),
                               ExitDate=c["d"], ExitPrice=c["p"], PnL_Rs=c["pnl"], PnL_pct=None if c.get("pct") is None else round(100 * c["pct"], 2),
                               Reason=c["why"]))
        for e in p["events"]:
            acts.append(dict(Model=model, Date=e["d"], Action=e["a"], Symbol=e["s"], Company=e.get("n"), Price=e["p"], Qty=e["q"], Reason=e["why"]))
    perf = perf_frame(portfolios)
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        pd.DataFrame([dict(Report="MAK ALPHA - Fundamental Rebalance Dashboard", Firm="MAK Capital - Growing Wealth Together",
                           DataDate=meta["data_date"], Universe_above_500cr=meta["mcap_ok"], Scored=meta["scored"],
                           Eligible=meta["eligible"], StopLoss_pct=int(STOP_LOSS_PCT * 100), Capital_per_model_Rs=INITIAL_CAPITAL,
                           SignedBy="Mandarr A Kashikar")]).T.to_excel(xw, sheet_name="Summary", header=False)
        perf.to_excel(xw, sheet_name="Performance", index=False)
        pd.DataFrame(hold).to_excel(xw, sheet_name="Holdings", index=False)
        pd.DataFrame(closed).to_excel(xw, sheet_name="Closed Trades", index=False)
        pd.DataFrame(acts).to_excel(xw, sheet_name="Recent Actions", index=False)
        df.to_excel(xw, sheet_name="Ranked Universe", index=False)
        df[df.Eligible == "NO"][["Symbol", "Company", "Sector", "MCap_Cr", "Score", "Why_Not"]].to_excel(xw, sheet_name="Rejected", index=False)
        from openpyxl.styles import Font, PatternFill
        for ws in xw.book.worksheets:
            if ws.title != "Summary":
                ws.freeze_panes = "B2"
                for c in ws[1]:
                    c.font = Font(bold=True, color="FFFFFF")
                    c.fill = PatternFill("solid", fgColor="004964")
            for col in ws.columns:
                ws.column_dimensions[col[0].column_letter].width = min(max(len(str(col[0].value or "")) + 3, 11), 34)


def write_html(path, rows, portfolios, meta):
    tpl = open(os.path.join(BASE, "dashboard_template.html"), "r", encoding="utf-8").read()
    logo = base64.b64encode(open(os.path.join(BASE, "mak_logo.png"), "rb").read()).decode()
    data = dict(meta=meta, stocks=rows, portfolios=portfolios, buckets=BUCKETS,
                config=dict(min_mcap=MIN_MCAP_CR, gsec=G_SEC_YIELD, cap=MAX_PER_SECTOR_FRACTION, min_turnover=MIN_AVG_TURNOVER_CR,
                            filters=FILTERS, sizes=PORTFOLIO_SIZES, freqs=FREQUENCIES, capital=INITIAL_CAPITAL, sl=STOP_LOSS_PCT,
                            exit_min=EXIT_MIN_SCORE, exit_rank=EXIT_RANK_MULT, cost=COST_PCT_PER_SIDE, cooldown=COOLDOWN_DAYS,
                            bench=BENCHMARK_NAME))
    payload = json.dumps(data, allow_nan=False, separators=(",", ":")).replace("</", "<\\/")
    html = tpl.replace("__LOGO__", logo).replace("__DATA__", payload)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(html)


def clean_for_json(rows):
    for r in rows:
        if r["r1y"] is not None:
            r["r1y"] = round(r["r1y"], 3)
    return rows


def get_benchmark(yf, data_date):
    try:
        d = yf.download(BENCHMARK_TICKER, period="10d", interval="1d", auto_adjust=False, progress=False)
        c = d["Close"]
        if isinstance(c, pd.DataFrame):
            c = c.iloc[:, 0]
        c = c.dropna()
        if len(c) and abs((data_date - c.index[-1].date()).days) <= 3:
            return float(c.iloc[-1])
    except Exception as e:
        log("benchmark not available:", e)
    return None


def screener_age_days():
    """Days since the newest Screener export in screener_export/ (None = no file)."""
    try:
        fs = [_file_date_ts(os.path.join(SCREENER_DIR, x)) for x in os.listdir(SCREENER_DIR)
              if x.lower().endswith((".csv", ".xlsx", ".xls"))]
        return int((time.time() - max(fs)) // 86400) if fs else None
    except Exception:
        return None


def make_meta(a_demo, universe_total, symbols, prices, cache, rows, surv, data_date):
    mcap_ok = sum(1 for s in symbols if s in cache and s in prices and (cache[s].get("shares") or 0) and
                  prices[s]["last"] * cache[s]["shares"] / 1e7 >= MIN_MCAP_CR)
    return dict(data_date=str(data_date), generated=dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).strftime("%d %b %Y, %I:%M %p") + " IST",
                universe_total=universe_total, mcap_ok=mcap_ok, scored=len(rows),
                eligible=sum(1 for r in rows if r["el"]), demo=bool(a_demo),
                screener_age=screener_age_days(),
                no_pledge_data=sum(1 for r in rows if r["m"].get("pledge") is None),
                surv_status=surv["status"], surv_removed=sum(1 for r in rows if r["sv"]),
                surv_counts=dict(asm=sum(1 for r in rows if "ASM" in r["sv"]), gsm=sum(1 for r in rows if "GSM" in r["sv"]),
                                 b2=sum(1 for r in rows if "2% band" in r["sv"]), b5=sum(1 for r in rows if "5% band" in r["sv"])))


# =====================================================================================
#  REPORTS: running P&L by rebalance type, a separate report page and a PDF report card
# =====================================================================================
def _inr_grp(x, sign=False, decimals=0):
    """Indian digit grouping (lakh / crore). Plain 'Rs' prefix so it prints in every font."""
    neg = x < 0
    s = f"{abs(x):.{decimals}f}"
    ip, _, fp = s.partition(".")
    if len(ip) > 3:
        head, tail = ip[:-3], ip[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:]); head = head[:-2]
        if head: parts.insert(0, head)
        ip = ",".join(parts + [tail])
    out = ip + ("." + fp if fp else "")
    if neg: return "-Rs " + out
    return ("+Rs " if (sign and x > 0) else "Rs ") + out


def _fpc(x, sign=True):
    return f"{x * 100:+.2f}%" if sign else f"{x * 100:.2f}%"


def running_pnl_summary(portfolios):
    """Combine the models of each rebalance type: total running P&L (profit or loss), realised, unrealised, history."""
    out = []
    for f in FREQUENCIES:
        models = [portfolios[f"N{n}_{f}"] for n in PORTFOLIO_SIZES if f"N{n}_{f}" in portfolios]
        if not models: continue
        cap = sum(m["capital"] for m in models)
        val = sum(m["value"] for m in models)
        re_ = sum(m["realised"] for m in models)
        un = sum(m["unrealised"] for m in models)
        closed = [c for m in models for c in m["closed"]]
        wins = sum(1 for c in closed if (c.get("pnl") or 0) > 0)
        dates = sorted({r[0] for m in models for r in m["nav"]})
        hist = []
        for d in dates:
            tot = 0.0
            for m in models:
                v = None
                for r in m["nav"]:
                    if r[0] <= d: v = r[1]
                    else: break
                tot += v if v is not None else m["capital"]
            hist.append((d, tot - cap, (tot - cap) / cap))
        peak, mdd = cap, 0.0
        for d, p, _ in hist:
            v = cap + p
            peak = max(peak, v); mdd = min(mdd, v - peak)
        out.append(dict(freq=f, models=models, capital=cap, value=val, pnl=val - cap, pct=(val - cap) / cap if cap else 0,
                        realised=re_, unrealised=un, trades=len(closed), wins=wins, hist=hist,
                        maxdd=mdd, maxdd_pct=(mdd / cap if cap else 0),
                        holdings=sum(len(m["holdings"]) for m in models)))
    return out


def _movers(portfolios, k=5):
    seen = {}
    for m in portfolios.values():
        for h in m["holdings"]:
            seen.setdefault(h["s"], h)
    allh = sorted(seen.values(), key=lambda h: h["pct"], reverse=True)
    return allh[:k], allh[-k:][::-1]


def write_report_html(path, portfolios, meta):
    logo = base64.b64encode(open(os.path.join(BASE, "mak_logo.png"), "rb").read()).decode()
    summ = running_pnl_summary(portfolios)
    FN = dict(weekly="Weekly", monthly="Monthly", quarterly="Quarterly", fortnightly="Fortnightly")
    col = lambda v: "pos" if v > 0 else ("neg" if v < 0 else "")
    gcap = sum(s["capital"] for s in summ); gval = sum(s["value"] for s in summ)
    gp = gval - gcap
    h = []
    h.append(f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MAK Alpha Performance Report | MAK Capital</title><style>
:root{{--navy:#004964;--green:#00713B;--copper:#C5702B;--ink:#12232E;--muted:#5B6B76;--line:#E1E7EC;--red:#B3261E}}
*{{box-sizing:border-box}}body{{margin:0;background:#F4F7F9;color:var(--ink);font:14px/1.45 -apple-system,"Segoe UI",Roboto,Arial,sans-serif}}
.wm{{position:fixed;inset:0;display:flex;align-items:center;justify-content:center;pointer-events:none}}.wm img{{width:min(70vw,600px);opacity:.06}}
header{{background:#fff;border-bottom:3px solid var(--copper)}}.hd{{max-width:1100px;margin:0 auto;padding:12px 14px;display:flex;align-items:center;gap:14px;flex-wrap:wrap}}
.hd img{{height:52px}}.hd h1{{margin:0;font-size:20px;color:var(--navy)}}.tag{{color:var(--copper);font-weight:600;font-size:13px}}
.wrap{{position:relative;max-width:1100px;margin:0 auto;padding:0 14px 40px}}h2{{font-size:16px;color:var(--navy);margin:24px 0 8px}}
.card{{background:#fff;border:1px solid var(--line);border-radius:10px;padding:12px;overflow-x:auto}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}}
.big{{font-size:24px;font-weight:700}}.sub{{color:var(--muted);font-size:12px}}.pos{{color:var(--green)}}.neg{{color:var(--red)}}
table{{border-collapse:collapse;width:100%;font-size:13px}}th{{background:var(--navy);color:#fff;text-align:left;padding:7px 9px;white-space:nowrap}}
td{{padding:7px 9px;border-bottom:1px solid var(--line);white-space:nowrap}}.n{{text-align:right}}th.n{{text-align:right}}
.btn{{display:inline-block;padding:8px 14px;border-radius:8px;background:var(--navy);color:#fff;text-decoration:none;font-weight:600;font-size:13px;margin-right:8px}}
.btn.o{{background:#fff;color:var(--navy);border:1px solid var(--navy)}}.note{{font-size:12px;color:var(--muted);margin-top:18px}}
@media print{{.noprint{{display:none}}body{{background:#fff}}}}
</style></head><body><div class="wm"><img src="data:image/png;base64,{logo}"></div>
<header><div class="hd"><img src="data:image/png;base64,{logo}"><div style="flex:1"><h1>MAK Alpha &middot; Performance Report</h1>
<div class="tag">Growing Wealth Together</div></div><div class="sub">Data as of {meta['data_date']} &middot; generated {meta['generated']}</div></div></header>
<div class="wrap"><p class="noprint" style="margin-top:14px"><a class="btn" href="MAK_Alpha_Report_Card.pdf" download>Download report card (PDF)</a><a class="btn o" href="./">Back to dashboard</a><a class="btn o" id="shr" href="#" style="display:none">Share</a></p>
<h2>Total running P&amp;L (profit or loss) by rebalance type</h2><div class="cards">""")
    for s in summ:
        h.append(f"""<div class="card"><div class="sub">{FN.get(s['freq'], s['freq'])} rebalance &middot; {len(s['models'])} models &middot; capital {_inr_grp(s['capital'])}</div>
<div class="big {col(s['pnl'])}">{_inr_grp(s['pnl'], True)}</div><div class="{col(s['pnl'])}"><b>{_fpc(s['pct'])}</b> <span class="sub">on capital</span></div>
<div class="sub" style="margin-top:6px">Realised <b class="{col(s['realised'])}">{_inr_grp(s['realised'], True)}</b> &middot; Unrealised <b class="{col(s['unrealised'])}">{_inr_grp(s['unrealised'], True)}</b></div>
<div class="sub">Max drawdown {_inr_grp(s['maxdd'])} ({_fpc(s['maxdd_pct'])})</div></div>""")
    h.append(f"""<div class="card" style="border-color:var(--copper)"><div class="sub">All {sum(len(s['models']) for s in summ)} models together &middot; capital {_inr_grp(gcap)}</div>
<div class="big {col(gp)}">{_inr_grp(gp, True)}</div><div class="{col(gp)}"><b>{_fpc(gp / gcap if gcap else 0)}</b> <span class="sub">on capital</span></div></div></div>""")
    # grid freq x size
    h.append("<h2>Running P&amp;L by model</h2><div class=\"card\"><table><tr><th>Rebalance</th>")
    for n in PORTFOLIO_SIZES: h.append(f"<th class=\"n\">Top {n}</th>")
    h.append("<th class=\"n\">Total</th></tr>")
    for s in summ:
        h.append(f"<tr><td><b>{FN.get(s['freq'], s['freq'])}</b></td>")
        for n in PORTFOLIO_SIZES:
            m = portfolios.get(f"N{n}_{s['freq']}")
            h.append(f"<td class=\"n {col(m['ret_abs'])}\">{_inr_grp(m['ret_abs'], True)}<div class=\"sub {col(m['ret_abs'])}\">{_fpc(m['ret_pct'])}</div></td>" if m else "<td></td>")
        h.append(f"<td class=\"n {col(s['pnl'])}\"><b>{_inr_grp(s['pnl'], True)}</b><div class=\"sub {col(s['pnl'])}\">{_fpc(s['pct'])}</div></td></tr>")
    h.append("</table></div>")
    # model detail
    h.append(f"<h2>Model scorecard</h2><div class=\"card\"><table><tr><th>Model</th><th class=\"n\">Value</th><th class=\"n\">P&amp;L</th><th class=\"n\">P&amp;L %</th><th class=\"n\">Realised</th><th class=\"n\">Unrealised</th><th class=\"n\">Max DD %</th><th class=\"n\">{BENCHMARK_NAME} %</th><th class=\"n\">vs {BENCHMARK_NAME}</th><th class=\"n\">Closed trades</th><th class=\"n\">Win rate</th></tr>")
    for s in summ:
        for m in s["models"]:
            bp = m.get("bench_pct") or 0
            wr = "-" if m.get("win_rate") is None else f"{m['win_rate'] * 100:.0f}%"
            h.append(f"<tr><td><b>Top {m['N']}</b> &middot; {FN.get(m['freq'], m['freq'])}</td><td class=\"n\">{_inr_grp(m['value'])}</td><td class=\"n {col(m['ret_abs'])}\">{_inr_grp(m['ret_abs'], True)}</td><td class=\"n {col(m['ret_abs'])}\">{_fpc(m['ret_pct'])}</td>"
                     f"<td class=\"n {col(m['realised'])}\">{_inr_grp(m['realised'], True)}</td><td class=\"n {col(m['unrealised'])}\">{_inr_grp(m['unrealised'], True)}</td><td class=\"n\">{_fpc(-abs(m['maxdd_pct']))}</td>"
                     f"<td class=\"n\">{_fpc(bp)}</td><td class=\"n {col(m['ret_pct'] - bp)}\">{_fpc(m['ret_pct'] - bp)}</td><td class=\"n\">{m['trades']}</td><td class=\"n\">{wr}</td></tr>")
    h.append("</table></div>")
    # history
    h.append("<h2>Running P&amp;L by date (all models of each rebalance type combined)</h2><div class=\"card\"><table><tr><th>Date</th>")
    for s in summ: h.append(f"<th class=\"n\">{FN.get(s['freq'], s['freq'])} &#8377;</th><th class=\"n\">%</th>")
    h.append("</tr>")
    alld = sorted({d for s in summ for d, _, _ in s["hist"]}, reverse=True)[:60]
    hm = [{d: (p, q) for d, p, q in s["hist"]} for s in summ]
    for d in alld:
        h.append(f"<tr><td>{dt.date.fromisoformat(d).strftime('%d %b %Y')}</td>")
        for mp in hm:
            if d in mp:
                p, q = mp[d]; h.append(f"<td class=\"n {col(p)}\">{_inr_grp(p, True)}</td><td class=\"n {col(p)}\">{_fpc(q)}</td>")
            else: h.append("<td></td><td></td>")
        h.append("</tr>")
    h.append("</table></div>")
    # movers
    up, dn = _movers(portfolios)
    h.append("<h2>Stocks held now: best and worst since entry</h2><div class=\"cards\">")
    for title, lst in (("Best", up), ("Worst", dn)):
        h.append(f"<div class=\"card\"><b>{title} 5</b><table>")
        for x in lst:
            h.append(f"<tr><td><b>{x['s']}</b><div class=\"sub\">{x['n']}</div></td><td class=\"n {col(x['pct'])}\">{_fpc(x['pct'])}</td></tr>")
        h.append("</table></div>")
    h.append("</div>")
    h.append("""<p class="note">Model portfolios are hypothetical, built from end-of-day prices after 0.1% cost per side, and are for information only. Past performance does not guarantee future results.
MAK Capital is not a SEBI registered investment advisor. Please consult your own advisor before acting on anything here. AMFI Registered Mutual Fund Distributor (ARN 122685).</p></div>
<script>(function(){if(location.protocol==="file:")return;var b=document.getElementById("shr");if(!b)return;b.style.display="inline-block";
b.onclick=function(e){e.preventDefault();var u=location.href.split("#")[0],t="MAK Alpha performance report by MAK Capital";
if(navigator.share){navigator.share({title:"MAK Alpha report",text:t,url:u}).catch(function(){});}
else{window.open("https://wa.me/?text="+encodeURIComponent(t+"\\n"+u),"_blank");}};})();</script></body></html>""")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("".join(h))


def write_report_pdf(path, portfolios, meta):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image, KeepTogether, PageBreak
    from reportlab.graphics.shapes import Drawing, String
    from reportlab.graphics.charts.barcharts import VerticalBarChart
    NAVY, COPPER, GREEN, RED, LINE = colors.HexColor("#004964"), colors.HexColor("#C5702B"), colors.HexColor("#00713B"), colors.HexColor("#B3261E"), colors.HexColor("#E1E7EC")
    FN = dict(weekly="Weekly", monthly="Monthly", quarterly="Quarterly", fortnightly="Fortnightly")
    summ = running_pnl_summary(portfolios)
    logo = os.path.join(BASE, "mak_logo.png")
    st_h = ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=13, textColor=NAVY, spaceBefore=10, spaceAfter=5)
    st_s = ParagraphStyle("s", fontName="Helvetica", fontSize=8, textColor=colors.HexColor("#5B6B76"), leading=10)
    st_t = ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=18, textColor=NAVY, leading=22)
    st_g = ParagraphStyle("g", fontName="Helvetica-Bold", fontSize=10, textColor=COPPER)

    def wm(canvas, doc):
        canvas.saveState()
        try:
            canvas.setFillAlpha(0.06)
            canvas.drawImage(logo, 35 * mm, 90 * mm, width=140 * mm, height=140 * mm, mask="auto", preserveAspectRatio=True)
        except Exception:
            pass
        canvas.setFillAlpha(1)
        canvas.setFont("Helvetica", 7); canvas.setFillColor(colors.HexColor("#5B6B76"))
        canvas.drawString(15 * mm, 9 * mm, "MAK Capital | Growing Wealth Together | MAK Alpha report card | Hypothetical model portfolios, not investment advice")
        canvas.drawRightString(195 * mm, 9 * mm, f"Page {doc.page}")
        canvas.restoreState()

    def cc(v): return GREEN if v > 0 else (RED if v < 0 else colors.black)
    doc = SimpleDocTemplate(path, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm, topMargin=14 * mm, bottomMargin=16 * mm,
                            title="MAK Alpha Report Card", author="MAK Capital")
    el = []
    head = Table([[Image(logo, 22 * mm, 22 * mm), [Paragraph("MAK Alpha &middot; Report Card", st_t), Paragraph("Growing Wealth Together", st_g),
                  Paragraph(f"Data as of {meta['data_date']} &middot; generated {meta['generated']} &middot; each model started with {_inr_grp(INITIAL_CAPITAL)}", st_s)]]],
                 colWidths=[26 * mm, 154 * mm])
    head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LINEBELOW", (0, 0), (-1, 0), 1.5, COPPER)]))
    el += [head, Spacer(1, 6)]

    # 1. totals by frequency
    el.append(Paragraph("Total running P&amp;L (profit or loss) by rebalance type", st_h))
    rows = [["Rebalance", "Capital", "Value now", "Running P&L", "P&L %", "Realised", "Unrealised", "Max drawdown"]]
    sty = [("BACKGROUND", (0, 0), (-1, 0), NAVY), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
           ("FONTSIZE", (0, 0), (-1, -1), 8), ("GRID", (0, 0), (-1, -1), 0.4, LINE), ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
           ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F4F7F9")])]
    gcap = gval = gre = gun = 0
    for i, s in enumerate(summ, 1):
        rows.append([FN.get(s["freq"], s["freq"]), _inr_grp(s["capital"]), _inr_grp(s["value"]), _inr_grp(s["pnl"], True), _fpc(s["pct"]),
                     _inr_grp(s["realised"], True), _inr_grp(s["unrealised"], True), f"{_inr_grp(s['maxdd'])} ({_fpc(s['maxdd_pct'])})"])
        sty += [("TEXTCOLOR", (3, i), (4, i), cc(s["pnl"])), ("FONTNAME", (3, i), (3, i), "Helvetica-Bold"),
                ("TEXTCOLOR", (5, i), (5, i), cc(s["realised"])), ("TEXTCOLOR", (6, i), (6, i), cc(s["unrealised"]))]
        gcap += s["capital"]; gval += s["value"]; gre += s["realised"]; gun += s["unrealised"]
    gp = gval - gcap; n = len(summ) + 1
    rows.append(["All models", _inr_grp(gcap), _inr_grp(gval), _inr_grp(gp, True), _fpc(gp / gcap if gcap else 0), _inr_grp(gre, True), _inr_grp(gun, True), ""])
    sty += [("FONTNAME", (0, n), (-1, n), "Helvetica-Bold"), ("TEXTCOLOR", (3, n), (4, n), cc(gp)), ("LINEABOVE", (0, n), (-1, n), 1, COPPER)]
    t = Table(rows, colWidths=[20 * mm, 23 * mm, 23 * mm, 24 * mm, 13 * mm, 21 * mm, 21 * mm, 35 * mm]); t.setStyle(TableStyle(sty)); el.append(t)

    # 2. grid by size
    el.append(Paragraph("Running P&amp;L by model", st_h))
    rows = [["Rebalance"] + [f"Top {k}" for k in PORTFOLIO_SIZES]]
    sty = [("BACKGROUND", (0, 0), (-1, 0), NAVY), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
           ("FONTSIZE", (0, 0), (-1, -1), 8), ("GRID", (0, 0), (-1, -1), 0.4, LINE), ("ALIGN", (1, 0), (-1, -1), "RIGHT")]
    for i, s in enumerate(summ, 1):
        r = [FN.get(s["freq"], s["freq"])]
        for j, k in enumerate(PORTFOLIO_SIZES, 1):
            m = portfolios.get(f"N{k}_{s['freq']}")
            r.append(f"{_inr_grp(m['ret_abs'], True)}  ({_fpc(m['ret_pct'])})" if m else "")
            if m: sty.append(("TEXTCOLOR", (j, i), (j, i), cc(m["ret_abs"])))
        rows.append(r)
    t = Table(rows, colWidths=[22 * mm] + [31.6 * mm] * len(PORTFOLIO_SIZES)); t.setStyle(TableStyle(sty)); el.append(t)

    # 3. running P&L history chart (needs at least 2 days of history)
    if any(len(x["hist"]) >= 2 for x in summ):
        from reportlab.graphics.charts.linecharts import HorizontalLineChart
        d = Drawing(180 * mm, 62 * mm)
        lc = HorizontalLineChart(); lc.x, lc.y, lc.width, lc.height = 40, 22, 440, 100
        dates = sorted({dd for x in summ for dd, _, _ in x["hist"]})[-60:]
        lc.data = []
        for x in summ:
            mp = {dd: pp for dd, pp, _ in x["hist"]}; last = 0.0; ser = []
            for dd in dates:
                last = mp.get(dd, last); ser.append(last)
            lc.data.append(ser)
        lc.categoryAxis.categoryNames = [dt.date.fromisoformat(dd).strftime("%d %b") for dd in dates]
        lc.categoryAxis.labels.fontSize = 6; lc.categoryAxis.labels.angle = 45; lc.categoryAxis.labels.boxAnchor = "ne"
        lc.categoryAxis.tickShift = 0; lc.valueAxis.labels.fontSize = 7
        lc.valueAxis.labelTextFormat = lambda v: _inr_grp(v)
        cols = [NAVY, COPPER, colors.HexColor("#3E8E9E")]
        for i in range(len(summ)):
            lc.lines[i].strokeColor = cols[i % 3]; lc.lines[i].strokeWidth = 1.4
        d.add(lc)
        for i, x in enumerate(summ):
            d.add(String(60 + i * 90, 6, FN.get(x["freq"], x["freq"]), fontSize=8, fillColor=cols[i % 3]))
        el.append(KeepTogether([Paragraph("Running P&amp;L over time (all models of each rebalance type combined)", st_h), d]))

    # 4. scorecard
    rows = [["Model", "Value", "P&L", "P&L %", "Realised", "Unrealised", f"Max DD", f"vs {BENCHMARK_NAME}", "Trades", "Win"]]
    sty = [("BACKGROUND", (0, 0), (-1, 0), NAVY), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
           ("FONTSIZE", (0, 0), (-1, -1), 7), ("GRID", (0, 0), (-1, -1), 0.4, LINE), ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
           ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F4F7F9")])]
    i = 0
    for s in summ:
        for m in s["models"]:
            i += 1; bp = m.get("bench_pct") or 0; ex = m["ret_pct"] - bp
            wr = "-" if m.get("win_rate") is None else f"{m['win_rate'] * 100:.0f}%"
            rows.append([f"Top {m['N']} {FN.get(m['freq'], m['freq'])}", _inr_grp(m["value"]), _inr_grp(m["ret_abs"], True), _fpc(m["ret_pct"]),
                         _inr_grp(m["realised"], True), _inr_grp(m["unrealised"], True), _fpc(-abs(m["maxdd_pct"])), _fpc(ex), str(m["trades"]), wr])
            sty += [("TEXTCOLOR", (2, i), (3, i), cc(m["ret_abs"])), ("TEXTCOLOR", (7, i), (7, i), cc(ex))]
    t = Table(rows, colWidths=[30 * mm, 23 * mm, 21 * mm, 14 * mm, 20 * mm, 21 * mm, 13 * mm, 16 * mm, 11 * mm, 11 * mm], repeatRows=1); t.setStyle(TableStyle(sty))
    el += [Paragraph("Model scorecard", st_h), t]

    # 5. movers
    up, dn = _movers(portfolios)
    def mv(lst):
        r = [[f"{x['s']}", _fpc(x["pct"])] for x in lst]
        tt = Table(r, colWidths=[45 * mm, 20 * mm]); tt.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 8), ("ALIGN", (1, 0), (1, -1), "RIGHT"), ("LINEBELOW", (0, 0), (-1, -1), 0.3, LINE)] + [("TEXTCOLOR", (1, j), (1, j), cc(x["pct"])) for j, x in enumerate(lst)]))
        return tt
    two = Table([[Paragraph("<b>Best 5 holdings since entry</b>", st_s), Paragraph("<b>Worst 5 holdings since entry</b>", st_s)], [mv(up), mv(dn)]], colWidths=[90 * mm, 90 * mm])
    two.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    el += [Paragraph("Stocks held now", st_h), two]
    # 6. full report for every rebalance type: holdings, latest trades and closed trades of each model
    def dmy(d):
        try: return dt.date.fromisoformat(d).strftime("%d %b %y")
        except Exception: return str(d or "")
    num = lambda x, sign=False: _inr_grp(x, sign).replace("Rs ", "")
    st_m = ParagraphStyle("m", fontName="Helvetica-Bold", fontSize=9.5, textColor=NAVY, spaceBefore=9, spaceAfter=2)
    def grid(rows, widths, right_from=1):
        t = Table(rows, colWidths=widths, repeatRows=1)
        t.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), NAVY), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                               ("FONTSIZE", (0, 0), (-1, -1), 6.5), ("GRID", (0, 0), (-1, -1), 0.3, LINE), ("ALIGN", (right_from, 0), (-1, -1), "RIGHT"),
                               ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F4F7F9")]), ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2)]))
        return t
    for sm in summ:
        fname = FN.get(sm["freq"], sm["freq"])
        el.append(PageBreak())
        el.append(Paragraph(f"{fname} rebalance - full report", ParagraphStyle("f", fontName="Helvetica-Bold", fontSize=15, textColor=NAVY, spaceAfter=2)))
        el.append(Paragraph(f"All {len(sm['models'])} models together: running P&amp;L <font color='{'#00713B' if sm['pnl'] > 0 else '#B3261E'}'><b>{_inr_grp(sm['pnl'], True)} ({_fpc(sm['pct'])})</b></font> "
                            f"&middot; realised {_inr_grp(sm['realised'], True)} &middot; unrealised {_inr_grp(sm['unrealised'], True)} &middot; {sm['trades']} closed trades", st_s))
        for m in sm["models"]:
            hc = "#00713B" if m["ret_abs"] > 0 else "#B3261E"
            blk = [Paragraph(f"Top {m['N']} &middot; {fname}: value {_inr_grp(m['value'])} &middot; P&amp;L <font color='{hc}'><b>{_inr_grp(m['ret_abs'], True)} ({_fpc(m['ret_pct'])})</b></font> "
                             f"&middot; realised {_inr_grp(m['realised'], True)} &middot; unrealised {_inr_grp(m['unrealised'], True)}", st_m),
                   Paragraph(f"{len(m['holdings'])} of {m['N']} slots filled &middot; cash {_inr_grp(m['cash'])} &middot; started {dmy(m['start'])} &middot; last rebalance {dmy(m['last'])} &middot; next entry day {dmy(m['next'])} "
                             f"&middot; stop-loss {int(STOP_LOSS_PCT * 100)}%", st_s), Spacer(1, 2)]
            rows = [["Stock", "Qty", "Entry", "Entry Rs", "CMP Rs", "Invested", "Value", "P&L Rs", "P&L %", "Stop-loss", "Wt %"]]
            sty2 = []
            for i, x in enumerate(m["holdings"], 1):
                rows.append([f"{x['s']}", str(x["q"]), dmy(x["ed"]), f"{x['ep']:,.1f}", f"{x['px']:,.1f}", num(x["cost"]), num(x["val"]), num(x["pnl"], True), _fpc(x["pct"]), f"{x['sl']:,.1f}", f"{x['w']:.1f}"])
                sty2.append(("TEXTCOLOR", (7, i), (8, i), cc(x["pnl"])))
            if not m["holdings"]: rows.append(["No holdings yet"] + [""] * 10)
            t = grid(rows, [27 * mm, 12 * mm, 16 * mm, 15 * mm, 15 * mm, 19 * mm, 19 * mm, 18 * mm, 13 * mm, 16 * mm, 10 * mm]); t.setStyle(TableStyle(sty2))
            blk.append(t)
            el.append(KeepTogether(blk[:3]) if len(m["holdings"]) > 12 else KeepTogether(blk))
            if len(m["holdings"]) > 12: el.append(t)
            if m["closed"]:
                rows = [["Closed trade", "Entry", "Exit", "Qty", "Entry Rs", "Exit Rs", "P&L Rs", "P&L %", "Exit reason"]]
                sty3 = []
                for i, c in enumerate(m["closed"][:25], 1):
                    rows.append([c["s"], dmy(c.get("ed")), dmy(c["d"]), str(c["q"]), f"{c['ep']:,.1f}", f"{c['p']:,.1f}", num(c["pnl"], True), _fpc(c["pct"]), (c.get("why") or "")[:48]])
                    sty3.append(("TEXTCOLOR", (6, i), (7, i), cc(c["pnl"])))
                t = grid(rows, [24 * mm, 15 * mm, 15 * mm, 11 * mm, 15 * mm, 15 * mm, 18 * mm, 13 * mm, 54 * mm]); t.setStyle(TableStyle(sty3 + [("ALIGN", (8, 0), (8, -1), "LEFT")]))
                el += [Spacer(1, 3), t]
            ev = m["events"][:10]
            if ev:
                rows = [["Latest trades", "Date", "Action", "Price Rs", "Qty", "Reason"]]
                for e in ev:
                    rows.append([e["s"], dmy(e["d"]), e["a"], f"{e['p']:,.1f}", str(e["q"]), (e.get("why") or "")[:70]])
                t = grid(rows, [27 * mm, 17 * mm, 14 * mm, 18 * mm, 13 * mm, 91 * mm]); t.setStyle(TableStyle([("ALIGN", (5, 0), (5, -1), "LEFT")]))
                el += [Spacer(1, 3), t]

    el += [Spacer(1, 10), Paragraph("Model portfolios are hypothetical, built from end-of-day prices after 0.1% cost per side, and are for information only. Past performance does not guarantee future results. "
           "MAK Capital is not a SEBI registered investment advisor. Please consult your own advisor before acting on anything here. AMFI Registered Mutual Fund Distributor (ARN 122685).", st_s)]
    doc.build(el, onFirstPage=wm, onLaterPages=wm)


def write_reports(portfolios, meta, suffix):
    try:
        write_report_html(os.path.join(OUT_DIR, f"report{suffix}.html"), portfolios, meta)
        log("       ", os.path.join(OUT_DIR, f"report{suffix}.html"))
    except Exception as e:
        log("report page skipped:", repr(e))
    try:
        write_report_pdf(os.path.join(OUT_DIR, f"MAK_Alpha_Report_Card{suffix}.pdf"), portfolios, meta)
        log("       ", os.path.join(OUT_DIR, f"MAK_Alpha_Report_Card{suffix}.pdf"))
    except Exception as e:
        log("PDF report card skipped:", repr(e))



def write_all(rows, portfolios, meta, data_date, suffix):
    html_path = os.path.join(OUT_DIR, f"MAK_Alpha_Dashboard{suffix}.html")
    write_html(html_path, rows, portfolios, meta)
    xl_path = os.path.join(OUT_DIR, f"MAK_Alpha_Scores{suffix}_{data_date}.xlsx")
    write_excel(xl_path, rows, portfolios, meta)
    hist = os.path.join(OUT_DIR, "history")
    os.makedirs(hist, exist_ok=True)
    pd.DataFrame([dict(symbol=r["s"], rank=r["rk"], score=r["sc"], eligible=r["el"], price=r["p"]) for r in rows]).to_csv(
        os.path.join(hist, f"scores{suffix}_{data_date}.csv"), index=False)
    write_reports(portfolios, meta, suffix)
    log("DONE ->", html_path)
    log("       ", xl_path)


# =====================================================================================
#  DEMO (synthetic - layout preview and testing only): simulates months of daily history
# =====================================================================================
def make_demo(asof, seed=7):
    rng = random.Random(seed)
    sectors = ["Technology", "Healthcare", "Consumer Defensive", "Consumer Cyclical", "Industrials", "Basic Materials",
               "Financial Services", "Energy", "Utilities", "Communication Services", "Real Estate"]
    cache, prices, names = {}, {}, {}
    for i in range(1, 761):
        sym = f"DEMO{i:03d}"
        sector = rng.choice(sectors)
        mcap = math.exp(rng.uniform(math.log(150), math.log(150000)))
        price = rng.uniform(40, 4000)
        shares = mcap * 1e7 / price
        q = rng.gauss(-0.35, 0.95)
        g0 = 0.09 + 0.045 * q + rng.gauss(0, 0.04)
        margin = max(0.02, 0.10 + 0.035 * q + rng.gauss(0, 0.03))
        rev = [mcap * 1e7 * rng.uniform(0.2, 1.2)]
        for _ in range(4):
            rev.append(rev[-1] / (1 + g0 + rng.gauss(0, 0.03)))
        ni = [r * margin * (1 + rng.gauss(0, 0.05)) for r in rev]
        if rng.random() < 0.06:
            ni[rng.randrange(0, 4)] *= -0.4
        ebit = [n * 1.35 for n in ni]
        assets = [r * rng.uniform(0.8, 1.6) for r in rev]
        eq = [a * rng.uniform(0.35, 0.7) for a in assets]
        debt = [a * max(0.0, rng.gauss(0.24 - 0.05 * q, 0.16)) for a in assets]
        interest = [d * 0.09 + 1e5 for d in debt]
        cfo = [n * max(0.2, 0.82 + 0.18 * q + rng.gauss(0, 0.3)) for n in ni]
        capex = [-r * rng.uniform(0.02, 0.08) for r in rev]
        if rng.random() < 0.09 and sector not in ("Financial Services", "Basic Materials", "Energy"):   # synthetic "new-age" growth stock
            gg = rng.uniform(0.28, 0.60)
            rev = [mcap * 1e7 * rng.uniform(0.04, 0.25)]
            for _ in range(4):
                rev.append(rev[-1] / (1 + gg + rng.gauss(0, 0.04)))
            m0, step = rng.uniform(-0.03, 0.14), rng.uniform(0.02, 0.07)
            ni = [r * (m0 - i * step) for i, r in enumerate(rev)]
            ebit = [n * 1.05 for n in ni]
            assets = [r * rng.uniform(0.9, 1.8) for r in rev]
            eq = [a * rng.uniform(0.5, 0.8) for a in assets]
            debt = [a * rng.uniform(0.0, 0.12) for a in assets]
            interest = [d * 0.09 + 1e5 for d in debt]
            cfo = [n + r * (0.05 - 0.01 * i) for i, (n, r) in enumerate(zip(ni, rev))]
            capex = [-r * rng.uniform(0.02, 0.06) for r in rev]
        sh = dict(eps=[n / shares for n in ni], revenue=rev, ebit=ebit, ebitda=[e * 1.15 for e in ebit], ni=ni, interest=interest, assets=assets,
                  cur_liab=[a * 0.25 for a in assets], equity=eq, debt=debt, cash=[a * (0.28 if ni[0] < 0 else 0.06) for a in assets],
                  cfo=cfo, capex=capex, fcf=[c + k for c, k in zip(cfo, capex)])
        cache[sym] = dict(sym=sym, name=f"Demo Company {i:03d}", sector=sector,
                          industry="steel" if sector == "Basic Materials" else sector.lower(),
                          shares=shares, mcap_cr=mcap, eps=ni[0] / shares, pe_info=None, pb_info=None,
                          insiders=max(0.05, min(0.75, 0.45 + rng.gauss(0, 0.2))),
                          fetched=str(asof), heavy=True, bad=False, series=sh)
        prices[sym] = dict(last=price, date=str(asof), ret1y=rng.gauss(0.12, 0.35),
                           turnover_cr=max(0.05, mcap / 900 * rng.uniform(0.3, 2.5)))
        names[sym] = cache[sym]["name"]
    return list(cache.keys()), prices, cache, names


def run_demo(asof, days, force=False):
    import shutil
    global STATE_DIR
    STATE_DIR = os.path.join(BASE, "state_demo")
    shutil.rmtree(STATE_DIR, ignore_errors=True)
    symbols, base, cache, names = make_demo(asof)
    n = len(symbols)
    nr = np.random.RandomState(7)
    dates = [d.date() for d in pd.bdate_range(end=pd.Timestamp(asof), periods=days)]
    mkt = nr.normal(0.0006, 0.0085, days)
    idio = nr.normal(0.0002, 0.0175, (days, n))
    lp = np.cumsum(mkt[:, None] + idio, axis=0)
    p0 = np.array([base[s]["last"] for s in symbols])
    px = p0[None, :] * np.exp(lp - lp[0])
    bench = 20000 * np.exp(np.cumsum(mkt) - mkt[0])
    rr = random.Random(11)
    asm, gsm = set(rr.sample(symbols, 22)), set(rr.sample(symbols, 9))
    bands = {**{x: 2.0 for x in rr.sample(symbols, 8)}, **{x: 5.0 for x in rr.sample(symbols, 24)}}
    state, logs = {}, []
    rows = portfolios = surv = None
    for t, d in enumerate(dates):
        if t and t % 63 == 0:                                    # quarterly results season
            for s in symbols:
                f_ = math.exp(nr.normal(0.025, 0.10))
                c = cache[s]
                c["eps"] *= f_
                for k in ("ni", "ebit", "ebitda", "cfo", "fcf"):
                    c["series"][k][0] *= f_
                c["series"]["revenue"][0] *= math.sqrt(f_)
        if t and t % 21 == 0:                                    # new surveillance names each month
            asm.update(rr.sample(symbols, 3))
            gsm.update(rr.sample(symbols, 1))
        prices = {s: dict(last=float(px[t, i]), date=str(d), ret1y=base[s]["ret1y"], turnover_cr=base[s]["turnover_cr"])
                  for i, s in enumerate(symbols)}
        surv = dict(asm=set(asm), gsm=set(gsm), bands=bands,
                    status={k: dict(state="ok", asof=str(d)) for k in ("asm", "gsm", "bands")})
        rows = clean_for_json(build_table(symbols, prices, cache, {}, surv))
        portfolios, lg = run_portfolios(rows, d, state, float(bench[t]), force=force and t == len(dates) - 1)
        logs += lg
        if t % 20 == 0:
            log(f"demo day {t + 1}/{len(dates)}  {d}")
    meta = make_meta(True, len(symbols) + 340, symbols, prices, cache, rows, surv, dates[-1])
    save_json(os.path.join(STATE_DIR, "portfolio_state.json"), state)
    pd.DataFrame(logs, columns=["date", "portfolio", "action", "symbol", "price", "qty", "pnl_rs", "reason"]).to_csv(
        os.path.join(STATE_DIR, "trade_log.csv"), index=False)
    write_all(rows, portfolios, meta, dates[-1], "_DEMO")


# =====================================================================================
#  main
# =====================================================================================
def _main():
    global PORTFOLIO_SIZES, FREQUENCIES, INITIAL_CAPITAL, CACHE_DIR, STATE_DIR
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-fetch", action="store_true", help="skip downloads, re-score from saved data")
    ap.add_argument("--force-rebalance", action="store_true", help="treat today as a rebalance day for all models")
    ap.add_argument("--demo", action="store_true", help="synthetic data with simulated history (layout preview only)")
    ap.add_argument("--asof", default=None, help="demo: last date YYYY-MM-DD")
    ap.add_argument("--days", type=int, default=170, help="demo: trading days of simulated history")
    ap.add_argument("--limit", type=int, default=None, help="test: fetch fundamentals for only N stocks")
    ap.add_argument("--sizes", default=None, help="portfolio sizes, e.g. 5,10,15,20,25")
    ap.add_argument("--freqs", default=None, help="rebalance frequencies, e.g. weekly,monthly,quarterly")
    ap.add_argument("--capital", type=float, default=None, help="Rs capital per model portfolio (new models only)")
    a = ap.parse_args()
    if a.sizes:
        PORTFOLIO_SIZES = [int(x) for x in a.sizes.split(",") if x.strip()]
    if a.freqs:
        FREQUENCIES = [x.strip().lower() for x in a.freqs.split(",") if x.strip()]
    if a.capital:
        INITIAL_CAPITAL = a.capital
    for fq in FREQUENCIES:
        if fq not in ("weekly", "fortnightly", "monthly", "quarterly"):
            raise SystemExit(f"Unknown frequency '{fq}'. Use weekly, fortnightly, monthly or quarterly.")
    today = dt.date.today()
    if a.demo:
        run_demo(dt.date.fromisoformat(a.asof) if a.asof else today, a.days, a.force_rebalance)
        return

    yf = None
    if not a.no_fetch:
        try:
            import yfinance as yf
        except ImportError:
            raise SystemExit("yfinance is not installed. Run:  py -m pip install -r requirements.txt")
    symbols, names = load_universe()
    universe_total = len(symbols)
    cache = load_json(os.path.join(CACHE_DIR, "fundamentals.json"), {})
    if a.no_fetch:
        prices = load_json(os.path.join(CACHE_DIR, "prices_last.json"), {})
    else:
        prices = download_prices(symbols, yf)
        save_json(os.path.join(CACHE_DIR, "prices_last.json"), prices)
    if not prices:
        raise SystemExit("No price data. Check your internet connection and try again.")
    dates = pd.Series([p["date"] for p in prices.values()])
    data_date = dt.date.fromisoformat(dates.mode().iloc[0])
    prices = {s: p for s, p in prices.items() if (data_date - dt.date.fromisoformat(p["date"])).days <= 7}
    log(f"EOD data date: {data_date}  ({len(prices)} stocks with fresh prices)")
    if not a.no_fetch:
        refresh_cache(symbols, prices, names, cache, yf, today, a.limit)
    screener = load_screener()
    surv = load_surveillance(today, offline=a.no_fetch)
    rows = clean_for_json(build_table(symbols, prices, cache, screener, surv))
    meta = make_meta(False, universe_total, symbols, prices, cache, rows, surv, data_date)
    log(f"Scored {meta['scored']} stocks above Rs {MIN_MCAP_CR} cr; eligible {meta['eligible']}")
    bench = get_benchmark(yf, data_date) if yf else None

    state_path = os.path.join(STATE_DIR, "portfolio_state.json")
    state = load_json(state_path, {})
    portfolios, logs = run_portfolios(rows, data_date, state, bench, force=a.force_rebalance)
    save_json(state_path, state)
    if logs:
        lp = os.path.join(STATE_DIR, "trade_log.csv")
        pd.DataFrame(logs, columns=["date", "portfolio", "action", "symbol", "price", "qty", "pnl_rs", "reason"]).to_csv(
            lp, mode="a", header=not os.path.exists(lp), index=False)
    write_all(rows, portfolios, meta, data_date, "")


def _keep_awake():
    """Windows: stop the PC from going to sleep while a (long) run is in progress."""
    try:
        if os.name == "nt":
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)   # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
    except Exception:
        pass


def main():
    """Wrapper: keeps the PC awake and makes sure two runs never overlap (e.g. the scheduled run
    starting while the first long run is still going). A lock older than 8 hours counts as stale."""
    _keep_awake()
    if "--demo" in sys.argv or "--no-fetch" in sys.argv:
        return _main()
    lock = os.path.join(BASE, "run.lock")
    try:
        if os.path.exists(lock) and time.time() - os.path.getmtime(lock) < 8 * 3600:
            log("Another MAK Alpha run is already in progress - this run is skipped.")
            return
        with open(lock, "w") as fh:
            fh.write(str(os.getpid()))
    except Exception:
        pass
    try:
        _main()
    finally:
        try:
            os.remove(lock)
        except Exception:
            pass


if __name__ == "__main__":
    main()
