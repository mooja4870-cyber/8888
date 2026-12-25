#!/usr/bin/env python3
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
    if hours <= 1: return df.copy()
    g = df.copy()
    g["grp"] = np.arange(len(g)) // hours
    return g.groupby("grp").agg(
        dt=("dt", "first"), open=("open", "first"), high=("high", "max"),
        low=("low", "min"), close=("close", "last"), volume=("volume", "sum"),
    ).reset_index(drop=True)

def add_ind(d: pd.DataFrame) -> pd.DataFrame:
    d = d.copy()
    c, h, l, v = d["close"], d["high"], d["low"], d["volume"]
    d["ema12"] = c.ewm(span=12, adjust=False).mean()
    d["ema20"] = c.ewm(span=20, adjust=False).mean()
    d["ema26"] = c.ewm(span=26, adjust=False).mean()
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
    s20, sd20 = c.rolling(20).mean(), c.rolling(20).std()
    d["bb20_sma"], d["bb20_u"], d["bb20_l"] = s20, s20 + 2.0 * sd20, s20 - 2.0 * sd20
    s30, sd30 = c.rolling(30).mean(), c.rolling(30).std()
    d["bb30_sma"], d["bb30_u"], d["bb30_l"] = s30, s30 + 2.2 * sd30, s30 - 2.2 * sd30
    s40, sd40 = c.rolling(40).mean(), c.rolling(40).std()
    d["bb40_sma"], d["bb40_u"], d["bb40_l"] = s40, s40 + 2.5 * sd40, s40 - 2.5 * sd40
    d["kc_u"], d["kc_l"] = d["ema20"] + 1.5 * d["atr"], d["ema20"] - 1.5 * d["atr"]
    d["don20_u"] = h.rolling(20).max().shift(1)
    d["don20_l"] = l.rolling(20).min().shift(1)
    d["don24_u"] = h.rolling(24).max().shift(1)
    d["don24_l"] = l.rolling(24).min().shift(1)
    d["vol_sma"] = v.rolling(20).mean()
    d["ret12"] = c / c.shift(12) - 1.0
    d["ret24"] = c / c.shift(24) - 1.0
    net_chg = (c - c.shift(20)).abs()
    sum_chg = c.diff().abs().rolling(20).sum()
    d["er20"] = (net_chg / (sum_chg + 1e-9)).fillna(0.5)
    return d

def build_tf_cache(data_map, btc_1h, tf_hours):
    syms = [s for s in data_map if s not in ("BTCUSDT", "BTC/USDT:USDT")]
    btc_tf = add_ind(resample_ohlcv(btc_1h, tf_hours))
    btc_4h = add_ind(resample_ohlcv(btc_1h, 4))
    tf_data = {s: add_ind(resample_ohlcv(data_map[s], tf_hours)) for s in syms}
    n_bars = min([len(btc_tf)] + [len(tf_data[s]) for s in syms])
    return syms, btc_tf, btc_4h, tf_data, n_bars

