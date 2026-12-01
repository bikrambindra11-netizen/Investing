"""Nifty next-day model with many explanatory variables, tested honestly.

Usage: python -m backend.nifty_factors OUT.json

Dependent variables (day t): close-to-close log return, opening gap, open-to-close move, and size of the move |return|.
Explanatory variables: only information known before 09:15 IST on day t:
  - US session that closed before India opened: Dow, S&P 500, Nasdaq, Russell 2000, US VIX, MOVE (bond volatility),
    US 10-year, 5-year and 3-month yields, dollar index, Indian ADRs (ICICI, HDFC Bank, Infosys, Wipro), India ETFs
    (INDA move after India's close, SMIN small caps), emerging markets ETF (EEM)
  - commodities (last settlement): Brent, WTI, diesel, gasoline, natural gas, gold, silver, platinum, palladium,
    copper, aluminium, zinc, US steel (HRC), iron ore, wheat, corn, soybeans, sugar, cotton, coffee, a broad commodity
    index (DBC) and a base-metals index (DBB); Bitcoin
  - Europe's last close: FTSE, DAX, Euro Stoxx 50; Asia's previous close: Nikkei, Hang Seng, Shanghai, Kospi, Taiwan
  - India: Nifty returns lags 1-5, Bank Nifty previous day, India VIX level and change, previous day's range and gap,
    20-day momentum (5-day momentum and the previous open-to-close move are exact sums of other variables, so left out), distance from 20- and 200-day averages, RSI(14), rupee change
  - calendar: Monday, Friday, expiry day, day before expiry, month end, first days of month, day after a holiday
  - separately, over the last ~2 years only (hourly data limit): the Asian morning move before India opens
    (Nikkei, Kospi, Hang Seng from their previous close to the last hourly bar finished before 09:10 IST)
A market that was closed contributes 0 change that day (no stale value is reused).

Models, all tested walk-forward (fitted only on data before each forecast day, refitted every 20-60 days):
OLS with everything, LASSO (variables picked automatically, penalty chosen by time-series cross-validation),
ridge, gradient-boosted trees (non-linear), and baselines (historical mean, Dow only). Reported: in-sample R2 and
adjusted R2, every coefficient with HAC t and p-values, out-of-sample R2, direction hit rate vs always guessing the
more common direction, and how often LASSO kept each variable."""
import json
import math
import os
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

os.environ.setdefault("RUN_JOBS", "false")

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import statsmodels.api as sm  # noqa: E402
from scipy.stats import binomtest  # noqa: E402

from backend import nifty_model as nm  # noqa: E402
from backend.sources import yahoo  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")

# name, Yahoo symbol, transform: "ret" log change, "diff" level change (yields)
SERIES = [
    ("dow", "^DJI", "ret"), ("spx", "^GSPC", "ret"), ("nasdaq", "^IXIC", "ret"), ("russell", "^RUT", "ret"),
    ("usvix", "^VIX", "ret"), ("move", "^MOVE", "ret"),
    ("us10y", "^TNX", "diff"), ("us5y", "^FVX", "diff"), ("us3m", "^IRX", "diff"),
    ("dxy", "DX-Y.NYB", "ret"), ("usdinr", "INR=X", "ret"),
    ("brent", "BZ=F", "ret"), ("wti", "CL=F", "ret"), ("gold", "GC=F", "ret"), ("silver", "SI=F", "ret"),
    ("copper", "HG=F", "ret"), ("natgas", "NG=F", "ret"), ("btc", "BTC-USD", "ret"),
    ("aluminium", "ALI=F", "ret"), ("zinc", "ZNC=F", "ret"), ("steel_hrc", "HRC=F", "ret"), ("iron_ore", "TIO=F", "ret"),
    ("platinum", "PL=F", "ret"), ("palladium", "PA=F", "ret"), ("diesel", "HO=F", "ret"), ("gasoline", "RB=F", "ret"),
    ("wheat", "ZW=F", "ret"), ("corn", "ZC=F", "ret"), ("soybeans", "ZS=F", "ret"), ("sugar", "SB=F", "ret"),
    ("cotton", "CT=F", "ret"), ("coffee", "KC=F", "ret"), ("commodity_index", "DBC", "ret"), ("base_metals", "DBB", "ret"),
    ("eem", "EEM", "ret"), ("inda", "INDA", "ret"), ("smin", "SMIN", "ret"),
    ("adr_icici", "IBN", "ret"), ("adr_hdfcb", "HDB", "ret"), ("adr_infy", "INFY", "ret"), ("adr_wipro", "WIT", "ret"),
    ("ftse", "^FTSE", "ret"), ("dax", "^GDAXI", "ret"), ("stoxx50", "^STOXX50E", "ret"),
    ("nikkei", "^N225", "ret"), ("hangseng", "^HSI", "ret"), ("shanghai", "000001.SS", "ret"),
    ("kospi", "^KS11", "ret"), ("taiwan", "^TWII", "ret"),
    ("banknifty", "^NSEBANK", "ret"),
]
ASIA_AM = [("nikkei_am", "^N225"), ("kospi_am", "^KS11"), ("hangseng_am", "^HSI")]
CUTOFF_UTC_MIN = 3 * 60 + 40  # 09:10 IST


