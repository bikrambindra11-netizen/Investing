"""Do chart support and resistance hold on Nifty's weekly expiry, beyond what India VIX already predicts?
And where are the levels for the coming expiry?

Usage: python -m backend.nifty_levels OUT.json

Test (every weekly expiry since Dec 2019): on each expiry day, using only data up to that day, find
  - swing resistance / support from daily bars (the chart engine's rule: a high/low above/below 3 bars each side,
    clustered within 0.4%, last 300 days), with how many times each was touched
  - previous week's high / low, weekly pivot R1 / S1, round numbers (multiples of 500)
For the nearest level of each kind above and below the price, measure its distance in VIX standard deviations
(sigma = VIX x sqrt(days/252)). Then compare what happened by the next expiry with what happens to an ordinary
level at the same distance (from all weeks):
  - closed beyond the level: actual vs expected
  - touched the level during the week: actual vs expected
  - touched it and still closed back on the near side ("held"): actual vs expected
A level "works" only if it is crossed clearly less often than an ordinary level the same distance away.
Current levels for the next expiry are listed with the same probabilities (from past weeks, by sigma distance)."""
import json
import math
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

from backend import nifty_model as nm
from backend.app import technicals

IST = ZoneInfo("Asia/Kolkata")
START = "2019-12-19"


def levels_at(bars: list[dict], i: int) -> dict:
    """All candidate levels known at the close of day i."""
    price = bars[i]["close"]
    hist = bars[max(0, i - 299):i + 1]
    sw = technicals.swing_levels(hist, price, window=3, lookback=300, tol=0.004)
    out = {"resistance": [], "support": []}
    for l in sw:
        out[l["kind"]].append({"level": l["level"], "kind": f"swing ({l['touches']} touches)", "touches": l["touches"]})
    # previous completed week (Mon-Fri) high/low and weekly pivots
    d = datetime.fromisoformat(bars[i]["date"]).date()
    wk = d.isocalendar()[:2]
    prev = [b for b in bars[max(0, i - 15):i + 1] if datetime.fromisoformat(b["date"]).date().isocalendar()[:2] < wk]
    if prev:
        last_wk = datetime.fromisoformat(prev[-1]["date"]).date().isocalendar()[:2]
        w = [b for b in prev if datetime.fromisoformat(b["date"]).date().isocalendar()[:2] == last_wk]
        h, lo, c = max(b["high"] for b in w), min(b["low"] for b in w), w[-1]["close"]
        p = (h + lo + c) / 3
        for v, name in ((h, "previous week high"), (lo, "previous week low"), (2 * p - lo, "weekly pivot R1"), (2 * p - h, "weekly pivot S1"),
                        (p + h - lo, "weekly pivot R2"), (p - (h - lo), "weekly pivot S2")):
            out["resistance" if v > price else "support"].append({"level": round(v, 2), "kind": name, "touches": 0})
    base = math.floor(price / 500) * 500
    for v in (base - 500, base, base + 500, base + 1000):
        if v != price:
            out["resistance" if v > price else "support"].append({"level": float(v), "kind": "round number", "touches": 0})
    out["resistance"].sort(key=lambda x: x["level"])
    out["support"].sort(key=lambda x: -x["level"])
    return out


