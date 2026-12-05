#!/usr/bin/env python3
"""
tune_8406_ensemble.py — Fast component-by-component & MTF (4h Trend + 1h Range/Execution) 3y ablation
using cached _cache_8406_3y_1h.pkl. Tests 12bps & 16bps + yearly consistency (2024/2025/2026).
"""
import os
import pickle
import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(HERE, "_cache_8406_3y_1h.pkl")


def resample_tf(df: pd.DataFrame, tf: str) -> pd.DataFrame:
    d = df.copy()
    d["dt"] = pd.to_datetime(d["ts"], unit="ms")
    d = d.set_index("dt")
    out = d.resample(tf, label="left", closed="left").agg(
        {"ts": "first", "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna().reset_index(drop=True)
    return out


def add_ind(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    c, h, l, v, o = d["close"], d["high"], d["low"], d["volume"], d["open"]
    d["ema20"] = c.ewm(span=20, adjust=False).mean()
    d["ema50"] = c.ewm(span=50, adjust=False).mean()
    d["ema200"] = c.ewm(span=200, adjust=False).mean()
    tr = pd.concat([(h - l), (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    d["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    up_m, dn_m = h.diff(), -l.diff()
    atr_s = d["atr"].replace(0, np.nan)
    pdi = 100.0 * pd.Series(np.where((up_m > dn_m) & (up_m > 0), up_m, 0.0), index=d.index).ewm(alpha=1 / 14, adjust=False).mean() / atr_s
    mdi = 100.0 * pd.Series(np.where((dn_m > up_m) & (dn_m > 0), dn_m, 0.0), index=d.index).ewm(alpha=1 / 14, adjust=False).mean() / atr_s
    dx = 100.0 * ((pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan))
    d["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean()
    delta = c.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean().replace(0, np.nan)
    d["rsi"] = 100.0 - (100.0 / (1.0 + gain / loss))
    d["vol_sma20"] = v.rolling(20).mean()
    d["don20_hi"] = h.rolling(20).max().shift(1)
    d["don20_lo"] = l.rolling(20).min().shift(1)
    d["roc16"] = c / c.shift(16) - 1.0
    d["roc16_hi"] = d["roc16"].rolling(30).max().shift(1)
    d["roc16_lo"] = d["roc16"].rolling(30).min().shift(1)
    d["bb_mid"] = c.rolling(20).mean()
    d["bb_std"] = c.rolling(20).std()
    d["bb_up20"] = d["bb_mid"] + 2.0 * d["bb_std"]
    d["bb_dn20"] = d["bb_mid"] - 2.0 * d["bb_std"]
    d["bull"] = c > o
    d["bear"] = c < o
    return d


def build_btc_context(btc_1h: pd.DataFrame, target_ts: np.ndarray):
    df = btc_1h.copy()
    df["dt"] = pd.to_datetime(df["ts"], unit="ms")
    df = df.set_index("dt")

    df4 = df.resample("4h", label="left", closed="left").agg(
        {"ts": "first", "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna()
    df4["ema200"] = df4["close"].ewm(span=200, adjust=False).mean()
    df4["ema50"] = df4["close"].ewm(span=50, adjust=False).mean()
    h, l, c = df4["high"], df4["low"], df4["close"]
    tr = pd.concat([(h - l), (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / 14, adjust=False).mean().replace(0, np.nan)
    up, dn = h.diff(), -l.diff()
    pdi = 100.0 * pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df4.index).ewm(alpha=1 / 14, adjust=False).mean() / atr
    mdi = 100.0 * pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df4.index).ewm(alpha=1 / 14, adjust=False).mean() / atr
    dx = 100.0 * ((pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan))
    df4["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean()
    df4["trend200"] = np.where(df4["close"] > df4["ema200"], 1, -1)
    df4_s = df4[["trend200", "adx"]].shift(1).dropna()

    df1d = df.resample("1D", label="left", closed="left").agg(
        {"ts": "first", "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna()
    df1d["ema200"] = df1d["close"].ewm(span=200, adjust=False).mean()
    h, l, c = df1d["high"], df1d["low"], df1d["close"]
    tr = pd.concat([(h - l), (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / 14, adjust=False).mean().replace(0, np.nan)
    up, dn = h.diff(), -l.diff()
    pdi = 100.0 * pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df1d.index).ewm(alpha=1 / 14, adjust=False).mean() / atr
    mdi = 100.0 * pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df1d.index).ewm(alpha=1 / 14, adjust=False).mean() / atr
    dx = 100.0 * ((pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan))
    df1d["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean()
    df1d["regime"] = np.where(df1d["adx"] < 20.0, "RANGE", np.where(df1d["close"] > df1d["ema200"], "BULL", "BEAR"))
    df1d_s = df1d[["regime", "adx"]].shift(1).dropna()

    t_idx = pd.to_datetime(target_ts, unit="ms")
    return pd.DataFrame({
        "ts": target_ts,
        "t4": df4_s["trend200"].reindex(t_idx, method="ffill").fillna(0).astype(int).values,
        "adx4": df4_s["adx"].reindex(t_idx, method="ffill").fillna(20.0).values,
        "r1d": df1d_s["regime"].reindex(t_idx, method="ffill").fillna("RANGE").values,
        "adx1d": df1d_s["adx"].reindex(t_idx, method="ffill").fillna(20.0).values,
    })


def run_sim(prep, ts_list, ctx_df, mode_cfg, cost_bps=12.0):
    t4_map = dict(zip(ctx_df["ts"], ctx_df["t4"]))
    adx4_map = dict(zip(ctx_df["ts"], ctx_df["adx4"]))
    r1d_map = dict(zip(ctx_df["ts"], ctx_df["r1d"]))
    adx1d_map = dict(zip(ctx_df["ts"], ctx_df["adx1d"]))

    max_pos = mode_cfg.get("max_pos", 1)
    lev = 3.0
    mfrac = 0.30
    cost = cost_bps / 10000.0
    eq = 100.0
    pk = 100.0
    mdd = 0.0
    open_p = {}
    last_exit = {}
    trades = []

    for i in range(220, len(ts_list)):
        cts = ts_list[i]
        pts = ts_list[i - 1]
        t4 = t4_map.get(pts, 0)
        adx4 = adx4_map.get(pts, 20.0)
        r1d = r1d_map.get(pts, "RANGE")
        adx1d = adx1d_map.get(pts, 20.0)

        done = []
        for sym, pos in open_p.items():
            row = prep[sym].get(cts)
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
                    if g >= mode_cfg.get("be_trig", 0.02):
                        pos["sl"] = max(pos["sl"], pos["entry"] * 1.0015)
                    if pos["is_trend"] and g >= mode_cfg.get("ts_act", 0.03):
                        pos["sl"] = max(pos["sl"], h * (1.0 - mode_cfg.get("ts_cb", 0.012)))
            else:
                if h >= pos["sl"]: ex_px = pos["sl"]
                elif l <= pos["tp"]: ex_px = pos["tp"]
                else:
                    g = (pos["entry"] - l) / pos["entry"]
                    if g >= mode_cfg.get("be_trig", 0.02):
                        pos["sl"] = min(pos["sl"], pos["entry"] * 0.9985)
                    if pos["is_trend"] and g >= mode_cfg.get("ts_act", 0.03):
                        pos["sl"] = min(pos["sl"], l * (1.0 + mode_cfg.get("ts_cb", 0.012)))
            if ex_px is None and pos["bars"] >= mode_cfg.get("max_bars", 60):
                ex_px = c
            if ex_px is not None:
                ret = ((ex_px - pos["entry"]) / pos["entry"]) if pos["side"] == "long" else ((pos["entry"] - ex_px) / pos["entry"])
                pnl = pos["notional"] * (ret - cost)
                eq += pnl
                pk = max(pk, eq)
                mdd = max(mdd, (pk - eq) / pk * 100.0)
                trades.append({"dt": pd.to_datetime(cts, unit="ms"), "eng": pos["eng"], "reg": r1d, "pnl": pnl})
                last_exit[sym] = i
                done.append(sym)
        for s in done:
            open_p.pop(s, None)

        if len(open_p) >= max_pos:
            continue

        cands = []
        cd_bars = mode_cfg.get("cooldown_bars", 2)
        for sym in prep:
            if sym in open_p or (i - last_exit.get(sym, -999) < cd_bars):
                continue
            r = prep[sym].get(pts)
            cr = prep[sym].get(cts)
            if not r or not cr:
                continue
            c, atr, adx, rsi, vsma, vol = r["close"], r["atr"], r["adx"], r["rsi"], r["vol_sma20"], r["volume"]
            if any(pd.isna(x) for x in (c, atr, adx, rsi, vsma, r["ema200"], r["don20_hi"], r["roc16_hi"], r["bb_up20"])) or c <= 0 or atr <= 0 or vsma <= 0:
                continue
            atr_pct = atr / c
            if atr_pct < 0.004:
                continue
            vr = vol / vsma
            sig = None

            # Strict regime gating option: in RANGE, block trend engines; in TREND, block MR
            is_btc_range = (r1d == "RANGE") if mode_cfg.get("gate_by_1d", False) else (adx4 < 20.0)
            allow_trend = True if not mode_cfg.get("strict_gate", False) else (not is_btc_range)
            allow_mr = True if not mode_cfg.get("strict_gate", False) else is_btc_range

            if mode_cfg.get("roc") and allow_trend and sig is None:
                if adx >= mode_cfg.get("roc_adx", 22.0) and vr >= mode_cfg.get("roc_vol", 1.2):
                    roc_min = mode_cfg.get("roc_min", 0.03)
                    if t4 > 0 and r["roc16"] > r["roc16_hi"] and r["roc16"] > roc_min:
                        sl_p = max(0.01, min(0.05, atr_pct * 2.0))
                        tp_p = max(0.015, atr_pct * 4.5)
                        sig = (95, "ROC16", "long", sl_p, tp_p, True)
                    elif t4 < 0 and r["roc16"] < r["roc16_lo"] and r["roc16"] < -roc_min:
                        sl_p = max(0.01, min(0.05, atr_pct * 2.0))
                        tp_p = max(0.015, atr_pct * 4.5)
                        sig = (95, "ROC16", "short", sl_p, tp_p, True)

            if mode_cfg.get("don") and allow_trend and sig is None:
                if vr >= mode_cfg.get("don_vol", 1.2) and adx >= mode_cfg.get("don_adx", 0.0):
                    if t4 > 0 and c > r["don20_hi"]:
                        sl_p = max(0.01, min(0.05, atr_pct * 2.0))
                        tp_p = max(0.015, atr_pct * 4.5)
                        sig = (85, "DON20", "long", sl_p, tp_p, True)
                    elif t4 < 0 and c < r["don20_lo"]:
                        sl_p = max(0.01, min(0.05, atr_pct * 2.0))
                        tp_p = max(0.015, atr_pct * 4.5)
                        sig = (85, "DON20", "short", sl_p, tp_p, True)

            if mode_cfg.get("pb") and allow_trend and sig is None:
                if adx >= mode_cfg.get("pb_adx", 20.0) and vr >= mode_cfg.get("pb_vol", 1.0):
                    e20, e50, e200 = r["ema20"], r["ema50"], r["ema200"]
                    tol = 0.008
                    if t4 > 0 and e20 > e50 > e200 and r["bull"] and 42 <= rsi <= 62 and r["low"] <= e20 * (1 + tol) and c >= e20:
                        sl_p = max(0.01, min(0.05, atr_pct * 2.0))
                        tp_p = max(0.015, atr_pct * 4.5)
                        sig = (78, "PULLBACK", "long", sl_p, tp_p, True)
                    elif t4 < 0 and e20 < e50 < e200 and r["bear"] and 38 <= rsi <= 58 and r["high"] >= e20 * (1 - tol) and c <= e20:
                        sl_p = max(0.01, min(0.05, atr_pct * 2.0))
                        tp_p = max(0.015, atr_pct * 4.5)
                        sig = (78, "PULLBACK", "short", sl_p, tp_p, True)

            if mode_cfg.get("mr") and allow_mr and sig is None:
                if adx <= mode_cfg.get("mr_adx", 24.0):
                    sl_p = max(0.008, min(0.018, atr_pct * 1.5))
                    if c < r["bb_dn20"] and rsi < mode_cfg.get("mr_rsi_lo", 30.0):
                        if not (mode_cfg.get("block_bear_long", True) and r1d == "BEAR"):
                            tp_p = max(abs(r["bb_mid"] - c) / c, sl_p * mode_cfg.get("mr_rr", 1.6))
                            sig = (65, "BB_MR", "long", sl_p, tp_p, False)
                    elif c > r["bb_up20"] and rsi > mode_cfg.get("mr_rsi_hi", 70.0):
                        if not (mode_cfg.get("block_bull_short", True) and r1d == "BULL"):
                            tp_p = max(abs(c - r["bb_mid"]) / c, sl_p * mode_cfg.get("mr_rr", 1.6))
                            sig = (65, "BB_MR", "short", sl_p, tp_p, False)

            if sig and cr["open"] > 0:
                cands.append((sig[0], sym, sig[1], sig[2], cr["open"], sig[3], sig[4], sig[5]))

        if cands:
            cands.sort(key=lambda x: x[0], reverse=True)
            for _, sym, eng, side, epx, sl_p, tp_p, is_tr in cands[: max_pos - len(open_p)]:
                open_p[sym] = {
                    "eng": eng, "side": side, "entry": epx,
                    "sl": epx * (1 - sl_p) if side == "long" else epx * (1 + sl_p),
                    "tp": epx * (1 + tp_p) if side == "long" else epx * (1 - tp_p),
                    "notional": eq * mfrac * lev, "bars": 0, "is_trend": is_tr,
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
        engs[e] = (len(g), round(w / l, 2) if l > 0 else 9.9, round(g["pnl"].sum(), 1))
    return {"n": len(tdf), "wr": round((tdf["pnl"] > 0).mean() * 100, 1), "pf": round(gw / gl, 2) if gl > 0 else 9.9, "ret": round(eq - 100, 1), "mdd": round(mdd, 1), "yrs": yrs, "engs": engs}


def main():
    raw = pickle.load(open(CACHE_PATH, "rb"))
    btc_1h = raw["BTC/USDT:USDT"]

    # Prepare 1h
    prep_1h = {}
    for s, df in raw.items():
        if s != "BTC/USDT:USDT":
            ind = add_ind(df)
            prep_1h[s] = {r["ts"]: r for r in ind.to_dict("records")}
    ts_1h = btc_1h["ts"].values
    ctx_1h = build_btc_context(btc_1h, ts_1h)

    # Prepare 4h
    btc_4h = resample_tf(btc_1h, "4h")
    prep_4h = {}
    for s, df in raw.items():
        if s != "BTC/USDT:USDT":
            ind4 = add_ind(resample_tf(df, "4h"))
            prep_4h[s] = {r["ts"]: r for r in ind4.to_dict("records")}
    ts_4h = btc_4h["ts"].values
    ctx_4h = build_btc_context(btc_1h, ts_4h)

    tests_1h = {
        "1h_ROC_ONLY": dict(roc=True, cooldown_bars=3, max_bars=120),
        "1h_DON20_ONLY": dict(don=True, cooldown_bars=3, max_bars=120),
        "1h_PB_ONLY": dict(pb=True, cooldown_bars=3, max_bars=120),
        "1h_BB_MR_ONLY": dict(mr=True, cooldown_bars=3, max_bars=48),
        "1h_STRICT_GATE_ALL4": dict(roc=True, don=True, pb=True, mr=True, strict_gate=True, gate_by_1d=True, cooldown_bars=3, max_bars=96),
        "1h_ROC+DON+MR_STRICT": dict(roc=True, don=True, pb=False, mr=True, strict_gate=True, gate_by_1d=True, roc_adx=25, don_adx=25, don_vol=1.4, cooldown_bars=3, max_bars=96),
    }
    print("=== 1H ABLATION ===")
    for k, cfg in tests_1h.items():
        r = run_sim(prep_1h, ts_1h, ctx_1h, cfg, 12.0)
        r16 = run_sim(prep_1h, ts_1h, ctx_1h, cfg, 16.0)
        print(f"{k:24s} | 12bps: N={r['n']:4d} PF={r['pf']:.2f} Ret={r['ret']:+6.1f}% MDD={r['mdd']:4.1f}% | 16bps PF={r16['pf']:.2f} | Y={r.get('yrs')} | E={r.get('engs')}")

    tests_4h = {
        "4h_ROC_ONLY": dict(roc=True, cooldown_bars=1, max_bars=60),
        "4h_DON20_ONLY": dict(don=True, cooldown_bars=1, max_bars=60),
        "4h_PB_ONLY": dict(pb=True, cooldown_bars=1, max_bars=60),
        "4h_BB_MR_ONLY": dict(mr=True, cooldown_bars=1, max_bars=30),
        "4h_ALL4_UNGATED": dict(roc=True, don=True, pb=True, mr=True, cooldown_bars=1, max_bars=60),
        "4h_ALL4_STRICT_GATE": dict(roc=True, don=True, pb=True, mr=True, strict_gate=True, gate_by_1d=True, cooldown_bars=1, max_bars=60),
        "4h_ROC+DON+PB_STRICT": dict(roc=True, don=True, pb=True, mr=False, strict_gate=True, gate_by_1d=True, cooldown_bars=1, max_bars=60),
    }
    print("\n=== 4H ABLATION ===")
    for k, cfg in tests_4h.items():
        r = run_sim(prep_4h, ts_4h, ctx_4h, cfg, 12.0)
        r16 = run_sim(prep_4h, ts_4h, ctx_4h, cfg, 16.0)
        print(f"{k:24s} | 12bps: N={r['n']:4d} PF={r['pf']:.2f} Ret={r['ret']:+6.1f}% MDD={r['mdd']:4.1f}% | 16bps PF={r16['pf']:.2f} | Y={r.get('yrs')} | E={r.get('engs')}")


if __name__ == "__main__":
    main()