def aligned_change(sym: str, kind: str, dates: pd.Series) -> np.ndarray:
    """For each Indian date: the change on that market's last session strictly before the date; 0 when that market
    has had no new session since the previous Indian date (holiday), so no move is counted twice."""
    s = pd.Series(dict(yahoo.fetch(sym))).sort_index()
    s.index = pd.to_datetime(s.index)
    s = s[s > 0] if kind == "ret" else s
    chg = (np.log(s).diff() if kind == "ret" else s.diff()).values
    idx = s.index.values
    out, prev_k = [], None
    for d in dates.values:
        k = np.searchsorted(idx, d, side="left") - 1
        out.append(np.nan if k < 1 else (0.0 if k == prev_k else chg[k]))
        prev_k = k
    return np.array(out, dtype=float)


def asia_morning(sym: str, dates: pd.Series) -> np.ndarray:
    """Move from the previous session's last hourly close to the last hourly bar finished by 09:10 IST that day."""
    bars = yahoo.hourly(sym)
    by_day: dict = {}
    for t, c in bars:
        dt = datetime.fromtimestamp(t, timezone.utc)
        by_day.setdefault(dt.date(), []).append((dt.hour * 60 + dt.minute, c))
    days = sorted(by_day)
    out = []
    for d in pd.to_datetime(dates).dt.date:
        if d not in by_day or d == days[0]:
            out.append(np.nan)
            continue
        prev = days[days.index(d) - 1]
        early = [c for m, c in by_day[d] if m + 60 <= CUTOFF_UTC_MIN]  # bar finished by 09:10 IST
        out.append(math.log(early[-1] / by_day[prev][-1][1]) if early else np.nan)
    return np.array(out, dtype=float)