def sim_cached(cache, tf_hours, strategy_fn, max_pos=2, risk_pct=0.013, max_mfrac=0.25,
               be_trig=0.025, be_prot=0.005, ts_act=0.032, ts_cb=0.007, fee_rt=0.0012, max_hold_bars=168):
    syms, btc_tf, btc_4h, tf_data, n_bars = cache
    base_eq, pnl_cum, peak_eq, max_dd = 10.0, 0.0, 10.0, 0.0
    positions, trades, cooldown_until = {}, [], {}
    start_i = min(210, max(60, n_bars // 4))

    for i in range(start_i, n_bars - 1):
        idx_4h = min(len(btc_4h) - 1, (i * tf_hours) // 4)
        btc_row4 = btc_4h.iloc[idx_4h]
        btc_trend = 1 if btc_row4["close"] > btc_row4["ema200"] else -1
        btc_ret12 = float(btc_tf["ret12"].iloc[i]) if not pd.isna(btc_tf["ret12"].iloc[i]) else 0.0
        btc_ret24 = float(btc_tf["ret24"].iloc[i]) if not pd.isna(btc_tf["ret24"].iloc[i]) else 0.0

        for s in list(positions.keys()):
            pos = positions[s]
            bar = tf_data[s].iloc[i + 1]
            hi, lo, cl = float(bar["high"]), float(bar["low"]), float(bar["close"])
            ent, sd = pos["entry"], pos["side"]
            pos["bars"] += 1
            exit_px = None
            if sd == "long":
                if lo <= pos["sl"]: exit_px = pos["sl"]
                elif hi >= pos["tp"]: exit_px = pos["tp"]
            else:
                if hi >= pos["sl"]: exit_px = pos["sl"]
                elif lo <= pos["tp"]: exit_px = pos["tp"]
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
                if pnl_usd < 0: cooldown_until[s] = i + max(1, 5 // tf_hours)
                del positions[s]
            else:
                if sd == "long":
                    pos["peak"] = max(pos["peak"], cl)
                    if be_trig > 0 and cl >= ent * (1.0 + be_trig):
                        pos["sl"] = max(pos["sl"], ent * (1.0 + be_prot))
                    if ts_act > 0 and (pos["peak"] / ent - 1.0) >= ts_act:
                        pos["sl"] = max(pos["sl"], pos["peak"] * (1.0 - ts_cb))
                else:
                    pos["peak"] = min(pos["peak"], cl)
                    if be_trig > 0 and cl <= ent * (1.0 - be_trig):
                        pos["sl"] = min(pos["sl"], ent * (1.0 - be_prot))
                    if ts_act > 0 and (1.0 - pos["peak"] / ent) >= ts_act:
                        pos["sl"] = min(pos["sl"], pos["peak"] * (1.0 + ts_cb))

        if len(positions) < max_pos:
            cands = []
            for s in syms:
                if s in positions or i < cooldown_until.get(s, 0): continue
                sig = strategy_fn(tf_data[s].iloc[i], tf_data[s].iloc[i - 1], btc_trend, btc_ret12, btc_ret24)
                if sig is not None: cands.append((sig[3], s, sig[0], sig[1], sig[2]))
            cands.sort(reverse=True)
            for _sc, s, sd, sl_pct, tp_pct in cands:
                if len(positions) >= max_pos: break
                ent = float(tf_data[s].iloc[i + 1]["open"])
                if ent <= 0 or sl_pct <= 0: continue
                lev = 3.0
                margin = min(base_eq * max_mfrac, max(1.85, (base_eq * risk_pct) / (sl_pct * lev)))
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
    mo_pct = (pnl_cum / base_eq) * 100.0 * (30.0 / max(1.0, days))
    return {"days": round(days,1), "N": len(trades), "WR": round(len(wins)/max(1,len(trades))*100,1),
            "PF": pf, "mo_pct": round(mo_pct, 2), "mdd": round(max_dd, 2)}

def fn_don20_strict(r, p, bt, br12, br24):
    if pd.isna(r["don20_u"]) or r["adx"] < 22 or r["volume"] < r["vol_sma"] * 1.4: return None
    rs24 = (r["ret24"] - br24) if not pd.isna(r["ret24"]) else 0.0
    atr_p = r["atr"] / r["close"]
    sl = min(0.025, max(0.01, atr_p * 2.0))
    tp = max(0.020, atr_p * 4.5)
    if bt == -1 and r["close"] < r["don20_l"] and rs24 < 0.015: return ("short", sl, tp, r["adx"] - rs24 * 40)
    if bt == 1 and r["close"] > r["don20_u"] and rs24 > -0.015: return ("long", sl, tp, r["adx"] + rs24 * 40)
    return None

def fn_don20_1h(r, p, bt, br12, br24):
    if pd.isna(r["don20_u"]) or r["adx"] < 24 or r["er20"] < 0.28 or r["volume"] < r["vol_sma"] * 1.4: return None
    rs24 = (r["ret24"] - br24) if not pd.isna(r["ret24"]) else 0.0
    atr_p = r["atr"] / r["close"]
    sl = min(0.025, max(0.01, atr_p * 2.0))
    tp = max(0.022, atr_p * 4.5)
    if bt == -1 and r["close"] < r["don20_l"] and rs24 < 0.0: return ("short", sl, tp, r["adx"] - rs24 * 50)
    if bt == 1 and r["close"] > r["don20_u"] and rs24 > 0.0: return ("long", sl, tp, r["adx"] + rs24 * 50)
    return None

def fn_pb_strict(r, p, bt, br12, br24):
    if pd.isna(r["ema200"]) or r["atr"] <= 0 or r["adx"] < 21 or r["er20"] < 0.22: return None
    atr_p = r["atr"] / r["close"]
    rs24 = (r["ret24"] - br24) if not pd.isna(r["ret24"]) else 0.0
    sl = min(0.026, max(0.01, atr_p * 2.0))
    tp = max(0.022, atr_p * 4.8)
    if bt == -1 and r["ema20"] < r["ema50"] < r["ema200"] and r["high"] >= r["ema20"] * 0.995 and r["close"] < r["ema20"] and r["close"] < r["open"] and 38 <= r["rsi"] <= 58 and rs24 < 0.01:
        return ("short", sl, tp, r["adx"] - rs24 * 50)
    if bt == 1 and r["ema20"] > r["ema50"] > r["ema200"] and r["low"] <= r["ema20"] * 1.005 and r["close"] > r["ema20"] and r["close"] > r["open"] and 42 <= r["rsi"] <= 62 and rs24 > -0.01:
        return ("long", sl, tp, r["adx"] + rs24 * 50)
    return None

def fn_fusion(r, p, bt, br12, br24):
    if pd.isna(r["bb40_u"]) or r["atr"] <= 0: return None
    atr_p = r["atr"] / r["close"]
    rs24 = (r["ret24"] - br24) if not pd.isna(r["ret24"]) else 0.0
    if r["adx"] >= 23 and r["er20"] >= 0.22 and r["volume"] >= r["vol_sma"] * 1.05:
        sl = min(0.024, max(0.01, atr_p * 2.6))
        tp = max(0.022, atr_p * 4.8)
        if bt <= 0 and r["close"] < r["bb40_l"] and rs24 < 0.005: return ("short", sl, tp, r["adx"] - rs24 * 50)
        if bt == 1 and r["close"] > r["bb40_u"] and rs24 > -0.005: return ("long", sl, tp, r["adx"] + rs24 * 50)
    elif r["adx"] < 21 and r["er20"] < 0.35:
        sl = min(0.024, max(0.01, atr_p * 1.8))
        tp = max(sl * 1.7, abs(r["close"] - r["bb40_sma"]) / r["close"])
        if bt <= 0 and r["close"] > r["bb40_u"] and r["rsi"] > 66 and rs24 < 0.015: return ("short", sl, tp, r["rsi"])
        if (bt == 1 or rs24 > 0.015) and r["close"] < r["bb40_l"] and r["rsi"] < 34: return ("long", sl, tp, 100 - r["rsi"])
    return None

def fn_bbts_trend4h(r, p, bt, br12, br24):
    # Track 4A: BB(20, 2.0) Trend Breakout 4h (volatility expansion + EMA50 alignment)
    if pd.isna(r["bb20_u"]) or pd.isna(r["ema200"]) or r["adx"] < 23 or r["er20"] < 0.28 or r["volume"] < r["vol_sma"] * 1.25: return None
    rs24 = (r["ret24"] - br24) if not pd.isna(r["ret24"]) else 0.0
    atr_p = r["atr"] / r["close"]
    sl = min(0.026, max(0.012, atr_p * 2.2))
    tp = max(0.026, atr_p * 5.2)
    if bt == -1 and r["close"] < r["bb20_l"] and r["ema20"] < r["ema50"] and rs24 < 0.01:
        return ("short", sl, tp, r["er20"] * 100 - rs24 * 40)
    if bt == 1 and r["close"] > r["bb20_u"] and r["ema20"] > r["ema50"] and rs24 > -0.01:
        return ("long", sl, tp, r["er20"] * 100 + rs24 * 40)
    return None

def fn_kc_strict4h(r, p, bt, br12, br24):
    # Track 4B: Keltner Squeeze Expansion 4h strict
    if pd.isna(r["kc_u"]) or pd.isna(r["ema200"]) or r["atr"] <= 0: return None
    if r["er20"] < 0.28 or r["adx"] < 22 or r["volume"] < r["vol_sma"] * 1.25: return None
    rs24 = (r["ret24"] - br24) if not pd.isna(r["ret24"]) else 0.0
    atr_p = r["atr"] / r["close"]
    sl = min(0.026, max(0.012, atr_p * 2.2))
    tp = max(0.026, atr_p * 5.2)
    if bt == -1 and r["close"] < r["kc_l"] and r["ema12"] < r["ema26"] < r["ema200"] and rs24 < 0.005:
        return ("short", sl, tp, r["er20"] * 100 - rs24 * 50)
    if bt == 1 and r["close"] > r["kc_u"] and r["ema12"] > r["ema26"] > r["ema200"] and rs24 > -0.005:
        return ("long", sl, tp, r["er20"] * 100 + rs24 * 50)
    return None

def fn_bb30_fusion(r, p, bt, br12, br24):
    # Track 4C: BB(30, 2.2) Hybrid for 8403/8406 (faster MR inside strict range, trend breakout inside high ADX+ER)
    if pd.isna(r["bb30_u"]) or r["atr"] <= 0: return None
    atr_p = r["atr"] / r["close"]
    rs24 = (r["ret24"] - br24) if not pd.isna(r["ret24"]) else 0.0
    if r["adx"] >= 24 and r["er20"] >= 0.26 and r["volume"] >= r["vol_sma"] * 1.15:
        sl = min(0.024, max(0.01, atr_p * 2.4))
        tp = max(0.022, atr_p * 4.8)
        if bt == -1 and r["close"] < r["bb30_l"] and rs24 < 0.005: return ("short", sl, tp, r["adx"] - rs24 * 50)
        if bt == 1 and r["close"] > r["bb30_u"] and rs24 > -0.005: return ("long", sl, tp, r["adx"] + rs24 * 50)
    elif r["adx"] < 21 and r["er20"] < 0.30:
        sl = min(0.022, max(0.01, atr_p * 1.8))
        tp = max(sl * 1.8, abs(r["close"] - r["bb30_sma"]) / r["close"])
        if bt <= 0 and r["close"] > r["bb30_u"] and r["rsi"] > 66: return ("short", sl, tp, r["rsi"])
        if bt == 1 and r["close"] < r["bb30_l"] and r["rsi"] < 34: return ("long", sl, tp, 100 - r["rsi"])
    return None

def fn_bb20_mr_1h_tight(r, p, bt, br12, br24):
    # Track 4D: Improved 8403 1h BB(20, 2.0) MR with macro gate + ER<0.30 + wBE
    if pd.isna(r["bb20_u"]) or r["atr"] <= 0 or r["adx"] > 23 or r["er20"] > 0.30: return None
    atr_p = r["atr"] / r["close"]
    rs12 = (r["ret12"] - br12) if not pd.isna(r["ret12"]) else 0.0
    sl = min(0.024, max(0.011, atr_p * 2.0))
    tp = max(sl * 1.8, abs(r["close"] - r["bb20_sma"]) / r["close"])
    if bt <= 0 and r["close"] > r["bb20_u"] and r["rsi"] > 66 and rs12 < 0.015:
        return ("short", sl, tp, r["rsi"])
    if bt == 1 and r["close"] < r["bb20_l"] and r["rsi"] < 34 and rs12 > -0.015:
        return ("long", sl, tp, 100 - r["rsi"])
    return None

live_map = {}
for s in SYMBOLS:
    try: live_map[s] = fetch_binance_1h(s, 1500)
    except Exception: pass
btc_live = live_map["BTCUSDT"]

pkl_raw = pickle.load(open('/Users/l/project/8888/lab/_cache_8406_3y_1h.pkl', 'rb'))
pkl_map = {}
for k, v in pkl_raw.items():
    if len(v) > 1000:
        d = v[['open','high','low','close','volume']].copy()
        d['dt'] = pd.date_range('2023-01-01', periods=len(d), freq='1h')
        pkl_map[k] = d
btc_pkl = pkl_map['BTC/USDT:USDT']

caches = {("live", tf): build_tf_cache(live_map, btc_live, tf) for tf in (1, 2, 4)}
caches.update({("3y", tf): build_tf_cache(pkl_map, btc_pkl, tf) for tf in (1, 2, 4)})

tests = [
    ("Don20 4h strict+RS+Carv(2sl,1.2%)", fn_don20_strict, 4, 2, 0.012, 0.25, 0.028, 0.006, 0.034, 0.008, 0.0012),
    ("Don20 1h strict+RS+Carv(2sl,1.2%)", fn_don20_1h,     1, 2, 0.012, 0.25, 0.024, 0.005, 0.036, 0.008, 0.0012),
    ("PB 4h strict+RS+Carv(2sl,1.3%)",    fn_pb_strict,    4, 2, 0.013, 0.25, 0.028, 0.005, 0.035, 0.007, 0.0012),
    ("Fusion 1h wBE+Carv(2sl,1.2%)",      fn_fusion,       1, 2, 0.012, 0.25, 0.022, 0.005, 0.030, 0.007, 0.0010),
    ("Fusion 2h wBE+Carv(2sl,1.3%)",      fn_fusion,       2, 2, 0.013, 0.25, 0.022, 0.005, 0.030, 0.007, 0.0010),
    ("BBTS20 Trend 4h +ER+Carv",          fn_bbts_trend4h, 4, 2, 0.013, 0.25, 0.026, 0.005, 0.034, 0.007, 0.0012),
    ("KC-SqzTrend 4h strict+Carv",        fn_kc_strict4h,  4, 2, 0.013, 0.25, 0.026, 0.005, 0.034, 0.007, 0.0012),
    ("BB30 Hybrid 1h +ER+Carv",           fn_bb30_fusion,  1, 2, 0.012, 0.25, 0.022, 0.005, 0.030, 0.007, 0.0010),
    ("BB30 Hybrid 2h +ER+Carv",           fn_bb30_fusion,  2, 2, 0.013, 0.25, 0.022, 0.005, 0.030, 0.007, 0.0010),
    ("BB20 MR 1h strict+Maker",           fn_bb20_mr_1h_tight,1,2,0.012,0.25, 0.020, 0.005, 0.028, 0.006, 0.0008),
]

print(f"{'Strategy':34s} | {'53d N':>5} {'WR':>5} {'PF':>4} {'Mo%':>7} {'MDD':>7} || {'3y N':>5} {'WR':>5} {'PF':>4} {'Mo%':>7} {'MDD':>7}")
print("-" * 107)
for name, fn, tf, mp, rp, mf, be, bp, ts, cb, fee in tests:
    r1 = sim_cached(caches[("live", tf)], tf, fn, mp, rp, mf, be, bp, ts, cb, fee)
    r3 = sim_cached(caches[("3y", tf)], tf, fn, mp, rp, mf, be, bp, ts, cb, fee)
    print(f"{name:34s} | {r1['N']:5d} {r1['WR']:4.1f}% {r1['PF']:4.2f} {r1['mo_pct']:+6.2f}% {r1['mdd']:+6.2f}% || {r3['N']:5d} {r3['WR']:4.1f}% {r3['PF']:4.2f} {r3['mo_pct']:+6.2f}% {r3['mdd']:+6.2f}%")
