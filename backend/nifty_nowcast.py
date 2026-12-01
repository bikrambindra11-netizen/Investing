"""Nifty close forecast during the trading day ("nowcast"), and the weekly expiry close during the week.

Usage: python -m backend.nifty_nowcast OUT.json

At fixed times of the day (09:30, 10:00, 11:00, 12:00, 13:00, 14:00, 15:00 IST) the model forecasts today's close
using everything known at that moment:
  - Nifty's move so far (previous close -> now)
  - the pre-open variables that tested best (US close, Indian ADRs, INDA after India's close, US VIX, copper,
    India VIX level, distance from the 200-day average)
  - India VIX change so far today (15-minute data)
  - Asian markets' move so far today (Nikkei, Hang Seng, Kospi; hourly, last ~2 years)
  - US S&P 500 futures' move since India's previous close (hourly, from mid-2024: shorter sample, shown separately)
Two dependent variables are reported:
  (a) the full day's move (previous close -> close): what a "where will Nifty close" forecast must hit
  (b) only the rest of the day (now -> close): the part not yet known
R2 of (a) rises during the day partly because more of the day is already known; (b) shows how much of the future
part is forecastable. Error bands are given in index points. All tests are walk-forward (fitted only on earlier
days). The same is done for the weekly expiry: on each day of the week, how well the expiry close is forecast."""
import json
import math
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import statsmodels.api as sm

from backend import nifty_factors as nf
from backend import nifty_model as nm
from backend.backtest import history_15m
from backend.sources import yahoo

IST = ZoneInfo("Asia/Kolkata")
CHECKS = ["09:30", "10:00", "11:00", "12:00", "13:00", "14:00", "15:00"]
PRE = ["dow", "russell", "usvix", "adr_hdfcb", "adr_infy", "inda_after_close", "copper", "vix_prev", "dist200"]
ASIA = [("nikkei", "^N225"), ("hangseng", "^HSI"), ("kospi", "^KS11")]


def intraday_table(key: str, days: int) -> pd.DataFrame:
    """One row per day: previous close, close, and price at each checkpoint (close of the 15-min candle ending then)."""
    rows = history_15m(key, days)
    by_day: dict = {}
    for r in rows:
        by_day.setdefault(r["t"][:10], {})[r["t"][11:16]] = r["close"]
    out = []
    days_sorted = sorted(by_day)
    for i, d in enumerate(days_sorted[1:], 1):
        bars = by_day[d]
        prev = by_day[days_sorted[i - 1]]
        if "15:15" not in bars or "15:15" not in prev:
            continue
        rec = {"date": pd.Timestamp(d), "prev_close": prev["15:15"], "close": bars["15:15"]}
        for c in CHECKS:
            h, m = map(int, c.split(":"))
            start = (datetime(2000, 1, 1, h, m) - timedelta(minutes=15)).strftime("%H:%M")
            rec[c] = bars.get(start)
        out.append(rec)
    return pd.DataFrame(out)


def hourly_moves(sym: str, dates: pd.Series, ref_utc_min: int | None = None) -> dict:
    """For each date and checkpoint: log move from the reference price to the last hourly bar finished by then.
    Reference: the previous trading day's last bar (Asia), or the price at India's previous close (futures)."""
    bars = yahoo.hourly(sym)
    ts = np.array([t for t, _ in bars])
    px = np.array([c for _, c in bars])
    res = {c: [] for c in CHECKS}
    by_day: dict = {}
    for t, c in bars:
        by_day.setdefault(datetime.fromtimestamp(t, timezone.utc).date(), []).append((t, c))
    days = sorted(by_day)
    for d in pd.to_datetime(dates):
        dd = d.date()
        for c in CHECKS:
            h, m = map(int, c.split(":"))
            cut = datetime(dd.year, dd.month, dd.day, h, m, tzinfo=IST).timestamp()
            k = np.searchsorted(ts, cut - 3600, side="right") - 1  # last bar that finished (start + 1h <= cut)
            if ref_utc_min is None:
                if dd <= days[0]:
                    res[c].append(np.nan)  # before the hourly history starts
                    continue
                if dd not in by_day or k < 0 or datetime.fromtimestamp(ts[k], timezone.utc).date() != dd:
                    res[c].append(0.0)  # market closed today, or not yet open at this time
                    continue
                prev = days[days.index(dd) - 1]
                res[c].append(math.log(px[k] / by_day[prev][-1][1]))
            else:
                # futures: reference = last bar finished by India's previous close (15:30 IST of the previous Indian day)
                res[c].append(np.nan)
    return res


