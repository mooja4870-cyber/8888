#!/usr/bin/env python3
"""
Unbiased Linear-Equity Replay Suite (`lab/overhaul_backtest.py`)
- Fixed $10 initial equity (linear PnL without geometric explosion, exact monthly % pace)
- Conservative intrabar exit: SL checked first, TP checked second, BE/TS ratchet ONLY at bar close!
- Realistic blended fee+slippage (12 bps RT = 0.0012, Maker MR = 0.0008)
"""
import json, pickle, urllib.request
import numpy as np
import pandas as pd

SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT",
    "TRXUSDT", "UNIUSDT", "FILUSDT", "NEARUSDT", "APTUSDT", "SUIUSDT",
    "ENAUSDT", "DOTUSDT", "AAVEUSDT", "LINKUSDT", "AVAXUSDT", "PENGUUSDT",
]

def fetch_binance_1h(sym: str, limit: int = 1500) -> pd.DataFrame:
    url = f"https://fapi.binance.com/fapi/v1/klines?symbol={sym}&interval=1h&limit={limit}"
    req = urllib.request.Request(url, headers={"User-Agent": "8888-quant-lab/2.0"})
    rows = json.loads(urllib.request.urlopen(req, timeout=8).read().decode("utf-8"))
    df = pd.DataFrame(rows, columns=["ot","open","high","low","close","volume","ct","qv","n","tb","tq","ig"])
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = df[c].astype(float)
    df["dt"] = pd.to_datetime(df["ot"], unit="ms")
    return df[["dt", "open", "high", "low", "close", "volume"]]

def resample_ohlcv(df: pd.DataFrame, hours: int) -> pd.DataFrame:
    g = df.copy()
    g["grp"] = np.arange(len(g)) // hours
    return g.groupby("grp").agg(
        dt=("dt", "first"), open=("open", "first"), high=("high", "max"),
        low=("low", "min"), close=("close", "last"), volume=("volume", "sum"),
    ).reset_index(drop=True)

def add_ind(d: pd.DataFrame, bb_len=20, bb_sd=2.0, don_len=20) -> pd.DataFrame:
    d = d.copy()
    c, h, l, v = d["close"], d["high"], d["low"], d["volume"]
    d["ema20"] = c.ewm(span=20, adjust=False).mean()
    d["ema50"] = c.ewm(span=50, adjust=False).mean()
    d["ema200"] = c.ewm(span=200, adjust=False).mean()
    tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    d["atr"] = tr.ewm(alpha=1/14, adjust=False).mean()
    up_m, dn_m = h.diff(), -l.diff()
    pdm = np.where((up_m > dn_m) & (up_m > 0), up_m, 0.0)
    ndm = np.where((dn_m > up_m) & (dn_m > 0), dn_m, 0.0)
    pdi = 100 * pd.Series(pdm, index=d.index).ewm(alpha=1/14, adjust=False).mean() / (d["atr"] + 1e-9)
    ndi = 100 * pd.Series(ndm, index=d.index).ewm(alpha=1/14, adjust=False).mean() / (d["atr"] + 1e-9)
    d["adx"] = (100 * (pdi - ndi).abs() / (pdi + ndi + 1e-9)).ewm(alpha=1/14, adjust=False).mean()
    delta = c.diff()
    g = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    ls = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    d["rsi"] = (100 - 100 / (1 + g / (ls + 1e-9))).fillna(50.0)
    d["sma"] = c.rolling(bb_len).mean()
    d["std"] = c.rolling(bb_len).std()
    d["bb_u"] = d["sma"] + bb_sd * d["std"]
    d["bb_l"] = d["sma"] - bb_sd * d["std"]
    d["z"] = (c - d["sma"]) / (d["std"] + 1e-9)
    d["don_u"] = h.rolling(don_len).max().shift(1)
    d["don_l"] = l.rolling(don_len).min().shift(1)
    d["vol_sma"] = v.rolling(20).mean()
    d["roc16"] = c / c.shift(16) - 1.0
    d["roc16_hi"] = d["roc16"].rolling(30).max().shift(1)
    d["roc16_lo"] = d["roc16"].rolling(30).min().shift(1)
    d["ret12"] = c / c.shift(12) - 1.0
    d["ret24"] = c / c.shift(24) - 1.0
    net_chg = (c - c.shift(20)).abs()
    sum_chg = c.diff().abs().rolling(20).sum()
    d["er20"] = (net_chg / (sum_chg + 1e-9)).fillna(0.5)
    # BB(40, 2.5) for Fusion
    s40 = c.rolling(40).mean()
    sd40 = c.rolling(40).std()
    d["bb40_sma"] = s40
    d["bb40_u"] = s40 + 2.5 * sd40
    d["bb40_l"] = s40 - 2.5 * sd40
    return d

