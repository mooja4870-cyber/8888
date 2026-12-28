#!/usr/bin/env python3
"""
8888 — Aegis V11.5 Four-Season Long-Term Survival & Maintenance Auditor (`core/profitability_phase4_auditor.py`)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Implements Boss's 4-pillar long-term bot maintenance + 7 critical completeness upgrades:
  - M51: ATR Cycle Percentile + Yang-Zhang Vol-of-Vol + Hurst/ER + Macro/Options Expiry/Spread Shock Guard (→ R30)
  - M52: Multi-Week Range Breakout Baseline Reset + 48h Profit Harvesting Protection + Re-anchoring (→ R31)
  - M53: Mechanical Profit Vault + Physical Internal Wallet Sweep (`WITHDRAWN_TOTAL_USDT` Peak-MDD Exempt) (→ R32)
  - M54: 4-Season Market Weather Funding/Long-Short/Time-in-Cash Selectivity Switcher (→ R33)
  - M55: Monthly Profit Goal Scorecard & Rolling 30d Winner/Loser Meta-Rebalancer (→ R34)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import calendar
import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from core.profitability_phase1_auditor import (
    _atomic_write_json,
    _bot_exchange,
    _load_json,
    _parse_dt,
    _safe_float,
    fetch_bulk_market_tickers,
    fetch_cached_klines,
    load_paired_trades,
)
from core.profitability_phase2_auditor import fetch_bulk_funding_rates
from watchdog_common import BASE_8888, BASE_PROJECT

FOUR_SEASON_STATE_FILE = os.path.join(BASE_8888, "data", "four_season_state.json")
LIVE_BALANCES_FILE = os.path.join(BASE_8888, "data", "live_balances.json")
STRATEGY_BASELINES_FILE = os.path.join(BASE_8888, "strategy_baselines.json")

# Official high-impact US macro binary events (UTC: FOMC rate/minutes, CPI, NFP, Core PCE)
_MACRO_EVENTS_UTC: List[Tuple[str, str]] = [
    ("2026-12-04 13:30", "US_NFP"),
    ("2026-12-10 13:30", "US_CPI"),
    ("2026-12-16 19:00", "FOMC"),
    ("2026-12-23 13:30", "US_PCE"),
    ("2027-01-06 19:00", "FOMC_MIN"),
    ("2027-01-08 13:30", "US_NFP"),
    ("2027-01-13 13:30", "US_CPI"),
    ("2027-01-27 19:00", "FOMC"),
    ("2027-01-29 13:30", "US_PCE"),
    ("2027-02-05 13:30", "US_NFP"),
    ("2027-02-10 13:30", "US_CPI"),
    ("2027-02-17 19:00", "FOMC_MIN"),
    ("2027-02-26 13:30", "US_PCE"),
    ("2027-03-05 13:30", "US_NFP"),
    ("2027-03-10 13:30", "US_CPI"),
    ("2027-03-17 18:00", "FOMC"),
    ("2027-03-26 12:30", "US_PCE"),
    ("2027-04-02 12:30", "US_NFP"),
    ("2027-04-13 12:30", "US_CPI"),
    ("2027-04-28 18:00", "FOMC"),
    ("2027-05-07 12:30", "US_NFP"),
    ("2027-05-12 12:30", "US_CPI"),
    ("2027-06-04 12:30", "US_NFP"),
    ("2027-06-10 12:30", "US_CPI"),
    ("2027-06-16 18:00", "FOMC"),
]

SEASON_LABELS_KR: Dict[str, str] = {
    "SPRING_RECOVERY": "🌱 봄 (회복·상승초입)",
    "SUMMER_BULL": "☀️ 여름 (강세·펀딩과열 롱우위)",
    "AUTUMN_CHOP": "🍂 가을 (횡보·저변동 박스권)",
    "WINTER_BEAR": "❄️ 겨울 (하락·고변동 현금방어)",
}

_MR_OR_FUSION_BOTS = {"8404", "8406"}


def _fetch_btc_bars(interval: str, limit: int, budget_box: List[int]) -> List[Dict[str, float]]:
    bars = fetch_cached_klines("binance", "BTC/USDT:USDT", interval=interval, limit=limit, budget_box=budget_box)
    if not bars or len(bars) < 30:
        bars = fetch_cached_klines("okx", "BTC/USDT:USDT", interval=interval, limit=limit, budget_box=budget_box)
    return bars or []


def _last_friday_of_month_utc(year: int, month: int) -> datetime:
    last_day = calendar.monthrange(year, month)[1]
    for day in range(last_day, 0, -1):
        dt = datetime(year, month, day, 8, 0, tzinfo=timezone.utc)
        if dt.weekday() == 4:  # Friday 08:00 UTC (Deribit/OKX/Binance options expiry)
            return dt
    return datetime(year, month, last_day, 8, 0, tzinfo=timezone.utc)


def _check_macro_event_window(now_utc: Optional[datetime] = None) -> Tuple[bool, Optional[str]]:
    now = now_utc or datetime.now(timezone.utc)
    # 1) Fixed macro release schedule (FOMC, FOMC Minutes, CPI, NFP, PCE)
    for dt_str, name in _MACRO_EVENTS_UTC:
        try:
            ev_dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        diff_min = (now - ev_dt).total_seconds() / 60.0
        if -30.0 <= diff_min <= 30.0:
            return True, f"{name}({dt_str}Z)"

    # 2) Monthly / Quarterly BTC Options Expiry (last Friday of month 08:00 UTC +-30m)
    opt_dt = _last_friday_of_month_utc(now.year, now.month)
    opt_diff = (now - opt_dt).total_seconds() / 60.0
    if -30.0 <= opt_diff <= 30.0:
        tag = "QUARTERLY_OPTIONS_EXPIRY" if now.month in (3, 6, 9, 12) else "MONTHLY_OPTIONS_EXPIRY"
        return True, f"{tag}({opt_dt.strftime('%Y-%m-%d %H:%MZ')})"

    return False, None


def _check_live_spread_shock() -> Tuple[bool, float]:
    """Detect sudden orderbook spread widening across top liquid perp pairs (>=25 bps median)."""
    try:
        tk = fetch_bulk_market_tickers(ttl_sec=180) or {}
        bin_tk = tk.get("binance") or {}
        majors = ("BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT", "XRP/USDT:USDT", "DOGE/USDT:USDT", "BNB/USDT:USDT")
        spreads: List[float] = []
        for s in majors:
            row = bin_tk.get(s) or {}
            sp = _safe_float(row.get("spread_bps"), 0.0)
            if sp > 0:
                spreads.append(sp)
        if len(spreads) >= 3:
            med = round(float(np.median(spreads)), 2)
            return (med >= 25.0), med
    except Exception:
        pass
    return False, 0.0


def _compute_hurst_exponent(closes: np.ndarray) -> float:
    if len(closes) < 70:
        return 0.50
    rets = np.diff(np.log(np.maximum(closes, 1e-9)))
    lags = [8, 16, 32, 64]
    rs_vals = []
    valid_lags = []
    for lag in lags:
        n_chunks = len(rets) // lag
        if n_chunks < 2:
            continue
        chunk_rs = []
        for i in range(n_chunks):
            sub = rets[i * lag : (i + 1) * lag]
            std = float(np.std(sub))
            if std <= 1e-12:
                continue
            dev = np.cumsum(sub - np.mean(sub))
            rng = float(np.max(dev) - np.min(dev))
            chunk_rs.append(rng / std)
        if chunk_rs:
            rs_vals.append(math.log(max(float(np.mean(chunk_rs)), 1e-9)))
            valid_lags.append(math.log(float(lag)))
    if len(valid_lags) < 2:
        return 0.50
    slope = float(np.polyfit(valid_lags, rs_vals, 1)[0])
    return round(min(0.95, max(0.05, slope)), 3)


def _compute_efficiency_ratio(closes: np.ndarray, period: int = 14) -> float:
    if len(closes) < period + 2:
        return 0.30
    sub = closes[-(period + 1) :]
    net = abs(float(sub[-1] - sub[0]))
    path = float(np.sum(np.abs(np.diff(sub))))
    if path <= 1e-12:
        return 0.0
    return round(min(1.0, max(0.0, net / path)), 3)


def _compute_yang_zhang_vol_series(bars: List[Dict[str, float]], window: int = 20) -> List[float]:
    if len(bars) < window + 5:
        return []
    o = np.array([max(_safe_float(b.get("open")), 1e-9) for b in bars], dtype=float)
    h = np.array([max(_safe_float(b.get("high")), 1e-9) for b in bars], dtype=float)
    l = np.array([max(_safe_float(b.get("low")), 1e-9) for b in bars], dtype=float)
    c = np.array([max(_safe_float(b.get("close")), 1e-9) for b in bars], dtype=float)

    prev_c = np.roll(c, 1)
    prev_c[0] = o[0]
    log_oc = np.log(o / prev_c)
    log_co = np.log(c / o)
    log_cc = np.log(c / prev_c)
    log_ho = np.log(h / o)
    log_lo = np.log(l / o)
    rs = log_ho * (log_ho - log_co) + log_lo * (log_lo - log_co)

    k = 0.34 / (1.34 + (window + 1.0) / max(window - 1.0, 1.0))
    out: List[float] = []
    for i in range(window, len(bars)):
        s_oc = float(np.var(log_oc[i - window : i], ddof=1))
        s_cc = float(np.var(log_cc[i - window : i], ddof=1))
        s_rs = float(np.mean(rs[i - window : i]))
        yz_var = max(0.0, s_oc + k * s_cc + (1.0 - k) * s_rs)
        out.append(math.sqrt(yz_var) * 100.0)
    return out


def _compute_ema(values: List[float], period: int) -> float:
    if not values:
        return 0.0
    alpha = 2.0 / (period + 1.0)
    ema = values[0]
    for v in values[1:]:
        ema = alpha * v + (1.0 - alpha) * ema
    return ema


def _compute_adx_14(bars: List[Dict[str, float]], n: int = 14) -> float:
    if len(bars) < n * 2 + 2:
        return 20.0
    h = np.array([_safe_float(b.get("high")) for b in bars], dtype=float)
    l = np.array([_safe_float(b.get("low")) for b in bars], dtype=float)
    c = np.array([_safe_float(b.get("close")) for b in bars], dtype=float)
    up = np.diff(h, prepend=h[0])
    dn = -np.diff(l, prepend=l[0])
    plus = np.where((up > dn) & (up > 0), up, 0.0)
    minus = np.where((dn > up) & (dn > 0), dn, 0.0)
    prev_c = np.roll(c, 1)
    prev_c[0] = c[0]
    tr = np.maximum.reduce([h - l, np.abs(h - prev_c), np.abs(l - prev_c)])

    alpha = 1.0 / n
    atr = np.zeros_like(tr)
    pdi_raw = np.zeros_like(tr)
    mdi_raw = np.zeros_like(tr)
    atr[0] = tr[0]
    for i in range(1, len(tr)):
        atr[i] = alpha * tr[i] + (1.0 - alpha) * atr[i - 1]
        pdi_raw[i] = alpha * plus[i] + (1.0 - alpha) * pdi_raw[i - 1]
        mdi_raw[i] = alpha * minus[i] + (1.0 - alpha) * mdi_raw[i - 1]

    safe_atr = np.where(atr > 1e-12, atr, 1e-12)
    pdi = 100.0 * pdi_raw / safe_atr
    mdi = 100.0 * mdi_raw / safe_atr
    denom = np.where((pdi + mdi) > 1e-12, pdi + mdi, 1e-12)
    dx = 100.0 * np.abs(pdi - mdi) / denom
    adx = dx[0]
    for i in range(1, len(dx)):
        adx = alpha * dx[i] + (1.0 - alpha) * adx
    return round(float(adx), 2)


# ── [M51] Volatility Cycle Percentile + Vol-of-Vol + Hurst/ER + Macro/Spread Shock ─
def audit_volatility_and_hurst_regime(
    bots: List[str],
    state_doc: Dict[str, Any],
    budget_box: List[int],
) -> Dict[str, Any]:
    """[M51] Classify volatility cycle across all 9 bots including asymmetric TP/SL & options expiry."""
    bars_4h = _fetch_btc_bars("4h", 240, budget_box)
    closed = bars_4h[:-1] if len(bars_4h) > 30 else bars_4h
    alerts: List[Dict[str, Any]] = []

    atr_pct_rank = 50.0
    natr_pct = 1.0
    yz_vol_pct = 1.0
    vol_of_vol = 0.0
    hurst = 0.50
    er = 0.30

    if len(closed) >= 40:
        h = np.array([_safe_float(b.get("high")) for b in closed], dtype=float)
        l = np.array([_safe_float(b.get("low")) for b in closed], dtype=float)
        c = np.array([max(_safe_float(b.get("close")), 1e-9) for b in closed], dtype=float)
        prev_c = np.roll(c, 1)
        prev_c[0] = c[0]
        tr = np.maximum.reduce([h - l, np.abs(h - prev_c), np.abs(l - prev_c)])
        natr_series = []
        atr_val = float(np.mean(tr[:14]))
        alpha = 1.0 / 14.0
        for i in range(len(tr)):
            atr_val = alpha * tr[i] + (1.0 - alpha) * atr_val
            if i >= 14:
                natr_series.append((atr_val / c[i]) * 100.0)
        if natr_series:
            natr_pct = round(natr_series[-1], 3)
            hist_window = natr_series[-200:]
            below = sum(1 for x in hist_window if x <= natr_series[-1])
            atr_pct_rank = round((below / max(len(hist_window), 1)) * 100.0, 1)

        yz_series = _compute_yang_zhang_vol_series(closed, window=20)
        if yz_series:
            yz_vol_pct = round(yz_series[-1], 3)
            if len(yz_series) >= 10:
                recent_yz = yz_series[-10:]
                mu_yz = float(np.mean(recent_yz))
                if mu_yz > 1e-9:
                    vol_of_vol = round(float(np.std(recent_yz)) / mu_yz, 3)

        hurst = _compute_hurst_exponent(c)
        er = _compute_efficiency_ratio(c, period=14)

    macro_active, macro_name = _check_macro_event_window()
    spread_shock, med_spread_bps = _check_live_spread_shock()

    prev_vol_regime = str(state_doc.get("vol_regime") or "NORMAL")
    if spread_shock:
        vol_regime = "HIGH_EXPLOSION"
        macro_name = macro_name or f"SPREAD_SHOCK({med_spread_bps:.1f}bps)"
    elif prev_vol_regime == "HIGH_EXPLOSION":
        vol_regime = "HIGH_EXPLOSION" if (atr_pct_rank >= 72.0 or vol_of_vol >= 0.35) else "NORMAL"
    elif prev_vol_regime == "ULTRA_LOW":
        vol_regime = "ULTRA_LOW" if (atr_pct_rank <= 32.0 and er <= 0.35) else "NORMAL"
    else:
        if atr_pct_rank >= 85.0 or vol_of_vol >= 0.45:
            vol_regime = "HIGH_EXPLOSION"
        elif atr_pct_rank <= 22.0 and er <= 0.25:
            vol_regime = "ULTRA_LOW"
        else:
            vol_regime = "NORMAL"

    state_doc["vol_regime"] = vol_regime

    if macro_active and macro_name:
        alerts.append({
            "bot_id": "8888",
            "key": "season_macro_window",
            "severity": "INFO",
            "title": f"M51 거시 이벤트 경계 구간 진입 ({macro_name})",
            "details": (
                f"주요 거시지표/옵션만기 전후 60분 휩쏘 주의 구간({macro_name}) · "
                f"BTC 4h ATR백분위={atr_pct_rank:.1f}% · 스프레드={med_spread_bps:.1f}bps (설정 강제변경·재기동 유예)"
            ),
            "recommendation": "일시적 60분 이벤트 구간은 단발성 SL/TP 변경·재기동 없이 모니터링 유지",
            "meta": {"macro_name": macro_name, "atr_pct_rank": atr_pct_rank},
        })

    per_bot: Dict[str, Any] = {}
    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue
        cfg = _load_json(os.path.join(bdir, "config.json"), {}) or {}
        cur_mode = str(cfg.get("VOL_REGIME_MODE") or "NORMAL")
        per_bot[bid] = {
            "vol_regime_target": vol_regime,
            "vol_regime_current": cur_mode,
            "atr_pct_rank": atr_pct_rank,
            "hurst": hurst,
            "er": er,
        }
        if cur_mode != vol_regime:
            alerts.append({
                "bot_id": bid,
                "key": "season_vol_spacing",
                "severity": "WARN" if vol_regime in ("HIGH_EXPLOSION", "MACRO_EVENT") else "INFO",
                "title": f"M51 변동성 주기·비대칭 TP/SL 보정 ({cur_mode}→{vol_regime})",
                "details": (
                    f"BTC 4h ATR백분위={atr_pct_rank:.1f}% (NATR={natr_pct:.2f}%) | "
                    f"YZ={yz_vol_pct:.2f}% (VoV={vol_of_vol:.2f}) | Hurst={hurst:.2f}, ER={er:.2f} | "
                    f"주요종목스프레드={med_spread_bps:.1f}bps"
                    + (f" | 이벤트={macro_name}" if macro_name else "")
                ),
                "recommendation": "R30 전 9개 봇 비대칭 변동성 간격·TP/SL 적응 연동",
                "meta": {
                    "vol_regime": vol_regime,
                    "atr_pct_rank": atr_pct_rank,
                    "vol_of_vol": vol_of_vol,
                    "hurst": hurst,
                    "er": er,
                    "macro_name": macro_name,
                },
            })

    return {
        "vol_regime": vol_regime,
        "atr_pct_rank": atr_pct_rank,
        "natr_pct": natr_pct,
        "yz_vol_pct": yz_vol_pct,
        "vol_of_vol": vol_of_vol,
        "hurst": hurst,
        "er": er,
        "med_spread_bps": med_spread_bps,
        "macro_event_active": macro_active,
        "macro_event_name": macro_name,
        "per_bot": per_bot,
        "alerts": alerts,
    }


# ── [M52] Multi-Week Range Breakout & Regime Level-Up Baseline Reset + Harvest ──────
def audit_range_breakout_baseline_reset(
    bots: List[str],
    btc_1d_bars: List[Dict[str, float]],
    state_doc: Dict[str, Any],
) -> Dict[str, Any]:
    """[M52] Detect 60-day structural range breakout → 48h active BE harvest + baseline re-anchoring."""
    alerts: List[Dict[str, Any]] = []
    if len(btc_1d_bars) < 65:
        return {"status": "insufficient_bars", "breakout_dir": None, "alerts": alerts}

    closed = btc_1d_bars[:-1]
    prev_window = closed[-62:-2]
    last2 = closed[-2:]
    range_high = max(_safe_float(b.get("high")) for b in prev_window)
    range_low = min(_safe_float(b.get("low")) for b in prev_window if _safe_float(b.get("low")) > 0)
    c_prev = _safe_float(last2[0].get("close"))
    c_last = _safe_float(last2[1].get("close"))

    anchor_px = _safe_float(state_doc.get("anchor_btc_price"), 0.0)
    if anchor_px <= 0 and c_last > 0:
        state_doc["anchor_btc_price"] = round(c_last, 2)
        state_doc["anchor_set_ts"] = time.time()
        anchor_px = c_last

    last_reset_ts = _safe_float(state_doc.get("last_range_reset_ts"), 0.0)
    cooldown_ok = (time.time() - last_reset_ts) >= 14 * 86400

    breakout_dir: Optional[str] = None
    pct_from_anchor = ((c_last - anchor_px) / anchor_px * 100.0) if anchor_px > 0 else 0.0
    if c_last > 0 and range_high > 0 and range_low > 0:
        if c_prev > range_high and c_last > range_high and abs(pct_from_anchor) >= 8.0:
            breakout_dir = "UP_LEVELUP"
        elif c_prev < range_low and c_last < range_low and abs(pct_from_anchor) >= 8.0:
            breakout_dir = "DOWN_BREAKDOWN"
        elif abs(pct_from_anchor) >= 18.0:
            breakout_dir = "UP_LEVELUP" if pct_from_anchor > 0 else "DOWN_BREAKDOWN"

    if breakout_dir and cooldown_ok:
        alerts.append({
            "bot_id": "8888",
            "key": "season_range_breakout_reset",
            "severity": "WARN",
            "title": f"M52 장기 박스권 이탈 감지 ({breakout_dir}: BTC ${c_last:,.0f})",
            "details": (
                f"BTC 60일 박스권(${range_low:,.0f}~${range_high:,.0f}) 2연속 일봉 돌파 | "
                f"기준가 대비 {pct_from_anchor:+.1f}% 이동 → 48h 보유수익 확정(BE 25% 조임)·기준선 재앵커링·수익이체"
            ),
            "recommendation": "R31 실수익 확정 보호·베이스라인 리셋 연동",
            "meta": {
                "direction": breakout_dir,
                "btc_price": round(c_last, 2),
                "range_high": round(range_high, 2),
                "range_low": round(range_low, 2),
                "pct_from_anchor": round(pct_from_anchor, 2),
                "harvest_protect_hours": 48,
            },
        })

    return {
        "btc_price": round(c_last, 2),
        "anchor_btc_price": round(anchor_px, 2),
        "range_60d_high": round(range_high, 2),
        "range_60d_low": round(range_low, 2),
        "pct_from_anchor": round(pct_from_anchor, 2),
        "breakout_dir": breakout_dir,
        "alerts": alerts,
    }


# ── [M53] Mechanical Profit Vault + Physical Internal Wallet Sweep ──────────────────
def audit_profit_harvest_vault(
    bots: List[str],
    state_doc: Dict[str, Any],
    force_harvest: bool = False,
) -> Dict[str, Any]:
    """[M53] Harvest 40% net gains, trigger physical Funding/Spot sweep when flat, and protect Peak-MDD."""
    live_doc = _load_json(LIVE_BALANCES_FILE, {}) or {}
    live_map = live_doc.get("bots") if isinstance(live_doc.get("bots"), dict) else {}
    baselines_doc = _load_json(STRATEGY_BASELINES_FILE, {}) or {}
    bl_bots = baselines_doc.get("bots") if isinstance(baselines_doc.get("bots"), dict) else {}

    harvest_state = state_doc.setdefault("harvest_state", {})
    withdrawn_map = state_doc.setdefault("withdrawn_by_bot", {})
    perm_map = state_doc.setdefault("sweep_perm_status", {})
    now_dt = datetime.now()
    cur_ym = now_dt.strftime("%Y-%m")

    per_bot: Dict[str, Any] = {}
    alerts: List[Dict[str, Any]] = []
    total_reserved = 0.0
    total_withdrawn = 0.0

    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue
        cfg = _load_json(os.path.join(bdir, "config.json"), {}) or {}
        stats = _load_json(os.path.join(bdir, "data", "stats.json"), {}) or {}
        act = _load_json(os.path.join(bdir, "data", "active_positions.json"), {}) or {}
        is_flat = not (isinstance(act, dict) and len(act) > 0)

        seed = _safe_float(stats.get("seed_money"), 0.0)
        if seed <= 0:
            seed = _safe_float((bl_bots.get(bid) or {}).get("seed_money"), 10.0)
        if seed <= 0:
            seed = 10.0

        live_bal = _safe_float(live_map.get(bid), 0.0)
        if live_bal <= 0:
            live_bal = _safe_float(stats.get("current_balance"), 0.0)

        exch = _bot_exchange(bid, cfg)
        min_seed_floor = max(round(seed * 0.85, 2), 8.0 if exch == "binance" else 7.5)
        cur_reserve = max(0.0, round(_safe_float(cfg.get("PROFIT_RESERVE_USDT"), 0.0), 2))
        withdrawn_total = max(
            _safe_float(cfg.get("WITHDRAWN_TOTAL_USDT"), 0.0),
            _safe_float(stats.get("withdrawn_total_usdt"), 0.0),
            _safe_float(withdrawn_map.get(bid), 0.0),
        )
        withdrawn_total = round(withdrawn_total, 2)
        withdrawn_map[bid] = withdrawn_total

        ratio = min(0.50, max(0.30, _safe_float(cfg.get("PROFIT_HARVEST_RATIO"), 0.40)))
        auto_sweep = bool(cfg.get("AUTO_WALLET_SWEEP", True))
        min_sweep_step = 1.00 if exch == "binance" else 0.50

        lifetime_equity = round((live_bal + withdrawn_total), 2) if live_bal > 0 else round(seed + withdrawn_total, 2)
        bstate = harvest_state.setdefault(bid, {"watermark": seed, "last_month": ""})
        watermark = max(seed, _safe_float(bstate.get("watermark"), seed))
        max_allowed_reserve = max(0.0, round(live_bal - min_seed_floor, 2)) if live_bal > 0 else cur_reserve

        # Physical manual withdrawal reconciliation only if NOT already accounted in withdrawn_total
        if live_bal > 0 and cur_reserve > max_allowed_reserve + 0.25 and live_bal < seed * 0.90:
            reconciled = max_allowed_reserve
            alerts.append({
                "bot_id": bid,
                "key": "season_profit_harvest",
                "severity": "INFO",
                "title": f"M53 수익 금고 실잔고 재정렬 (${cur_reserve:.2f}→${reconciled:.2f})",
                "details": f"실잔고(${live_bal:.2f})·최소운용시드(${min_seed_floor:.2f}) 기준 금고 상한 재정렬",
                "recommendation": "R32 금고 상한 동기화",
                "meta": {
                    "target_reserve": reconciled,
                    "new_watermark": round(max(seed, lifetime_equity), 2),
                    "cur_ym": cur_ym,
                    "live_bal": live_bal,
                    "seed": seed,
                    "exch": exch,
                    "min_seed_floor": min_seed_floor,
                    "auto_sweep": False,
                    "reconcile": True,
                },
            })
            total_reserved += reconciled
            total_withdrawn += withdrawn_total
            per_bot[bid] = {
                "seed": round(seed, 2),
                "live_bal": round(live_bal, 2),
                "reserve_usdt": reconciled,
                "withdrawn_usdt": withdrawn_total,
                "effective_seed": round(max(min(live_bal, min_seed_floor), live_bal - reconciled), 2),
                "principal_recovered_pct": round(((reconciled + withdrawn_total) / seed) * 100.0, 1) if seed > 0 else 0.0,
            }
            continue

        total_reserved += cur_reserve
        total_withdrawn += withdrawn_total

        unharvested = round(lifetime_equity - watermark, 2) if live_bal > 0 else 0.0
        monthly_due = (bstate.get("last_month") != cur_ym) and (unharvested >= 0.50)
        threshold_due = unharvested >= max(1.50, round(seed * 0.15, 2))

        eff_seed = round(max(min(live_bal, min_seed_floor), live_bal - cur_reserve), 2) if live_bal > 0 else round(seed, 2)
        total_locked = round(cur_reserve + withdrawn_total, 2)
        rec_pct = round((total_locked / seed) * 100.0, 1) if seed > 0 else 0.0
        per_bot[bid] = {
            "seed": round(seed, 2),
            "live_bal": round(live_bal, 2),
            "reserve_usdt": cur_reserve,
            "withdrawn_usdt": withdrawn_total,
            "effective_seed": eff_seed,
            "unharvested_profit": max(0.0, unharvested),
            "principal_recovered_pct": rec_pct,
            "sweep_perm": perm_map.get(bid, "ready"),
        }

        new_harvest_needed = (monthly_due or threshold_due or force_harvest) and (unharvested >= 0.50)
        delta = round(unharvested * ratio, 2) if new_harvest_needed else 0.0
        target_reserve = min(round(cur_reserve + delta, 2), max_allowed_reserve)
        reserve_growth = target_reserve >= cur_reserve + 0.10

        # Check if existing OR newly harvested reserve can be swept physically while flat
        pending_sweep_amt = round(min(target_reserve, max_allowed_reserve), 2)
        sweep_ready = (
            auto_sweep
            and is_flat
            and pending_sweep_amt >= min_sweep_step
            and perm_map.get(bid) != "permission_needed"
        )

        if reserve_growth or sweep_ready:
            new_tot_locked = round(target_reserve + withdrawn_total, 2)
            new_rec_pct = round((new_tot_locked / seed) * 100.0, 1) if seed > 0 else 0.0
            alerts.append({
                "bot_id": bid,
                "key": "season_profit_harvest",
                "severity": "INFO",
                "title": (
                    f"M53 기계적 수익 격리·실물 이체 (${cur_reserve:.2f}→${target_reserve:.2f}, 누적회수 ${withdrawn_total:.2f})"
                    if sweep_ready
                    else f"M53 기계적 수익 격리 (${cur_reserve:.2f}→${target_reserve:.2f})"
                ),
                "details": (
                    f"총유효자산=${lifetime_equity:.2f} (실잔고=${live_bal:.2f}+회수=${withdrawn_total:.2f}) | "
                    f"총보호금고=${new_tot_locked:.2f} (원금회수 {new_rec_pct:.1f}%)"
                ),
                "recommendation": "R32 선물→펀딩/현물 내부자동이체 및 금고잠금 연동",
                "meta": {
                    "target_reserve": target_reserve,
                    "new_watermark": round(max(watermark, lifetime_equity), 2),
                    "cur_ym": cur_ym,
                    "live_bal": live_bal,
                    "seed": seed,
                    "exch": exch,
                    "min_seed_floor": min_seed_floor,
                    "auto_sweep": auto_sweep,
                    "sweep_amt": pending_sweep_amt if sweep_ready else 0.0,
                    "ratio": ratio,
                    "principal_recovered_pct": new_rec_pct,
                },
            })

    return {
        "total_reserved_usdt": round(total_reserved, 2),
        "total_withdrawn_usdt": round(total_withdrawn, 2),
        "per_bot": per_bot,
        "alerts": alerts,
    }


def compute_winter_max_positions(cfg: Dict[str, Any], sc: Dict[str, Any], live_bal: float) -> int:
    """Compute safe max concurrent positions in WINTER_BEAR without choking proven winners or Carver-risk-capped bots."""
    pf30 = _safe_float((sc or {}).get("pf_30d"), 0.0)
    net30 = _safe_float((sc or {}).get("net_30d_usdt"), 0.0)
    n30 = int(_safe_float((sc or {}).get("n_30d"), 0))
    use_cmp = bool(cfg.get("USE_AUTO_COMPOUND", False))
    eff_cmp = _safe_float(cfg.get("AUTO_COMPOUND_PCT"), 25.0) * _safe_float(cfg.get("EQUITY_SCALE_FACTOR"), 1.0)
    mgn = _safe_float(cfg.get("MARGIN_USDT"), 2.5)
    risk_pct = _safe_float(cfg.get("RISK_PER_TRADE_PCT"), 0.0)
    max_mf = _safe_float(cfg.get("QUANT_MAX_MARGIN_FRAC"), 0.28)
    mp_cfg = int(_safe_float(cfg.get("MAX_POSITIONS"), 2))
    use_v155_ml = (
        bool(cfg.get("QUANT_CARVER_ENABLED", False))
        and bool(cfg.get("QUANT_META_ENABLED", False))
        and (bool(cfg.get("QUANT_MLP_ENABLED", False)) or bool(cfg.get("QUANT_ANTI_CHASE_ENABLED", False)))
        and 0.0 < risk_pct <= 0.030
        and max_mf <= 0.42
    )
    use_v155_fixed_cmp = (
        bool(cfg.get("QUANT_CARVER_ENABLED", False))
        and bool(cfg.get("QUANT_META_ENABLED", False))
        and (bool(cfg.get("QUANT_MLP_ENABLED", False)) or bool(cfg.get("QUANT_ANTI_CHASE_ENABLED", False)))
        and use_cmp
        and risk_pct <= 0.0
        and ((mp_cfg == 3 and eff_cmp <= 26.0) or (mp_cfg == 2 and eff_cmp <= 41.0))
    )
    if use_v155_ml or use_v155_fixed_cmp:
        return min(3, max(2, mp_cfg))
    use_carver_meta = (
        bool(cfg.get("QUANT_CARVER_ENABLED", False))
        and bool(cfg.get("QUANT_META_ENABLED", False))
        and 0.0 < risk_pct <= 0.018
        and max_mf <= 0.28
    )
    is_winner = (
        str((sc or {}).get("tier") or "") == "WINNER"
        or (pf30 >= 1.25 and net30 > 0.15)
        or (pf30 >= 1.05 and net30 >= 0.0)
    )
    safe_2slot = True if use_carver_meta else ((eff_cmp <= 28.0) if use_cmp else ((mgn * 2.0) <= (live_bal * 0.65)))
    if live_bal >= 25.0 and (pf30 >= 1.0 or n30 < 10) and (use_carver_meta or eff_cmp <= 21.0):
        return 3 if pf30 >= 1.0 else 2
    if live_bal >= 15.0 and safe_2slot and (pf30 >= 1.0 or n30 < 10):
        return 2
    if is_winner and safe_2slot:
        return 2
    if use_carver_meta:
        return 2
    if (
        safe_2slot
        and bool(cfg.get("BLOCK_COUNTER_TREND_LONG_IN_BEAR", False))
        and str(cfg.get("TIMEFRAME") or "") == "1h"
        and pf30 >= 0.90
    ):
        return 2
    return 1


# ── [M54] Funding Rate + 4-Season Market Weather Mode Switcher ───────────────────────
def audit_funding_and_four_season_balance(
    bots: List[str],
    btc_1d_bars: List[Dict[str, float]],
    vol_regime: str,
    m43_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """[M54] Classify 4-season weather and enforce funding exit, entry gate & winter cash selectivity."""
    btc_regime = "RANGE"
    btc_adx = 20.0
    btc_close = 0.0
    btc_ema200 = 0.0
    btc_ret_30d = 0.0

    if len(btc_1d_bars) >= 202:
        closed = btc_1d_bars[:-1]
        closes = [max(_safe_float(b.get("close")), 1e-9) for b in closed]
        btc_close = closes[-1]
        btc_ema200 = _compute_ema(closes, 200)
        btc_adx = _compute_adx_14(closed, 14)
        if len(closes) >= 31:
            btc_ret_30d = round(((closes[-1] - closes[-31]) / closes[-31]) * 100.0, 2)
        if btc_adx < 20.0:
            btc_regime = "RANGE"
        elif btc_close > btc_ema200:
            btc_regime = "BULL"
        else:
            btc_regime = "BEAR"

    funding_map = fetch_bulk_funding_rates(bots, ttl_sec=600) or {}
    bin_fr = funding_map.get("binance") or {}
    majors = ("BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT", "XRP/USDT:USDT", "DOGE/USDT:USDT", "BNB/USDT:USDT")
    fr_samples = [_safe_float(bin_fr.get(s), 0.0) for s in majors if s in bin_fr]
    avg_fr = float(np.mean(fr_samples)) if fr_samples else 0.0

    if btc_regime == "BEAR":
        season_code = "WINTER_BEAR"
    elif btc_regime == "BULL":
        if avg_fr >= 0.00025 or btc_ret_30d >= 12.0:
            season_code = "SUMMER_BULL"
        else:
            season_code = "SPRING_RECOVERY"
    else:
        season_code = "AUTUMN_CHOP"

    live_doc = _load_json(LIVE_BALANCES_FILE, {}) or {}
    live_map = live_doc.get("bots") if isinstance(live_doc.get("bots"), dict) else {}
    m43_bots = (m43_report or {}).get("per_bot") if isinstance(m43_report, dict) else {}
    fs_doc = _load_json(FOUR_SEASON_STATE_FILE, {}) or {}
    winter_baselines = fs_doc.get("winter_baselines") or {}

    alerts: List[Dict[str, Any]] = []
    per_bot: Dict[str, Any] = {}

    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue
        cfg = _load_json(os.path.join(bdir, "config.json"), {}) or {}
        live_bal = _safe_float(live_map.get(bid), 10.0)

        m43_info = (m43_bots or {}).get(bid) or {}
        weak_side = m43_info.get("weak_side")
        long_pf = _safe_float((m43_info.get("long") or {}).get("pf"), 1.0)
        long_n = int((m43_info.get("long") or {}).get("n") or 0)

        cur_fe = bool(cfg.get("USE_FUNDING_EXIT", False))
        cur_feg = bool(cfg.get("USE_FUNDING_ENTRY_GATE", True))
        cur_blk_long = bool(cfg.get("BLOCK_COUNTER_TREND_LONG_IN_BEAR", False))
        cur_blk_short = bool(cfg.get("BLOCK_COUNTER_TREND_SHORT_IN_BULL", False))
        cur_mp = int(_safe_float(cfg.get("MAX_POSITIONS"), 1))
        cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 4.0)
        cur_eq_scale = _safe_float(cfg.get("EQUITY_SCALE_FACTOR"), 1.0)

        has_btc_4h_filter = False if bid in ("8404", "8406") else bool(cfg.get("USE_BTC_TREND_FILTER", True))
        extreme_pos_funding = avg_fr >= 0.00040
        extreme_neg_funding = avg_fr <= -0.00040

        desired_fe = True
        desired_feg = True
        _gc_mode_b = str(cfg.get("BTC_GOLDEN_CROSS_MODE") or "none").lower()
        _sname_b = str(cfg.get("STRATEGY_NAME") or "")
        _exempt_bear_blk = (_gc_mode_b in ("gc_long", "gc_dual")) or ("FUSION" in _sname_b)
        if season_code == "SUMMER_BULL":
            desired_blk_short = True if ((not has_btc_4h_filter) or extreme_pos_funding or weak_side == "short") else False
            desired_blk_long = True if (weak_side == "long" or (long_n >= 12 and long_pf < 0.85)) else False
        elif season_code == "WINTER_BEAR":
            desired_blk_long = False if _exempt_bear_blk else bool(extreme_neg_funding or (weak_side == "long" and long_n >= 12 and long_pf < 0.85))
            desired_blk_short = False
        else:
            desired_blk_short = False
            desired_blk_long = False if _exempt_bear_blk else bool(weak_side == "long" and long_n >= 12 and long_pf < 0.85)

        reasons: List[str] = []
        if cur_fe != desired_fe:
            reasons.append("USE_FUNDING_EXIT→True")
        if cur_feg != desired_feg:
            reasons.append("USE_FUNDING_ENTRY_GATE→True")
        if cur_blk_long != desired_blk_long:
            reasons.append(f"BEAR롱차단→{desired_blk_long}")
        if cur_blk_short != desired_blk_short:
            reasons.append(f"BULL숏차단→{desired_blk_short}")

        if season_code == "WINTER_BEAR":
            sc54 = ((fs_doc.get("m55_monthly_scorecard") or {}).get("per_bot") or {}).get(bid) or {}
            safe_w_mp = compute_winter_max_positions(cfg, sc54, live_bal)
            if cur_mp > safe_w_mp:
                reasons.append(f"겨울현금방어 MP {cur_mp}→{safe_w_mp}")
            _w_cd_floor = 4.5 if (str(cfg.get("TIMEFRAME") or "").lower() == "1h" and (cur_blk_long or int(_safe_float(sc54.get("n_30d"), 0)) < 10)) else 5.0
            if cur_cd < _w_cd_floor:
                reasons.append(f"겨울쿨다운 {cur_cd:.1f}h→{_w_cd_floor:.1f}h")
            if live_bal >= 20.0 and cur_eq_scale > 0.85:
                reasons.append(f"겨울현금비중 Scale {cur_eq_scale:.2f}→0.80")
            # Signal selectivity boost so MAX_POSITIONS=1 bots ALSO increase Time-in-Cash safely
            saved_w = winter_baselines.get(bid) or {}
            _sname_w = str(cfg.get("STRATEGY_NAME") or (cfg.get("DASHBOARD_META") or {}).get("strategy") or "")
            if "Pullback" in _sname_w and "PB_ADX_MIN" in cfg and "PB_ADX_MIN" not in saved_w and _safe_float(cfg.get("PB_ADX_MIN"), 20.0) < 23.0:
                reasons.append("겨울선별강화 PB_ADX_MIN↑")
            if "ROC" in _sname_w and "ROC_ADX_MIN" in cfg and "ROC_ADX_MIN" not in saved_w and _safe_float(cfg.get("ROC_ADX_MIN"), 22.0) < 25.0:
                reasons.append("겨울선별강화 ROC_ADX_MIN↑")
            if "DON_VOL_MULT" in cfg and "DON_VOL_MULT" not in saved_w and _safe_float(cfg.get("DON_VOL_MULT"), 1.2) < 1.40:
                reasons.append("겨울선별강화 DON_VOL_MULT↑")
            if bid in _MR_OR_FUSION_BOTS and "MR_MAX_ADX" in cfg and "MR_MAX_ADX" not in saved_w and _safe_float(cfg.get("MR_MAX_ADX"), 30.0) > 26.0:
                reasons.append("겨울선별강화 MR_MAX_ADX↓")
        else:
            saved_w = winter_baselines.get(bid) or {}
            if isinstance(saved_w, dict) and saved_w:
                reasons.append("봄/가을 겨울방어 파라미터 복원")

        per_bot[bid] = {
            "season_code": season_code,
            "use_funding_exit": cur_fe,
            "use_funding_entry_gate": cur_feg,
            "block_bear_long": cur_blk_long,
            "block_bull_short": cur_blk_short,
        }

        if reasons:
            alerts.append({
                "bot_id": bid,
                "key": "season_four_season_mode",
                "severity": "WARN" if season_code == "WINTER_BEAR" else "INFO",
                "title": f"M54 4계절 펀딩·방향·현금비중 전환 ({SEASON_LABELS_KR.get(season_code, season_code)})",
                "details": (
                    f"BTC 1d={btc_regime}(ADX={btc_adx:.1f}, 30d={btc_ret_30d:+.1f}%) | "
                    f"평균펀딩비={avg_fr*100:+.4f}% | 변경: {', '.join(reasons)}"
                ),
                "recommendation": "R33 펀딩게이트·방향밸런스·겨울현금방어 연동",
                "meta": {
                    "season_code": season_code,
                    "desired_fe": desired_fe,
                    "desired_feg": desired_feg,
                    "desired_blk_long": desired_blk_long,
                    "desired_blk_short": desired_blk_short,
                    "winter_cash_defense": season_code == "WINTER_BEAR",
                    "live_bal": live_bal,
                    "avg_funding_pct": round(avg_fr * 100.0, 5),
                },
            })

    return {
        "season_code": season_code,
        "season_label": SEASON_LABELS_KR.get(season_code, season_code),
        "btc_regime": btc_regime,
        "btc_adx": btc_adx,
        "btc_close": round(btc_close, 2),
        "btc_ema200": round(btc_ema200, 2),
        "btc_ret_30d_pct": btc_ret_30d,
        "avg_funding_pct": round(avg_fr * 100.0, 5),
        "vol_regime": vol_regime,
        "per_bot": per_bot,
        "alerts": alerts,
    }


# ── [M55] Monthly Goal Scorecard & Winner/Loser Meta-Rebalancer ─────────────────────
def audit_monthly_goal_and_meta_rebalance(
    bots: List[str],
    state_doc: Dict[str, Any],
    season_code: str,
) -> Dict[str, Any]:
    """[M55] Compute rolling 30d monthly KPIs, emit monthly report on the 1st, and propose weekly budget rebalancing."""
    live_doc = _load_json(LIVE_BALANCES_FILE, {}) or {}
    live_map = live_doc.get("bots") if isinstance(live_doc.get("bots"), dict) else {}
    withdrawn_map = state_doc.get("withdrawn_by_bot") or {}

    now_dt = datetime.now()
    cur_ym = now_dt.strftime("%Y-%m")
    scorecard: Dict[str, Dict[str, Any]] = {}
    alerts: List[Dict[str, Any]] = []

    tot_seed = 0.0
    tot_equity_incl_withdrawn = 0.0
    tot_30d_net = 0.0

    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue
        cfg = _load_json(os.path.join(bdir, "config.json"), {}) or {}
        stats = _load_json(os.path.join(bdir, "data", "stats.json"), {}) or {}
        seed = max(_safe_float(stats.get("seed_money"), 10.0), 1.0)
        live_bal = _safe_float(live_map.get(bid), _safe_float(stats.get("current_balance"), seed))
        withdrawn = round(max(_safe_float(cfg.get("WITHDRAWN_TOTAL_USDT"), 0.0), _safe_float(withdrawn_map.get(bid), 0.0)), 2)

        trades = load_paired_trades(bid, lookback_days=30)
        n = len(trades)
        pnls = [_safe_float(t.get("net_pnl")) for t in trades]
        gross_pnls = [_safe_float(t.get("pnl")) for t in trades]
        fees = [_safe_float(t.get("fee")) for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [abs(p) for p in pnls if p < 0]
        gw, gl = sum(wins), sum(losses)
        pf = round(gw / gl, 2) if gl > 0 else (9.99 if gw > 0 else 0.0)
        wr_pct = round((len(wins) / n) * 100.0, 1) if n > 0 else 0.0
        net_30d = round(sum(pnls), 4)
        gross_30d = round(sum(gross_pnls), 4)
        fee_30d = round(sum(fees), 4)
        fee_ratio = round((fee_30d / max(gross_30d, 1e-6)) * 100.0, 1) if gross_30d > 0 else (999.0 if fee_30d > 0 else 0.0)
        ret_30d_pct = round((net_30d / seed) * 100.0, 2)

        tot_seed += seed
        tot_equity_incl_withdrawn += (live_bal + withdrawn)
        tot_30d_net += net_30d

        tier = "NEUTRAL"
        if n >= 12 and pf >= 1.25 and net_30d > 0.30 and fee_ratio <= 45.0:
            tier = "WINNER"
        elif n >= 12 and pf < 0.80 and net_30d < -0.50:
            tier = "BLEEDING"

        scorecard[bid] = {
            "n_30d": n,
            "wr_pct": wr_pct,
            "pf_30d": pf,
            "net_30d_usdt": net_30d,
            "ret_30d_pct": ret_30d_pct,
            "fee_30d_usdt": fee_30d,
            "fee_ratio_pct": fee_ratio,
            "tier": tier,
        }

        exch = _bot_exchange(bid, cfg)
        min_cmp = 22.0 if exch == "binance" else 18.0
        cur_cmp = _safe_float(cfg.get("AUTO_COMPOUND_PCT"), 25.0)
        cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 4.0)

        if tier == "WINNER" and cfg.get("USE_AUTO_COMPOUND") and cur_cmp < 32.0:
            alerts.append({
                "bot_id": bid,
                "key": "season_monthly_meta_rebalance",
                "severity": "INFO",
                "title": f"M55 월간 성과 우수 봇 리스크 예산 증액 (PF {pf:.2f}, {ret_30d_pct:+.1f}%)",
                "details": f"최근 30일 N={n}건, PF={pf:.2f}, 순손익=${net_30d:+.2f}, 수수료비중={fee_ratio:.1f}% → 복리비중 +2% 상향 검토",
                "recommendation": "R34 월간 승자 자본 재분배",
                "meta": {"action": "boost", "target_cmp": min(32.0, round(cur_cmp + 2.0, 1)), "pf": pf, "n": n},
            })
        elif tier == "BLEEDING" and ((cfg.get("USE_AUTO_COMPOUND") and cur_cmp > min_cmp + 0.5) or cur_cd < 9.0):
            alerts.append({
                "bot_id": bid,
                "key": "season_monthly_meta_rebalance",
                "severity": "WARN",
                "title": f"M55 월간 부진 봇 방어 압축 (PF {pf:.2f}, {ret_30d_pct:+.1f}%)",
                "details": f"최근 30일 N={n}건, PF={pf:.2f}, 순손익=${net_30d:+.2f} → 진입쿨다운·복리비중 하향 방어",
                "recommendation": "R34 월간 적자 봇 비중 압축",
                "meta": {"action": "compress", "target_cmp": min_cmp, "target_cd": min(10.0, round(cur_cd + 1.5, 1)), "pf": pf, "n": n},
            })

    fleet_ret_30d = round((tot_30d_net / max(tot_seed, 1.0)) * 100.0, 2)
    if state_doc.get("monthly_report_ym") != cur_ym:
        alerts.append({
            "bot_id": "8888",
            "key": "season_monthly_scorecard",
            "severity": "INFO",
            "title": f"M55 월간 결산·적정수익 리포트 ({cur_ym})",
            "details": (
                f"총유효자산=${tot_equity_incl_withdrawn:.2f} (기준시드=${tot_seed:.2f}) | "
                f"30일 플릿 순손익=${tot_30d_net:+.2f} ({fleet_ret_30d:+.2f}%) | 국면={season_code}"
            ),
            "recommendation": "R34 월간 성적표 디스코드 정례 발송",
            "meta": {"cur_ym": cur_ym, "fleet_ret_30d": fleet_ret_30d, "tot_30d_net": tot_30d_net, "scorecard": scorecard},
        })

    return {
        "fleet_ret_30d_pct": fleet_ret_30d,
        "tot_30d_net_usdt": round(tot_30d_net, 4),
        "per_bot": scorecard,
        "alerts": alerts,
    }


# ── [M56] Scheduled Checkpoint Verdict & Autonomous Strategy Replacement Trigger ───────
def audit_strategy_checkpoints(
    bots: List[str],
    state_doc: Dict[str, Any],
    scorecard: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    [M56] Track fixed checkpoint schedules (`12/16` 2-week fix check, `12/28` 30-day graduation check)
    from `strategy_baselines.json` (`checkpoint` block) strictly using trades exited after `checkpoint.since`.
    Emits `checkpoint_verdict` alerts once `eval_date` & sample sufficiency (or grace_days) are reached.
    """
    bl_doc = _load_json(STRATEGY_BASELINES_FILE, {}) or {}
    bl_bots = bl_doc.get("bots") if isinstance(bl_doc.get("bots"), dict) else {}
    now_dt = datetime.now()
    per_bot: Dict[str, Dict[str, Any]] = {}
    alerts: List[Dict[str, Any]] = []

    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue

        bl = bl_bots.get(bid) if isinstance(bl_bots.get(bid), dict) else {}
        cp = bl.get("checkpoint") if isinstance(bl.get("checkpoint"), dict) else None
        if not cp or not cp.get("eval_date"):
            continue

        since_str = str(cp.get("since") or bl.get("strategy_effective_since") or "").strip()
        since_dt = _parse_dt(since_str) if since_str else None
        eval_str = str(cp.get("eval_date") or "").strip()
        try:
            eval_dt = datetime.strptime(eval_str, "%Y-%m-%d")
        except Exception:
            continue

        grace_days = int(_safe_float(cp.get("grace_days"), 7))
        force_dt = eval_dt + timedelta(days=grace_days)
        min_trades = int(_safe_float(cp.get("min_trades"), 15))
        pass_pf = _safe_float(cp.get("pass_pf"), 1.0)
        pass_min_net = _safe_float(cp.get("pass_min_net_usdt"), 0.0)
        on_fail = str(cp.get("on_fail") or "transplant_best_compatible")
        candidates = [str(x) for x in (cp.get("candidate_sources") or [])]

        trades = load_paired_trades(bid, lookback_days=90)
        cp_trades = [
            t for t in trades
            if since_dt is None or (t.get("exit_ts") and t["exit_ts"] >= since_dt)
        ]
        n = len(cp_trades)
        pnls = [_safe_float(t.get("net_pnl")) for t in cp_trades]
        fees = [_safe_float(t.get("fee")) for t in cp_trades]
        gross = [_safe_float(t.get("pnl")) for t in cp_trades]
        wins = [p for p in pnls if p > 0]
        losses = [abs(p) for p in pnls if p < 0]
        gw, gl = sum(wins), sum(losses)
        pf = round(gw / gl, 2) if gl > 0 else (9.99 if gw > 0 else 0.0)
        wr_pct = round((len(wins) / n) * 100.0, 1) if n > 0 else 0.0
        net_usdt = round(sum(pnls), 4)
        gross_usdt = round(sum(gross), 4)
        fee_usdt = round(sum(fees), 4)
        fee_ratio = (
            round((fee_usdt / max(gross_usdt, 1e-6)) * 100.0, 1)
            if gross_usdt > 0
            else (999.0 if fee_usdt > 0 else 0.0)
        )

        days_elapsed = round(max(0.0, (now_dt - since_dt).total_seconds() / 86400.0), 1) if since_dt else 0.0
        days_left = round(max(0.0, (eval_dt - now_dt).total_seconds() / 86400.0), 1)

        prev_status = str(cp.get("status") or "PENDING")
        resolved_for = str(cp.get("resolved_for_since") or "")
        already_resolved = (
            prev_status in ("PASSED", "TRANSPLANTED", "FAIL_DEFENDED")
            and resolved_for == since_str
        )

        if already_resolved:
            status = prev_status
        elif now_dt < eval_dt:
            # [2026-12-10] 보스 지침: 명백한 구조적 부진 봇은 예정일(eval_date)까지 방치하지 않고 조기 자율 교체
            early_fail = (
                on_fail == "transplant_best_compatible"
                and days_elapsed >= 7.0
                and n >= 12
                and pf < 0.80
                and net_usdt <= -0.35
            )
            if early_fail:
                status = "READY_EARLY_FAIL"
                alerts.append({
                    "bot_id": bid,
                    "key": "checkpoint_verdict",
                    "severity": "CRITICAL",
                    "title": (
                        f"M56 조기 불합격 → 승자 전략 자동 교체 [{cp.get('label', eval_str)}]"
                    ),
                    "details": (
                        f"기준일 {since_str} 이후 {days_elapsed:.1f}일차 N={n}건에서 승률={wr_pct:.1f}% · "
                        f"PF={pf:.2f}(<0.80) · 순손익=${net_usdt:+.4f}로 부진이 굳어져 예정일({eval_str}) 전 조기 교체합니다."
                    ),
                    "recommendation": "R35 검증된 승자 전략 자율 이식 및 경과일수 0일차 리셋",
                    "meta": {
                        "verdict": "FAIL",
                        "early_fail": True,
                        "since": since_str,
                        "eval_date": eval_str,
                        "label": cp.get("label", eval_str),
                        "n": n,
                        "wr_pct": wr_pct,
                        "pf": pf,
                        "net_usdt": net_usdt,
                        "fee_usdt": fee_usdt,
                        "fee_ratio_pct": fee_ratio,
                        "on_fail": on_fail,
                        "candidate_sources": candidates,
                        "scorecard": scorecard or {},
                    },
                })
            else:
                status = "OBSERVING"
        else:
            sample_ready = (n >= min_trades) or (now_dt >= force_dt and n >= 5)
            if not sample_ready:
                status = "AWAITING_SAMPLES"
            else:
                passed = (pf >= pass_pf) and (net_usdt >= pass_min_net)
                status = "READY_PASS" if passed else "READY_FAIL"
                alerts.append({
                    "bot_id": bid,
                    "key": "checkpoint_verdict",
                    "severity": "INFO" if passed else "CRITICAL",
                    "title": (
                        f"M56 체크포인트 {'합격(PASS)' if passed else '불합격(FAIL → 자율전환)'} "
                        f"[{cp.get('label', eval_str)}]"
                    ),
                    "details": (
                        f"기준일 {since_str} 이후 N={n}건 (최소 {min_trades}건) | "
                        f"승률={wr_pct:.1f}% | PF={pf:.2f} (기준>={pass_pf:.2f}) | "
                        f"순손익=${net_usdt:+.4f} | 수수료={fee_usdt:.4f}"
                    ),
                    "recommendation": (
                        "R35 체크포인트 합격 확정" if passed else "R35 검증된 승자 전략 자율 이식/방어"
                    ),
                    "meta": {
                        "verdict": "PASS" if passed else "FAIL",
                        "since": since_str,
                        "eval_date": eval_str,
                        "label": cp.get("label", eval_str),
                        "n": n,
                        "wr_pct": wr_pct,
                        "pf": pf,
                        "net_usdt": net_usdt,
                        "fee_usdt": fee_usdt,
                        "fee_ratio_pct": fee_ratio,
                        "on_fail": on_fail,
                        "candidate_sources": candidates,
                        "scorecard": scorecard or {},
                    },
                })

        per_bot[bid] = {
            "label": cp.get("label", ""),
            "since": since_str,
            "eval_date": eval_str,
            "min_trades": min_trades,
            "pass_pf": pass_pf,
            "n": n,
            "wins": len(wins),
            "wr_pct": wr_pct,
            "pf": pf,
            "net_usdt": net_usdt,
            "fee_usdt": fee_usdt,
            "days_elapsed": days_elapsed,
            "days_left": days_left,
            "status": status,
            "on_fail": on_fail,
        }

    return {"per_bot": per_bot, "alerts": alerts}