def futures_moves(sym: str, india_dates: pd.Series) -> dict:
    bars = yahoo.hourly(sym)
    ts = np.array([t for t, _ in bars])
    px = np.array([c for _, c in bars])
    res = {c: [] for c in CHECKS}
    ds = list(pd.to_datetime(india_dates))
    for i, d in enumerate(ds):
        if i == 0:
            for c in CHECKS:
                res[c].append(np.nan)
            continue
        p = ds[i - 1]
        ref_t = datetime(p.year, p.month, p.day, 15, 30, tzinfo=IST).timestamp()
        kr = np.searchsorted(ts, ref_t - 3600, side="right") - 1
        for c in CHECKS:
            h, m = map(int, c.split(":"))
            cut = datetime(d.year, d.month, d.day, h, m, tzinfo=IST).timestamp()
            k = np.searchsorted(ts, cut - 3600, side="right") - 1
            ok = kr >= 0 and k >= 0 and ts[kr] > ref_t - 6 * 3600 and ts[k] > cut - 6 * 3600
            res[c].append(math.log(px[k] / px[kr]) if ok else np.nan)
    return res


def wf(X, y, start, step=20):
    p = np.full(len(y), np.nan)
    for i in range(start, len(y), step):
        A = np.column_stack([np.ones(i), X[:i]])
        b = np.linalg.lstsq(A, y[:i], rcond=None)[0]
        j = slice(i, min(i + step, len(y)))
        p[j] = np.column_stack([np.ones(j.stop - j.start), X[j]]) @ b
    return p


def evaluate(df, target, cols, start, level):
    data = df.dropna(subset=cols + [target]).reset_index(drop=True)
    if len(data) < start + 60:
        return None
    m = sm.OLS(data[target], sm.add_constant(data[cols])).fit(cov_type="HAC", cov_kwds={"maxlags": 5})
    p = wf(data[cols].values, data[target].values, start)
    ok = ~np.isnan(p)
    y = data[target].values[ok]
    hist = np.array([data[target].values[:i].mean() for i in np.where(ok)[0]])
    e = y - p[ok]
    lv = data[level].values[ok]
    err_pts = np.abs(e) * lv
    out = {"days": int(len(data)), "oos_days": int(ok.sum()), "r2_pct": round(m.rsquared * 100, 1),
           "adj_r2_pct": round(m.rsquared_adj * 100, 1),
           "oos_r2_pct": round(float(1 - (e ** 2).sum() / ((y - hist) ** 2).sum()) * 100, 1),
           "median_error_pts": round(float(np.median(err_pts)), 0), "p80_error_pts": round(float(np.percentile(err_pts, 80)), 0),
           "p95_error_pts": round(float(np.percentile(err_pts, 95)), 0),
           "direction_hit_pct": round(float(np.mean(np.sign(p[ok]) == np.sign(y))) * 100, 1),
           "coef": {c: [round(float(m.params[c]), 4), round(float(m.tvalues[c]), 1)] for c in cols}}
    return out


