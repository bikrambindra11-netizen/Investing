"""Nifty model for weekly option selling: what moves Nifty day to day, how far it is likely to move before the
next weekly expiry, and whether those forecasts held up on past data.

Usage: python -m backend.nifty_model OUT.json

Part A - next-day model (the owner's specification): Nifty's next-day return regressed on information known
  before that day opens: Nifty's previous-day return, the overnight Dow and S&P 500 returns (the US session that
  closed after India's last close), US VIX change, India VIX level and change, rupee and crude changes, 5-day
  momentum and distance from the 20-day average. Tested walk-forward (fitted only on data before each day).
Part B - move to expiry: the expected size of Nifty's move from one weekly expiry to the next, three ways:
  India VIX (annual implied volatility x sqrt(trading days / 252)), GARCH(1,1) on daily returns, and HAR on
  realised range-based volatility. Tested on every past expiry week: how often Nifty finished inside +-1, 1.5, 2
  forecast standard deviations, and how far it travelled intraweek.
Part C - option-selling backtest: sell a strangle at +-k forecast standard deviations at one expiry's close and
  hold to the next expiry. Premiums from Black-Scholes with India VIX as the volatility (skew ignored), costs
  included; also an iron condor (wings bought further out) to cap losses.
Weekly expiry day: Thursday until 28 Aug 2025, Tuesday from 2 Sep 2025 (previous trading day on holidays)."""
import json
import math
import os
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo

os.environ.setdefault("RUN_JOBS", "false")

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from scipy.stats import norm  # noqa: E402

from backend.app import charts, jobs  # noqa: E402
from backend.sources import fred, upstox_candles, yahoo  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")
RATE = 0.065          # risk-free rate for option pricing
COST_PTS = 2.0        # per leg, round trip: slippage + charges, in index points
TUESDAY_FROM = date(2025, 9, 1)


# ------------------------------------------------------------------ data

def load() -> pd.DataFrame:
    today = jobs.today_ist()
    n, _ = upstox_candles.daily("NSE_INDEX|Nifty 50", today)
    v, _ = upstox_candles.daily("NSE_INDEX|India VIX", today)
    nifty = pd.DataFrame(n)[["date", "open", "high", "low", "close"]]
    vix = pd.DataFrame(v)[["date", "close"]].rename(columns={"close": "vix"})
    # today's bar from intraday candles if the daily history has not caught up
    now = datetime.now(IST)
    if nifty["date"].iloc[-1] < today.isoformat() and now.hour * 60 + now.minute >= 15 * 60 + 30 and today.weekday() < 5:
        for key, frame, col in (("NSE_INDEX|Nifty 50", "nifty", None), ("NSE_INDEX|India VIX", "vix", "vix")):
            c = [b for b in charts.candles(key, "15m") if b["t"][:10] == today.isoformat()]
            if c:
                if frame == "nifty":
                    nifty.loc[len(nifty)] = [today.isoformat(), c[0]["open"], max(b["high"] for b in c), min(b["low"] for b in c), c[-1]["close"]]
                else:
                    vix.loc[len(vix)] = [today.isoformat(), c[-1]["close"]]
    df = nifty.merge(vix, on="date", how="left")
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").reset_index(drop=True)
    us = {}
    yahoo_sym = {"DJIA": "^DJI", "SP500": "^GSPC", "VIXCLS": "^VIX", "DEXINUS": "INR=X", "DCOILBRENTEU": "BZ=F"}
    for sid in ("DJIA", "SP500", "VIXCLS", "DEXINUS", "DCOILBRENTEU"):
        try:
            s = yahoo.fetch(yahoo_sym[sid])
        except Exception:  # noqa: BLE001 - fall back to FRED
            s = fred.fetch(sid, "2016-01-01")
        us[sid] = pd.Series({pd.Timestamp(d): x for d, x in s}).sort_index()
    return df, us


def _last_before(series: pd.Series, dates: pd.Series, lag_days: int = 0) -> np.ndarray:
    """For each Indian trading date, the value of `series` on the last date strictly before it (US sessions that
    closed before India opened)."""
    idx = series.index.values
    out = []
    for d in dates.values:
        k = np.searchsorted(idx, d, side="left") - 1 - lag_days
        out.append(series.iloc[k] if k >= 0 else np.nan)
    return np.array(out, dtype=float)