def build() -> tuple[pd.DataFrame, list[str], list[str]]:
    df, us = nm.load()
    d = nm.features(df, us)[["date", "open", "high", "low", "close", "vix", "ret", "gap", "pk_var"]].copy()
    d["oc"] = np.log(d["close"] / d["open"])
    d["absret"] = d["ret"].abs()
    ext = []
    for name, sym, kind in SERIES:
        try:
            d[name] = aligned_change(sym, kind, d["date"])
            ext.append(name)
        except Exception as e:  # noqa: BLE001
            print("skip", name, e, flush=True)
    # INDA trades in US hours: its move minus India's own last session (in dollars) = the move after India closed
    if "inda" in ext:
        d["inda_after_close"] = d["inda"] - d["ret"].shift(1) + d.get("usdinr", 0)
        ext[ext.index("inda")] = "inda_after_close"
    for k in range(1, 6):
        d[f"nifty_lag{k}"] = d["ret"].shift(k)
    d["absret_prev"] = d["absret"].shift(1)
    d["range_prev"] = np.sqrt(d["pk_var"]).shift(1)
    d["gap_prev"] = d["gap"].shift(1)
    d["oc_prev"] = d["oc"].shift(1)
    d["vix_prev"] = d["vix"].shift(1)
    d["vix_chg"] = np.log(d["vix"] / d["vix"].shift(1)).shift(1)
    d["mom5"] = np.log(d["close"] / d["close"].shift(5)).shift(1)
    d["mom20"] = np.log(d["close"] / d["close"].shift(20)).shift(1)
    d["dist20"] = np.log(d["close"] / d["close"].rolling(20).mean()).shift(1)
    d["dist200"] = np.log(d["close"] / d["close"].rolling(200).mean()).shift(1)
    delta = d["close"].diff()
    up, dn = delta.clip(lower=0).ewm(alpha=1 / 14).mean(), (-delta.clip(upper=0)).ewm(alpha=1 / 14).mean()
    d["rsi14"] = (100 - 100 / (1 + up / dn)).shift(1)
    india = ["nifty_lag1", "nifty_lag2", "nifty_lag3", "nifty_lag4", "nifty_lag5", "absret_prev", "range_prev", "gap_prev",
             "vix_prev", "vix_chg", "mom20", "dist20", "dist200", "rsi14"]
    ex = set(nm.expiry_days(d["date"]))
    d["cal_monday"] = (d["date"].dt.weekday == 0).astype(float)
    d["cal_friday"] = (d["date"].dt.weekday == 4).astype(float)
    d["cal_expiry"] = [float(i in ex) for i in range(len(d))]
    d["cal_pre_expiry"] = [float(i + 1 in ex) for i in range(len(d))]
    m = d["date"].dt.to_period("M")
    d["cal_month_end"] = (m != m.shift(-3)).astype(float)
    d["cal_month_start"] = (m != m.shift(2)).astype(float)
    gapdays = d["date"].diff().dt.days
    d["cal_after_holiday"] = ((gapdays > 1) & ~((d["date"].dt.weekday == 0) & (gapdays == 3))).astype(float)
    cal = ["cal_monday", "cal_friday", "cal_expiry", "cal_pre_expiry", "cal_month_end", "cal_month_start", "cal_after_holiday"]
    am = []
    for name, sym in ASIA_AM:
        try:
            d[name] = asia_morning(sym, d["date"])
            am.append(name)
        except Exception as e:  # noqa: BLE001
            print("skip", name, e, flush=True)
    return d, ext + india + cal, am


# ------------------------------------------------------------------ models

def _std(Xtr, Xte):
    mu, sd = Xtr.mean(0), Xtr.std(0)
    sd[sd == 0] = 1
    return (Xtr - mu) / sd, (Xte - mu) / sd


def m_ols(Xtr, ytr, Xte):
    b = np.linalg.lstsq(np.column_stack([np.ones(len(Xtr)), Xtr]), ytr, rcond=None)[0]
    return np.column_stack([np.ones(len(Xte)), Xte]) @ b, None


def m_lasso(Xtr, ytr, Xte):
    from sklearn.linear_model import LassoCV
    from sklearn.model_selection import TimeSeriesSplit
    a, b = _std(Xtr, Xte)
    m = LassoCV(cv=TimeSeriesSplit(5), alphas=40, max_iter=20000).fit(a, ytr)
    return m.predict(b), m.coef_ != 0


def m_ridge(Xtr, ytr, Xte):
    from sklearn.linear_model import RidgeCV
    a, b = _std(Xtr, Xte)
    m = RidgeCV(alphas=np.logspace(-1, 4, 30)).fit(a, ytr)
    return m.predict(b), None


def m_gbm(Xtr, ytr, Xte):
    from sklearn.ensemble import HistGradientBoostingRegressor
    m = HistGradientBoostingRegressor(max_depth=3, learning_rate=0.03, max_iter=200, min_samples_leaf=40,
                                      l2_regularization=1.0, random_state=0).fit(Xtr, ytr)
    return m.predict(Xte), None


def walk_forward(data, y, cols, model, start, step):
    p = np.full(len(data), np.nan)
    kept = np.zeros(len(cols))
    fits = 0
    X, Y = data[cols].values, data[y].values
    for i in range(start, len(data), step):
        j = slice(i, min(i + step, len(data)))
        pred, sel = model(X[:i], Y[:i], X[j])
        p[j] = pred
        if sel is not None:
            kept += sel
            fits += 1
    m = ~np.isnan(p)
    yy, pp = Y[m], p[m]
    hist = np.array([Y[:i].mean() for i in np.where(m)[0]])
    e = yy - pp
    res = {"oos_days": int(m.sum()), "oos_from": str(data["date"].iloc[np.where(m)[0][0]].date()),
           "oos_r2": round(float(1 - (e ** 2).sum() / ((yy - hist) ** 2).sum()), 4),
           "corr": round(float(np.corrcoef(pp, yy)[0, 1]), 3) if pp.std() > 0 else None}
    if y != "absret":
        hits = int(np.sum(np.sign(pp) == np.sign(yy)))
        base = max(np.mean(yy > 0), np.mean(yy < 0))
        res.update({"direction_hit_pct": round(hits / len(yy) * 100, 1), "always_majority_pct": round(base * 100, 1),
                    "hit_beats_majority_p": round(float(binomtest(hits, len(yy), base, alternative="greater").pvalue), 4)})
    if fits:
        res["lasso_kept_share"] = {c: round(float(k / fits), 2) for c, k in zip(cols, kept)}
    return res


