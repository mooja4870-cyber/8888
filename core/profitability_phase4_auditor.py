#!/usr/bin/env python3
"""
8888 — Aegis V11 Four-Season Long-Term Survival & Maintenance Auditor (`core/profitability_phase4_auditor.py`)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Implements Boss's 4-pillar long-term bot maintenance framework (non-overlapping with M1~M50):
  - M51: ATR Cycle Percentile + Yang-Zhang Vol-of-Vol + Hurst/ER + Macro Event Spacing Check (→ R30)
  - M52: Multi-Week Range Breakout & Regime Level-Up Baseline Reset + Profit Harvesting (→ R31)
  - M53: Mechanical Profit Vault Isolation (`PROFIT_RESERVE_USDT`, 30~50% harvest lock w/ min-notional safety floor) (→ R32)
  - M54: 4-Season Market Weather (`SPRING/SUMMER/AUTUMN/WINTER`) Funding & Long/Short/Cash Balance Switcher (→ R33)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import math
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from core.profitability_phase1_auditor import (
    _atomic_write_json,
    _bot_exchange,
    _load_json,
    _safe_float,
    fetch_cached_klines,
)
from core.profitability_phase2_auditor import fetch_bulk_funding_rates
from watchdog_common import BASE_8888, BASE_PROJECT

FOUR_SEASON_STATE_FILE = os.path.join(BASE_8888, "data", "four_season_state.json")
LIVE_BALANCES_FILE = os.path.join(BASE_8888, "data", "live_balances.json")
STRATEGY_BASELINES_FILE = os.path.join(BASE_8888, "strategy_baselines.json")

# High-impact US macro binary events (UTC timestamps, ISO date + HH:MM) for 2026-11 ~ 2027-12
# FOMC decision days (19:00 UTC) & US CPI/NFP typical release days (13:30 UTC winter / 12:30 UTC DST)
_MACRO_EVENTS_UTC: List[Tuple[str, str]] = [
    ("2026-12-04 13:30", "US_NFP"),
    ("2026-12-10 13:30", "US_CPI"),
    ("2026-12-16 19:00", "FOMC"),
    ("2027-01-08 13:30", "US_NFP"),
    ("2027-01-13 13:30", "US_CPI"),
    ("2027-01-27 19:00", "FOMC"),
    ("2027-02-05 13:30", "US_NFP"),
    ("2027-02-10 13:30", "US_CPI"),
    ("2027-03-05 13:30", "US_NFP"),
    ("2027-03-10 13:30", "US_CPI"),
    ("2027-03-17 18:00", "FOMC"),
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

_MR_OR_FUSION_BOTS = {"8403", "8404", "8408"}


def _fetch_btc_bars(interval: str, limit: int, budget_box: List[int]) -> List[Dict[str, float]]:
    bars = fetch_cached_klines("binance", "BTC/USDT:USDT", interval=interval, limit=limit, budget_box=budget_box)
    if not bars or len(bars) < 30:
        bars = fetch_cached_klines("okx", "BTC/USDT:USDT", interval=interval, limit=limit, budget_box=budget_box)
    return bars or []


def _check_macro_event_window(now_utc: Optional[datetime] = None) -> Tuple[bool, Optional[str]]:
    now = now_utc or datetime.now(timezone.utc)
    for dt_str, name in _MACRO_EVENTS_UTC:
        try:
            ev_dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        diff_min = (now - ev_dt).total_seconds() / 60.0
        if -30.0 <= diff_min <= 30.0:
            return True, f"{name}({dt_str}Z)"
    return False, None


def _compute_hurst_exponent(closes: np.ndarray) -> float:
    """Compute simplified R/S Hurst exponent over multi-scale lags."""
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


# ── [M51] Volatility Cycle Percentile + Vol-of-Vol + Hurst/ER + Macro Guard ─────────
def audit_volatility_and_hurst_regime(
    bots: List[str],
    state_doc: Dict[str, Any],
    budget_box: List[int],
) -> Dict[str, Any]:
    """[M51] Measure BTC 4h ATR percentile, Yang-Zhang Vol-of-Vol, Hurst/ER, and macro events."""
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
    prev_vol_regime = str(state_doc.get("vol_regime") or "NORMAL")

    # Apply hysteresis bands so regime doesn't ping-pong near threshold boundaries
    if macro_active:
        vol_regime = "MACRO_EVENT"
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
                "title": f"M51 변동성 주기·간격 적응 보정 ({cur_mode}→{vol_regime})",
                "details": (
                    f"BTC 4h ATR백분위={atr_pct_rank:.1f}% (NATR={natr_pct:.2f}%) | "
                    f"YZ변동성={yz_vol_pct:.2f}% (Vol-of-Vol={vol_of_vol:.2f}) | "
                    f"Hurst={hurst:.2f}, ER={er:.2f}"
                    + (f" | 거시이벤트={macro_name}" if macro_name else "")
                ),
                "recommendation": "R30 변동성 주기 간격·SL/TP 자율 보정 연동",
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
        "macro_event_active": macro_active,
        "macro_event_name": macro_name,
        "per_bot": per_bot,
        "alerts": alerts,
    }


# ── [M52] Multi-Week Range Breakout & Regime Level-Up Baseline Reset ────────────────
def audit_range_breakout_baseline_reset(
    bots: List[str],
    btc_1d_bars: List[Dict[str, float]],
    state_doc: Dict[str, Any],
) -> Dict[str, Any]:
    """[M52] Detect 60-day structural range breakout (2+ daily closes) → reset baselines & harvest."""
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
                f"기준가 대비 {pct_from_anchor:+.1f}% 이동 → 기수익 확정·베이스라인 리셋 권고"
            ),
            "recommendation": "R31 베이스라인 리셋 & 수익 확정(Harvesting) 연동",
            "meta": {
                "direction": breakout_dir,
                "btc_price": round(c_last, 2),
                "range_high": round(range_high, 2),
                "range_low": round(range_low, 2),
                "pct_from_anchor": round(pct_from_anchor, 2),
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


# ── [M53] Mechanical Profit Harvest Vault (`PROFIT_RESERVE_USDT`) ───────────────────
def audit_profit_harvest_vault(
    bots: List[str],
    state_doc: Dict[str, Any],
    force_harvest: bool = False,
) -> Dict[str, Any]:
    """[M53] Mechanically isolate 30~50% (default 40%) of realized net gains into PROFIT_RESERVE_USDT."""
    live_doc = _load_json(LIVE_BALANCES_FILE, {}) or {}
    live_map = live_doc.get("bots") if isinstance(live_doc.get("bots"), dict) else {}
    baselines_doc = _load_json(STRATEGY_BASELINES_FILE, {}) or {}
    bl_bots = baselines_doc.get("bots") if isinstance(baselines_doc.get("bots"), dict) else {}

    harvest_state = state_doc.setdefault("harvest_state", {})
    now_dt = datetime.now()
    cur_ym = now_dt.strftime("%Y-%m")

    per_bot: Dict[str, Any] = {}
    alerts: List[Dict[str, Any]] = []
    total_reserved = 0.0

    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue
        cfg = _load_json(os.path.join(bdir, "config.json"), {}) or {}
        stats = _load_json(os.path.join(bdir, "data", "stats.json"), {}) or {}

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
        ratio = min(0.50, max(0.30, _safe_float(cfg.get("PROFIT_HARVEST_RATIO"), 0.40)))

        bstate = harvest_state.setdefault(bid, {"watermark": seed, "last_month": ""})
        watermark = max(seed, _safe_float(bstate.get("watermark"), seed))
        max_allowed_reserve = max(0.0, round(live_bal - min_seed_floor, 2)) if live_bal > 0 else cur_reserve

        # Physical withdrawal reconciliation if balance dropped manually below reserve floor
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
                    "new_watermark": round(max(seed, live_bal), 2),
                    "cur_ym": cur_ym,
                    "live_bal": live_bal,
                    "seed": seed,
                    "reconcile": True,
                },
            })
            total_reserved += reconciled
            per_bot[bid] = {
                "seed": round(seed, 2),
                "live_bal": round(live_bal, 2),
                "reserve_usdt": reconciled,
                "effective_seed": round(max(min(live_bal, min_seed_floor), live_bal - reconciled), 2),
                "principal_recovered_pct": round((reconciled / seed) * 100.0, 1) if seed > 0 else 0.0,
            }
            continue

        total_reserved += cur_reserve
        unharvested = round(live_bal - watermark, 2) if live_bal > 0 else 0.0
        monthly_due = (bstate.get("last_month") != cur_ym) and (unharvested >= 0.50)
        threshold_due = unharvested >= max(1.50, round(seed * 0.15, 2))

        eff_seed = round(max(min(live_bal, min_seed_floor), live_bal - cur_reserve), 2) if live_bal > 0 else round(seed, 2)
        per_bot[bid] = {
            "seed": round(seed, 2),
            "live_bal": round(live_bal, 2),
            "reserve_usdt": cur_reserve,
            "effective_seed": eff_seed,
            "unharvested_profit": max(0.0, unharvested),
            "principal_recovered_pct": round((cur_reserve / seed) * 100.0, 1) if seed > 0 else 0.0,
        }

        if (monthly_due or threshold_due or force_harvest) and unharvested >= 0.50:
            delta = round(unharvested * ratio, 2)
            target_reserve = min(round(cur_reserve + delta, 2), max_allowed_reserve)
            if target_reserve >= cur_reserve + 0.10:
                rec_pct = round((target_reserve / seed) * 100.0, 1) if seed > 0 else 0.0
                alerts.append({
                    "bot_id": bid,
                    "key": "season_profit_harvest",
                    "severity": "INFO",
                    "title": f"M53 기계적 수익 격리 (${cur_reserve:.2f}→${target_reserve:.2f})",
                    "details": (
                        f"순수익 +${unharvested:.2f} 중 {ratio*100:.0f}% 격리 | "
                        f"실잔고=${live_bal:.2f}, 누적금고=${target_reserve:.2f} (원금회수 {rec_pct:.1f}%)"
                    ),
                    "recommendation": "R32 복리 제외 수익금고 잠금 자동 실행",
                    "meta": {
                        "target_reserve": target_reserve,
                        "new_watermark": round(live_bal, 2),
                        "cur_ym": cur_ym,
                        "live_bal": live_bal,
                        "seed": seed,
                        "ratio": ratio,
                        "principal_recovered_pct": rec_pct,
                    },
                })

    return {
        "total_reserved_usdt": round(total_reserved, 2),
        "per_bot": per_bot,
        "alerts": alerts,
    }


# ── [M54] Funding Rate + 4-Season Market Weather Mode Switcher ───────────────────────
def audit_funding_and_four_season_balance(
    bots: List[str],
    btc_1d_bars: List[Dict[str, float]],
    vol_regime: str,
    m43_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """[M54] Classify 4-season weather using BTC 1d EMA200/ADX14 + live funding rates and sync bot modes."""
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

    # 4-Season Weather Classification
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
        cur_blk_long = bool(cfg.get("BLOCK_COUNTER_TREND_LONG_IN_BEAR", False))
        cur_blk_short = bool(cfg.get("BLOCK_COUNTER_TREND_SHORT_IN_BULL", False))
        cur_mp = int(_safe_float(cfg.get("MAX_POSITIONS"), 1))
        cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 4.0)
        cur_eq_scale = _safe_float(cfg.get("EQUITY_SCALE_FACTOR"), 1.0)

        has_btc_4h_filter = bool(cfg.get("USE_BTC_TREND_FILTER", False))
        extreme_pos_funding = avg_fr >= 0.00040
        extreme_neg_funding = avg_fr <= -0.00040

        desired_fe = True
        if season_code == "SUMMER_BULL":
            # Trend bots with BTC 4h filter only block shorts if funding is extreme or M43 flags weak short;
            # MR/Fusion bots without BTC filter block counter-trend shorts whenever SUMMER_BULL is active.
            desired_blk_short = (
                True
                if ((not has_btc_4h_filter) or extreme_pos_funding or weak_side == "short")
                else False
            )
            desired_blk_long = True if (weak_side == "long" or (long_n >= 12 and long_pf < 0.85)) else False
        elif season_code == "WINTER_BEAR":
            desired_blk_long = (
                True
                if ((not has_btc_4h_filter) or extreme_neg_funding or weak_side == "long")
                else False
            )
            desired_blk_short = False
        else:
            desired_blk_short = False
            desired_blk_long = True if (weak_side == "long" or (long_n >= 12 and long_pf < 0.85)) else False

        reasons: List[str] = []
        if cur_fe != desired_fe:
            reasons.append("USE_FUNDING_EXIT→True")
        if cur_blk_long != desired_blk_long:
            reasons.append(f"BEAR롱차단→{desired_blk_long}")
        if cur_blk_short != desired_blk_short:
            reasons.append(f"BULL숏차단→{desired_blk_short}")
        if season_code == "WINTER_BEAR":
            if cur_mp > 1:
                reasons.append(f"겨울현금방어 MP {cur_mp}→1")
            if cur_cd < 6.0:
                reasons.append(f"겨울쿨다운 {cur_cd:.1f}h→6.0h")
            if live_bal >= 20.0 and cur_eq_scale > 0.85:
                reasons.append(f"겨울현금비중 Scale {cur_eq_scale:.2f}→0.80")
        else:
            # Restore winter-reduced MAX_POSITIONS / EQUITY_SCALE_FACTOR if saved in state
            fs_doc = _load_json(FOUR_SEASON_STATE_FILE, {}) or {}
            saved_winter = (fs_doc.get("winter_baselines") or {}).get(bid) or {}
            if saved_winter.get("MAX_POSITIONS") and cur_mp < int(saved_winter["MAX_POSITIONS"]):
                reasons.append(f"봄/가을 MP 복원 {cur_mp}→{int(saved_winter['MAX_POSITIONS'])}")

        per_bot[bid] = {
            "season_code": season_code,
            "use_funding_exit": cur_fe,
            "block_bear_long": cur_blk_long,
            "block_bull_short": cur_blk_short,
        }

        if reasons:
            alerts.append({
                "bot_id": bid,
                "key": "season_four_season_mode",
                "severity": "WARN" if season_code == "WINTER_BEAR" else "INFO",
                "title": f"M54 4계절 펀딩·방향 모드 보정 ({SEASON_LABELS_KR.get(season_code, season_code)})",
                "details": (
                    f"BTC 1d={btc_regime}(ADX={btc_adx:.1f}, 30d={btc_ret_30d:+.1f}%) | "
                    f"평균펀딩비={avg_fr*100:+.4f}% | 변경: {', '.join(reasons)}"
                ),
                "recommendation": "R33 펀딩비 청산·롱/숏 밸런스·현금 비중 자동 전환",
                "meta": {
                    "season_code": season_code,
                    "desired_fe": desired_fe,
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


def run_four_season_maintenance_audit(
    bots: List[Any],
    m43_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run M51~M54 cohesively, update `data/four_season_state.json`, and return alerts + summary."""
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

    state_doc["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    state_doc["season_code"] = m54.get("season_code")
    state_doc["season_label"] = m54.get("season_label")
    state_doc["vol_regime"] = m51.get("vol_regime")
    state_doc["atr_pct_rank"] = m51.get("atr_pct_rank")
    state_doc["yz_vol_pct"] = m51.get("yz_vol_pct")
    state_doc["vol_of_vol"] = m51.get("vol_of_vol")
    state_doc["hurst"] = m51.get("hurst")
    state_doc["er"] = m51.get("er")
    state_doc["macro_event_active"] = m51.get("macro_event_active")
    state_doc["macro_event_name"] = m51.get("macro_event_name")
    state_doc["btc_regime"] = m54.get("btc_regime")
    state_doc["btc_adx"] = m54.get("btc_adx")
    state_doc["avg_funding_pct"] = m54.get("avg_funding_pct")
    state_doc["total_reserved_usdt"] = m53.get("total_reserved_usdt", 0.0)
    state_doc["range_60d_high"] = m52.get("range_60d_high")
    state_doc["range_60d_low"] = m52.get("range_60d_low")
    state_doc["vault_per_bot"] = m53.get("per_bot") or {}
    _atomic_write_json(FOUR_SEASON_STATE_FILE, state_doc)

    all_alerts = (
        (m51.get("alerts") or [])
        + (m52.get("alerts") or [])
        + (m53.get("alerts") or [])
        + (m54.get("alerts") or [])
    )
    return {
        "m51_vol_hurst": m51,
        "m52_range_reset": m52,
        "m53_profit_vault": m53,
        "m54_four_season": m54,
        "alerts": all_alerts,
        "state": state_doc,
    }
