#!/usr/bin/env python3
"""
8888 Shared Quantitative Alpha Gate & Carver Volatility Sizing (`core/quant_alpha_gate.py`)

Provides:
1. Shared BTC 12h / 24h benchmark return cache (`get_btc_anchor_returns`)
2. Cross-Sectional Relative Strength (vs BTC) + Kaufman Efficiency Ratio (ER20)
   Meta-Labeling Gate (`evaluate_entry_meta`)
3. Robert Carver ATR Volatility-Targeted Margin Sizing (`compute_carver_margin`)
   unified across fixed, M4, and auto-compound equity modes.
"""
import json
import math
import os
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

_BTC_CACHE: Dict[str, Any] = {
    "ts": 0.0,
    "ret_12h": None,
    "ret_24h": None,
    "close": 0.0,
}
_BTC4_CACHE: Dict[str, Any] = {
    "ts": 0.0,
    "ret_4h": 0.0,
    "ret_12h": 0.0,
    "ret_24h": 0.0,
    "adx": 20.0,
    "er20": 0.35,
    "btc_trend": 0,
    "btc_gold_cross": False,
}
_MLP_CACHE: Dict[str, Any] = {"mtime": 0.0, "payload": None}
_BTC_TTL_SEC = 120.0
_MLP_MODEL_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "meta_mlp_models.json"
)


def _tf_to_hours(tf_str: str) -> float:
    s = str(tf_str or "1h").strip().lower()
    if s.endswith("m"):
        try:
            return max(1.0 / 60.0, float(s[:-1]) / 60.0)
        except Exception:
            return 1.0
    if s.endswith("h"):
        try:
            return max(1.0, float(s[:-1]))
        except Exception:
            return 1.0
    if s.endswith("d"):
        try:
            return max(24.0, float(s[:-1]) * 24.0)
        except Exception:
            return 24.0
    return 1.0


def get_btc_anchor_returns(force: bool = False) -> Tuple[Optional[float], Optional[float]]:
    """Fetch cached BTC 12h and 24h returns from Binance Futures (OKX fallback)."""
    now = time.time()
    if not force and _BTC_CACHE["ret_12h"] is not None and (now - _BTC_CACHE["ts"]) <= _BTC_TTL_SEC:
        return _BTC_CACHE["ret_12h"], _BTC_CACHE["ret_24h"]

    closes = []
    try:
        url = "https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=1h&limit=30"
        req = urllib.request.Request(url, headers={"User-Agent": "8888-quant-gate/1.0"})
        rows = json.loads(urllib.request.urlopen(req, timeout=4).read().decode("utf-8"))
        # Use closed candles only (exclude forming bar -1)
        if len(rows) >= 26:
            closes = [float(r[4]) for r in rows[:-1]]
    except Exception:
        closes = []

    if len(closes) < 25:
        try:
            url = "https://www.okx.com/api/v5/market/candles?instId=BTC-USDT-SWAP&bar=1H&limit=30"
            req = urllib.request.Request(url, headers={"User-Agent": "8888-quant-gate/1.0"})
            data = json.loads(urllib.request.urlopen(req, timeout=4).read().decode("utf-8")).get("data") or []
            # OKX returns newest-first [ts, o, h, l, c, ...]
            data = list(reversed(data))
            if len(data) >= 26:
                closes = [float(r[4]) for r in data[:-1]]
        except Exception:
            closes = []

    if len(closes) >= 25 and closes[-13] > 0 and closes[-25] > 0:
        r12 = (closes[-1] / closes[-13]) - 1.0
        r24 = (closes[-1] / closes[-25]) - 1.0
        _BTC_CACHE["ts"] = now
        _BTC_CACHE["ret_12h"] = r12
        _BTC_CACHE["ret_24h"] = r24
        _BTC_CACHE["close"] = closes[-1]
        return r12, r24

    return _BTC_CACHE.get("ret_12h"), _BTC_CACHE.get("ret_24h")


def compute_efficiency_ratio(closes: pd.Series, period: int = 20) -> float:
    """Kaufman Efficiency Ratio ER(N) in [0.0, 1.0]. Higher = cleaner directional trend."""
    if closes is None or len(closes) < period + 2:
        return 0.5
    s = closes.iloc[-(period + 1):].astype(float)
    net = abs(float(s.iloc[-1]) - float(s.iloc[0]))
    path = float(s.diff().abs().iloc[1:].sum())
    if path <= 1e-12:
        return 0.0
    return float(max(0.0, min(1.0, net / path)))