def full_ols(data, y, cols):
    m = sm.OLS(data[y], sm.add_constant(data[cols])).fit(cov_type="HAC", cov_kwds={"maxlags": 5})
    sd_y = data[y].std()
    rows = sorted([{"var": c, "coef": float(m.params[c]), "t": round(float(m.tvalues[c]), 2), "p": round(float(m.pvalues[c]), 4),
                    "std_beta": round(float(m.params[c] * data[c].std() / sd_y), 3)} for c in cols], key=lambda r: r["p"])
    return {"n": int(m.nobs), "k": len(cols), "r2": round(m.rsquared, 4), "adj_r2": round(m.rsquared_adj, 4),
            "f_p": float(m.f_pvalue), "significant_5pct": sum(r["p"] < 0.05 for r in rows),
            "expected_by_chance_5pct": round(0.05 * len(cols), 1), "table": rows}


def main() -> None:
    out_path = sys.argv[1]
    d, cols, am = build()
    data = d.dropna(subset=cols + ["ret", "gap", "oc"]).reset_index(drop=True)
    print("rows", len(data), data["date"].iloc[0].date(), data["date"].iloc[-1].date(), "vars", len(cols), flush=True)
    out = {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "variables": cols, "asia_morning_vars": am,
           "sample": [str(data["date"].iloc[0].date()), str(data["date"].iloc[-1].date())], "method": __doc__}
    start = 750
    for y in ("ret", "gap", "oc", "absret"):
        r = {"full_ols": full_ols(data, y, cols)}
        r["wf_ols_all"] = walk_forward(data, y, cols, m_ols, start, 20)
        r["wf_lasso"] = walk_forward(data, y, cols, m_lasso, start, 60)
        r["wf_ridge"] = walk_forward(data, y, cols, m_ridge, start, 20)
        r["wf_gbm"] = walk_forward(data, y, cols, m_gbm, start, 120)
        base = ["vix_prev"] if y == "absret" else ["dow"]
        r["wf_baseline_" + base[0]] = walk_forward(data, y, base, m_ols, start, 20)
        out[y] = r
        print(y, {k: v.get("oos_r2") for k, v in r.items() if k.startswith("wf")}, r["full_ols"]["r2"], r["full_ols"]["adj_r2"], flush=True)
    # Asian morning, last ~2 years only
    if am:
        sub = d.dropna(subset=cols + am + ["ret", "gap", "oc"]).reset_index(drop=True)
        st = max(120, len(sub) // 3)
        r = {"rows": len(sub), "from": str(sub["date"].iloc[0].date()) if len(sub) else None}
        for y in ("ret", "gap", "oc"):
            r[y] = {"ols_dow": full_ols(sub, y, ["dow"]), "ols_asia_am": full_ols(sub, y, am),
                    "ols_dow_asia_am": full_ols(sub, y, ["dow"] + am), "ols_all_plus_am": full_ols(sub, y, cols + am),
                    "wf_dow": walk_forward(sub, y, ["dow"], m_ols, st, 20),
                    "wf_dow_asia_am": walk_forward(sub, y, ["dow"] + am, m_ols, st, 20),
                    "wf_lasso_all_plus_am": walk_forward(sub, y, cols + am, m_lasso, st, 40)}
            for k in ("ols_dow", "ols_asia_am", "ols_dow_asia_am", "ols_all_plus_am"):
                r[y][k].pop("table") if k == "ols_all_plus_am" else None
            print("AM", y, {k: (v.get("r2"), v.get("adj_r2"), v.get("oos_r2")) for k, v in r[y].items()}, flush=True)
        out["asia_morning"] = r
    with open(out_path, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    print("saved", out_path)


if __name__ == "__main__":
    main()
