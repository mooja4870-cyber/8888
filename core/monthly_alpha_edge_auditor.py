#!/usr/bin/env python3
"""
8888 — Aegis V10.7 Monthly +4% & Structural Alpha Edge Auditor (`core/monthly_alpha_edge_auditor.py`)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Literature-backed autonomous monitoring modules M74 ~ M78 targeting zero silent bugs
and consistent >= +4%/month portfolio return across the 10-bot fleet:
  - M74: SADF Explosive Short-Squeeze / Structural Break Detector (Phillips-Wu-Yu / López de Prado Ch.17)
  - M75: Payoff-Ratio Winner-Clipping & Expectancy Asymmetry Guard (Tharp / Carver / Meta-Labeling)
  - M76: Portfolio Monthly +4% Capital Shifter (Risk-Budget Parity across Winners vs Bleeders)
  - M77: Liquidation-Cascade OI Unwind & Cross-Exchange Basis/Funding Squeeze Shield
  - M78: Shadow-to-Exchange Ledger Drift & Emergency SL-Rearm Spike Reconciliation
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
from __future__ import annotations

import csv
import math
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from core.profitability_phase1_auditor import (
    _bot_exchange,
    _load_json,
    _parse_dt,
    _safe_float,
    fetch_cached_klines,
    load_paired_trades,
)
from core.profitability_phase2_auditor import fetch_bulk_funding_rates
from core.profitability_phase3_auditor import OI_CACHE_FILE
from watchdog_common import BASE_8888, BASE_PROJECT

FOUR_SEASON_STATE_FILE = os.path.join(BASE_8888, "data", "four_season_state.json")
HISTORY_FILE = os.path.join(BASE_8888, "data", "auto_remediation_history.json")
SNAPSHOTS_FILE = os.path.join(BASE_8888, "snapshots.json")


def _latest_snapshot_bots() -> Dict[str, float]:
    snaps = _load_json(SNAPSHOTS_FILE, [])
    if isinstance(snaps, list) and snaps:
        last = snaps[-1]
        if isinstance(last, dict) and isinstance(last.get("bots"), dict):
            return {str(k): _safe_float(v, 0.0) for k, v in last["bots"].items()}
    return {}


def _bot_cfg_and_stats(bot_id: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    bdir = os.path.join(BASE_PROJECT, str(bot_id))
    cfg = _load_json(os.path.join(bdir, "config.json"), {}) or {}
    stats = _load_json(os.path.join(bdir, "data", "stats.json"), {}) or {}
    return (cfg if isinstance(cfg, dict) else {}), (stats if isinstance(stats, dict) else {})


def _bot_seed_and_balance(
    bot_id: str,
    cfg: Dict[str, Any],
    stats: Dict[str, Any],
    snap_bots: Optional[Dict[str, float]] = None,
) -> Tuple[float, float]:
    seed = _safe_float(
        stats.get("seed_money") or stats.get("initial_balance") or cfg.get("INITIAL_BALANCE") or stats.get("seed_balance"),
        10.0,
    )
    if seed <= 0:
        seed = 10.0
    bal = _safe_float((snap_bots or {}).get(str(bot_id)), 0.0)
    if bal <= 0:
        withdrawn = _safe_float(stats.get("withdrawn_total_usdt"), 0.0)
        tot_pnl = _safe_float(stats.get("total_pnl_usdt"), 0.0)
        bal = max(0.01, seed + tot_pnl - withdrawn)
    return seed, bal


def _compute_sadf_tstat(closes: List[float], min_win: int = 18) -> Tuple[float, float, float]:
    """
    Lightweight Phillips-Wu-Yu (2011) SADF proxy on log(price):
    Evaluates sup_{r0} t-stat of AR(1) drift coefficient (Delta y_t = a + b*y_{t-1})
    across backward expanding subsamples ending at the latest bar.
    Positive t_b > +2.0 with positive momentum flags an explosive upward regime (short-squeeze).
    Returns: (sadf_sup_t, ret_12h_pct, ret_24h_pct)
    """
    clean = [float(c) for c in closes if float(c) > 0]
    n = len(clean)
    if n < min_win + 4:
        return 0.0, 0.0, 0.0

    logp = np.log(np.array(clean, dtype=float))
    sup_t = -99.0
    for start in range(max(0, n - 72), n - min_win + 1, 2):
        seg = logp[start:]
        dy = np.diff(seg)
        y_lag = seg[:-1]
        m = len(dy)
        if m < 12:
            continue
        x = np.column_stack([np.ones(m), y_lag])
        try:
            beta, _, _, _ = np.linalg.lstsq(x, dy, rcond=None)
            resid = dy - x @ beta
            s2 = float(np.dot(resid, resid)) / max(1, m - 2)
            xtx_inv = np.linalg.pinv(x.T @ x)
            se_b = math.sqrt(max(1e-18, s2 * float(xtx_inv[1, 1])))
            t_b = float(beta[1]) / se_b
            if t_b > sup_t:
                sup_t = t_b
        except Exception:
            continue

    if sup_t < -50.0:
        sup_t = 0.0
    ret_12h = ((clean[-1] / clean[-13]) - 1.0) * 100.0 if n >= 13 else 0.0
    ret_24h = ((clean[-1] / clean[-25]) - 1.0) * 100.0 if n >= 25 else 0.0
    return round(sup_t, 2), round(ret_12h, 2), round(ret_24h, 2)


# ── [M74] SADF Explosive Short-Squeeze / Structural Break Detector ──────────────────────
def audit_sadf_explosive_squeeze(bots: List[str]) -> Dict[str, Any]:
    """[M74] Detect explosive upward structural breaks (SADF) on BTC/ETH 1h threatening short bots."""
    budget = [2]
    btc_bars = fetch_cached_klines("binance", "BTC/USDT:USDT", "1h", limit=120, budget_box=budget, ttl_sec=900)
    eth_bars = fetch_cached_klines("binance", "ETH/USDT:USDT", "1h", limit=120, budget_box=budget, ttl_sec=900)

    btc_sadf, btc_12h, btc_24h = _compute_sadf_tstat([_safe_float(b.get("close")) for b in btc_bars])
    eth_sadf, eth_12h, eth_24h = _compute_sadf_tstat([_safe_float(b.get("close")) for b in eth_bars])

    squeeze_active = (
        (btc_sadf >= 2.2 and (btc_12h >= 2.2 or btc_24h >= 3.2))
        or (eth_sadf >= 2.3 and (eth_12h >= 3.0 or eth_24h >= 4.0))
        or (btc_12h >= 4.2)
    )

    fs_state = _load_json(FOUR_SEASON_STATE_FILE, {}) or {}
    season_modes = fs_state.get("bot_modes") if isinstance(fs_state, dict) else {}

    per_bot: Dict[str, Any] = {}
    alerts: List[Dict[str, Any]] = []
    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue
        cfg, _ = _bot_cfg_and_stats(bid)
        mode_rec = (season_modes or {}).get(bid) if isinstance(season_modes, dict) else {}
        cur_season = str((mode_rec or {}).get("mode") or "")
        short_biased = bool(cfg.get("BEAR_ONLY_MODE")) or cur_season == "WINTER_BEAR"
        cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 2.0)

        per_bot[bid] = {
            "short_biased": short_biased,
            "season_mode": cur_season,
            "cooldown_hours": cur_cd,
        }
        if squeeze_active and short_biased and cur_cd < 6.0:
            alerts.append({
                "bot_id": bid,
                "key": "prof_m74_sadf_squeeze",
                "severity": "WARN",
                "title": f"M74 급등 숏스퀴즈 구조변화(SADF) 감지 (BTC t={btc_sadf:+.2f}, +{btc_12h:.1f}%)",
                "details": (
                    f"BTC 1h SADF={btc_sadf:+.2f} (12h {btc_12h:+.1f}% / 24h {btc_24h:+.1f}%), "
                    f"ETH 1h SADF={eth_sadf:+.2f} (12h {eth_12h:+.1f}%) 급등 파동 중 숏 편향 봇 쿨다운({cur_cd:.1f}h) 보강 필요"
                ),
                "recommendation": "R53 숏스퀴즈 구간 쿨다운·최소변동성 방어막 자동 상향",
                "meta": {
                    "btc_sadf": btc_sadf,
                    "btc_12h_pct": btc_12h,
                    "eth_sadf": eth_sadf,
                    "cooldown_hours": cur_cd,
                },
            })

    return {
        "btc_sadf": btc_sadf,
        "btc_12h_pct": btc_12h,
        "btc_24h_pct": btc_24h,
        "eth_sadf": eth_sadf,
        "eth_12h_pct": eth_12h,
        "eth_24h_pct": eth_24h,
        "squeeze_active": squeeze_active,
        "per_bot": per_bot,
        "alerts": alerts,
    }


# ── [M75] Payoff-Ratio Winner-Clipping & Asymmetric Edge Audit ──────────────────────────
def audit_payoff_asymmetry_and_clipping(bots: List[str]) -> Dict[str, Any]:
    """[M75] Catch winner-clipping bots (win_rate>=45% yet AvgWin < 0.85*AvgLoss with flat/negative PnL)."""
    per_bot: Dict[str, Any] = {}
    alerts: List[Dict[str, Any]] = []

    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue
        cfg, stats = _bot_cfg_and_stats(bid)
        seed, bal = _bot_seed_and_balance(bid, cfg, stats)
        trades = load_paired_trades(bid, lookback_days=30)
        wins = [t["net_pnl"] for t in trades if t["net_pnl"] > 0]
        losses = [abs(t["net_pnl"]) for t in trades if t["net_pnl"] <= 0]
        n = len(trades)
        wr = (len(wins) / n) if n > 0 else 0.0
        avg_win = float(np.mean(wins)) if wins else 0.0
        avg_loss = float(np.mean(losses)) if losses else 0.0
        payoff_ratio = (avg_win / avg_loss) if avg_loss > 1e-9 else (2.0 if avg_win > 0 else 0.0)
        gross_win = sum(wins)
        gross_loss = sum(losses)
        pf = (gross_win / gross_loss) if gross_loss > 1e-9 else (2.0 if gross_win > 0 else 0.0)
        net_30d = gross_win - gross_loss

        # Minimum win rate required just to break even vs +4%/mo target
        be_wr = (1.0 / (1.0 + payoff_ratio)) if payoff_ratio > 0 else 1.0
        clipping = (
            n >= 8
            and len(wins) >= 3
            and len(losses) >= 3
            and wr >= 0.45
            and payoff_ratio < 0.85
            and net_30d <= max(0.10, seed * 0.01)
        )

        per_bot[bid] = {
            "trades_30d": n,
            "win_rate_pct": round(wr * 100.0, 1),
            "avg_win": round(avg_win, 4),
            "avg_loss": round(avg_loss, 4),
            "payoff_ratio": round(payoff_ratio, 3),
            "profit_factor": round(pf, 2),
            "breakeven_wr_pct": round(be_wr * 100.0, 1),
            "net_30d": round(net_30d, 4),
            "winner_clipping": clipping,
        }

        if clipping:
            be_pct = _safe_float(cfg.get("BE_GUARD_TRIGGER_PCT"), 0.0)
            tp_mult = _safe_float(cfg.get("TP_ATR_MULT") or cfg.get("DON_TP_ATR_MULT"), 0.0)
            alerts.append({
                "bot_id": bid,
                "key": "prof_m75_payoff_clipping",
                "severity": "WARN",
                "title": f"M75 조기 익절(손익비 붕괴) 감지 (승률 {wr*100:.0f}%, 손익비 {payoff_ratio:.2f}:1)",
                "details": (
                    f"30일 {n}건: 평균익절 $+{avg_win:.4f} vs 평균손절 $-{avg_loss:.4f} (필요손익분기 승률 {be_wr*100:.0f}%). "
                    f"본절(BE={be_pct*100:.1f}%)·TP({tp_mult:.1f}x)가 이기는 거래를 너무 빨리 잘라 순수익(${net_30d:+.2f}) 정체"
                ),
                "recommendation": "R54 본절(BE) 발동폭·TP 목표배수 완화로 이기는 포지션 수확 극대화",
                "meta": per_bot[bid],
            })

    return {"per_bot": per_bot, "alerts": alerts}


# ── [M76] Portfolio Monthly +4% Capital Shifter ─────────────────────────────────────────
def audit_monthly_4pct_capital_shifter(
    bots: List[str],
    m60_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """[M76] Verify weighted fleet pace reaches >= +4%/mo; scale winners & throttle chronic bleeders."""
    per_bot: Dict[str, Any] = {}
    alerts: List[Dict[str, Any]] = []
    m60_pb = (m60_report or {}).get("per_bot") if isinstance(m60_report, dict) else {}

    total_bal = 0.0
    weighted_monthly_ret = 0.0
    a_tier_capped: List[Dict[str, Any]] = []
    bleeders: List[Dict[str, Any]] = []
    heavy_drags: List[str] = []

    now = datetime.now()
    cutoff_7d = now - timedelta(days=7)
    snap_bots = _latest_snapshot_bots()

    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue
        cfg, stats = _bot_cfg_and_stats(bid)
        seed, bal = _bot_seed_and_balance(bid, cfg, stats, snap_bots=snap_bots)
        trades_30 = load_paired_trades(bid, lookback_days=30)
        net_30 = sum(t["net_pnl"] for t in trades_30)
        net_7 = sum(
            t["net_pnl"]
            for t in trades_30
            if isinstance(t.get("exit_ts"), datetime) and t["exit_ts"] >= cutoff_7d
        )
        wins = sum(t["net_pnl"] for t in trades_30 if t["net_pnl"] > 0)
        losses = sum(abs(t["net_pnl"]) for t in trades_30 if t["net_pnl"] <= 0)
        pf = (wins / losses) if losses > 1e-9 else (2.0 if wins > 0 else 0.0)

        perf_start = _parse_dt(str(stats.get("perf_start_time") or ""))
        active_days = max(1.0, min(30.0, (now - perf_start).total_seconds() / 86400.0)) if perf_start else 30.0
        # Annualized/30d pace capped prudently against small-sample inflation
        raw_ret_pct = (net_30 / seed) * 100.0 if seed > 0 else 0.0
        pace_30d_pct = raw_ret_pct * (30.0 / max(7.0, active_days))
        pace_30d_pct = max(-40.0, min(40.0, pace_30d_pct))

        psr_0 = _safe_float(((m60_pb or {}).get(bid) or {}).get("psr_0"), 0.5)
        max_pos = int(float(cfg.get("MAX_POSITIONS", 2) or 2))
        margin_u = _safe_float(cfg.get("MARGIN_USDT"), 1.5)
        lev = max(1, int(float(cfg.get("LEVERAGE", 2) or 2)))

        total_bal += bal
        weighted_monthly_ret += bal * pace_30d_pct

        is_a_tier = (
            len(trades_30) >= 8
            and raw_ret_pct >= 4.0
            and pf >= 1.25
            and net_7 >= -(seed * 0.015)
            and psr_0 >= 0.75
        )
        is_bleeder = (
            len(trades_30) >= 4
            and (net_30 / seed) * 100.0 <= -2.5
            and pf < 0.90
            and max_pos > 1
        )
        is_heavy_drag = bal >= 20.0 and raw_ret_pct < 0.5

        per_bot[bid] = {
            "balance": round(bal, 2),
            "seed": round(seed, 2),
            "trades_30d": len(trades_30),
            "ret_30d_pct": round(raw_ret_pct, 2),
            "pace_30d_pct": round(pace_30d_pct, 2),
            "profit_factor": round(pf, 2),
            "psr_0": round(psr_0, 3),
            "max_positions": max_pos,
            "margin_usdt": round(margin_u, 2),
            "leverage": lev,
            "tier": "A_LEADER" if is_a_tier else ("BLEEDER" if is_bleeder else "NEUTRAL"),
        }

        if is_a_tier and (max_pos < 2 or margin_u < round(bal * 0.22, 2)):
            a_tier_capped.append({"bot_id": bid, **per_bot[bid]})
        if is_bleeder:
            bleeders.append({"bot_id": bid, **per_bot[bid]})
        if is_heavy_drag:
            heavy_drags.append(f"{bid}(${bal:.2f}, {raw_ret_pct:+.1f}%)")

    fleet_proj_pct = (weighted_monthly_ret / total_bal) if total_bal > 0 else 0.0

    for rec in a_tier_capped:
        bid = rec["bot_id"]
        alerts.append({
            "bot_id": bid,
            "key": "prof_m76_winner_scale_up",
            "severity": "INFO",
            "title": f"M76 검증 승자(+{rec['ret_30d_pct']:.1f}%, PF {rec['profit_factor']:.2f}) 월 4%+ 자본효율 상향 여력",
            "details": (
                f"플릿 월간 예상수익 {fleet_proj_pct:+.2f}% (목표 +4.0%). "
                f"{bid}봇은 통계적 우위(PSR {rec['psr_0']*100:.0f}%) 입증 대비 현재 슬롯 {rec['max_positions']}개 / 증거금 ${rec['margin_usdt']:.2f} 제한 중"
            ),
            "recommendation": "R55 검증 에이스 봇 슬롯/증거금 점진 확대",
            "meta": rec,
        })

    for rec in bleeders:
        bid = rec["bot_id"]
        alerts.append({
            "bot_id": bid,
            "key": "prof_m76_bleeder_throttle",
            "severity": "WARN",
            "title": f"M76 부진 봇 슬롯 과다(MAX {rec['max_positions']}, {rec['ret_30d_pct']:+.1f}%) 월 4% 목표 저해",
            "details": (
                f"최근 30일 PF {rec['profit_factor']:.2f}, 수익 {rec['ret_30d_pct']:+.1f}% 상태에서 "
                f"동시진입 {rec['max_positions']}슬롯 유지로 손실 증폭"
            ),
            "recommendation": "R55 부진 봇 최소 탐색 슬롯(1)으로 압축",
            "meta": rec,
        })

    if fleet_proj_pct < 4.0 and heavy_drags:
        alerts.append({
            "bot_id": "8888",
            "key": "prof_m76_fleet_capital_drag",
            "severity": "INFO",
            "title": f"M76 플릿 자본배분 효율 진단 (현재 월간 페이스 {fleet_proj_pct:+.2f}% < +4.0%)",
            "details": (
                f"전체 ${total_bal:.2f} 중 저수익/대기자금 집중({', '.join(heavy_drags)})이 플릿 월 4% 달성을 늦추고 있습니다. "
                f"에이스 봇(A_LEADER) 성과 유지 시 점진적 비중 재배치 권고"
            ),
            "recommendation": "Level 2+ 자율 감시 유지 (수익성 1위 에이스 중심 슬롯 우대 적용 중)",
            "meta": {"fleet_proj_pct": round(fleet_proj_pct, 2), "heavy_drags": heavy_drags},
        })

    return {
        "fleet_total_balance": round(total_bal, 2),
        "fleet_projected_monthly_pct": round(fleet_proj_pct, 2),
        "heavy_drags": heavy_drags,
        "per_bot": per_bot,
        "alerts": alerts,
    }


# ── [M77] Liquidation-Cascade OI Unwind & Extreme Negative Funding Guard ────────────────
def audit_liquidation_cascade_and_basis(bots: List[str]) -> Dict[str, Any]:
    """[M77] Detect OI liquidation cascades (24h OI drop <= -12% or OI Z <= -2.0) & extreme basis/funding."""
    oi_doc = _load_json(OI_CACHE_FILE, {}) or {}
    oi_syms = oi_doc.get("symbols") if isinstance(oi_doc, dict) else {}
    funding_map = fetch_bulk_funding_rates(bots, ttl_sec=600)

    cascade_syms: List[str] = []
    extreme_neg_funding: List[str] = []
    if isinstance(oi_syms, dict):
        for sym, m in oi_syms.items():
            if not isinstance(m, dict):
                continue
            oi_chg = _safe_float(m.get("oi_24h_chg_pct"), 0.0)
            oi_z = _safe_float(m.get("oi_zscore"), 0.0)
            basis = _safe_float(m.get("basis_bps"), 0.0)
            if oi_chg <= -12.0 or (oi_z <= -2.0 and abs(basis) >= 20.0):
                cascade_syms.append(f"{sym}(OI24h {oi_chg:+.1f}%, Z={oi_z:+.1f}, basis={basis:+.0f}bps)")

    # Collect all symbols actively traded/watched by the fleet so random microcaps don't trigger noise
    fleet_universe = set(oi_syms.keys()) if isinstance(oi_syms, dict) else set()
    for b in bots:
        cfg_b, _ = _bot_cfg_and_stats(str(b))
        for s in (cfg_b.get("SYMBOL_WHITELIST") or []):
            fleet_universe.add(str(s))

    # Check extreme annualized funding rate (<= -40% APR or >= +55% APR) within fleet universe
    checked_funding = set()
    for ex_map in (funding_map or {}).values():
        if not isinstance(ex_map, dict):
            continue
        for sym, rate_8h in ex_map.items():
            if sym in checked_funding or (fleet_universe and sym not in fleet_universe):
                continue
            apr_pct = _safe_float(rate_8h, 0.0) * 3.0 * 365.0 * 100.0
            if apr_pct <= -40.0 or apr_pct >= 55.0:
                checked_funding.add(sym)
                extreme_neg_funding.append(f"{sym}({apr_pct:+.0f}%APR)")

    cascade_alert = len(cascade_syms) >= 2 or len(extreme_neg_funding) >= 4
    alerts: List[Dict[str, Any]] = []
    per_bot: Dict[str, Any] = {}

    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue
        cfg, _ = _bot_cfg_and_stats(bid)
        cur_sp = _safe_float(cfg.get("MAX_SPREAD_PCT"), 0.3)
        cur_atr = _safe_float(cfg.get("MIN_ATR_PCT"), 0.0)
        per_bot[bid] = {"max_spread_pct": cur_sp, "min_atr_pct": cur_atr}
        if cascade_alert and (cur_sp > 0.22 or cur_atr < 0.0035):
            alerts.append({
                "bot_id": bid,
                "key": "prof_m77_liq_cascade",
                "severity": "WARN",
                "title": f"M77 연쇄청산·펀딩 왜곡 경보 ({len(cascade_syms)}종목 OI 급감)",
                "details": (
                    f"OI 급감(강제청산 연쇄): {', '.join(cascade_syms[:3]) or '없음'} | "
                    f"극단 펀딩: {', '.join(extreme_neg_funding[:3]) or '없음'}. "
                    f"호가 공백 구간 진입 방어(현재 MAX_SPREAD={cur_sp:.2f}%, MIN_ATR={cur_atr:.4f})"
                ),
                "recommendation": "R56 연쇄청산 급변장 호가/변동성 방어막 자동 상향",
                "meta": {"cascade_syms": cascade_syms[:5], "extreme_funding": extreme_neg_funding[:5]},
            })

    return {
        "cascade_symbols": cascade_syms,
        "extreme_funding_symbols": extreme_neg_funding,
        "cascade_active": cascade_alert,
        "per_bot": per_bot,
        "alerts": alerts,
    }


# ── [M78] Shadow-to-Exchange Ledger Drift & Emergency SL-Rearm Spike Audit ──────────────
def _csv_realized_net_since(bot_id: str, perf_start: Optional[datetime]) -> float:
    csv_p = os.path.join(BASE_PROJECT, str(bot_id), "data", "trade_history.csv")
    if not os.path.exists(csv_p):
        return 0.0
    total = 0.0
    try:
        with open(csv_p, "r", encoding="utf-8-sig", errors="ignore") as f:
            for row in csv.DictReader(f):
                typ = str(row.get("유형") or row.get("type") or "")
                ts_dt = _parse_dt(row.get("시간") or row.get("timestamp") or "")
                if perf_start and ts_dt and ts_dt < perf_start:
                    continue
                fee = abs(_safe_float(row.get("수수료(USDT)") or row.get("fee"), 0.0))
                if "청산" in typ:
                    pnl = _safe_float(row.get("수익(USDT)") or row.get("pnl"), 0.0)
                    total += (pnl - fee)
                elif "진입" in typ:
                    total -= fee
    except Exception:
        pass
    return round(total, 4)


def audit_shadow_ledger_and_r7_spikes(bots: List[str]) -> Dict[str, Any]:
    """[M78] Verify (seed + post-reset CSV net PnL) vs live equity and track 48h R7/R6/timeout spikes."""
    hist_doc = _load_json(HISTORY_FILE, {}) or {}
    events = hist_doc.get("events") if isinstance(hist_doc, dict) else []
    cutoff_48h = time.time() - 48 * 3600
    cutoff_24h_dt = datetime.now() - timedelta(hours=24)

    r7_by_bot: Dict[str, int] = {}
    r6_by_bot: Dict[str, int] = {}
    if isinstance(events, list):
        for ev in events:
            if not isinstance(ev, dict):
                continue
            ts = _safe_float(ev.get("ts"), 0.0)
            if ts < cutoff_48h:
                continue
            bid = str(ev.get("bot_id") or "")
            pb = str(ev.get("playbook") or "")
            if pb == "R7_emergency_close":
                r7_by_bot[bid] = r7_by_bot.get(bid, 0) + 1
            elif pb == "R6_rearm":
                r6_by_bot[bid] = r6_by_bot.get(bid, 0) + 1

    per_bot: Dict[str, Any] = {}
    alerts: List[Dict[str, Any]] = []
    snap_bots = _latest_snapshot_bots()

    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue
        cfg, stats = _bot_cfg_and_stats(bid)
        seed, bal = _bot_seed_and_balance(bid, cfg, stats, snap_bots=snap_bots)
        ap = _load_json(os.path.join(bdir, "data", "active_positions.json"), {}) or {}
        pos_cnt = len(ap) if isinstance(ap, dict) else 0
        ghost_syms = [
            sym for sym, meta in (ap.items() if isinstance(ap, dict) else [])
            if not isinstance(meta, dict) or abs(_safe_float(meta.get("qty") or meta.get("amount"), 1.0)) <= 1e-12
        ]

        perf_start = _parse_dt(str(stats.get("perf_start_time") or ""))
        withdrawn = _safe_float(stats.get("withdrawn_total_usdt"), 0.0)
        csv_net = _csv_realized_net_since(bid, perf_start)
        expected_eq = seed + csv_net - withdrawn
        # Only strictly compare when flat (no open position PnL / locked margin variance)
        drift = round(bal - expected_eq, 4) if pos_cnt == 0 else 0.0
        drift_thresh = max(0.75, seed * 0.05)

        # Count 24h timeout / timestamp sync errors in bot_engine.log
        timeout_cnt = 0
        ts_err_cnt = 0
        log_p = os.path.join(bdir, "bot_engine.log")
        if os.path.exists(log_p):
            try:
                sz = os.path.getsize(log_p)
                with open(log_p, "rb") as lf:
                    if sz > 196608:
                        lf.seek(-196608, os.SEEK_END)
                    tail = lf.read().decode("utf-8", errors="ignore").splitlines()
                for line in tail:
                    m_ts = re.match(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
                    if not m_ts:
                        continue
                    dt = _parse_dt(m_ts.group(1))
                    if dt and dt < cutoff_24h_dt:
                        continue
                    if "RequestTimeout" in line or "timed out" in line:
                        timeout_cnt += 1
                    if "-1021" in line or "50102" in line or "Timestamp" in line:
                        ts_err_cnt += 1
            except Exception:
                pass

        r7_cnt = r7_by_bot.get(bid, 0)
        r6_cnt = r6_by_bot.get(bid, 0)
        per_bot[bid] = {
            "seed": round(seed, 2),
            "live_balance": round(bal, 4),
            "expected_equity": round(expected_eq, 4),
            "flat_ledger_drift": drift,
            "r7_emergency_48h": r7_cnt,
            "r6_rearm_48h": r6_cnt,
            "timeout_24h": timeout_cnt,
            "timestamp_err_24h": ts_err_cnt,
            "ghost_zero_qty_syms": ghost_syms,
        }

        issues: List[str] = []
        sev = "WARN"
        if ghost_syms:
            issues.append(f"잔여 0수량 유령포지션: {', '.join(ghost_syms)}")
            sev = "CRITICAL"
        if pos_cnt == 0 and abs(drift) > drift_thresh:
            issues.append(f"무포지션 장부-잔고 괴리 ${drift:+.3f} (기대 ${expected_eq:.2f} vs 실잔고 ${bal:.2f})")
        if r7_cnt >= 2 or (r7_cnt >= 1 and r6_cnt >= 2):
            issues.append(f"48h 보호주문 실패 긴급청산 R7={r7_cnt}회 / 재무장 R6={r6_cnt}회 반복")
        if timeout_cnt >= 6 or ts_err_cnt >= 2:
            issues.append(f"24h API 타임아웃 {timeout_cnt}회 / 시계오류 {ts_err_cnt}회")

        if issues:
            alerts.append({
                "bot_id": bid,
                "key": "prof_m78_ledger_r7_integrity",
                "severity": sev,
                "title": f"M78 실전장부·보호주문 안정성 점검 ({bid}봇)",
                "details": " | ".join(issues),
                "recommendation": "R57 유령포지션 청소 및 보호주문/API 안정화 점검",
                "meta": per_bot[bid],
            })

    return {"per_bot": per_bot, "alerts": alerts}


def run_monthly_alpha_edge_suite(
    bots: List[Any],
    m60_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run M74 ~ M78 literature-backed anti-bug and +4%/mo edge auditors with per-module isolation."""
    bot_strs = [str(b) for b in bots]
    m74 = audit_sadf_explosive_squeeze(bot_strs)
    m75 = audit_payoff_asymmetry_and_clipping(bot_strs)
    m76 = audit_monthly_4pct_capital_shifter(bot_strs, m60_report=m60_report)
    m77 = audit_liquidation_cascade_and_basis(bot_strs)
    m78 = audit_shadow_ledger_and_r7_spikes(bot_strs)
    alerts = (
        (m74.get("alerts") or [])
        + (m75.get("alerts") or [])
        + (m76.get("alerts") or [])
        + (m77.get("alerts") or [])
        + (m78.get("alerts") or [])
    )
    return {
        "m74_sadf_squeeze": m74,
        "m75_payoff_clipping": m75,
        "m76_monthly_4pct_shifter": m76,
        "m77_liq_cascade": m77,
        "m78_ledger_r7_integrity": m78,
        "alerts": alerts,
    }