def main() -> None:
    out_path = sys.argv[1]
    df, us = nm.load()
    d = nm.features(df, us)
    bars = [{"date": str(x.date()), "open": o, "high": h, "low": l, "close": c} for x, o, h, l, c in
            zip(d["date"], d["open"], d["high"], d["low"], d["close"])]
    ex = [i for i in nm.expiry_days(d["date"]) if bars[i]["date"] >= START]
    weeks = []
    for a, b in zip(ex[:-1], ex[1:]):
        S0, n = bars[a]["close"], b - a
        sig = d["vix"][a] / 100 * math.sqrt(n / 252)
        hi = max(x["high"] for x in bars[a + 1:b + 1])
        lo = min(x["low"] for x in bars[a + 1:b + 1])
        ST = bars[b]["close"]
        weeks.append({"a": a, "S0": S0, "sig": sig, "z_close": math.log(ST / S0) / sig, "z_hi": math.log(hi / S0) / sig,
                      "z_lo": math.log(lo / S0) / sig, "lv": levels_at(bars, a)})
    zc = np.array([w["z_close"] for w in weeks])
    zh = np.array([w["z_hi"] for w in weeks])
    zl = np.array([w["z_lo"] for w in weeks])

    def base_up(k):  # an ordinary level k sigma above: P(close above), P(touched), P(close below | touched)
        t = zh > k
        return float(np.mean(zc > k)), float(np.mean(t)), float(np.mean(zc[t] < k)) if t.any() else None

    def base_dn(k):
        t = zl < -k
        return float(np.mean(zc < -k)), float(np.mean(t)), float(np.mean(zc[t] > -k)) if t.any() else None

    def test(side, pick):
        rows = []
        for w in weeks:
            cands = [x for x in w["lv"][side] if pick(x)]
            if not cands:
                continue
            L = cands[0]["level"]
            k = abs(math.log(L / w["S0"])) / w["sig"]
            if k > 3:
                continue
            if side == "resistance":
                crossed, touched = w["z_close"] > k, w["z_hi"] > k
                e_cross, e_touch, e_hold = base_up(k)
            else:
                crossed, touched = w["z_close"] < -k, w["z_lo"] < -k
                e_cross, e_touch, e_hold = base_dn(k)
            rows.append((k, crossed, touched, e_cross, e_touch, e_hold))
        if not rows:
            return None
        k, cr, to, ec, et, eh = map(np.array, zip(*rows))
        cr, to = cr.astype(float), to.astype(float)
        se = math.sqrt(np.sum(ec * (1 - ec))) / len(ec)
        held = 1 - cr[to == 1].mean() if to.sum() else None
        eh_t = np.array([x for x, t in zip(eh, to) if t and x is not None])
        return {"weeks": len(rows), "median_distance_sigma": round(float(np.median(k)), 2),
                "closed_beyond_actual_pct": round(cr.mean() * 100, 1), "closed_beyond_expected_pct": round(ec.mean() * 100, 1),
                "z_score": round(float((cr.mean() - ec.mean()) / se), 2) if se else None,
                "touched_actual_pct": round(to.mean() * 100, 1), "touched_expected_pct": round(et.mean() * 100, 1),
                "held_after_touch_actual_pct": round(held * 100, 1) if held is not None else None,
                "held_after_touch_expected_pct": round(float(eh_t.mean()) * 100, 1) if len(eh_t) else None, "touch_weeks": int(to.sum())}

    kinds = {
        "nearest_any_level": lambda x: True,
        "nearest_swing": lambda x: x["kind"].startswith("swing"),
        "nearest_swing_2plus_touches": lambda x: x["touches"] >= 2,
        "nearest_swing_3plus_touches": lambda x: x["touches"] >= 3,
        "previous_week_extreme": lambda x: x["kind"] in ("previous week high", "previous week low"),
        "weekly_pivot_1": lambda x: x["kind"] in ("weekly pivot R1", "weekly pivot S1"),
        "round_number": lambda x: x["kind"] == "round number",
    }
    res = {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "weeks": len(weeks), "from": START, "method": __doc__, "test": {}}
    for side in ("resistance", "support"):
        res["test"][side] = {name: test(side, f) for name, f in kinds.items()}
        print(side, json.dumps(res["test"][side], indent=0), flush=True)

    # current levels for the next expiry
    i = len(bars) - 1
    S0 = bars[i]["close"]
    days_left = 5
    sig = d["vix"].iloc[-1] / 100 * math.sqrt(days_left / 252)
    cur = levels_at(bars, i)
    table = []
    for side in ("resistance", "support"):
        for x in cur[side]:
            k = abs(math.log(x["level"] / S0)) / sig
            if k > 3:
                continue
            c, t, h = base_up(k) if side == "resistance" else base_dn(k)
            table.append({"side": side, "level": x["level"], "what": x["kind"], "points_away": round(x["level"] - S0),
                          "sigma": round(k, 2), "closed_beyond_pct": round(c * 100, 1), "touched_pct": round(t * 100, 1),
                          "held_after_touch_pct": round(h * 100, 1) if h is not None else None})
    res["current"] = {"date": bars[i]["date"], "close": S0, "vix": float(d["vix"].iloc[-1]), "sigma_pts": round(S0 * sig), "levels": table}
    for r in table:
        print(r)
    with open(out_path, "w") as fh:
        json.dump(res, fh, indent=1, default=str)
    print("saved", out_path)


if __name__ == "__main__":
    main()