def run_four_season_maintenance_audit(
    bots: List[Any],
    m43_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run M51~M56 cohesively, persist `data/four_season_state.json`, and return unified directives."""
    bot_strs = [str(b) for b in bots]
    state_doc = _load_json(FOUR_SEASON_STATE_FILE, {}) or {}
    if not isinstance(state_doc, dict):
        state_doc = {}

    budget_box = [4]
    btc_1d_bars = _fetch_btc_bars("1d", 240, budget_box)

    m51 = audit_volatility_and_hurst_regime(bot_strs, state_doc, budget_box)
    m52 = audit_range_breakout_baseline_reset(bot_strs, btc_1d_bars, state_doc)
    force_harvest = bool(m52.get("breakout_dir"))
    m53 = audit_profit_harvest_vault(bot_strs, state_doc, force_harvest=force_harvest)
    m54 = audit_funding_and_four_season_balance(
        bot_strs, btc_1d_bars, m51.get("vol_regime", "NORMAL"), m43_report=m43_report
    )
    m55 = audit_monthly_goal_and_meta_rebalance(bot_strs, state_doc, m54.get("season_code", "AUTUMN_CHOP"))
    m56 = audit_strategy_checkpoints(bot_strs, state_doc, scorecard=m55.get("per_bot") or {})

    state_doc["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    state_doc["season_code"] = m54.get("season_code")
    state_doc["season_label"] = m54.get("season_label")
    state_doc["vol_regime"] = m51.get("vol_regime")
    state_doc["atr_pct_rank"] = m51.get("atr_pct_rank")
    state_doc["yz_vol_pct"] = m51.get("yz_vol_pct")
    state_doc["vol_of_vol"] = m51.get("vol_of_vol")
    state_doc["hurst"] = m51.get("hurst")
    state_doc["er"] = m51.get("er")
    state_doc["med_spread_bps"] = m51.get("med_spread_bps")
    state_doc["macro_event_active"] = m51.get("macro_event_active")
    state_doc["macro_event_name"] = m51.get("macro_event_name")
    state_doc["btc_regime"] = m54.get("btc_regime")
    state_doc["btc_adx"] = m54.get("btc_adx")
    state_doc["avg_funding_pct"] = m54.get("avg_funding_pct")
    state_doc["total_reserved_usdt"] = m53.get("total_reserved_usdt", 0.0)
    state_doc["total_withdrawn_usdt"] = m53.get("total_withdrawn_usdt", 0.0)
    if m52.get("btc_price"):
        state_doc["btc_price"] = m52.get("btc_price")
    state_doc["range_60d_high"] = m52.get("range_60d_high")
    state_doc["range_60d_low"] = m52.get("range_60d_low")
    state_doc["vault_per_bot"] = m53.get("per_bot") or {}
    state_doc["m55_monthly_scorecard"] = {
        "fleet_ret_30d_pct": m55.get("fleet_ret_30d_pct"),
        "tot_30d_net_usdt": m55.get("tot_30d_net_usdt"),
        "per_bot": m55.get("per_bot") or {},
    }
    state_doc["m56_checkpoints"] = m56.get("per_bot") or {}
    _atomic_write_json(FOUR_SEASON_STATE_FILE, state_doc)

    all_alerts = (
        (m51.get("alerts") or [])
        + (m52.get("alerts") or [])
        + (m53.get("alerts") or [])
        + (m54.get("alerts") or [])
        + (m55.get("alerts") or [])
        + (m56.get("alerts") or [])
    )
    return {
        "m51_vol_hurst": m51,
        "m52_range_reset": m52,
        "m53_profit_vault": m53,
        "m54_four_season": m54,
        "m55_monthly": m55,
        "m56_checkpoints": m56,
        "alerts": all_alerts,
        "state": state_doc,
    }