def features(df: pd.DataFrame, us: dict) -> pd.DataFrame:
    d = df.copy()
    d["ret"] = np.log(d["close"] / d["close"].shift(1))
    d["gap"] = np.log(d["open"] / d["close"].shift(1))
    d["ret_prev"] = d["ret"].shift(1)
    for sid, name in (("DJIA", "dow"), ("SP500", "spx"), ("VIXCLS", "usvix"), ("DEXINUS", "usdinr"), ("DCOILBRENTEU", "brent")):
        s = us[sid].dropna()
        lvl = pd.Series(np.log(s.values), index=s.index)
        chg = lvl.diff()
        d[f"{name}_ret"] = _last_before(chg, d["date"])  # the last move known before India's open on that day
    d["vix_prev"] = d["vix"].shift(1)
    d["vix_chg"] = np.log(d["vix"] / d["vix"].shift(1)).shift(1)
    d["mom5"] = np.log(d["close"] / d["close"].shift(5)).shift(1)
    d["dist20"] = (np.log(d["close"] / d["close"].rolling(20).mean())).shift(1)
    # Parkinson range-based daily variance
    d["pk_var"] = (np.log(d["high"] / d["low"]) ** 2) / (4 * math.log(2))
    return d


# ------------------------------------------------------------------ Part A

FEATS = ["ret_prev", "dow_ret", "spx_ret", "usvix_ret", "vix_prev", "vix_chg", "usdinr_ret", "brent_ret", "mom5", "dist20"]


def ols(X, y):
    X1 = np.column_stack([np.ones(len(X)), X])
    beta, *_ = np.linalg.lstsq(X1, y, rcond=None)
    return beta


def part_a(d: pd.DataFrame) -> dict:
    import statsmodels.api as sm
    data = d.dropna(subset=FEATS + ["ret", "gap"]).reset_index(drop=True)
    full = {}
    for target in ("ret", "gap"):
        m = sm.OLS(data[target], sm.add_constant(data[FEATS])).fit(cov_type="HAC", cov_kwds={"maxlags": 5})
        full[target] = {"r2": round(m.rsquared, 4), "coef": {k: round(float(m.params[k]), 5) for k in m.params.index},
                        "t": {k: round(float(m.tvalues[k]), 2) for k in m.tvalues.index}, "n": int(m.nobs)}
    # Walk-forward: refit every 20 days on all data before, predict the next 20 days
    start = 750
    preds = {"ret": [], "gap": []}
    for target in preds:
        p = np.full(len(data), np.nan)
        for i in range(start, len(data), 20):
            b = ols(data.loc[: i - 1, FEATS].values, data.loc[: i - 1, target].values)
            j = slice(i, min(i + 20, len(data)))
            p[j] = np.column_stack([np.ones(j.stop - j.start), data.loc[j.start:j.stop - 1, FEATS].values]) @ b
        preds[target] = p
    oos = {}
    for target, p in preds.items():
        m = ~np.isnan(p)
        y = data[target].values[m]
        e_model = y - p[m]
        e_zero = y - 0.0
        e_mean = y - np.array([data[target].values[: i].mean() for i in np.where(m)[0]])
        r2_zero = 1 - (e_model ** 2).sum() / (e_zero ** 2).sum()
        r2_mean = 1 - (e_model ** 2).sum() / (e_mean ** 2).sum()
        hit = float(np.mean(np.sign(p[m]) == np.sign(y)))
        oos[target] = {"days": int(m.sum()), "r2_vs_zero": round(float(r2_zero), 4), "r2_vs_hist_mean": round(float(r2_mean), 4),
                       "direction_hit_pct": round(hit * 100, 1), "corr": round(float(np.corrcoef(p[m], y)[0, 1]), 3),
                       "rmse_model_pts_pct": round(float(np.sqrt((e_model ** 2).mean()) * 100), 3),
                       "rmse_naive_pts_pct": round(float(np.sqrt((e_zero ** 2).mean()) * 100), 3),
                       "from": str(data["date"].iloc[np.where(m)[0][0]].date())}
    # Simple, robust version: only the overnight US move
    simple = {}
    for target in ("ret", "gap"):
        m = sm.OLS(data[target], sm.add_constant(data[["dow_ret"]])).fit(cov_type="HAC", cov_kwds={"maxlags": 5})
        simple[target] = {"beta": round(float(m.params["dow_ret"]), 3), "t": round(float(m.tvalues["dow_ret"]), 1), "r2": round(m.rsquared, 3)}
    return {"full_sample": full, "walk_forward": oos, "overnight_dow_only": simple, "features": FEATS,
            "latest_coef": {k: round(float(v), 5) for k, v in zip(["const"] + FEATS, ols(data[FEATS].values, data["ret"].values))}}


# ------------------------------------------------------------------ Part B

def expiry_days(dates: pd.Series) -> list[int]:
    """Indexes of weekly expiry days (Thursday, Tuesday from Sep 2025; previous trading day on holidays)."""
    ds = [x.date() for x in dates]
    out = []
    by_week = {}
    for i, x in enumerate(ds):
        by_week.setdefault(x.isocalendar()[:2], []).append(i)
    for wk, idxs in sorted(by_week.items()):
        target = 1 if ds[idxs[0]] >= TUESDAY_FROM else 3  # Tue=1, Thu=3
        cand = [i for i in idxs if ds[i].weekday() <= target]
        if cand:
            out.append(cand[-1])
    return out


