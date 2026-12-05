#!/usr/bin/env python3
"""
backtest_8406_ensemble.py — Multi-year (3y 1h + BTC 4h/1d) Backtest & Ablation for 8406 Adaptive All-Weather Ensemble
Combines:
  1. Strong Trend Acceleration: ROC16 Momentum Breakout
  2. Strong Trend Breakout: Donchian20 Volume Breakout
  3. Sustained Trend Pullback: EMA20/50/200 Pullback V2
  4. Range-Bound Mean Reversion: BB MR (ADX-gated + Bear Long Guard)
With realistic MAX_POSITIONS=1, no look-ahead, SL-first bar collision, BE+Trailing, 12bps & 16bps cost stress.
"""
import os
import pickle
import time
import ccxt
import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(HERE, "_cache_8406_3y_1h.pkl")

SYMBOLS = [
    "SOL/USDT:USDT", "ETH/USDT:USDT", "XRP/USDT:USDT", "DOGE/USDT:USDT",
    "BNB/USDT:USDT", "SUI/USDT:USDT", "ARB/USDT:USDT", "NEAR/USDT:USDT",
    "AAVE/USDT:USDT", "DOT/USDT:USDT", "UNI/USDT:USDT", "APT/USDT:USDT",
    "TRX/USDT:USDT", "ADA/USDT:USDT", "FIL/USDT:USDT",
]


def fetch_3y_data(days: int = 1095):
    if os.path.exists(CACHE_PATH):
        print(f"Loading cached 3y 1h data: {CACHE_PATH}")
        with open(CACHE_PATH, "rb") as f:
            return pickle.load(f)

    ex = ccxt.binance({"enableRateLimit": True, "timeout": 15000, "options": {"defaultType": "future"}})
    end_ms = ex.milliseconds()
    start_ms = end_ms - days * 86400 * 1000
    all_syms = ["BTC/USDT:USDT"] + SYMBOLS
    out = {}

    for sym in all_syms:
        rows = []
        cur = start_ms
        while cur < end_ms - 3600_000:
            for attempt in range(3):
                try:
                    batch = ex.fetch_ohlcv(sym, "1h", since=cur, limit=1000)
                    break
                except Exception as exc:
                    if attempt == 2:
                        print(f"  WARN {sym}: {exc}")
                        batch = []
                    time.sleep(0.5)
            if not batch:
                break
            rows.extend(batch)
            nxt = batch[-1][0] + 3600_000
            if nxt <= cur:
                break
            cur = nxt
            time.sleep(0.05)

        if rows:
            df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
            df = df.drop_duplicates("ts").sort_values("ts").reset_index(drop=True)
            out[sym] = df
            print(f"  Fetched {sym:18s}: {len(df)} bars ({pd.to_datetime(df['ts'].iloc[0], unit='ms').date()} ~ {pd.to_datetime(df['ts'].iloc[-1], unit='ms').date()})")

    with open(CACHE_PATH, "wb") as f:
        pickle.dump(out, f)
    return out


