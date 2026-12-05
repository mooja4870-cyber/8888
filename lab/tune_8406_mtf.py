#!/usr/bin/env python3
"""
tune_8406_mtf.py — Non-compounding + Compounding 3y validation for:
  - 4h Trend (ROC16 + Donchian20/48 + EMA Pullback V2) + 4h BB_MR
  - MTF (4h Trend engines + 1h Strict Range BB_MR)
  - Verifies 2024, 2025, 2026 ALL positive PF, both 12bps & 16bps, MAX_POS=1 & MAX_POS=2.
"""
import os
import pickle
import numpy as np
import pandas as pd
from tune_8406_ensemble import CACHE_PATH, resample_tf, add_ind, build_btc_context


def sim_mtf(prep_4h, prep_1h, ts_1h, ctx_1h, cfg, cost_bps=12.0, compound=False):
    t4_map = dict(zip(ctx_1h["ts"], ctx_1h["t4"]))
    adx4_map = dict(zip(ctx_1h["ts"], ctx_1h["adx4"]))
    r1d_map = dict(zip(ctx_1h["ts"], ctx_1h["r1d"]))

    max_pos = cfg.get("max_pos", 1)
    lev = 3.0
    mfrac = 0.30
    cost = cost_bps / 10000.0
    eq = 100.0
    pk = 100.0
    mdd = 0.0
    open_p = {}
    last_exit_4h = {}
    last_exit_1h = {}
    trades = []

    # Map each 1h bar -> latest CLOSED 4h bar ts (i.e. bar open ts <= pts - 4h)
    # A 4h candle starting at H4_ts closes at H4_ts + 4h. So at 1h bar pts (which closed at pts + 1h),
    # a 4h bar is closed iff (h4_ts + 4*3600_000) <= (pts + 3600_000), i.e., h4_ts <= pts - 3*3600_000!
    FOUR_H_MS = 4 * 3600_000
    THREE_H_MS = 3 * 3600_000

    for i in range(900, len(ts_1h)):
        cts = int(ts_1h[i])
        pts = int(ts_1h[i - 1])
        t4 = t4_map.get(pts, 0)
        adx4 = adx4_map.get(pts, 20.0)
        r1d = r1d_map.get(pts, "RANGE")

        # Only trigger 4h strategy check right after a 4h boundary closes (every 4 hours: cts % 4h == 0)
        is_4h_close = (cts % FOUR_H_MS == 0)
        h4_closed_ts = cts - FOUR_H_MS

        # 1) Exit check on 1h granularity
        done = []
        for sym, pos in open_p.items():
            row = prep_1h[sym].get(cts)
            if not row:
                continue
            o, h, l, c = row["open"], row["high"], row["low"], row["close"]
            pos["bars"] += 1
            ex_px = None
            if pos["side"] == "long":
                if l <= pos["sl"]: ex_px = pos["sl"]
                elif h >= pos["tp"]: ex_px = pos["tp"]
                else:
                    g = (h - pos["entry"]) / pos["entry"]
                    if g >= cfg.get("be_trig", 0.02):
                        pos["sl"] = max(pos["sl"], pos["entry"] * 1.0015)
                    if pos["is_trend"] and g >= cfg.get("ts_act", 0.03):
                        pos["sl"] = max(pos["sl"], h * (1.0 - cfg.get("ts_cb", 0.012)))
            else:
                if h >= pos["sl"]: ex_px = pos["sl"]
                elif l <= pos["tp"]: ex_px = pos["tp"]
                else:
                    g = (pos["entry"] - l) / pos["entry"]
                    if g >= cfg.get("be_trig", 0.02):
                        pos["sl"] = min(pos["sl"], pos["entry"] * 0.9985)
                    if pos["is_trend"] and g >= cfg.get("ts_act", 0.03):
                        pos["sl"] = min(pos["sl"], l * (1.0 + cfg.get("ts_cb", 0.012)))

            max_b = cfg.get("max_bars_trend", 240) if pos["is_trend"] else cfg.get("max_bars_mr", 72)
            if ex_px is None and pos["bars"] >= max_b:
                ex_px = c
            if ex_px is not None:
                ret = ((ex_px - pos["entry"]) / pos["entry"]) if pos["side"] == "long" else ((pos["entry"] - ex_px) / pos["entry"])
                pnl = pos["notional"] * (ret - cost)
                eq += pnl
                pk = max(pk, eq)
                mdd = max(mdd, (pk - eq) / pk * 100.0)
                trades.append({"dt": pd.to_datetime(cts, unit="ms"), "eng": pos["eng"], "reg": r1d, "pnl": pnl})
                last_exit_1h[sym] = i
                if pos["is_trend"]:
                    last_exit_4h[sym] = i
                done.append(sym)
        for s in done:
            open_p.pop(s, None)

        if len(open_p) >= max_pos:
            continue

        cands = []
        # 2) Trend engines on closed 4h bar (ROC16 + DON20 + PULLBACK)
        if is_4h_close:
            for sym in prep_4h:
                if sym in open_p or (i - last_exit_1h.get(sym, -999) < cfg.get("cd_1h", 4)):
                    continue
                r = prep_4h[sym].get(h4_closed_ts)
                cr = prep_1h[sym].get(cts)
                if not r or not cr:
                    continue
                c, atr, adx, rsi, vsma, vol = r["close"], r["atr"], r["adx"], r["rsi"], r["vol_sma20"], r["volume"]
                if any(pd.isna(x) for x in (c, atr, adx, rsi, vsma, r["ema200"], r["don20_hi"], r["roc16_hi"], r["bb_up20"])) or c <= 0 or atr <= 0 or vsma <= 0:
                    continue
                atr_pct = atr / c
                if atr_pct < 0.005:
                    continue
                vr = vol / vsma

                is_range_day = (r1d == "RANGE")
                allow_tr = True if not cfg.get("gate_4h_by_1d", False) else (not is_range_day)
                sig = None

                if cfg.get("use_roc", True) and allow_tr and sig is None:
                    if adx >= cfg.get("roc_adx", 22.0) and vr >= cfg.get("roc_vol", 1.2):
                        rm = cfg.get("roc_min", 0.03)
                        if t4 > 0 and r["roc16"] > r["roc16_hi"] and r["roc16"] > rm:
                            sl_p = max(0.01, min(0.05, atr_pct * 2.0))
                            tp_p = max(0.015, atr_pct * 4.5)
                            sig = (95, "ROC16_4h", "long", sl_p, tp_p, True)
                        elif t4 < 0 and r["roc16"] < r["roc16_lo"] and r["roc16"] < -rm:
                            sl_p = max(0.01, min(0.05, atr_pct * 2.0))
                            tp_p = max(0.015, atr_pct * 4.5)
                            sig = (95, "ROC16_4h", "short", sl_p, tp_p, True)

                if cfg.get("use_don", True) and allow_tr and sig is None:
                    if adx >= cfg.get("don_adx", 20.0) and vr >= cfg.get("don_vol", 1.2):
                        if t4 > 0 and c > r["don20_hi"]:
                            sl_p = max(0.01, min(0.05, atr_pct * 2.0))
                            tp_p = max(0.015, atr_pct * 4.5)
                            sig = (85, "DON20_4h", "long", sl_p, tp_p, True)
                        elif t4 < 0 and c < r["don20_lo"]:
                            sl_p = max(0.01, min(0.05, atr_pct * 2.0))
                            tp_p = max(0.015, atr_pct * 4.5)
                            sig = (85, "DON20_4h", "short", sl_p, tp_p, True)

                if cfg.get("use_pb", True) and allow_tr and sig is None:
                    if adx >= cfg.get("pb_adx", 20.0) and vr >= cfg.get("pb_vol", 1.0):
                        e20, e50, e200 = r["ema20"], r["ema50"], r["ema200"]
                        tol = 0.008
                        if t4 > 0 and e20 > e50 > e200 and r["bull"] and 42 <= rsi <= 62 and r["low"] <= e20 * (1 + tol) and c >= e20:
                            sl_p = max(0.01, min(0.05, atr_pct * 2.0))
                            tp_p = max(0.015, atr_pct * 4.5)
                            sig = (78, "PULLBACK_4h", "long", sl_p, tp_p, True)
                        elif t4 < 0 and e20 < e50 < e200 and r["bear"] and 38 <= rsi <= 58 and r["high"] >= e20 * (1 - tol) and c <= e20:
                            sl_p = max(0.01, min(0.05, atr_pct * 2.0))
                            tp_p = max(0.015, atr_pct * 4.5)
                            sig = (78, "PULLBACK_4h", "short", sl_p, tp_p, True)

                if cfg.get("mr_tf", "4h") == "4h" and cfg.get("use_mr", True) and sig is None:
                    allow_mr = (adx <= cfg.get("mr_adx", 22.0)) and (True if not cfg.get("mr_require_1d_range", False) else (r1d == "RANGE"))
                    if allow_mr:
                        sl_p = max(0.008, min(0.025, atr_pct * 1.5))
                        if c < r["bb_dn20"] and rsi < cfg.get("mr_rsi_lo", 30.0):
                            if not (cfg.get("block_bear_long", True) and r1d == "BEAR"):
                                tp_p = max(abs(r["bb_mid"] - c) / c, sl_p * cfg.get("mr_rr", 1.6))
                                sig = (65, "BB_MR_4h", "long", sl_p, tp_p, False)
                        elif c > r["bb_up20"] and rsi > cfg.get("mr_rsi_hi", 70.0):
                            if not (cfg.get("block_bull_short", True) and r1d == "BULL"):
                                tp_p = max(abs(c - r["bb_mid"]) / c, sl_p * cfg.get("mr_rr", 1.6))
                                sig = (65, "BB_MR_4h", "short", sl_p, tp_p, False)

                if sig and cr["open"] > 0:
                    cands.append((sig[0], sym, sig[1], sig[2], cr["open"], sig[3], sig[4], sig[5]))

        # 3) Optional 1h Range BB_MR when mr_tf == "1h"
        if cfg.get("mr_tf", "4h") == "1h" and cfg.get("use_mr", True):
            for sym in prep_1h:
                if sym in open_p or (i - last_exit_1h.get(sym, -999) < cfg.get("cd_1h", 4)):
                    continue
                r = prep_1h[sym].get(pts)
                cr = prep_1h[sym].get(cts)
                if not r or not cr:
                    continue
                c, atr, adx, rsi = r["close"], r["atr"], r["adx"], r["rsi"]
                if any(pd.isna(x) for x in (c, atr, adx, rsi, r["bb_up20"])) or c <= 0 or atr <= 0:
                    continue
                atr_pct = atr / c
                if atr_pct < 0.004:
                    continue
                allow_mr = (adx <= cfg.get("mr_adx", 20.0)) and (adx4 <= cfg.get("mr_max_btc_adx4", 22.0)) and (r1d == "RANGE" if cfg.get("mr_require_1d_range", True) else True)
                if allow_mr:
                    sl_p = max(0.008, min(0.018, atr_pct * 1.5))
                    sig = None
                    if c < r["bb_dn20"] and rsi < cfg.get("mr_rsi_lo", 28.0) and not (cfg.get("block_bear_long", True) and r1d == "BEAR"):
                        tp_p = max(abs(r["bb_mid"] - c) / c, sl_p * cfg.get("mr_rr", 1.8))
                        sig = (60, "BB_MR_1h", "long", sl_p, tp_p, False)
                    elif c > r["bb_up20"] and rsi > cfg.get("mr_rsi_hi", 72.0) and not (cfg.get("block_bull_short", True) and r1d == "BULL"):
                        tp_p = max(abs(c - r["bb_mid"]) / c, sl_p * cfg.get("mr_rr", 1.8))
                        sig = (60, "BB_MR_1h", "short", sl_p, tp_p, False)
                    if sig and cr["open"] > 0:
                        cands.append((sig[0], sym, sig[1], sig[2], cr["open"], sig[3], sig[4], sig[5]))

        if cands:
            cands.sort(key=lambda x: x[0], reverse=True)
            base_eq = eq if compound else 100.0
            for _, sym, eng, side, epx, sl_p, tp_p, is_tr in cands[: max_pos - len(open_p)]:
                open_p[sym] = {
                    "eng": eng, "side": side, "entry": epx,
                    "sl": epx * (1 - sl_p) if side == "long" else epx * (1 + sl_p),
                    "tp": epx * (1 + tp_p) if side == "long" else epx * (1 - tp_p),
                    "notional": base_eq * mfrac * lev, "bars": 0, "is_trend": is_tr,
                }

    tdf = pd.DataFrame(trades)
    if tdf.empty:
        return {"n": 0, "pf": 0, "ret": 0, "mdd": 0}
    gw = tdf.loc[tdf["pnl"] > 0, "pnl"].sum()
    gl = abs(tdf.loc[tdf["pnl"] < 0, "pnl"].sum())
    yrs = {}
    for y, g in tdf.groupby(tdf["dt"].dt.year):
        w, l = g.loc[g["pnl"] > 0, "pnl"].sum(), abs(g.loc[g["pnl"] < 0, "pnl"].sum())
        yrs[int(y)] = (len(g), round(w / l, 2) if l > 0 else 9.9, round(g["pnl"].sum(), 1))
    engs = {}
    for e, g in tdf.groupby("eng"):
        w, l = g.loc[g["pnl"] > 0, "pnl"].sum(), abs(g.loc[g["pnl"] < 0, "pnl"].sum())
        engs[e] = (len(g), round((g["pnl"] > 0).mean() * 100, 1), round(w / l, 2) if l > 0 else 9.9, round(g["pnl"].sum(), 1))
    regs = {}
    for rg, g in tdf.groupby("reg"):
        w, l = g.loc[g["pnl"] > 0, "pnl"].sum(), abs(g.loc[g["pnl"] < 0, "pnl"].sum())
        regs[rg] = (len(g), round(w / l, 2) if l > 0 else 9.9, round(g["pnl"].sum(), 1))
    return {"n": len(tdf), "wr": round((tdf["pnl"] > 0).mean() * 100, 1), "pf": round(gw / gl, 2) if gl > 0 else 9.9, "ret": round(eq - 100, 1), "mdd": round(mdd, 1), "yrs": yrs, "engs": engs, "regs": regs}


