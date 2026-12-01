"""When to sell the weekly call: day of entry, and whether to wait a day after a fall.

Usage: python -m backend.nifty_entry OUT.json

1. Next-day move after a down day: after Nifty falls 1% or more (any day, and on expiry days), how did the next day go?
2. Wait-a-day test (every weekly expiry since Dec 2019): the call is placed `K_SIGMA` VIX standard deviations above
   the expiry-day close (this week the Rs 8.5 call is at ~1.9 sigma).
     A: sell it at the expiry-day close
     B: wait, and sell the SAME strike at the next day's close (premium from that day's price and VIX)
     C: wait, and sell a fresh strike at the same sigma distance from the next day's close
   Compared for all weeks, weeks where the expiry day fell 1% or more, and those split by what the next day did.
3. Day of entry: selling a call at the same sigma distance at the close of each day of the expiry week.
Premiums are Black-Scholes estimates with India VIX as the volatility (no historical option prices; skew ignored),
charges 0.25 points. Results are per unit, in index points, held to expiry, no hedge."""
import json
import math
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

from backend import nifty_model as nm

IST = ZoneInfo("Asia/Kolkata")
K_SIGMA = 1.9
CHARGES = 0.25
RATE = 0.065


def call(S, K, T, vol):
    return nm.bs(S, K, T, vol, True)


def summary(rows, key):
    if not rows:
        return {"weeks": 0}
    x = np.array([r[key] for r in rows])
    out = {"weeks": len(rows), "avg_result_pts": round(float(x.mean()), 2), "win_pct": round(float(np.mean(x > 0)) * 100, 1),
           "worst_pts": round(float(x.min()), 1)}
    for extra in ("credit", "hit"):
        k = key.replace("res", extra)
        if k in rows[0]:
            v = np.array([r[k] for r in rows], dtype=float)
            out["avg_" + extra + ("_pts" if extra == "credit" else "_pct")] = round(float(v.mean() * (100 if extra == "hit" else 1)), 2)
    return out


def main() -> None:
    out_path = sys.argv[1]
    df, us = nm.load()
    d = nm.features(df, us)
    close, vix, ret, dates = d["close"].values, d["vix"].values / 100, d["ret"].values, d["date"]
    dow = dates.dt.weekday.values
    res = {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "k_sigma": K_SIGMA, "method": __doc__}

    # 1. next day after a fall
    nxt = {}
    for name, mask in (("any day", np.ones(len(d), bool)),):
        pass
    exp_idx = set(nm.expiry_days(dates))
    for label, cond in (("all days", lambda i: True), ("after a fall of 1% or more", lambda i: ret[i] <= -0.01),
                        ("after a fall of 1% or more on an expiry day", lambda i: ret[i] <= -0.01 and i in exp_idx),
                        ("after a rise of 1% or more", lambda i: ret[i] >= 0.01)):
        idx = [i for i in range(1, len(d) - 1) if not np.isnan(ret[i]) and cond(i)]
        r1 = np.array([ret[i + 1] for i in idx])
        r3 = np.array([math.log(close[min(i + 3, len(d) - 1)] / close[i]) for i in idx])
        nxt[label] = {"days": len(idx), "next_day_avg_pct": round(float(r1.mean() * 100), 3), "next_day_up_pct": round(float(np.mean(r1 > 0)) * 100, 1),
                      "next_3_days_avg_pct": round(float(r3.mean() * 100), 3), "next_3_days_up_pct": round(float(np.mean(r3 > 0)) * 100, 1)}
    res["after_a_move"] = nxt

    # 2. wait-a-day
    ex = [i for i in nm.expiry_days(dates) if str(dates[i].date()) >= "2019-12-19"]
    rows = []
    for a, b in zip(ex[:-1], ex[1:]):
        n = b - a
        if n < 3 or np.isnan(vix[a]) or np.isnan(vix[a + 1]):
            continue
        S, ST = close[a], close[b]
        sig = vix[a] * math.sqrt(n / 252)
        K = S * math.exp(K_SIGMA * sig)
        cA = call(S, K, n / 252, vix[a])
        S1 = close[a + 1]
        cB = call(S1, K, (n - 1) / 252, vix[a + 1])
        K2 = S1 * math.exp(K_SIGMA * vix[a + 1] * math.sqrt((n - 1) / 252))
        cC = call(S1, K2, (n - 1) / 252, vix[a + 1])
        rows.append({"date": str(dates[a].date()), "exp_day_ret": ret[a], "next_ret": ret[a + 1],
                     "A_credit": cA, "A_res": cA - max(ST - K, 0) - CHARGES, "A_hit": ST > K,
                     "B_credit": cB, "B_res": cB - max(ST - K, 0) - CHARGES, "B_hit": ST > K,
                     "C_credit": cC, "C_res": cC - max(ST - K2, 0) - CHARGES, "C_hit": ST > K2})
    groups = {"all weeks": rows,
              "expiry day fell 1%+": [r for r in rows if r["exp_day_ret"] <= -0.01],
              "expiry day fell 1%+, next day up": [r for r in rows if r["exp_day_ret"] <= -0.01 and r["next_ret"] > 0],
              "expiry day fell 1%+, next day down": [r for r in rows if r["exp_day_ret"] <= -0.01 and r["next_ret"] <= 0],
              "expiry day fell 0.5%+": [r for r in rows if r["exp_day_ret"] <= -0.005]}
    res["wait_a_day"] = {g: {"A_sell_on_expiry_day": summary(v, "A_res"), "B_wait_same_strike": summary(v, "B_res"),
                             "C_wait_fresh_strike": summary(v, "C_res")} for g, v in groups.items()}

    # 3. day of entry (fresh strike at K_SIGMA from that day's close)
    names = {0: "Monday", 1: "Tuesday", 2: "Wednesday", 3: "Thursday", 4: "Friday"}
    by_day = {}
    for a, b in zip(ex[:-1], ex[1:]):
        for i in range(a, b):
            left = b - i
            if np.isnan(vix[i]) or left < 1:
                continue
            S = close[i]
            sig = vix[i] * math.sqrt(left / 252)
            K = S * math.exp(K_SIGMA * sig)
            c = call(S, K, left / 252, vix[i])
            by_day.setdefault(f"{left} trading days before expiry ({names.get(dow[i], '?')} close, usually)", []).append(
                {"res": c - max(close[b] - K, 0) - CHARGES, "credit": c, "hit": close[b] > K, "touch": max(d["high"].values[i + 1:b + 1]) > K})
    res["entry_day"] = {k: {**summary(v, "res"), "avg_credit_pts": round(float(np.mean([x["credit"] for x in v])), 2),
                            "closed_above_pct": round(float(np.mean([x["hit"] for x in v])) * 100, 1),
                            "touched_pct": round(float(np.mean([x["touch"] for x in v])) * 100, 1)}
                        for k, v in sorted(by_day.items(), key=lambda kv: -int(kv[0].split()[0])) if len(v) >= 50}
    with open(out_path, "w") as fh:
        json.dump(res, fh, indent=1, default=str)
    print(json.dumps({k: v for k, v in res.items() if k != "method"}, indent=1, default=str))


if __name__ == "__main__":
    main()