def sim_linear(data_map, btc_1h, strategy_fn, tf_hours=1, max_pos=2, risk_pct=0.016,
               margin_frac=0.25, be_trig=0.016, be_prot=0.005, ts_act=0.024, ts_cb=0.006,
               fee_rt=0.0012, max_hold_bars=168, last_days_only=None):
    syms = [s for s in data_map if s not in ("BTCUSDT", "BTC/USDT:USDT")]
    btc_tf = add_ind(resample_ohlcv(btc_1h, tf_hours) if tf_hours > 1 else btc_1h)
    btc_4h = add_ind(resample_ohlcv(btc_1h, 4))
    tf_data = {s: add_ind(resample_ohlcv(data_map[s], tf_hours) if tf_hours > 1 else data_map[s]) for s in syms}
    n_bars = min([len(btc_tf)] + [len(tf_data[s]) for s in syms])

    base_eq = 10.0
    pnl_cum = 0.0
    peak_eq = 10.0
    max_dd = 0.0
    positions = {}
    trades = []
    cooldown_until = {}

    start_i = min(210, max(60, n_bars // 4))
    if last_days_only is not None:
        want_bars = int(last_days_only * 24 / tf_hours)
        start_i = max(start_i, n_bars - 1 - want_bars)

    for i in range(start_i, n_bars - 1):
        idx_4h = min(len(btc_4h) - 1, (i * tf_hours) // 4)
        btc_row4 = btc_4h.iloc[idx_4h]
        btc_trend = 1 if btc_row4["close"] > btc_row4["ema200"] else -1
        btc_ret24 = float(btc_tf["ret24"].iloc[i]) if not pd.isna(btc_tf["ret24"].iloc[i]) else 0.0
        btc_ret12 = float(btc_tf["ret12"].iloc[i]) if not pd.isna(btc_tf["ret12"].iloc[i]) else 0.0

        # Check exits conservatively using SL/TP fixed at entry of bar, then update BE/TS on close!
        for s in list(positions.keys()):
            pos = positions[s]
            bar = tf_data[s].iloc[i + 1]
            hi, lo, cl = float(bar["high"]), float(bar["low"]), float(bar["close"])
            ent, sd = pos["entry"], pos["side"]
            pos["bars"] += 1
            exit_px = None
            if sd == "long":
                if lo <= pos["sl"]:
                    exit_px = pos["sl"]
                elif hi >= pos["tp"]:
                    exit_px = pos["tp"]
            else:
                if hi >= pos["sl"]:
                    exit_px = pos["sl"]
                elif lo <= pos["tp"]:
                    exit_px = pos["tp"]

            if exit_px is None and pos["bars"] >= max_hold_bars:
                exit_px = cl

            if exit_px is not None:
                ret_px = (exit_px / ent - 1.0) if sd == "long" else (1.0 - exit_px / ent)
                pnl_usd = pos["notional"] * (ret_px - fee_rt)
                pnl_cum += pnl_usd
                cur_eq = base_eq + pnl_cum
                peak_eq = max(peak_eq, cur_eq)
                max_dd = min(max_dd, (cur_eq / peak_eq - 1.0) * 100.0)
                trades.append((sd, pnl_usd))
                if pnl_usd < 0:
                    cooldown_until[s] = i + max(2, 4 // tf_hours)
                del positions[s]
            else:
                # Bar-close BE/TS ratchet for NEXT bar
                if sd == "long":
                    pos["peak"] = max(pos["peak"], cl)
                    if cl >= ent * (1.0 + be_trig):
                        pos["sl"] = max(pos["sl"], ent * (1.0 + be_prot))
                    if ts_act > 0 and (pos["peak"] / ent - 1.0) >= ts_act:
                        pos["sl"] = max(pos["sl"], pos["peak"] * (1.0 - ts_cb))
                else:
                    pos["peak"] = min(pos["peak"], cl)
                    if cl <= ent * (1.0 - be_trig):
                        pos["sl"] = min(pos["sl"], ent * (1.0 - be_prot))
                    if ts_act > 0 and (1.0 - pos["peak"] / ent) >= ts_act:
                        pos["sl"] = min(pos["sl"], pos["peak"] * (1.0 + ts_cb))

        if len(positions) < max_pos:
            cands = []
            for s in syms:
                if s in positions or i < cooldown_until.get(s, 0):
                    continue
                sig = strategy_fn(s, tf_data[s].iloc[i], tf_data[s].iloc[i - 1], btc_trend, btc_ret12, btc_ret24)
                if sig is not None:
                    cands.append((sig[3], s, sig[0], sig[1], sig[2]))
            cands.sort(reverse=True)
            for _sc, s, sd, sl_pct, tp_pct in cands:
                if len(positions) >= max_pos:
                    break
                ent = float(tf_data[s].iloc[i + 1]["open"])
                if ent <= 0 or sl_pct <= 0:
                    continue
                lev = 3.0
                if risk_pct > 0:
                    margin = min(base_eq * 0.30, max(1.85, (base_eq * risk_pct) / (sl_pct * lev)))
                else:
                    margin = base_eq * margin_frac
                positions[s] = {
                    "side": sd, "entry": ent, "peak": ent, "bars": 0,
                    "notional": margin * lev,
                    "sl": ent * (1 - sl_pct) if sd == "long" else ent * (1 + sl_pct),
                    "tp": ent * (1 + tp_pct) if sd == "long" else ent * (1 - tp_pct),
                }

    days = (n_bars - 1 - start_i) * tf_hours / 24.0
    wins = [p for _, p in trades if p > 0]
    losses = [p for _, p in trades if p <= 0]
    gw, gl = sum(wins), abs(sum(losses))
    pf = round(gw / gl, 2) if gl > 0 else (99.0 if gw > 0 else 0.0)
    ret_pct = (pnl_cum / base_eq) * 100.0
    mo_pct = ret_pct * (30.0 / max(1.0, days))
    return {"days": round(days,1), "N": len(trades), "WR": round(len(wins)/max(1,len(trades))*100,1),
            "PF": pf, "mo_pct": round(mo_pct, 2), "mdd": round(max_dd, 2)}

def s_base_roc16(s, r, p, bt, br12, br24):
    if pd.isna(r["roc16_hi"]) or r["adx"] < 22 or r["volume"] < r["vol_sma"] * 1.2:
        return None
    sl = min(0.035, max(0.01, (r["atr"] / r["close"]) * 2.0))
    tp = max(0.015, (r["atr"] / r["close"]) * 4.5)
    if bt == -1 and r["roc16"] < r["roc16_lo"] and r["roc16"] < -0.03:
        return ("short", sl, tp, r["adx"])
    if bt == 1 and r["roc16"] > r["roc16_hi"] and r["roc16"] > 0.03:
        return ("long", sl, tp, r["adx"])
    return None

def s_base_don(s, r, p, bt, br12, br24):
    if pd.isna(r["don_u"]) or r["adx"] < 22 or r["volume"] < r["vol_sma"] * 1.4:
        return None
    sl = min(0.025, max(0.01, (r["atr"] / r["close"]) * 2.0))
    tp = max(0.015, (r["atr"] / r["close"]) * 4.5)
    if bt == -1 and r["close"] < r["don_l"]:
        return ("short", sl, tp, r["adx"])
    if bt == 1 and r["close"] > r["don_u"]:
        return ("long", sl, tp, r["adx"])
    return None

def s_up_don_rs(s, r, p, bt, br12, br24):
    if pd.isna(r["don_u"]) or r["adx"] < 20 or r["er20"] < 0.25 or r["volume"] < r["vol_sma"] * 1.35:
        return None
    rs24 = (r["ret24"] - br24) if not pd.isna(r["ret24"]) else 0.0
    sl = min(0.026, max(0.01, (r["atr"] / r["close"]) * 2.2))
    tp = max(0.020, (r["atr"] / r["close"]) * 4.8)
    if bt == -1 and r["close"] < r["don_l"] and r["close"] < r["ema50"] and rs24 < -0.005:
        return ("short", sl, tp, r["adx"] - rs24 * 100)
    if bt == 1 and r["close"] > r["don_u"] and r["close"] > r["ema50"] and rs24 > 0.005:
        return ("long", sl, tp, r["adx"] + rs24 * 100)
    return None

def s_up_zmr(s, r, p, bt, br12, br24):
    if pd.isna(r["z"]) or r["atr"] <= 0 or r["adx"] > 28 or r["er20"] > 0.55:
        return None
    atr_p = r["atr"] / r["close"]
    rs12 = (r["ret12"] - br12) if not pd.isna(r["ret12"]) else 0.0
    sl = min(0.024, max(0.012, atr_p * 2.2))
    tp = max(0.015, atr_p * 3.0)
    if r["z"] > 2.0 and r["rsi"] > 62 and r["close"] < p["close"] * 1.008 and (bt <= 0 or rs12 < 0.025):
        return ("short", sl, tp, abs(r["z"]) * 10)
    if r["z"] < -2.0 and r["rsi"] < 38 and r["close"] > p["close"] * 0.992 and (bt >= 0 or rs12 > 0.008):
        return ("long", sl, tp, abs(r["z"]) * 10)
    return None

def s_up_fusion_rs(s, r, p, bt, br12, br24):
    if pd.isna(r["bb40_u"]) or r["atr"] <= 0:
        return None
    atr_p = r["atr"] / r["close"]
    rs24 = (r["ret24"] - br24) if not pd.isna(r["ret24"]) else 0.0
    if r["adx"] >= 22 and r["volume"] >= r["vol_sma"] * 1.05:
        sl = min(0.024, max(0.01, atr_p * 2.8))
        tp = max(0.020, atr_p * 4.8)
        if bt <= 0 and r["close"] < r["bb40_l"] and rs24 < 0.005:
            return ("short", sl, tp, r["adx"] - rs24 * 50)
        if bt == 1 and r["close"] > r["bb40_u"] and rs24 > -0.005:
            return ("long", sl, tp, r["adx"] + rs24 * 50)
    elif r["adx"] < 24:
        sl = min(0.024, max(0.01, atr_p * 1.8))
        tp = max(sl * 1.6, abs(r["close"] - r["bb40_sma"]) / r["close"])
        if bt <= 0 and r["close"] > r["bb40_u"] and r["rsi"] > 66 and rs24 < 0.02:
            return ("short", sl, tp, r["rsi"])
        if (bt == 1 or rs24 > 0.015) and r["close"] < r["bb40_l"] and r["rsi"] < 34:
            return ("long", sl, tp, 100 - r["rsi"])
    return None

def s_base_pb(s, r, p, bt, br12, br24):
    if pd.isna(r["ema200"]) or r["atr"] <= 0 or r["adx"] < 20:
        return None
    atr_p = r["atr"] / r["close"]
    sl = min(0.035, max(0.01, atr_p * 2.0))
    tp = max(0.015, atr_p * 4.5)
    if bt == -1 and r["ema20"] < r["ema50"] < r["ema200"] and r["high"] >= r["ema20"] * 0.995 and r["close"] < r["ema20"] and r["close"] < r["open"] and 38 <= r["rsi"] <= 58:
        return ("short", sl, tp, r["adx"])
    if bt == 1 and r["ema20"] > r["ema50"] > r["ema200"] and r["low"] <= r["ema20"] * 1.005 and r["close"] > r["ema20"] and r["close"] > r["open"] and 42 <= r["rsi"] <= 62:
        return ("long", sl, tp, r["adx"])
    return None

def s_up_pb_2h(s, r, p, bt, br12, br24):
    if pd.isna(r["ema200"]) or r["atr"] <= 0 or r["adx"] < 18 or r["volume"] < r["vol_sma"] * 0.9:
        return None
    rs24 = (r["ret24"] - br24) if not pd.isna(r["ret24"]) else 0.0
    atr_p = r["atr"] / r["close"]
    sl = min(0.026, max(0.01, atr_p * 2.0))
    tp = max(0.018, atr_p * 4.5)
    if bt == -1 and r["ema20"] < r["ema50"] < r["ema200"] and r["high"] >= r["ema20"] * 0.992 and r["close"] < r["ema20"] and r["close"] < r["open"] and 35 <= r["rsi"] <= 62 and rs24 < 0.01:
        return ("short", sl, tp, r["adx"] - rs24 * 50)
    if bt == 1 and r["ema20"] > r["ema50"] > r["ema200"] and r["low"] <= r["ema20"] * 1.008 and r["close"] > r["ema20"] and r["close"] > r["open"] and 38 <= r["rsi"] <= 65 and rs24 > -0.01:
        return ("long", sl, tp, r["adx"] + rs24 * 50)
    return None

live_map = {}
for s in SYMBOLS:
    try:
        live_map[s] = fetch_binance_1h(s, 1500)
    except Exception:
        pass
btc_live = live_map["BTCUSDT"]

pkl_raw = pickle.load(open('/Users/l/project/8888/lab/_cache_8406_3y_1h.pkl', 'rb'))
pkl_map = {}
for k, v in pkl_raw.items():
    if len(v) > 1000:
        d = v[['open','high','low','close','volume']].copy()
        d['dt'] = pd.date_range('2023-01-01', periods=len(d), freq='1h')
        pkl_map[k] = d
btc_pkl = pkl_map['BTC/USDT:USDT']

cases = [
    ("8402 BASE ROC16 4h", s_base_roc16, 4, 1, 0.0, 0.20, 0.028, 0.008, 0.032, 0.006, 0.0012),
    ("8402 UP Z-MR 1h + Carver", s_up_zmr, 1, 2, 0.016, 0.28, 0.014, 0.005, 0.024, 0.006, 0.0008),
    ("8405 BASE Don 4h", s_base_don, 4, 1, 0.0, 0.25, 0.028, 0.008, 0.032, 0.006, 0.0012),
    ("8405 UP Don 1h + RS/ER + Carver", s_up_don_rs, 1, 2, 0.016, 0.28, 0.018, 0.005, 0.028, 0.006, 0.0010),
    ("8404/08 UP Fusion 1h + RS + Carver", s_up_fusion_rs, 1, 2, 0.016, 0.28, 0.016, 0.005, 0.024, 0.006, 0.0010),
    ("8409 BASE PB 4h ($2)", s_base_pb, 4, 1, 0.0, 0.20, 0.029, 0.002, 0.032, 0.006, 0.0012),
    ("8409 UP PB 2h + RS + Carver 2sl", s_up_pb_2h, 2, 2, 0.018, 0.28, 0.018, 0.005, 0.028, 0.006, 0.0010),
    ("8401 UP PB 4h + RS + Carver 2sl", s_up_pb_2h, 4, 2, 0.018, 0.28, 0.018, 0.005, 0.030, 0.006, 0.0010),
]

for label, dmap, btc_df, last_d in [("LIVE RECENT 53d (18 sym)", live_map, btc_live, None), ("3-YEAR OOS (16 sym, 1000d+)", pkl_map, btc_pkl, None)]:
    print(f"\n=== {label} ===")
    for name, fn, tf, mp, rp, mf, be, bp, ts, cb, fee in cases:
        r = sim_linear(dmap, btc_df, fn, tf, mp, rp, mf, be, bp, ts, cb, fee, last_days_only=last_d)
        print(f"  {name:34s} | {r['days']:6.1f}d N={r['N']:4d} WR={r['WR']:5.1f}% PF={r['PF']:4.2f} | Mo={r['mo_pct']:+6.2f}%/mo | MDD={r['mdd']:+6.2f}%")
PY