def main():
    raw = pickle.load(open(CACHE_PATH, "rb"))
    btc_1h = raw["BTC/USDT:USDT"]
    prep_1h, prep_4h = {}, {}
    for s, df in raw.items():
        if s != "BTC/USDT:USDT":
            prep_1h[s] = {r["ts"]: r for r in add_ind(df).to_dict("records")}
            prep_4h[s] = {r["ts"]: r for r in add_ind(resample_tf(df, "4h")).to_dict("records")}
    ts_1h = btc_1h["ts"].values
    ctx_1h = build_btc_context(btc_1h, ts_1h)

    variants = {
        "M1_4hALL4_DONADX20": dict(max_pos=1, mr_tf="4h", roc_adx=22, don_adx=20, pb_adx=20, mr_adx=22),
        "M2_4hALL4_DONADX22": dict(max_pos=1, mr_tf="4h", roc_adx=24, don_adx=22, don_vol=1.3, pb_adx=21, mr_adx=22),
        "M3_4hTREND+4hMR_STRICT": dict(max_pos=1, mr_tf="4h", gate_4h_by_1d=True, mr_require_1d_range=True, roc_adx=22, don_adx=20, pb_adx=20, mr_adx=22),
        "M4_MTF_4hTREND+1hMR": dict(max_pos=1, mr_tf="1h", roc_adx=22, don_adx=22, don_vol=1.3, pb_adx=20, mr_adx=19, mr_rsi_lo=26, mr_rsi_hi=74, mr_require_1d_range=True),
        "M5_4hROC+PB+MR_NODON": dict(max_pos=1, mr_tf="4h", use_don=False, roc_adx=22, pb_adx=20, mr_adx=22),
        "M6_4hALL4_MP2": dict(max_pos=2, mr_tf="4h", roc_adx=22, don_adx=22, don_vol=1.3, pb_adx=20, mr_adx=22),
    }
    print("=== NON-COMPOUNDED (TRUE EDGE) ===")
    for k, c in variants.items():
        r12 = sim_mtf(prep_4h, prep_1h, ts_1h, ctx_1h, c, cost_bps=12.0, compound=False)
        r16 = sim_mtf(prep_4h, prep_1h, ts_1h, ctx_1h, c, cost_bps=16.0, compound=False)
        rc = sim_mtf(prep_4h, prep_1h, ts_1h, ctx_1h, c, cost_bps=12.0, compound=True)
        print(f"\n{k}:")
        print(f"  Fixed $100 (12bps): N={r12['n']} WR={r12['wr']}% PF={r12['pf']} Ret={r12['ret']:+.1f}% MDD={r12['mdd']}% | 16bps PF={r16['pf']}")
        print(f"  Compounded (12bps): Ret={rc['ret']:+.1f}% MDD={rc['mdd']}% PF={rc['pf']}")
        print(f"  Yrs(Fixed): {r12['yrs']}")
        print(f"  Eng(Fixed): {r12['engs']}")
        print(f"  Reg(Fixed): {r12['regs']}")


if __name__ == "__main__":
    main()