def garch_sigma(rets: np.ndarray, horizon: int) -> float:
    from arch import arch_model
    am = arch_model(rets * 100, vol="GARCH", p=1, q=1, mean="Constant", dist="t")
    res = am.fit(disp="off", show_warning=False)
    f = res.forecast(horizon=horizon, reindex=False)
    return float(np.sqrt(f.variance.values[-1].sum()) / 100)


def har_sigma(pk: np.ndarray, rets: np.ndarray, horizon: int) -> float:
    """HAR on daily range-based variance: tomorrow's variance from the last day, week and month."""
    v = np.maximum(pk, 1e-10)
    s = pd.Series(v)
    d1, w5, m22 = s, s.rolling(5).mean(), s.rolling(22).mean()
    X = np.column_stack([d1.shift(1), w5.shift(1), m22.shift(1)])[22:]
    y = s.values[22:]
    ok = ~np.isnan(X).any(axis=1)
    b = ols(X[ok], y[ok])
    nxt = b[0] + b[1] * s.iloc[-1] + b[2] * w5.iloc[-1] + b[3] * m22.iloc[-1]
    # range variance understates close-to-close variance (overnight gaps): scale by the long-run ratio
    ratio = np.nanmean(rets[-500:] ** 2) / np.nanmean(v[-500:])
    return float(math.sqrt(max(nxt, 1e-10) * ratio * horizon))


def bs(S, K, T, sig, call):
    if T <= 0 or sig <= 0:
        return max(0.0, (S - K) if call else (K - S))
    d1 = (math.log(S / K) + (RATE + sig * sig / 2) * T) / (sig * math.sqrt(T))
    d2 = d1 - sig * math.sqrt(T)
    if call:
        return S * norm.cdf(d1) - K * math.exp(-RATE * T) * norm.cdf(d2)
    return K * math.exp(-RATE * T) * norm.cdf(-d2) - S * norm.cdf(-d1)


def part_b_c(d: pd.DataFrame) -> dict:
    ex = expiry_days(d["date"])
    rows = []
    for a, b in zip(ex, ex[1:]):
        if a < 750:
            continue
        n = b - a                                   # trading days to the next expiry
        cal = (d["date"][b] - d["date"][a]).days    # calendar days
        S0, ST = d["close"][a], d["close"][b]
        hi, lo = d["high"][a + 1:b + 1].max(), d["low"][a + 1:b + 1].min()
        vix = d["vix"][a]
        s_vix = vix / 100 * math.sqrt(n / 252)
        rets = d["ret"][1:a + 1].values[-1500:]
        s_garch = garch_sigma(rets, n)
        s_har = har_sigma(d["pk_var"][:a + 1].values[-1500:], d["ret"][:a + 1].values[-1500:], n)
        mv = math.log(ST / S0)
        rows.append({"entry": str(d["date"][a].date()), "expiry": str(d["date"][b].date()), "days": n, "cal": cal, "S0": S0, "ST": ST,
                     "vix": vix, "s_vix": s_vix, "s_garch": s_garch, "s_har": s_har, "move": mv,
                     "up_excursion": math.log(hi / S0), "down_excursion": math.log(lo / S0)})
    df = pd.DataFrame(rows)
    df["s_blend"] = (df["s_vix"] + df["s_garch"] + df["s_har"]) / 3
    cover = {}
    for m in ("s_vix", "s_garch", "s_har", "s_blend"):
        z = (df["move"] / df[m]).abs()
        zx = np.maximum(df["up_excursion"].abs(), df["down_excursion"].abs()) / df[m]
        cover[m] = {f"inside_{k}s_pct": round(float((z <= k).mean() * 100), 1) for k in (1, 1.5, 2, 2.5)}
        cover[m].update({f"touched_{k}s_intraweek_pct": round(float((zx > k).mean() * 100), 1) for k in (1, 1.5, 2)})
        cover[m]["avg_forecast_pct"] = round(float(df[m].mean() * 100), 2)
        cover[m]["realised_abs_move_pct"] = round(float(df["move"].abs().mean() * 100), 2)
        cover[m]["log_score"] = round(float(np.mean(norm.logpdf(df["move"], 0, df[m]))), 3)
    normal = {f"inside_{k}s_pct": round(float((norm.cdf(k) - norm.cdf(-k)) * 100), 1) for k in (1, 1.5, 2, 2.5)}

    # Part C: short strangle / iron condor at +-k sigma (sigma from the blend), priced with India VIX
    strat = {}
    for k in (1.0, 1.25, 1.5, 2.0):
        for kind in ("strangle", "condor"):
            pnl = []
            for _, r in df.iterrows():
                S0, ST, T, iv = r["S0"], r["ST"], r["cal"] / 365, r["vix"] / 100
                s = r["s_blend"]
                Kc = math.ceil(S0 * math.exp(k * s) / 50) * 50
                Kp = math.floor(S0 * math.exp(-k * s) / 50) * 50
                prem = bs(S0, Kc, T, iv, True) + bs(S0, Kp, T, iv, False)
                pay = max(0.0, ST - Kc) + max(0.0, Kp - ST)
                cost = 2 * COST_PTS
                if kind == "condor":
                    Wc = math.ceil(S0 * math.exp((k + 1) * s) / 50) * 50
                    Wp = math.floor(S0 * math.exp(-(k + 1) * s) / 50) * 50
                    prem -= bs(S0, Wc, T, iv, True) + bs(S0, Wp, T, iv, False)
                    pay -= max(0.0, ST - Wc) + max(0.0, Wp - ST)
                    cost = 4 * COST_PTS
                pnl.append(prem - pay - cost)
            p = np.array(pnl)
            eq = np.cumsum(p)
            strat[f"{kind}_{k}"] = {"weeks": len(p), "win_pct": round(float((p > 0).mean() * 100), 1), "avg_pts": round(float(p.mean()), 1),
                                    "median_pts": round(float(np.median(p)), 1), "worst_week_pts": round(float(p.min()), 1),
                                    "best_week_pts": round(float(p.max()), 1), "total_pts": round(float(p.sum()), 0),
                                    "max_drawdown_pts": round(float((np.maximum.accumulate(eq) - eq).max()), 0),
                                    "avg_win_pts": round(float(p[p > 0].mean()), 1) if (p > 0).any() else None,
                                    "avg_loss_pts": round(float(p[p <= 0].mean()), 1) if (p <= 0).any() else None,
                                    "last_52_weeks_total": round(float(p[-52:].sum()), 0)}
    return {"weeks": len(df), "from": df["entry"].iloc[0], "to": df["expiry"].iloc[-1], "coverage": cover, "normal_reference": normal,
            "strategies": strat, "recent": df.tail(12).to_dict("records")}


