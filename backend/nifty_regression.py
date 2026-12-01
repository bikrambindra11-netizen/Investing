"""Full regression statistics for the Nifty next-day model: coefficients with HAC errors, p-values, R2, adjusted R2,
VIF, drop-one contribution, walk-forward out-of-sample R2 and direction hit rate for alternative variable sets,
stability by period, the levels regression, and how much of the size of the move India VIX explains.

Usage: python -m backend.nifty_regression OUT.json"""
import json, sys, math
import numpy as np, pandas as pd, statsmodels.api as sm
from statsmodels.stats.outliers_influence import variance_inflation_factor
from backend import nifty_model as nm

df, us = nm.load()
d = nm.features(df, us)
d["oc"] = np.log(d["close"] / d["open"])
d["ret_prev2"] = d["ret"].shift(2)
d["dow_prev2"] = d["dow_ret"].shift(1)
d["absret"] = d["ret"].abs()
d["absret_prev"] = d["absret"].shift(1)
d["vix_daily"] = d["vix_prev"] / 100 / math.sqrt(252)
F = nm.FEATS
data = d.dropna(subset=F + ["ret", "gap", "oc", "ret_prev2", "dow_prev2", "absret_prev"]).reset_index(drop=True)
print("sample", data.date.iloc[0].date(), data.date.iloc[-1].date(), len(data))
out = {}

def fit(y, cols, frame=data):
    X = sm.add_constant(frame[cols]); return sm.OLS(frame[y], X).fit(cov_type="HAC", cov_kwds={"maxlags": 5})

def wf(y, cols, frame=data, start=750, step=20):
    p = np.full(len(frame), np.nan)
    for i in range(start, len(frame), step):
        b = nm.ols(frame.loc[: i - 1, cols].values, frame.loc[: i - 1, y].values)
        j = slice(i, min(i + step, len(frame)))
        p[j] = np.column_stack([np.ones(j.stop - j.start), frame.loc[j.start:j.stop - 1, cols].values]) @ b
    m = ~np.isnan(p); yy = frame[y].values[m]; e = yy - p[m]
    mean_pred = np.array([frame[y].values[:i].mean() for i in np.where(m)[0]])
    return {"oos_days": int(m.sum()), "oos_r2_vs_hist_mean": round(1 - (e**2).sum() / ((yy - mean_pred)**2).sum(), 4),
            "oos_r2_vs_zero": round(1 - (e**2).sum() / (yy**2).sum(), 4),
            "direction_hit": round(float(np.mean(np.sign(p[m]) == np.sign(yy))) * 100, 1),
            "up_days_share": round(float(np.mean(yy > 0)) * 100, 1)}

def table(m, cols):
    sd_y = m.model.endog.std()
    rows = []
    for k in ["const"] + cols:
        sb = m.params[k] * data[k].std() / sd_y if k != "const" else None
        rows.append({"var": k, "coef": round(float(m.params[k]), 5), "se_hac": round(float(m.bse[k]), 5), "t": round(float(m.tvalues[k]), 2),
                     "p": round(float(m.pvalues[k]), 4), "std_beta": None if sb is None else round(float(sb), 3)})
    return rows

for y in ("ret", "gap", "oc"):
    m = fit(y, F)
    X = sm.add_constant(data[F]).values
    vif = {F[i]: round(variance_inflation_factor(X, i + 1), 2) for i in range(len(F))}
    drop = {}
    for c in F:
        rest = [x for x in F if x != c]
        drop[c] = {"in_sample_r2_lost": round(m.rsquared - fit(y, rest).rsquared, 4)}
    out[y] = {"n": int(m.nobs), "r2": round(m.rsquared, 4), "adj_r2": round(m.rsquared_adj, 4), "F_p": float(m.f_pvalue),
              "table": table(m, F), "vif": vif, "drop_one": drop, "walk_forward": wf(y, F)}

# alternative specs, close-to-close and gap
specs = {"prev_nifty_only": ["ret_prev"], "prev_nifty_2lags": ["ret_prev", "ret_prev2"], "dow_only": ["dow_ret"],
         "spx_only": ["spx_ret"], "dow+prev_nifty": ["dow_ret", "ret_prev"], "dow+usvix": ["dow_ret", "usvix_ret"],
         "dow+prev+vixchg+inr+brent": ["dow_ret", "ret_prev", "vix_chg", "usdinr_ret", "brent_ret"],
         "india_only(prev,vix,mom,dist)": ["ret_prev", "vix_prev", "vix_chg", "mom5", "dist20"],
         "all10": F, "all10+lag2": F + ["ret_prev2", "dow_prev2"]}
alt = {}
for y in ("ret", "gap", "oc"):
    alt[y] = {}
    for name, cols in specs.items():
        m = fit(y, cols)
        alt[y][name] = {"r2": round(m.rsquared, 4), "adj_r2": round(m.rsquared_adj, 4), **wf(y, cols),
                        "coef": {c: [round(float(m.params[c]), 4), round(float(m.tvalues[c]), 2), round(float(m.pvalues[c]), 4)] for c in cols}}
