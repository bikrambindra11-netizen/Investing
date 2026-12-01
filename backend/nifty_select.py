"""Find the variables that genuinely forecast Nifty, without fooling ourselves.

Usage: python -m backend.nifty_select OUT.json

Data is split by time into three parts:
  - training: everything before 2023 (models are always fitted only on data before the day forecast)
  - selection: 2023-2024; variables are picked by how much they improve forecasts here
  - final test: 2025 onwards; never looked at while picking, so its numbers are an honest estimate for the future
Steps:
  1. Each variable alone: its out-of-sample R2 in the selection period, its t-value in training, and whether its sign
     was the same in each calendar year (a real effect should not flip).
  2. Forward selection (plain, and strict: only variables with |t| >= 2 in training whose direction held in all but
     at most one year): start from nothing, add the variable that improves the selection-period out-of-sample R2 the
     most, stop when the gain is below 0.2 percentage points.
  3. The chosen set is fitted on all data up to each test day and scored on the final test period, next to simple
     baselines. Coefficients, t, p, R2 and adjusted R2 of the final model are reported.
Targets: next-day return (close to close), opening gap, and the size of the day's move |return|."""
import json
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import statsmodels.api as sm

from backend import nifty_factors as nf

IST = ZoneInfo("Asia/Kolkata")
SEL_FROM, TEST_FROM = "2023-01-01", "2025-01-01"
STEP = 20
MIN_GAIN = 0.002


def wf_pred(X: np.ndarray, y: np.ndarray, first: int, last: int) -> np.ndarray:
    """Predictions for rows first..last-1, refitting every STEP rows on all rows before."""
    p = np.empty(last - first)
    for i in range(first, last, STEP):
        j = min(i + STEP, last)
        A = np.column_stack([np.ones(i), X[:i]]) if X.shape[1] else np.ones((i, 1))
        b = np.linalg.lstsq(A, y[:i], rcond=None)[0]
        B = np.column_stack([np.ones(j - i), X[i:j]]) if X.shape[1] else np.ones((j - i, 1))
        p[i - first:j - first] = B @ b
    return p


def oos_r2(data, y, cols, first, last):
    Y = data[y].values
    p = wf_pred(data[cols].values if cols else np.empty((len(data), 0)), Y, first, last)
    base = wf_pred(np.empty((len(data), 0)), Y, first, last)  # historical mean
    yy = Y[first:last]
    return 1 - ((yy - p) ** 2).sum() / ((yy - base) ** 2).sum(), p


def scores(yy, p, direction=True):
    out = {"days": len(yy), "corr": round(float(np.corrcoef(p, yy)[0, 1]), 3) if p.std() > 0 else None}
    if direction:
        out["direction_hit_pct"] = round(float(np.mean(np.sign(p) == np.sign(yy))) * 100, 1)
        out["always_majority_pct"] = round(float(max(np.mean(yy > 0), np.mean(yy < 0))) * 100, 1)
    return out


def analyse(data, y, cols, i_sel, i_test, n, strict=False):
    # 1. each variable alone
    single = []
    years = data["date"].dt.year
    for c in cols:
        r2, _ = oos_r2(data, y, [c], i_sel, i_test)
        tr = data.iloc[:i_sel]
        m = sm.OLS(tr[y], sm.add_constant(tr[[c]])).fit(cov_type="HAC", cov_kwds={"maxlags": 5})
        signs = []
        for yr in sorted(years[:i_test].unique()):
            f = data[(years == yr)]
            if len(f) > 100 and f[c].std() > 0:
                signs.append(np.sign(np.polyfit(f[c], f[y], 1)[0]))
        same = int(max(signs.count(1.0), signs.count(-1.0))) if signs else 0
        single.append({"var": c, "sel_oos_r2_pct": round(r2 * 100, 2), "train_t": round(float(m.tvalues[c]), 2),
                       "sign_same_years": f"{same}/{len(signs)}"})
    single.sort(key=lambda r: -r["sel_oos_r2_pct"])
    # 2. forward selection on the selection period; strict mode only allows variables significant in training
    #    (|t| >= 2) whose direction held in all but at most one calendar year
    ok = {r["var"] for r in single if abs(r["train_t"]) >= 2 and int(r["sign_same_years"].split("/")[0]) >= int(r["sign_same_years"].split("/")[1]) - 1}
    pool = [c for c in cols if c in ok] if strict else cols
    chosen, path, best = [], [], 0.0
    while True:
        cand = [(oos_r2(data, y, chosen + [c], i_sel, i_test)[0], c) for c in pool if c not in chosen]
        if not cand:
            break
        r2, c = max(cand)
        if r2 - best < MIN_GAIN:
            break
        chosen.append(c)
        best = r2
        path.append({"added": c, "sel_oos_r2_pct": round(r2 * 100, 2)})
    # 3. final test
    Y = data[y].values
    test = {}
    yy = Y[i_test:n]
    for name, cs in (("selected", chosen), ("dow_only", ["dow"]), ("vix_only", ["vix_prev"]), ("all_variables", cols)):
        if y != "absret" and name == "vix_only":
            continue
        r2, p = oos_r2(data, y, cs, i_test, n)
        test[name] = {"oos_r2_pct": round(r2 * 100, 2), **scores(yy, p, y != "absret")}
    m = sm.OLS(data[y], sm.add_constant(data[chosen])).fit(cov_type="HAC", cov_kwds={"maxlags": 5}) if chosen else None
    final = None
    if m is not None:
        final = {"n": int(m.nobs), "r2_pct": round(m.rsquared * 100, 2), "adj_r2_pct": round(m.rsquared_adj * 100, 2),
                 "coef": [{"var": c, "coef": float(m.params[c]), "t": round(float(m.tvalues[c]), 2), "p": round(float(m.pvalues[c]), 4),
                           "std_beta": round(float(m.params[c] * data[c].std() / data[y].std()), 3)} for c in ["const"] + chosen if c != "const"],
                 "const": float(m.params["const"])}
    return {"strict": strict, "eligible": sorted(ok) if strict else None, "single": single, "path": path, "selected": chosen, "test": test, "final_model": final}


def main() -> None:
    out_path = sys.argv[1]
    d, cols, am = nf.build()
    data = d.dropna(subset=cols + ["ret", "gap", "oc"]).reset_index(drop=True)
    n = len(data)
    i_sel = int(np.searchsorted(data["date"].values, np.datetime64(SEL_FROM)))
    i_test = int(np.searchsorted(data["date"].values, np.datetime64(TEST_FROM)))
    print("rows", n, "selection from", data["date"][i_sel].date(), "test from", data["date"][i_test].date(), flush=True)
    out = {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "rows": n, "variables": cols,
           "train": [str(data["date"][0].date()), str(data["date"][i_sel - 1].date())],
           "selection": [str(data["date"][i_sel].date()), str(data["date"][i_test - 1].date())],
           "test": [str(data["date"][i_test].date()), str(data["date"][n - 1].date())], "method": __doc__}
    for y in ("ret", "gap", "absret"):
        out[y] = analyse(data, y, cols, i_sel, i_test, n)
        out[y + "_strict"] = analyse(data, y, cols, i_sel, i_test, n, strict=True)
        for k in (y, y + "_strict"):
            print(k, [p["added"] for p in out[k]["path"]], {m: v["oos_r2_pct"] for m, v in out[k]["test"].items()}, flush=True)
    with open(out_path, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    print("saved", out_path)


if __name__ == "__main__":
    main()
