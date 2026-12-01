"""Every Nifty call spread (sell one call, buy a higher call) on the live option chain, priced at the prices you would
actually get (sell at the bid, buy at the ask), checked against Nifty's real moves in past expiry weeks.

Usage: python -m backend.nifty_spreads EXPIRY OUT.json      e.g. 2026-12-08
       python -m backend.nifty_spreads rule OUT.json [8.5] [CE|PE]   the owner's rule: the option whose bid is
       closest to the target premium on the next weekly expiry, with every hedge choice

For each spread: credit received, maximum loss, breakeven, and from the 363 past weekly expiries (each week's move
scaled to today's VIX-based expected move, sigma = VIX x sqrt(days/252)):
  - chance Nifty closed above the sold strike / above breakeven / above the bought strike (full loss)
  - chance it touched the sold strike during the week
  - average result per lot-unit in points (credit minus the average payout, minus charges (about 0.25 points per leg; prices are taken at the bid/ask, so slippage is already included))
  - the same average in a "stressed" week where moves are 25% bigger than VIX implies (event weeks, e.g. RBI)
  - what the market's own prices imply: credit / width is roughly the market's probability of a full loss
Analysis only: the owner picks strikes and size and places any trade."""
import json
import math
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo

import numpy as np

from backend import nifty_model as nm
from backend.app import derivatives as dv

IST = ZoneInfo("Asia/Kolkata")
COST_LEG = 0.25  # points per unit per leg: brokerage, STT, exchange and stamp charges (prices already at bid/ask, so slippage is included)
COST = 2 * COST_LEG


def history_z(start="2019-12-19"):
    df, us = nm.load()
    d = nm.features(df, us)
    ex = [i for i in nm.expiry_days(d["date"]) if str(d["date"][i].date()) >= start]
    zc, zh = [], []
    for a, b in zip(ex[:-1], ex[1:]):
        s = d["vix"][a] / 100 * math.sqrt((b - a) / 252)
        S = d["close"][a]
        zc.append(math.log(d["close"][b] / S) / s)
        zh.append(math.log(max(d["high"][a + 1:b + 1]) / S) / s)
    return np.array(zc), np.array(zh), d


def trading_days(today: date, expiry: date) -> int:
    import pandas as pd
    return len(pd.bdate_range(today, expiry)) - 1


def next_expiry(today: date) -> str:
    """Next weekly Nifty expiry with a live option chain (Tuesday; the trading day before it on a holiday)."""
    from datetime import timedelta
    d = today + timedelta(days=1)
    while d.weekday() != 1:
        d += timedelta(days=1)
    for back in range(0, 4):
        e = (d - timedelta(days=back)).isoformat()
        if dv.option_chain("NSE_INDEX|Nifty 50", e):
            return e
    return d.isoformat()


def premium_rule(expiry: str, target: float = 8.5, side: str = "CE") -> dict:
    """The owner's rule: sell the option whose bid is closest to `target` rupees. For it, every hedge (buying the
    next options further out) with its numbers, plus the unhedged sale, checked against past expiry weeks."""
    zc, zh, d = history_z()
    zl = None
    if side == "PE":
        df, us = nm.load()
        dd = nm.features(df, us)
        ex = [i for i in nm.expiry_days(dd["date"]) if str(dd["date"][i].date()) >= "2019-12-19"]
        zl = np.array([math.log(min(dd["low"][a + 1:b + 1]) / dd["close"][a]) / (dd["vix"][a] / 100 * math.sqrt((b - a) / 252)) for a, b in zip(ex[:-1], ex[1:])])
    chain = dv.read_chain(dv.option_chain("NSE_INDEX|Nifty 50", expiry))
    S = chain["spot"]
    vix = float(d["vix"].iloc[-1])
    n = trading_days(datetime.now(IST).date(), date.fromisoformat(expiry))
    sig = vix / 100 * math.sqrt(n / 252)
    key = "ce" if side == "CE" else "pe"
    opts = {r["strike"]: r for r in chain["rows"] if (r[key].get("bid_price") or 0) > 0
            and (r["strike"] > S if side == "CE" else r["strike"] < S)}
    k1 = min(opts, key=lambda k: abs(opts[k][key]["bid_price"] - target))
    bid = opts[k1][key]["bid_price"]
    ST = S * np.exp(zc * sig)
    ST_s = S * np.exp(zc * sig * 1.25)
    ext = S * np.exp((zh if side == "CE" else zl) * sig)
    sign = 1 if side == "CE" else -1

    def payout(st, k):
        return np.maximum(sign * (st - k), 0)
    away = sign * (k1 - S)
    base = {"side": side, "sell_strike": k1, "sell_bid": bid, "points_away": round(away), "sigma_away": round(abs(math.log(k1 / S)) / sig, 2),
            "sell_iv": opts[k1][f"{key}_g"].get("iv"), "sell_oi": opts[k1][key].get("oi"),
            "p_close_beyond_pct": round(float(np.mean(sign * (ST - k1) > 0)) * 100, 1),
            "p_touch_pct": round(float(np.mean(sign * (ext - k1) > 0)) * 100, 1)}
    naked = payout(ST, k1)
    base["unhedged"] = {"credit": bid, "avg_result_pts": round(float(bid - naked.mean() - COST_LEG), 2),
                        "avg_result_stressed_pts": round(float(bid - payout(ST_s, k1).mean() - COST_LEG), 2),
                        "worst_week_pts": round(float(bid - naked.max() - COST_LEG), 1), "max_loss": "unlimited"}
    hedges = []
    for w in (50, 100, 150, 200, 300, 500):
        k2 = k1 + sign * w
        r2 = next((r for r in chain["rows"] if r["strike"] == k2), None)
        if not r2 or not r2[key].get("ask_price"):
            continue
        credit = bid - r2[key]["ask_price"]
        pay = np.minimum(payout(ST, k1), w)
        pay_s = np.minimum(payout(ST_s, k1), w)
        hedges.append({"buy_strike": k2, "width": w, "buy_ask": r2[key]["ask_price"], "net_credit": round(credit, 2),
                       "max_loss": round(w - credit, 2), "breakeven": round(k1 + sign * credit, 1),
                       "p_loss_pct": round(float(np.mean(sign * (ST - (k1 + sign * credit)) > 0)) * 100, 1),
                       "p_full_loss_pct": round(float(np.mean(sign * (ST - k2) > 0)) * 100, 1),
                       "avg_result_pts": round(float(credit - pay.mean() - COST), 2),
                       "avg_result_stressed_pts": round(float(credit - pay_s.mean() - COST), 2),
                       "worst_week_pts": round(float(credit - pay.max() - COST), 1)})
    return {"expiry": expiry, "spot": S, "vix": vix, "trading_days": n, "sigma_pts": round(S * sig), "target_premium": target,
            "weeks_tested": len(zc), **base, "hedges": hedges, "generated_at": datetime.now(IST).isoformat(timespec="seconds")}