def calc_indicators(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    c = d["close"].astype(float)
    h = d["high"].astype(float)
    l = d["low"].astype(float)
    v = d["volume"].astype(float)
    o = d["open"].astype(float)

    d["ema20"] = c.ewm(span=20, adjust=False).mean()
    d["ema50"] = c.ewm(span=50, adjust=False).mean()
    d["ema200"] = c.ewm(span=200, adjust=False).mean()

    tr = pd.concat([(h - l), (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    d["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()

    up_m = h.diff()
    dn_m = -l.diff()
    plus_dm = pd.Series(np.where((up_m > dn_m) & (up_m > 0), up_m, 0.0), index=d.index)
    minus_dm = pd.Series(np.where((dn_m > up_m) & (dn_m > 0), dn_m, 0.0), index=d.index)
    atr_s = d["atr"].replace(0, np.nan)
    pdi = 100.0 * (plus_dm.ewm(alpha=1 / 14, adjust=False).mean() / atr_s)
    mdi = 100.0 * (minus_dm.ewm(alpha=1 / 14, adjust=False).mean() / atr_s)
    dx = 100.0 * ((pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan))
    d["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean()

    delta = c.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean().replace(0, np.nan)
    d["rsi"] = 100.0 - (100.0 / (1.0 + gain / loss))

    d["vol_sma20"] = v.rolling(20).mean()

    # Donchian(20) on prior bars
    d["don_hi"] = h.rolling(20).max().shift(1)
    d["don_lo"] = l.rolling(20).min().shift(1)
    # Donchian(24) / (40) also tested
    d["don48_hi"] = h.rolling(48).max().shift(1)
    d["don48_lo"] = l.rolling(48).min().shift(1)

    # ROC(16) breakout
    d["roc16"] = (c / c.shift(16) - 1.0)
    d["roc16_hi"] = d["roc16"].rolling(30).max().shift(1)
    d["roc16_lo"] = d["roc16"].rolling(30).min().shift(1)

    # Bollinger Bands (20, 2.0) and (20, 2.2)
    d["bb_mid"] = c.rolling(20).mean()
    d["bb_std"] = c.rolling(20).std()
    d["bb_up20"] = d["bb_mid"] + 2.0 * d["bb_std"]
    d["bb_dn20"] = d["bb_mid"] - 2.0 * d["bb_std"]
    d["bb_up22"] = d["bb_mid"] + 2.2 * d["bb_std"]
    d["bb_dn22"] = d["bb_mid"] - 2.2 * d["bb_std"]

    # Efficiency Ratio (Kaufman ER over 20 bars) for trend vs chop quality
    net_ch = (c - c.shift(20)).abs()
    tot_ch = c.diff().abs().rolling(20).sum().replace(0, np.nan)
    d["er20"] = (net_ch / tot_ch).fillna(0.0)

    d["bull_candle"] = c > o
    d["bear_candle"] = c < o
    return d


def build_btc_macro(btc_df: pd.DataFrame):
    """Build causal 4h EMA200 trend & 1d ADX/EMA200 regime aligned to 1h timestamps."""
    df = btc_df.copy()
    df["dt"] = pd.to_datetime(df["ts"], unit="ms")
    df = df.set_index("dt")

    df4 = df.resample("4h", label="left", closed="left").agg(
        {"ts": "first", "open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna()
    df4["ema200"] = df4["close"].ewm(span=200, adjust=False).mean()
    # Closed 4h bar is previous completed bar (shift 1) so no look-ahead during active 4h candle
    df4["trend"] = np.where(df4["close"] > df4["ema200"], 1, -1)
    df4_s = df4[["trend"]].shift(1).dropna()

    df1d = df.resample("1d", label="left", closed="left").agg(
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
    df1d["regime"] = np.where(
        df1d["adx"] < 20.0, "RANGE",
        np.where(df1d["close"] > df1d["ema200"], "BULL", "BEAR")
    )
    df1d_s = df1d[["regime", "adx"]].shift(1).dropna()

    ts_1h = df.index
    t4 = df4_s["trend"].reindex(ts_1h, method="ffill").fillna(0).astype(int)
    r1d = df1d_s["regime"].reindex(ts_1h, method="ffill").fillna("RANGE")
    a1d = df1d_s["adx"].reindex(ts_1h, method="ffill").fillna(20.0)
    return pd.DataFrame({"ts": df["ts"].values, "btc_4h_trend": t4.values, "btc_1d_regime": r1d.values, "btc_1d_adx": a1d.values})


def simulate_ensemble(data_map, btc_macro_df, cfg: dict, cost_bps_rt: float = 12.0):
    """Run synchronous portfolio simulation across all symbols with MAX_POSITIONS cap."""
    # Precompute indicators per symbol and index by ts
    prep = {}
    ts_grid = btc_macro_df["ts"].values
    btc_t4 = dict(zip(btc_macro_df["ts"].values, btc_macro_df["btc_4h_trend"].values))
    btc_r1d = dict(zip(btc_macro_df["ts"].values, btc_macro_df["btc_1d_regime"].values))

    for sym, df in data_map.items():
        if sym == "BTC/USDT:USDT":
            continue
        ind = calc_indicators(df)
        prep[sym] = {row["ts"]: row for row in ind.to_dict("records")}

    max_pos = cfg.get("max_pos", 1)
    lev = cfg.get("leverage", 3.0)
    margin_frac = cfg.get("margin_frac", 0.30)  # 30% compound margin of balance (realistic $3 on $10)
    cost_rate = cost_bps_rt / 10000.0
    cooldown_bars = cfg.get("cooldown_bars", 4)

    equity = 100.0
    peak_eq = 100.0
    max_dd = 0.0
    open_pos = {}   # sym -> dict
    last_exit_bar = {}
    trades = []     # list of dicts

    ts_list = list(ts_grid)
    for bar_i in range(250, len(ts_list)):
        cur_ts = ts_list[bar_i]
        prev_ts = ts_list[bar_i - 1]
        b_trend = btc_t4.get(prev_ts, 0)
        b_reg = btc_r1d.get(prev_ts, "RANGE")

        # 1) Manage open positions using current bar OHLC
        closed_syms = []
        for sym, pos in open_pos.items():
            row = prep[sym].get(cur_ts)
            if not row:
                continue
            o, h, l, c = row["open"], row["high"], row["low"], row["close"]
            pos["bars"] += 1
            exit_px = None
            reason = ""

            # Trailing / BE update from prior peak
            if pos["side"] == "long":
                # SL first (pessimistic)
                if l <= pos["sl"]:
                    exit_px = pos["sl"]
                    reason = "SL"
                elif h >= pos["tp"]:
                    exit_px = pos["tp"]
                    reason = "TP"
                else:
                    # BE guard & Trailing stop update for next bars
                    gain_pct = (h - pos["entry"]) / pos["entry"]
                    if cfg.get("use_be", True) and gain_pct >= cfg.get("be_trig", 0.022):
                        be_px = pos["entry"] * (1.0 + 0.002)
                        if be_px > pos["sl"]:
                            pos["sl"] = be_px
                    if pos.get("is_trend") and cfg.get("use_ts", True) and gain_pct >= cfg.get("ts_act", 0.030):
                        tr_sl = h * (1.0 - cfg.get("ts_cb", 0.012))
                        if tr_sl > pos["sl"]:
                            pos["sl"] = tr_sl
            else:
                if h >= pos["sl"]:
                    exit_px = pos["sl"]
                    reason = "SL"
                elif l <= pos["tp"]:
                    exit_px = pos["tp"]
                    reason = "TP"
                else:
                    gain_pct = (pos["entry"] - l) / pos["entry"]
                    if cfg.get("use_be", True) and gain_pct >= cfg.get("be_trig", 0.022):
                        be_px = pos["entry"] * (1.0 - 0.002)
                        if be_px < pos["sl"]:
                            pos["sl"] = be_px
                    if pos.get("is_trend") and cfg.get("use_ts", True) and gain_pct >= cfg.get("ts_act", 0.030):
                        tr_sl = l * (1.0 + cfg.get("ts_cb", 0.012))
                        if tr_sl < pos["sl"]:
                            pos["sl"] = tr_sl

            if exit_px is None and pos["bars"] >= cfg.get("max_hold_bars", 168):
                exit_px = c
                reason = "TIME"

            if exit_px is not None:
                raw_ret = ((exit_px - pos["entry"]) / pos["entry"]) if pos["side"] == "long" else ((pos["entry"] - exit_px) / pos["entry"])
                pnl_usd = pos["notional"] * (raw_ret - cost_rate)
                equity += pnl_usd
                peak_eq = max(peak_eq, equity)
                dd = (peak_eq - equity) / peak_eq * 100.0
                max_dd = max(max_dd, dd)
                trades.append({
                    "ts": cur_ts,
                    "dt": pd.to_datetime(cur_ts, unit="ms"),
                    "sym": sym,
                    "side": pos["side"],
                    "engine": pos["engine"],
                    "regime": b_reg,
                    "pnl": pnl_usd,
                    "ret_pct": (raw_ret - cost_rate) * lev * 100.0,
                    "reason": reason,
                })
                last_exit_bar[sym] = bar_i
                closed_syms.append(sym)

        for sym in closed_syms:
            open_pos.pop(sym, None)

        if len(open_pos) >= max_pos:
            continue

        # 2) Generate signals on prev closed bar (prev_ts) -> enter at current bar open
        candidates = []
        for sym in prep:
            if sym in open_pos:
                continue
            if bar_i - last_exit_bar.get(sym, -999) < cooldown_bars:
                continue
            r = prep[sym].get(prev_ts)
            cur_r = prep[sym].get(cur_ts)
            if not r or not cur_r:
                continue
            c, o = r["close"], r["open"]
            atr, adx, rsi = r["atr"], r["adx"], r["rsi"]
            vsma, vol = r["vol_sma20"], r["volume"]
            if any(pd.isna(x) for x in (c, atr, adx, rsi, vsma, r["ema200"], r["don_hi"], r["roc16_hi"], r["bb_up20"])):
                continue
            if c <= 0 or atr <= 0 or vsma <= 0:
                continue

            atr_pct = atr / c
            if atr_pct < cfg.get("min_atr_pct", 0.004):
                continue

            sig = None  # (score, engine, side, sl_pct, tp_pct, is_trend)
            er20 = r.get("er20", 0.0)
            vol_ratio = vol / vsma

            # Engine A: Strong Trend Momentum Acceleration (ROC16)
            if cfg.get("use_roc", True) and sig is None:
                roc_adx = cfg.get("roc_adx", 24.0)
                roc_vol = cfg.get("roc_vol", 1.2)
                roc_min = cfg.get("roc_min", 0.025)
                if adx >= roc_adx and vol_ratio >= roc_vol:
                    if b_trend > 0 and r["roc16"] > r["roc16_hi"] and r["roc16"] > roc_min:
                        sl_p = max(0.01, min(0.045, atr_pct * cfg.get("trend_sl_atr", 2.0)))
                        tp_p = max(0.018, atr_pct * cfg.get("trend_tp_atr", 4.5))
                        sig = (95 + min(adx, 40) * 0.1, "ROC16", "long", sl_p, tp_p, True)
                    elif b_trend < 0 and r["roc16"] < r["roc16_lo"] and r["roc16"] < -roc_min:
                        sl_p = max(0.01, min(0.045, atr_pct * cfg.get("trend_sl_atr", 2.0)))
                        tp_p = max(0.018, atr_pct * cfg.get("trend_tp_atr", 4.5))
                        sig = (95 + min(adx, 40) * 0.1, "ROC16", "short", sl_p, tp_p, True)

            # Engine B: Trend Breakout (Donchian)
            if cfg.get("use_don", True) and sig is None:
                don_adx = cfg.get("don_adx", 20.0)
                don_vol = cfg.get("don_vol", 1.3)
                d_hi = r["don48_hi"] if cfg.get("don_len", 20) == 48 else r["don_hi"]
                d_lo = r["don48_lo"] if cfg.get("don_len", 20) == 48 else r["don_lo"]
                if adx >= don_adx and vol_ratio >= don_vol and er20 >= cfg.get("min_er_trend", 0.0):
                    if b_trend > 0 and c > d_hi:
                        sl_p = max(0.01, min(0.045, atr_pct * cfg.get("trend_sl_atr", 2.0)))
                        tp_p = max(0.018, atr_pct * cfg.get("trend_tp_atr", 4.5))
                        sig = (85 + min(adx, 40) * 0.1, "DONCHIAN", "long", sl_p, tp_p, True)
                    elif b_trend < 0 and c < d_lo:
                        sl_p = max(0.01, min(0.045, atr_pct * cfg.get("trend_sl_atr", 2.0)))
                        tp_p = max(0.018, atr_pct * cfg.get("trend_tp_atr", 4.5))
                        sig = (85 + min(adx, 40) * 0.1, "DONCHIAN", "short", sl_p, tp_p, True)

            # Engine C: Pullback Trend Following (EMA20/50/200 Pullback)
            if cfg.get("use_pb", True) and sig is None:
                pb_adx = cfg.get("pb_adx", 20.0)
                pb_vol = cfg.get("pb_vol", 0.9)
                tol = cfg.get("pb_tol", 0.008)
                e20, e50, e200 = r["ema20"], r["ema50"], r["ema200"]
                if adx >= pb_adx and vol_ratio >= pb_vol:
                    if b_trend > 0 and e20 > e50 > e200 and r["bull_candle"] and 40.0 <= rsi <= 62.0:
                        if r["low"] <= e20 * (1.0 + tol) and c >= e20 * (1.0 - tol * 0.5):
                            sl_p = max(0.01, min(0.045, atr_pct * cfg.get("trend_sl_atr", 2.0)))
                            tp_p = max(0.018, atr_pct * cfg.get("trend_tp_atr", 4.5))
                            sig = (78 + min(adx, 40) * 0.1, "PULLBACK", "long", sl_p, tp_p, True)
                    elif b_trend < 0 and e20 < e50 < e200 and r["bear_candle"] and 38.0 <= rsi <= 60.0:
                        if r["high"] >= e20 * (1.0 - tol) and c <= e20 * (1.0 + tol * 0.5):
                            sl_p = max(0.01, min(0.045, atr_pct * cfg.get("trend_sl_atr", 2.0)))
                            tp_p = max(0.018, atr_pct * cfg.get("trend_tp_atr", 4.5))
                            sig = (78 + min(adx, 40) * 0.1, "PULLBACK", "short", sl_p, tp_p, True)

            # Engine D: Range-Bound Mean Reversion (BB MR)
            if cfg.get("use_mr", True) and sig is None:
                mr_max_adx = cfg.get("mr_max_adx", 22.0)
                mr_max_er = cfg.get("mr_max_er", 0.35)
                bb_up = r["bb_up22"] if cfg.get("mr_bb_std", 2.0) == 2.2 else r["bb_up20"]
                bb_dn = r["bb_dn22"] if cfg.get("mr_bb_std", 2.0) == 2.2 else r["bb_dn20"]
                if adx <= mr_max_adx and er20 <= mr_max_er:
                    sl_cap = cfg.get("mr_sl_cap", 0.018)
                    sl_p = max(0.008, min(sl_cap, atr_pct * cfg.get("mr_sl_atr", 1.5)))
                    if c < bb_dn and rsi < cfg.get("mr_rsi_lo", 28.0) and r["bull_candle"]:
                        if not (cfg.get("block_bear_long", True) and b_reg == "BEAR"):
                            tp_mid = abs(r["bb_mid"] - c) / c
                            tp_p = max(tp_mid, sl_p * cfg.get("mr_rr", 1.6))
                            sig = (65 + (30.0 - rsi) * 0.3, "BB_MR", "long", sl_p, tp_p, False)
                    elif c > bb_up and rsi > cfg.get("mr_rsi_hi", 72.0) and r["bear_candle"]:
                        if not (cfg.get("block_bull_short", False) and b_reg == "BULL"):
                            tp_mid = abs(c - r["bb_mid"]) / c
                            tp_p = max(tp_mid, sl_p * cfg.get("mr_rr", 1.6))
                            sig = (65 + (rsi - 70.0) * 0.3, "BB_MR", "short", sl_p, tp_p, False)

            if sig is not None:
                entry_px = cur_r["open"]
                if entry_px > 0:
                    candidates.append((sig[0], sym, sig[1], sig[2], entry_px, sig[3], sig[4], sig[5]))

        if candidates:
            candidates.sort(key=lambda x: x[0], reverse=True)
            for cand in candidates[: max_pos - len(open_pos)]:
                _, sym, eng, side, entry_px, sl_p, tp_p, is_trend = cand
                sl_px = entry_px * (1.0 - sl_p) if side == "long" else entry_px * (1.0 + sl_p)
                tp_px = entry_px * (1.0 + tp_p) if side == "long" else entry_px * (1.0 - tp_p)
                notional = equity * margin_frac * lev
                open_pos[sym] = {
                    "side": side,
                    "engine": eng,
                    "entry": entry_px,
                    "sl": sl_px,
                    "tp": tp_px,
                    "notional": notional,
                    "bars": 0,
                    "is_trend": is_trend,
                }

    tdf = pd.DataFrame(trades)
    if tdf.empty:
        return {"trades": 0, "pf": 0.0, "ret_pct": 0.0, "mdd_pct": 0.0}

    gw = tdf.loc[tdf["pnl"] > 0, "pnl"].sum()
    gl = abs(tdf.loc[tdf["pnl"] < 0, "pnl"].sum())
    pf = round(gw / gl, 2) if gl > 0 else 9.99
    wr = round((tdf["pnl"] > 0).mean() * 100.0, 1)
    ret_pct = round((equity - 100.0), 1)

    # Yearly & Regime splits
    tdf["year"] = tdf["dt"].dt.year
    yr_pf = {}
    for yr, grp in tdf.groupby("year"):
        w = grp.loc[grp["pnl"] > 0, "pnl"].sum()
        l = abs(grp.loc[grp["pnl"] < 0, "pnl"].sum())
        yr_pf[int(yr)] = (len(grp), round(w / l, 2) if l > 0 else 9.99, round(grp["pnl"].sum(), 1))

    eng_stats = {}
    for eng, grp in tdf.groupby("engine"):
        w = grp.loc[grp["pnl"] > 0, "pnl"].sum()
        l = abs(grp.loc[grp["pnl"] < 0, "pnl"].sum())
        eng_stats[eng] = (len(grp), round((grp["pnl"] > 0).mean() * 100, 1), round(w / l, 2) if l > 0 else 9.99, round(grp["pnl"].sum(), 1))

    reg_stats = {}
    for reg, grp in tdf.groupby("regime"):
        w = grp.loc[grp["pnl"] > 0, "pnl"].sum()
        l = abs(grp.loc[grp["pnl"] < 0, "pnl"].sum())
        reg_stats[reg] = (len(grp), round(w / l, 2) if l > 0 else 9.99, round(grp["pnl"].sum(), 1))

    return {
        "trades": len(tdf),
        "wr_pct": wr,
        "pf": pf,
        "ret_pct": ret_pct,
        "mdd_pct": round(max_dd, 1),
        "years": yr_pf,
        "engines": eng_stats,
        "regimes": reg_stats,
    }


def main():
    data = fetch_3y_data(days=1095)
    btc_macro = build_btc_macro(data["BTC/USDT:USDT"])

    configs = {
        "V1_BASE_ALL4": dict(max_pos=1, roc_adx=24, don_adx=20, don_vol=1.3, pb_adx=20, mr_max_adx=22, mr_rsi_lo=28, mr_rsi_hi=72, block_bear_long=True),
        "V2_STRICT_TREND+SAFE_MR": dict(max_pos=1, roc_adx=25, roc_vol=1.3, roc_min=0.03, don_adx=22, don_vol=1.4, don_len=48, pb_adx=21, pb_vol=1.0, mr_max_adx=20, mr_max_er=0.30, mr_bb_std=2.2, mr_rsi_lo=27, mr_rsi_hi=73, block_bear_long=True, block_bull_short=True),
        "V3_TREND_ONLY_NO_MR": dict(max_pos=1, use_mr=False, roc_adx=25, roc_vol=1.3, roc_min=0.03, don_adx=22, don_vol=1.4, don_len=48, pb_adx=21, pb_vol=1.0),
        "V4_STRONGER_FILTER_ER": dict(max_pos=1, roc_adx=24, roc_vol=1.25, roc_min=0.025, don_adx=22, don_vol=1.4, don_len=48, min_er_trend=0.25, pb_adx=22, pb_vol=1.0, mr_max_adx=20, mr_max_er=0.25, mr_bb_std=2.2, mr_rsi_lo=26, mr_rsi_hi=74, mr_rr=1.8, block_bear_long=True, block_bull_short=True),
        "V5_DON20_ENSEMBLE_ALL4": dict(max_pos=1, roc_adx=25, roc_vol=1.3, roc_min=0.03, don_adx=23, don_vol=1.5, don_len=20, min_er_trend=0.25, pb_adx=22, pb_vol=1.0, mr_max_adx=20, mr_max_er=0.25, mr_bb_std=2.2, mr_rsi_lo=26, mr_rsi_hi=74, mr_rr=1.8, block_bear_long=True, block_bull_short=True),
    }

    for name, c in configs.items():
        r12 = simulate_ensemble(data, btc_macro, c, cost_bps_rt=12.0)
        r16 = simulate_ensemble(data, btc_macro, c, cost_bps_rt=16.0)
        print(f"\n=== {name} ===")
        print(f"  12bps: N={r12['trades']} WR={r12['wr_pct']}% PF={r12['pf']} Ret={r12['ret_pct']:+.1f}% MDD={r12['mdd_pct']}%")
        print(f"  16bps: N={r16['trades']} WR={r16['wr_pct']}% PF={r16['pf']} Ret={r16['ret_pct']:+.1f}% MDD={r16['mdd_pct']}%")
        print(f"  Years(12bps): {r12['years']}")
        print(f"  Engines(12bps): {r12['engines']}")
        print(f"  Regimes(12bps): {r12['regimes']}")


if __name__ == "__main__":
    main()