def _compute_adx_series(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    tr = pd.concat(
        [high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()], axis=1
    ).max(axis=1)
    atr = tr.ewm(alpha=1.0 / period, adjust=False).mean()
    um, dm = high.diff(), -low.diff()
    pdm = pd.Series(np.where((um > dm) & (um > 0), um, 0.0), index=close.index)
    ndm = pd.Series(np.where((dm > um) & (dm > 0), dm, 0.0), index=close.index)
    pdi = 100.0 * pdm.ewm(alpha=1.0 / period, adjust=False).mean() / (atr + 1e-9)
    ndi = 100.0 * ndm.ewm(alpha=1.0 / period, adjust=False).mean() / (atr + 1e-9)
    return (100.0 * (pdi - ndi).abs() / (pdi + ndi + 1e-9)).ewm(alpha=1.0 / period, adjust=False).mean()


def get_btc_4h_context(force: bool = False) -> Dict[str, Any]:
    """Fetch cached BTC 4h trend/ADX/ER20/GC metrics (Binance Futures with OKX fallback)."""
    now = time.time()
    if not force and _BTC4_CACHE["ts"] > 0 and (now - _BTC4_CACHE["ts"]) <= _BTC_TTL_SEC:
        return _BTC4_CACHE

    ohlcv: List[Tuple[float, float, float]] = []
    try:
        url = "https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=4h&limit=220"
        req = urllib.request.Request(url, headers={"User-Agent": "8888-quant-gate/1.0"})
        rows = json.loads(urllib.request.urlopen(req, timeout=4).read().decode("utf-8"))
        if len(rows) >= 35:
            ohlcv = [(float(r[2]), float(r[3]), float(r[4])) for r in rows[:-1]]
    except Exception:
        ohlcv = []

    if len(ohlcv) < 30:
        try:
            url = "https://www.okx.com/api/v5/market/candles?instId=BTC-USDT-SWAP&bar=4H&limit=220"
            req = urllib.request.Request(url, headers={"User-Agent": "8888-quant-gate/1.0"})
            data = json.loads(urllib.request.urlopen(req, timeout=4).read().decode("utf-8")).get("data") or []
            data = list(reversed(data))
            if len(data) >= 35:
                ohlcv = [(float(r[2]), float(r[3]), float(r[4])) for r in data[:-1]]
        except Exception:
            ohlcv = []

    if len(ohlcv) >= 25:
        hs = pd.Series([x[0] for x in ohlcv], dtype=float)
        ls = pd.Series([x[1] for x in ohlcv], dtype=float)
        cs = pd.Series([x[2] for x in ohlcv], dtype=float)
        adx_s = _compute_adx_series(hs, ls, cs, period=14)
        e20_4 = float(cs.ewm(span=20, adjust=False).mean().iloc[-1])
        e50_4 = float(cs.ewm(span=50, adjust=False).mean().iloc[-1])
        e200_4 = float(cs.ewm(span=min(200, len(cs)), adjust=False).mean().iloc[-1])
        c4_now = float(cs.iloc[-1])
        _BTC4_CACHE["ts"] = now
        _BTC4_CACHE["ret_4h"] = float(c4_now / cs.iloc[-2] - 1.0) if cs.iloc[-2] > 0 else 0.0
        _BTC4_CACHE["ret_12h"] = float(c4_now / cs.iloc[-4] - 1.0) if len(cs) >= 4 and cs.iloc[-4] > 0 else 0.0
        _BTC4_CACHE["ret_24h"] = float(c4_now / cs.iloc[-7] - 1.0) if len(cs) >= 7 and cs.iloc[-7] > 0 else 0.0
        _BTC4_CACHE["adx"] = float(adx_s.iloc[-1]) if not pd.isna(adx_s.iloc[-1]) else 20.0
        _BTC4_CACHE["er20"] = compute_efficiency_ratio(cs, period=20)
        _BTC4_CACHE["btc_trend"] = 1 if c4_now > e200_4 else -1
        _BTC4_CACHE["btc_gold_cross"] = bool(e20_4 > e50_4 and c4_now > e20_4)
    return _BTC4_CACHE


def _load_mlp_models() -> Optional[Dict[str, Any]]:
    try:
        if not os.path.exists(_MLP_MODEL_PATH):
            return None
        mtime = float(os.path.getmtime(_MLP_MODEL_PATH))
        if _MLP_CACHE["payload"] is None or mtime > _MLP_CACHE["mtime"]:
            with open(_MLP_MODEL_PATH, "r", encoding="utf-8") as f:
                _MLP_CACHE["payload"] = json.load(f)
            _MLP_CACHE["mtime"] = mtime
        return _MLP_CACHE["payload"]
    except Exception:
        return None


def predict_mlp_bundle(bundle: Dict[str, Any], feat_vec: List[float]) -> Optional[float]:
    """Pure-NumPy forward pass matching PyTorch MetaMLP (Linear+BN1d+SiLU x2 -> Linear -> Sigmoid)."""
    ens = (bundle or {}).get("ensemble") or []
    if not ens:
        return None
    x = np.nan_to_num(np.array(feat_vec, dtype=np.float64), nan=0.0, posinf=5.0, neginf=-5.0)
    probs: List[float] = []
    for m in ens:
        mean = np.array(m["mean"], dtype=np.float64)
        scale_raw = np.array(m["scale"], dtype=np.float64)
        scale = np.where(scale_raw > 1e-12, scale_raw, 1.0)
        z = (x - mean) / scale
        h1 = np.dot(np.array(m["w1"], dtype=np.float64), z) + np.array(m["b1"], dtype=np.float64)
        bn1 = np.array(m["bn1_w"], dtype=np.float64) * (h1 - np.array(m["bn1_rm"], dtype=np.float64)) / np.sqrt(
            np.array(m["bn1_rv"], dtype=np.float64) + 1e-5
        ) + np.array(m["bn1_b"], dtype=np.float64)
        s1 = bn1 / (1.0 + np.exp(-np.clip(bn1, -40.0, 40.0)))
        h2 = np.dot(np.array(m["w2"], dtype=np.float64), s1) + np.array(m["b2"], dtype=np.float64)
        bn2 = np.array(m["bn2_w"], dtype=np.float64) * (h2 - np.array(m["bn2_rm"], dtype=np.float64)) / np.sqrt(
            np.array(m["bn2_rv"], dtype=np.float64) + 1e-5
        ) + np.array(m["bn2_b"], dtype=np.float64)
        s2 = bn2 / (1.0 + np.exp(-np.clip(bn2, -40.0, 40.0)))
        logit = float(np.dot(np.array(m["w3"], dtype=np.float64)[0], s2) + float(m["b3"][0]))
        probs.append(1.0 / (1.0 + math.exp(-max(-40.0, min(40.0, logit)))))
    return float(np.mean(probs)) if probs else None


def score_mlp_meta(
    df: Optional[pd.DataFrame],
    direction: str,
    cfg: Any = None,
    btc_ret12: Optional[float] = None,
    btc_ret24: Optional[float] = None,
) -> Optional[float]:
    """Compute 26-dim causal feature vector from closed bars and score win probability via NumPy MetaMLP."""
    payload = _load_mlp_models()
    if not payload or df is None or len(df) < 28:
        return None
    ex_id = str(getattr(cfg, "EXCHANGE_ID", "universal") if cfg is not None else "universal").lower()
    models = payload.get("models") or {}
    bundle = models.get(ex_id) or models.get("universal")
    if not bundle:
        return None

    closed = df.iloc[:-1] if len(df) >= 28 else df
    c_s = closed["close"].astype(float)
    h_s = closed["high"].astype(float)
    l_s = closed["low"].astype(float)
    o_s = closed["open"].astype(float) if "open" in closed.columns else c_s.shift(1).fillna(c_s)
    v_s = closed["volume"].astype(float) if "volume" in closed.columns else pd.Series(1.0, index=closed.index)

    c = float(c_s.iloc[-1])
    if c <= 0:
        return None
    e20_s = c_s.ewm(span=20, adjust=False).mean()
    e50_s = c_s.ewm(span=50, adjust=False).mean()
    e200_s = c_s.ewm(span=200, adjust=False).mean()
    tr = pd.concat([h_s - l_s, (h_s - c_s.shift(1)).abs(), (l_s - c_s.shift(1)).abs()], axis=1).max(axis=1)
    atr_s = tr.ewm(alpha=1.0 / 14.0, adjust=False).mean()
    adx_s = _compute_adx_series(h_s, l_s, c_s, period=14)
    delta = c_s.diff()
    rsi_g = delta.clip(lower=0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rsi_l = (-delta.clip(upper=0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rsi_s = (100.0 - 100.0 / (1.0 + rsi_g / (rsi_l + 1e-9))).fillna(50.0)
    bb_m = c_s.rolling(20).mean()
    bb_sd = c_s.rolling(20).std()
    bbw20_s = ((bb_m + 2.0 * bb_sd) - (bb_m - 2.0 * bb_sd)) / (c_s + 1e-9)
    bbw20_pct_s = bbw20_s.rolling(min(100, len(c_s))).rank(pct=True).fillna(0.5)
    vol_sma = v_s.rolling(20).mean()

    atr = float(atr_s.iloc[-1])
    adx = float(adx_s.iloc[-1])
    vs = float(vol_sma.iloc[-1]) if not pd.isna(vol_sma.iloc[-1]) and float(vol_sma.iloc[-1]) > 0 else 1.0
    if atr <= 0 or pd.isna(atr) or pd.isna(adx):
        return None
    er20 = compute_efficiency_ratio(c_s, period=20)
    ap = atr / c
    vol_ratio = min(5.0, float(v_s.iloc[-1]) / vs)
    bbw20 = float(bbw20_s.iloc[-1]) if not pd.isna(bbw20_s.iloc[-1]) else 0.04
    bbw20_pct = float(bbw20_pct_s.iloc[-1]) if not pd.isna(bbw20_pct_s.iloc[-1]) else 0.5
    e20, e50, e200 = float(e20_s.iloc[-1]), float(e50_s.iloc[-1]), float(e200_s.iloc[-1])
    rsi = float(rsi_s.iloc[-1])

    tf_h = _tf_to_hours(getattr(cfg, "TIMEFRAME", "4h") if cfg is not None else "4h")
    b12 = min(len(c_s) - 1, max(2, int(round(12.0 / tf_h))))
    b24 = min(len(c_s) - 1, max(4, int(round(24.0 / tf_h))))
    b72 = min(len(c_s) - 1, max(6, int(round(72.0 / tf_h))))
    r1b = float(c / float(c_s.iloc[-2]) - 1.0) if len(c_s) >= 2 and float(c_s.iloc[-2]) > 0 else 0.0
    r4b = float(c / float(c_s.iloc[-min(len(c_s), 5)]) - 1.0) if len(c_s) >= 5 else r1b
    r12 = float(c / float(c_s.iloc[-1 - b12]) - 1.0) if float(c_s.iloc[-1 - b12]) > 0 else 0.0
    r24 = float(c / float(c_s.iloc[-1 - b24]) - 1.0) if float(c_s.iloc[-1 - b24]) > 0 else 0.0
    r72 = float(c / float(c_s.iloc[-1 - b72]) - 1.0) if float(c_s.iloc[-1 - b72]) > 0 else 0.0

    btc4 = get_btc_4h_context()
    br4 = float(btc4.get("ret_4h", 0.0) or 0.0)
    br12 = float(btc_ret12) if btc_ret12 is not None else float(btc4.get("ret_12h", 0.0) or 0.0)
    br24 = float(btc_ret24) if btc_ret24 is not None else float(btc4.get("ret_24h", 0.0) or 0.0)
    b_adx = float(btc4.get("adx", 20.0) or 20.0)
    b_er = float(btc4.get("er20", 0.35) or 0.35)

    hi_l, lo_l, op_l = float(h_s.iloc[-1]), float(l_s.iloc[-1]), float(o_s.iloc[-1])
    rng = max(1e-9, hi_l - lo_l)
    body_pct = abs(c - op_l) / rng
    uwick_pct = (hi_l - max(c, op_l)) / rng
    lwick_pct = (min(c, op_l) - lo_l) / rng
    sgn = 1.0 if str(direction).lower() in ("long", "buy") else -1.0

    feats = [
        adx, er20, ap, vol_ratio,
        bbw20, bbw20_pct,
        (e20 - e50) / c * sgn, (c - e20) / atr * sgn, (c - e200) / c * sgn,
        (rsi - 50.0) / 50.0 * sgn,
        r1b * sgn, r4b * sgn, r12 * sgn, r24 * sgn, r72 * sgn,
        (r12 - br12) * sgn, (r24 - br24) * sgn,
        body_pct,
        uwick_pct if sgn > 0 else lwick_pct,
        lwick_pct if sgn > 0 else uwick_pct,
        br4 * sgn, br12 * sgn, br24 * sgn, b_adx,
        b_er, sgn,
    ]
    return predict_mlp_bundle(bundle, feats)


def evaluate_entry_meta(
    df: Optional[pd.DataFrame],
    symbol: str,
    direction: str,
    strategy_kind: str = "TREND",
    cfg: Any = None,
    btc_ret12: Optional[float] = None,
    btc_ret24: Optional[float] = None,
) -> Tuple[bool, float, str, Dict[str, Any]]:
    """
    Meta-Labeling Gate combining Cross-Sectional Relative Strength vs BTC and Kaufman ER20.

    Returns:
        (allowed, size_scale, reason, diagnostics)
    """
    d_norm = str(direction or "").lower()
    if d_norm in ("buy", "long"):
        d_norm = "long"
    elif d_norm in ("sell", "short"):
        d_norm = "short"
    else:
        return True, 1.0, "no_direction", {}

    if cfg is not None and not bool(getattr(cfg, "QUANT_META_ENABLED", True)):
        return True, 1.0, "meta_disabled", {}

    if df is None or len(df) < 26:
        return True, 1.0, "insufficient_df", {}

    # Use closed candles when df has enough rows
    closed = df.iloc[:-1] if len(df) >= 28 else df
    closes = closed["close"].astype(float)
    tf_h = _tf_to_hours(getattr(cfg, "TIMEFRAME", "1h") if cfg is not None else "1h")
    bars_12h = max(3, int(round(12.0 / tf_h)))
    bars_24h = max(6, int(round(24.0 / tf_h)))

    if len(closes) <= bars_24h:
        bars_24h = min(len(closes) - 1, bars_24h)
    if len(closes) <= bars_12h:
        bars_12h = min(len(closes) - 1, bars_12h)

    c_now = float(closes.iloc[-1])
    coin_r12 = (c_now / float(closes.iloc[-1 - bars_12h]) - 1.0) if bars_12h >= 1 and float(closes.iloc[-1 - bars_12h]) > 0 else 0.0
    coin_r24 = (c_now / float(closes.iloc[-1 - bars_24h]) - 1.0) if bars_24h >= 1 and float(closes.iloc[-1 - bars_24h]) > 0 else 0.0
    er20 = compute_efficiency_ratio(closes, period=20)

    if btc_ret12 is None or btc_ret24 is None:
        b12, b24 = get_btc_anchor_returns()
        if btc_ret12 is None:
            btc_ret12 = b12
        if btc_ret24 is None:
            btc_ret24 = b24

    rs12 = (coin_r12 - float(btc_ret12)) if btc_ret12 is not None else 0.0
    rs24 = (coin_r24 - float(btc_ret24)) if btc_ret24 is not None else 0.0

    # Relative Strength alignment score (>0 means coin outperforming in trade direction)
    rs_align24 = rs24 if d_norm == "long" else -rs24
    rs_align12 = rs12 if d_norm == "long" else -rs12

    kind_up = str(strategy_kind or "TREND").upper()
    is_mr = ("MR" in kind_up) or ("MEAN" in kind_up) or ("REVERSION" in kind_up)

    diag = {
        "er20": round(er20, 3),
        "rs12_pct": round(rs12 * 100.0, 2),
        "rs24_pct": round(rs24 * 100.0, 2),
        "rs_align24_pct": round(rs_align24 * 100.0, 2),
        "kind": kind_up,
    }

    if is_mr:
        mr_max_er = float(getattr(cfg, "QUANT_MR_MAX_ER", 0.35) if cfg is not None else 0.35)
        mr_max_rs12 = float(getattr(cfg, "QUANT_MR_MAX_ABS_RS12", 0.035) if cfg is not None else 0.035)
        if er20 > mr_max_er:
            return False, 0.0, f"MR 추세고착 차단(ER20={er20:.2f}>{mr_max_er:.2f})", diag
        # Don't fade strong relative breakout leaders (short) or flush laggards (long)
        if d_norm == "short" and rs12 > mr_max_rs12:
            return False, 0.0, f"MR 상대강도 급등숏 차단(RS12={rs12*100:+.2f}%>{mr_max_rs12*100:.1f}%)", diag
        if d_norm == "long" and rs12 < -mr_max_rs12:
            return False, 0.0, f"MR 상대약세 낙하롱 차단(RS12={rs12*100:+.2f}%<-{mr_max_rs12*100:.1f}%)", diag
        scale = 1.05 if er20 <= 0.22 else 0.90
        return True, scale, f"MR 메타통과(ER20={er20:.2f}, RS12={rs12*100:+.2f}%)", diag

    # 1.5) Anti-Chase Volatility & Over-Extension Guard (zero-leak 333-audit correlation fix)
    if bool(getattr(cfg, "QUANT_ANTI_CHASE_ENABLED", False)) if cfg is not None else False:
        _hs = closed["high"].astype(float)
        _ls = closed["low"].astype(float)
        _tr = pd.concat([_hs - _ls, (_hs - closes.shift(1)).abs(), (_ls - closes.shift(1)).abs()], axis=1).max(axis=1)
        _atr = float(_tr.ewm(alpha=1.0 / 14.0, adjust=False).mean().iloc[-1])
        _e20 = float(closes.ewm(span=20, adjust=False).mean().iloc[-1])
        _ap = (_atr / c_now) if c_now > 0 else 0.0
        _sgn = 1.0 if d_norm == "long" else -1.0
        _dist_e20 = ((c_now - _e20) / _atr * _sgn) if _atr > 0 else 0.0
        _max_ap = float(getattr(cfg, "QUANT_ANTI_CHASE_MAX_ATR_PCT", 0.042) or 0.042)
        _max_dist = float(getattr(cfg, "QUANT_ANTI_CHASE_MAX_EMA_DIST", 2.9) or 2.9)
        if _ap > _max_ap:
            return False, 0.0, f"Anti-Chase 과열변동 차단(ATR%={_ap*100:.2f}%>{_max_ap*100:.1f}%)", diag
        if _dist_e20 > _max_dist:
            return False, 0.0, f"Anti-Chase 추격이격 차단(EMA20={_dist_e20:.2f}ATR>{_max_dist:.1f})", diag

    # TREND / BREAKOUT / PULLBACK
    min_er = float(getattr(cfg, "QUANT_ER_MIN", 0.20) if cfg is not None else 0.20)
    min_rs24 = float(getattr(cfg, "QUANT_RS_MIN", -0.015) if cfg is not None else -0.015)
    if min_er > 0 and er20 < min_er:
        return False, 0.0, f"TREND 횡보노이즈 차단(ER20={er20:.2f}<{min_er:.2f})", diag
    if btc_ret24 is not None and rs_align24 < min_rs24 and rs_align12 < min_rs24:
        return False, 0.0, f"TREND 상대강도 역행 차단(RS24정렬={rs_align24*100:+.2f}%<{min_rs24*100:+.1f}%)", diag

    # 2) Pure-NumPy PyTorch MetaMLP Meta-Labeling Gate (López de Prado Triple-Barrier Probability)
    if bool(getattr(cfg, "QUANT_MLP_ENABLED", False)) if cfg is not None else False:
        mlp_prob = score_mlp_meta(df, d_norm, cfg=cfg, btc_ret12=btc_ret12, btc_ret24=btc_ret24)
        mlp_thresh = float(getattr(cfg, "QUANT_MLP_THRESHOLD", 0.50) or 0.50)
        if mlp_prob is not None:
            diag["mlp_prob"] = round(mlp_prob, 4)
            if mlp_prob < mlp_thresh:
                return False, 0.0, f"DL MLP 메타필터 차단(p={mlp_prob:.3f}<{mlp_thresh:.2f})", diag
            scale = min(1.35, max(0.70, 0.70 + (mlp_prob - mlp_thresh) * 2.5))
            return True, scale, f"DL MLP 통과(p={mlp_prob:.3f}, ER20={er20:.2f}, RS24={rs_align24*100:+.2f}%, x{scale:.2f})", diag

    # Carver/Meta-Labeling fallback size multiplier [0.80, 1.20]
    scale = 1.0
    if rs_align24 >= 0.015 and er20 >= 0.30:
        scale = 1.15
    elif rs_align24 >= 0.005 and er20 >= 0.24:
        scale = 1.05
    elif rs_align24 < 0.0:
        scale = 0.85
    return True, scale, f"TREND 메타통과(ER20={er20:.2f}, RS24정렬={rs_align24*100:+.2f}%, x{scale:.2f})", diag


def compute_carver_margin(
    equity_usdt: float,
    risk_pct: float,
    sl_pct: float,
    leverage: float,
    min_notional: float = 5.0,
    max_margin_frac: float = 0.28,
    meta_scale: float = 1.0,
    exchange_id: str = "binance",
) -> Tuple[float, str]:
    """
    Robert Carver Volatility-Targeted Sizing:
        margin = (equity * risk_pct * meta_scale) / (sl_pct * leverage)
    Clamped safely to [exchange_min_margin, equity * max_margin_frac].
    """
    eq = max(0.0, float(equity_usdt or 0.0))
    rp = max(0.002, min(0.05, float(risk_pct or 0.013)))
    sl = max(0.005, min(0.08, float(sl_pct or 0.02)))
    lev = max(1.0, float(leverage or 3.0))
    ms = max(0.70, min(1.35, float(meta_scale or 1.0)))
    mf = max(0.10, min(0.45, float(max_margin_frac or 0.28)))

    raw_margin = (eq * rp * ms) / (sl * lev)
    cap_margin = eq * mf
    is_bn = str(exchange_id or "").lower() == "binance"
    min_not = max(float(min_notional or 5.0), 5.0 if is_bn else 3.0)
    floor_margin = max(1.0, (min_not * 1.12) / lev)

    # Never exceed 45% of available equity even on floor
    if eq > 0 and floor_margin > eq * 0.45:
        floor_margin = max(1.0, eq * 0.40)
    margin = max(floor_margin, min(raw_margin, cap_margin if cap_margin >= floor_margin else floor_margin))
    margin = round(margin, 2)
    note = f"Carver(rp={rp*100:.2f}%,sl={sl*100:.2f}%,x{ms:.2f}->${margin:.2f})"
    return margin, note


def compute_signal_sl_pct(sig: Any, cfg: Any, profile: Optional[Dict[str, Any]] = None) -> float:
    """Compute effective SL distance ratio for Carver ATR volatility targeting."""
    close = float(getattr(sig, "close", 0.0) or 0.0)
    sl_px = float(getattr(sig, "sl_price", 0.0) or 0.0)
    sw_sl = float(getattr(sig, "swing_sl_price", 0.0) or 0.0)
    atr = float(getattr(sig, "atr", 0.0) or 0.0)
    sl_pct = 0.0
    if close > 0 and sl_px > 0 and abs(close - sl_px) / close > 0.002:
        sl_pct = abs(close - sl_px) / close
    elif close > 0 and sw_sl > 0 and abs(close - sw_sl) / close > 0.002:
        sl_pct = abs(close - sw_sl) / close
    elif close > 0 and atr > 0:
        k = float((profile or {}).get("SIZING_K", getattr(cfg, "SIZING_K", 2.2) or 2.2))
        sl_pct = (k * atr) / close
    else:
        sl_pct = float(getattr(cfg, "STOP_LOSS_PCT", 0.02) or 0.02)
    floor_pct = float((profile or {}).get("DBB_MIN_SL_PCT", getattr(cfg, "MIN_SL_PCT", getattr(cfg, "DBB_MIN_SL_PCT", 0.008)) or 0.008))
    cap_pct = float(getattr(cfg, "DYNAMIC_SL_CAP_PCT", 0.05) or 0.05)
    return max(floor_pct, min(cap_pct if cap_pct >= floor_pct else 0.05, sl_pct))


def apply_router_post_guards(
    sig: Any,
    df: Optional[pd.DataFrame],
    symbol: str,
    cfg: Any,
    detector_regime: str = "",
    detector_detail: str = "",
    bear_regime_key: str = "BEAR",
) -> Any:
    """Unified M80 pivot guard + Bear-Long guard + Cross-Sectional RS/ER20 Meta-Labeling gate."""
    from dataclasses import replace

    d_sig = str(getattr(sig, "direction", "none") or "none").lower()
    if d_sig not in ("long", "short"):
        return sig

    # 1) Read fresh fleet_guard_state.json for M80 SURGE_BULL / CRASH_BEAR
    intra_reg = "NORMAL"
    btc_1h_pct = 0.0
    try:
        import os as _os
        _fg_p = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "data", "fleet_guard_state.json")
        if _os.path.exists(_fg_p):
            with open(_fg_p, "r", encoding="utf-8") as _f:
                _fg = json.load(_f)
            _now_t = time.time()
            if (_now_t - float(_fg.get("updated_ts") or 0.0)) <= 300 and float(_fg.get("override_until_ts") or _fg.get("freeze_until_ts") or 0.0) > _now_t:
                intra_reg = str(_fg.get("intraday_regime") or "NORMAL")
                btc_1h_pct = float(_fg.get("btc_ret_1h_pct") or 0.0)
    except Exception:
        intra_reg = "NORMAL"

    def _block(msg: str) -> Any:
        try:
            return replace(sig, direction="none", strength=0, ema_ok=False, bb_ok=False, macd_ok=False, reason=msg)
        except Exception:
            sig.direction = "none"
            sig.strength = 0
            sig.reason = msg
            return sig

    if intra_reg == "SURGE_BULL" and d_sig == "short":
        return _block(f"[M80 급등피벗 숏 차단 1h {btc_1h_pct:+.2f}%] {getattr(sig, 'reason', '')}")
    if intra_reg == "CRASH_BEAR" and d_sig == "long":
        return _block(f"[M80 급락피벗 롱 차단 1h {btc_1h_pct:+.2f}%] {getattr(sig, 'reason', '')}")

    _gc_mode = str(getattr(cfg, "BTC_GOLDEN_CROSS_MODE", "none") or "none").lower()
    _sig_gc = bool(getattr(sig, "_btc_gold_cross", False)) or "GC" in str(getattr(sig, "reason", ""))
    if not _sig_gc and _gc_mode in ("gc_long", "gc_dual"):
        _sig_gc = bool(_BTC4_CACHE.get("btc_gold_cross", False))
    _gc_authorized = bool(_gc_mode in ("gc_long", "gc_dual") and _sig_gc)
    if (
        bool(getattr(cfg, "BLOCK_COUNTER_TREND_LONG_IN_BEAR", False))
        and str(detector_regime) == str(bear_regime_key)
        and d_sig == "long"
        and not _gc_authorized
    ):
        return _block(f"[BEAR 역추세 롱 차단({detector_detail})] {getattr(sig, 'reason', '')}")

    if (
        bool(getattr(cfg, "BLOCK_COUNTER_TREND_SHORT_IN_BULL", False))
        and str(detector_regime) == "BULL"
        and d_sig == "short"
    ):
        return _block(f"[BULL 역추세 숏 차단({detector_detail})] {getattr(sig, 'reason', '')}")

    if bool(getattr(cfg, "QUANT_BTC_4H_MACRO_GATE", False)):
        _btc4_ctx = get_btc_4h_context()
        _bt4 = int(_btc4_ctx.get("btc_trend", 0) or 0)
        if _bt4 < 0 and d_sig == "long" and not _gc_authorized:
            return _block(f"[BTC4h Macro] EMA200 하락국면 롱 차단 | {getattr(sig, 'reason', '')}")
        if _bt4 > 0 and d_sig == "short":
            return _block(f"[BTC4h Macro] EMA200 상승국면 숏 차단 | {getattr(sig, 'reason', '')}")

    # 2) Cross-Sectional RS vs BTC + Kaufman ER20 Meta-Labeling Gate
    strat_kind = str(getattr(sig, "strategy_type", "") or getattr(sig, "regime", "") or getattr(cfg, "STRATEGY_NAME", "TREND"))
    ok_meta, scale, meta_rsn, _diag = evaluate_entry_meta(df, symbol, d_sig, strategy_kind=strat_kind, cfg=cfg)
    if not ok_meta:
        return _block(f"[QUANT META] {meta_rsn} | {getattr(sig, 'reason', '')}")

    try:
        setattr(sig, "meta_scale", float(scale))
        if hasattr(sig, "reason") and isinstance(sig.reason, str):
            sig.reason = f"{sig.reason} | {meta_rsn}"
    except Exception:
        pass
    return sig