def weekly(d: pd.DataFrame) -> dict:
    """On each trading day of an expiry week: forecast the expiry close from the move so far + VIX."""
    ex = nm.expiry_days(d["date"])
    rows = []
    for a, b in zip(ex[:-1], ex[1:]):
        for k in range(0, b - a):
            i = a + k
            rows.append({"k": k, "left": b - i, "so_far": math.log(d["close"][i] / d["close"][a]),
                         "rest": math.log(d["close"][b] / d["close"][i]), "week": math.log(d["close"][b] / d["close"][a]),
                         "vix_sig": d["vix"][i] / 100 * math.sqrt((b - i) / 252), "level": d["close"][i]})
    w = pd.DataFrame(rows).dropna()
    out = {}
    for left in sorted(w["left"].unique()):
        f = w[w["left"] == left].reset_index(drop=True)
        if len(f) < 200:
            continue
        r = evaluate(f, "week", ["so_far"], 150, "level")
        rest = np.abs(f["rest"]) * f["level"]
        out[f"{left}_days_to_expiry"] = {"weeks": len(f), "full_week_r2_pct": r["r2_pct"], "full_week_oos_r2_pct": r["oos_r2_pct"],
                                         "median_error_pts": r["median_error_pts"], "p80_error_pts": r["p80_error_pts"],
                                         "p95_error_pts": r["p95_error_pts"],
                                         "rest_abs_move_median_pts": round(float(np.median(rest)), 0),
                                         "vix_expected_move_median_pts": round(float(np.median(f["vix_sig"] * f["level"])), 0)}
    return out


def main() -> None:
    out_path = sys.argv[1]
    d, cols, _ = nf.build()
    it = intraday_table("NSE_INDEX|Nifty 50", 1850)
    vx = intraday_table("NSE_INDEX|India VIX", 1850)
    df = it.merge(d[["date"] + PRE], on="date", how="left")
    df["target_day"] = np.log(df["close"] / df["prev_close"])
    vx = vx.set_index("date")
    for nm_, sym in ASIA:
        mv = hourly_moves(sym, df["date"])
        for c in CHECKS:
            df[f"{nm_}@{c}"] = mv[c]
    fu = futures_moves("ES=F", df["date"])
    for c in CHECKS:
        df[f"spfut@{c}"] = fu[c]
        df[f"sofar@{c}"] = np.log(df[c] / df["prev_close"])
        df[f"rest@{c}"] = np.log(df["close"] / df[c])
        vnow = df["date"].map(vx[c]) if c in vx else np.nan
        vprev = df["date"].map(vx["prev_close"])
        df[f"vixchg@{c}"] = np.log(vnow / vprev)
    df["level"] = df["prev_close"]
    print("days", len(df), df["date"].iloc[0].date(), df["date"].iloc[-1].date(), flush=True)
    res = {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "sample": [str(df["date"].iloc[0].date()), str(df["date"].iloc[-1].date())],
           "pre_open_only": {}, "checkpoints": {}, "method": __doc__}
    res["pre_open_only"] = {"day": evaluate(df, "target_day", PRE, 250, "level")}
    for c in CHECKS:
        base = [f"sofar@{c}"]
        full = base + PRE + [f"vixchg@{c}"]
        asia = full + [f"{n}@{c}" for n, _ in ASIA]
        fut = asia + [f"spfut@{c}"]
        r = {}
        for name, cs, st in (("move_so_far_only", base, 250), ("plus_pre_open_and_vix", full, 250), ("plus_asia", asia, 150), ("plus_us_futures", fut, 120)):
            r[name] = {"full_day": evaluate(df, "target_day", cs, st, "level"), "rest_of_day": evaluate(df, f"rest@{c}", cs, st, "level")}
        res["checkpoints"][c] = r
        print(c, {k: (v["full_day"] or {}).get("oos_r2_pct") for k, v in r.items()}, {k: (v["rest_of_day"] or {}).get("oos_r2_pct") for k, v in r.items()}, flush=True)
    res["weekly"] = weekly(nm.features(*nm.load()))
    print("weekly", res["weekly"], flush=True)
    with open(out_path, "w") as fh:
        json.dump(res, fh, indent=1, default=str)
    print("saved", out_path)


if __name__ == "__main__":
    main()