out["alternatives"] = alt
# stability of Dow beta by period
per = {}
for a, b in (("2016", "2019-12-31"), ("2020", "2021-12-31"), ("2022", "2023-12-31"), ("2024", "2026-12-31")):
    f = data[(data.date >= a) & (data.date <= b)]
    if len(f) > 100:
        m = sm.OLS(f["ret"], sm.add_constant(f[["dow_ret"]])).fit(cov_type="HAC", cov_kwds={"maxlags": 5})
        g = sm.OLS(f["gap"], sm.add_constant(f[["dow_ret"]])).fit(cov_type="HAC", cov_kwds={"maxlags": 5})
        r = sm.OLS(f["ret"], sm.add_constant(f[["ret_prev"]])).fit(cov_type="HAC", cov_kwds={"maxlags": 5})
        per[f"{f.date.iloc[0].date()}..{f.date.iloc[-1].date()}"] = {"n": len(f), "dow_beta_ret": round(float(m.params["dow_ret"]), 3), "r2_ret": round(m.rsquared, 3),
            "adj_r2_ret": round(m.rsquared_adj, 3), "dow_beta_gap": round(float(g.params["dow_ret"]), 3), "r2_gap": round(g.rsquared, 3),
            "prev_nifty_beta": round(float(r.params["ret_prev"]), 3), "prev_nifty_p": round(float(r.pvalues["ret_prev"]), 3), "prev_nifty_r2": round(r.rsquared, 4)}
out["by_period"] = per
# levels regression (the misleading one)
lv = d.dropna(subset=["close"]).copy(); lv["close_prev"] = lv["close"].shift(1); lv = lv.dropna(subset=["close_prev"])
m = sm.OLS(lv["close"], sm.add_constant(lv[["close_prev"]])).fit()
e = lv["close"] - lv["close_prev"]
out["levels"] = {"r2": round(m.rsquared, 6), "adj_r2": round(m.rsquared_adj, 6), "coef": round(float(m.params["close_prev"]), 5),
                 "rmse_pts": round(float(np.sqrt(m.mse_resid)), 1), "rmse_naive_same_as_yesterday_pts": round(float(np.sqrt((e**2).mean())), 1)}
# size of move (what matters for option selling): |ret| on India VIX daily sigma and prev |ret|
for cols, name in ((["vix_daily"], "vix"), (["vix_daily", "absret_prev"], "vix+prev_abs"), (["absret_prev"], "prev_abs_only")):
    m = fit("absret", cols)
    out.setdefault("abs_move_daily", {})[name] = {"r2": round(m.rsquared, 4), "adj_r2": round(m.rsquared_adj, 4), **{k: v for k, v in wf("absret", cols).items() if k in ("oos_r2_vs_hist_mean", "oos_days")},
        "coef": {c: [round(float(m.params[c]), 4), round(float(m.tvalues[c]), 2)] for c in cols}}
# weekly expiry-to-expiry: realised |move| vs VIX-implied sigma
ex = nm.expiry_days(d["date"])
w = []
for a, b in zip(ex[:-1], ex[1:]):
    if pd.isna(d.vix[a]): continue
    n = b - a
    w.append({"date": d.date[a], "abs": abs(math.log(d.close[b] / d.close[a])), "sig": d.vix[a] / 100 * math.sqrt(n / 252),
              "ret": math.log(d.close[b] / d.close[a]), "dow_w": None})
W = pd.DataFrame(w)
m = sm.OLS(W["abs"], sm.add_constant(W[["sig"]])).fit(cov_type="HAC", cov_kwds={"maxlags": 4})
m2 = sm.OLS(W["abs"] ** 2, sm.add_constant(W[["sig"]] ** 2)).fit(cov_type="HAC", cov_kwds={"maxlags": 4})
out["weekly_abs_move_on_vix"] = {"weeks": len(W), "r2": round(m.rsquared, 4), "adj_r2": round(m.rsquared_adj, 4), "slope": round(float(m.params["sig"]), 3),
    "t": round(float(m.tvalues["sig"]), 2), "const": round(float(m.params["const"]), 5),
    "variance_r2": round(m2.rsquared, 4), "corr": round(float(np.corrcoef(W["abs"], W["sig"])[0, 1]), 3),
    "mean_abs_move_pct": round(W["abs"].mean() * 100, 2), "mean_sig_pct": round(W["sig"].mean() * 100, 2),
    "ratio_abs_to_sig": round(float((W["abs"] / W["sig"]).mean()), 3), "normal_expected_ratio": round(math.sqrt(2 / math.pi), 3)}
# weekly direction: does anything predict expiry-to-expiry direction? last-week return
W["prev"] = W["ret"].shift(1); Wd = W.dropna(subset=["prev"])
m = sm.OLS(Wd["ret"], sm.add_constant(Wd[["prev"]])).fit(cov_type="HAC", cov_kwds={"maxlags": 4})
out["weekly_direction_on_prev_week"] = {"r2": round(m.rsquared, 4), "adj_r2": round(m.rsquared_adj, 4), "beta": round(float(m.params["prev"]), 3), "p": round(float(m.pvalues["prev"]), 3)}
out["corr_dow_spx"] = round(float(data[["dow_ret", "spx_ret"]].corr().iloc[0, 1]), 3)
json.dump(out, open(sys.argv[1], "w"), indent=1, default=str)
print(json.dumps(out, indent=1, default=str))