def main() -> None:
    if sys.argv[1] == "rule":  # python -m backend.nifty_spreads rule OUT.json [target] [CE|PE]
        out_path = sys.argv[2]
        target = float(sys.argv[3]) if len(sys.argv) > 3 else 8.5
        side = sys.argv[4] if len(sys.argv) > 4 else "CE"
        res = premium_rule(next_expiry(datetime.now(IST).date()), target, side)
        with open(out_path, "w") as fh:
            json.dump(res, fh, indent=1, default=str)
        print(json.dumps(res, indent=1, default=str))
        return
    expiry, out_path = sys.argv[1], sys.argv[2]
    zc, zh, d = history_z()
    chain = dv.read_chain(dv.option_chain("NSE_INDEX|Nifty 50", expiry))
    S = chain["spot"]
    vix = float(d["vix"].iloc[-1])
    n = trading_days(datetime.now(IST).date(), date.fromisoformat(expiry))
    sig = vix / 100 * math.sqrt(n / 252)
    calls = {r["strike"]: r for r in chain["rows"] if r["strike"] > S and (r["ce"].get("bid_price") or 0) > 0}
    strikes = sorted(calls)
    ST = S * np.exp(zc * sig)
    ST_stress = S * np.exp(zc * sig * 1.25)
    HI = S * np.exp(zh * sig)
    rows = []
    for k1 in strikes:
        if k1 > S * math.exp(2.5 * sig):
            break
        for w in (100, 150, 200, 300, 500):
            k2 = k1 + w
            if k2 not in calls or not calls[k2]["ce"].get("ask_price"):
                continue
            credit = calls[k1]["ce"]["bid_price"] - calls[k2]["ce"]["ask_price"]
            if credit <= 0:
                continue
            loss = w - credit
            be = k1 + credit
            pay = np.clip(ST - k1, 0, w)
            pay_s = np.clip(ST_stress - k1, 0, w)
            ev = credit - pay.mean() - COST
            ev_s = credit - pay_s.mean() - COST
            rows.append({"sell": k1, "buy": k2, "width": w, "sell_bid": calls[k1]["ce"]["bid_price"], "buy_ask": calls[k2]["ce"]["ask_price"],
                         "sell_oi": calls[k1]["ce"].get("oi"), "sell_iv": calls[k1]["ce_g"].get("iv"),
                         "credit": round(credit, 2), "max_loss": round(loss, 2), "breakeven": round(be, 1),
                         "sigma_away": round(math.log(k1 / S) / sig, 2),
                         "p_close_above_sell_pct": round(float(np.mean(ST > k1)) * 100, 1),
                         "p_close_above_breakeven_pct": round(float(np.mean(ST > be)) * 100, 1),
                         "p_full_loss_pct": round(float(np.mean(ST > k2)) * 100, 1),
                         "p_touch_sell_pct": round(float(np.mean(HI > k1)) * 100, 1),
                         "market_implied_full_loss_pct": round(credit / w * 100, 1),
                         "avg_result_pts": round(float(ev), 2), "avg_result_stressed_pts": round(float(ev_s), 2),
                         "avg_result_per_100_risked": round(float(ev) / loss * 100, 2) if loss > 0 else None,
                         "worst_week_pts": round(float(-(pay.max()) + credit - COST), 1)})
    rows.sort(key=lambda r: (r["sell"], r["width"]))
    res = {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "expiry": expiry, "spot": S, "vix": vix, "trading_days": n,
           "sigma_pts": round(S * sig), "weeks_tested": len(zc), "chain": {k: chain[k] for k in ("pcr", "max_pain", "atm_iv", "call_wall", "put_wall")},
           "call_oi_top": sorted(((r["strike"], r["ce"].get("oi") or 0) for r in chain["rows"]), key=lambda x: -x[1])[:6],
           "spreads": rows, "method": __doc__}
    with open(out_path, "w") as fh:
        json.dump(res, fh, indent=1, default=str)
    print(json.dumps({k: v for k, v in res.items() if k not in ("spreads", "method")}, default=str))
    for r in rows:
        if r["width"] in (100, 200, 300):
            print(r["sell"], r["buy"], r["credit"], r["max_loss"], r["breakeven"], r["sigma_away"], r["p_close_above_sell_pct"], r["p_close_above_breakeven_pct"],
                  r["p_full_loss_pct"], r["p_touch_sell_pct"], r["market_implied_full_loss_pct"], r["avg_result_pts"], r["avg_result_stressed_pts"], r["avg_result_per_100_risked"], r["sell_oi"])


if __name__ == "__main__":
    main()