# ------------------------------------------------------------------ forecast now

def forecast(d: pd.DataFrame, a: dict) -> dict:
    last = d.iloc[-1]
    today = last["date"].date()
    # next weekly expiry: next Tuesday after today (today included only if it is not already an expiry day)
    k = 1
    while True:
        nd = today + pd.Timedelta(days=k)
        if nd.weekday() == 1:
            break
        k += 1
    exp = nd
    n = int(np.busday_count(today + pd.Timedelta(days=1), exp + pd.Timedelta(days=1)))  # trading days (holidays not removed)
    cal = (exp - today).days
    s_vix = last["vix"] / 100 * math.sqrt(n / 252)
    s_garch = garch_sigma(d["ret"].dropna().values[-1500:], n)
    s_har = har_sigma(d["pk_var"].values[-1500:], d["ret"].values[-1500:], n)
    s = (s_vix + s_garch + s_har) / 3
    S0 = float(last["close"])
    bands = {f"{kk}s": {"low": round(S0 * math.exp(-kk * s), 0), "high": round(S0 * math.exp(kk * s), 0),
                        "prob_inside_normal_pct": round((norm.cdf(kk) - norm.cdf(-kk)) * 100, 1)} for kk in (1, 1.5, 2, 2.5)}
    return {"as_of": str(today), "nifty_close": S0, "india_vix": float(last["vix"]), "next_expiry": str(exp), "trading_days": n, "calendar_days": cal,
            "sigma_pct": {"india_vix": round(s_vix * 100, 2), "garch": round(s_garch * 100, 2), "har": round(s_har * 100, 2), "blend": round(s * 100, 2)},
            "one_sigma_points": round(S0 * s, 0), "bands": bands,
            "next_day_rule": f"Expected next-day Nifty move ≈ {a['overnight_dow_only']['ret']['beta']} × tonight's Dow move (from the overnight-only model); the open gap ≈ {a['overnight_dow_only']['gap']['beta']} × it."}


def main() -> None:
    out = sys.argv[1]
    df, us = load()
    d = features(df, us)
    a = part_a(d)
    bc = part_b_c(d)
    f = forecast(d, a)
    res = {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "part_a": a, "part_b_c": bc, "forecast": f, "method": __doc__}
    with open(out, "w") as fh:
        json.dump(res, fh, default=str, indent=1)
    print(json.dumps({"A": a["walk_forward"], "A_simple": a["overnight_dow_only"], "B": bc["coverage"], "normal": bc["normal_reference"],
                      "C": bc["strategies"], "F": f}, indent=1, default=str))


if __name__ == "__main__":
    main()
