#!/usr/bin/env python3
"""
8888 — Quantitative Alpha, Microstructure & Adaptive Capital Auditor (`core/quant_alpha_auditor.py`)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Implements literature-backed quantitative monitoring modules M57 ~ M63 targeting >= +4%/month net return:
  - M57: Small-Account Fee-to-Target Edge Gate, Taker Ratio & Rounding Amplification (Perold IS)
  - M58: Bulk-Volume VPIN & Order-Book Imbalance (OBI) Toxic Order Flow Filter (Easley/López de Prado)
  - M59: Shadow Paper Twin Execution Alpha Leakage & Post-Only Chasing Audit
  - M60: Deflated Sharpe Ratio (DSR) & Probabilistic Sharpe Ratio (PSR) (Bailey & López de Prado / Harvey-Liu)
  - M61: Volatility-Managed Sizing & Fractional Kelly Risk Efficiency (Moreira & Muir 2017)
  - M62: Multi-Armed Bandit (Thompson Sampling CVaR-Adjusted) Dynamic Capital Rebalancer
  - M63: Zero-Trade Starvation & Over-Filtering Conjunction Trap Detector
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import math
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from core.profitability_phase1_auditor import (
    _atomic_write_json,
    _bot_exchange,
    _load_json,
    _parse_dt,
    _safe_float,
    load_paired_trades,
    sym_to_binance_inst,
    sym_to_okx_inst,
)
from watchdog_common import BASE_8888, BASE_PROJECT, get_fixed_compound_pct, http_get_json

VPIN_CACHE_FILE = os.path.join(BASE_8888, "data", "quant_vpin_cache.json")
CONTRACT_SIZES_FILE = os.path.join(BASE_8888, "data", "contract_sizes.json")
BANDIT_STATE_FILE = os.path.join(BASE_8888, "data", "quant_bandit_state.json")

_POST_ONLY_REJ_RE = re.compile(r"(-5022|post[- ]?only|could not be executed as maker|51015)", re.I)
_SIGNAL_RAW_RE = re.compile(r"(LONG|SHORT)\s*(?:\(|진입|신호)|\[.*?차단\]", re.I)
_BLOCK_REASON_RE = re.compile(r"\[([^\]]*차단[^\]]*)\]")


def _norm_cdf(x: float) -> float:
    """Standard normal CDF via math.erf."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam's rational approximation for inverse standard normal CDF."""
    p = max(1e-9, min(1.0 - 1e-9, float(p)))
    a = (-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00)
    b = (-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
         3.754408661907416e+00)
    plow, phigh = 0.02425, 1.0 - 0.02425
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0]*q + c[1])*q + c[2])*q + c[3])*q + c[4])*q + c[5]) / ((((d[0]*q + d[1])*q + d[2])*q + d[3])*q + 1.0)
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return (((((a[0]*r + a[1])*r + a[2])*r + a[3])*r + a[4])*r + a[5]) * q / (((((b[0]*r + b[1])*r + b[2])*r + b[3])*r + b[4])*r + 1.0)
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0]*q + c[1])*q + c[2])*q + c[3])*q + c[4])*q + c[5]) / ((((d[0]*q + d[1])*q + d[2])*q + d[3])*q + 1.0)


def _bot_cfg(bot_id: str) -> Dict[str, Any]:
    return _load_json(os.path.join(BASE_PROJECT, str(bot_id), "config.json"), {}) or {}


def _bot_seed(bot_id: str) -> float:
    st = _load_json(os.path.join(BASE_PROJECT, str(bot_id), "data", "stats.json"), {}) or {}
    return max(1.0, _safe_float(st.get("seed_money"), 10.0))


def _tail_log_lines(bot_id: str, max_bytes: int = 262144) -> List[str]:
    lp = os.path.join(BASE_PROJECT, str(bot_id), "bot_engine.log")
    if not os.path.exists(lp):
        return []
    try:
        with open(lp, "rb") as f:
            f.seek(0, os.SEEK_END)
            sz = f.tell()
            f.seek(max(0, sz - max_bytes))
            return f.read().decode("utf-8", errors="ignore").splitlines()
    except Exception:
        return []


# ── [M57] Small-Account Fee-to-Target Edge Gate & Rounding Amplification ──────────────

def audit_small_account_fee_edge_gate(bots: List[str]) -> Dict[str, Any]:
    """[M57] Measure Taker fill ratio, cost-to-gross-edge ratio, and minNotional rounding amplification."""
    cs_doc = _load_json(CONTRACT_SIZES_FILE, {}) or {}
    okx_cs = cs_doc.get("OKX") or {}
    per_bot: Dict[str, Any] = {}
    alerts: List[Dict[str, Any]] = []

    for bid in [str(b) for b in bots]:
        cfg = _bot_cfg(bid)
        ex = _bot_exchange(bid, cfg)
        margin_cfg = max(0.5, _safe_float(cfg.get("MARGIN_USDT"), 2.0))
        lev_cfg = max(1.0, _safe_float(cfg.get("LEVERAGE"), 3.0))
        intended_notional = margin_cfg * lev_cfg
        prefer_maker = bool(cfg.get("PREFER_MAKER_ORDER", False))

        trades = [t for t in load_paired_trades(bid, lookback_days=30) if t.get("has_entry")]
        recent = trades[-20:]
        if not recent:
            per_bot[bid] = {"n": 0, "prefer_maker": prefer_maker}
            continue

        taker_cnt = 0
        amp_cnt = 0
        fee_rates_rt: List[float] = []
        win_gross_vals: List[float] = []
        gross_vals: List[float] = []
        all_fees: List[float] = []
        amp_ratios: List[float] = []
        net_vals: List[float] = []

        for tr in recent:
            sym = str(tr.get("symbol") or "")
            ct_sz = _safe_float(okx_cs.get(sym), 1.0) if ex == "okx" else 1.0
            notional = _safe_float(tr.get("notional"), 0.0) * (ct_sz if ct_sz > 0 else 1.0)
            fee_tot = _safe_float(tr.get("fee"), 0.0)
            gross = _safe_float(tr.get("pnl"), 0.0)
            net_pnl = _safe_float(tr.get("net_pnl"), gross - fee_tot)
            all_fees.append(fee_tot)
            gross_vals.append(gross)
            net_vals.append(net_pnl)
            if gross > 0:
                win_gross_vals.append(gross)

            if notional > 0:
                rt_pct = (fee_tot / notional) * 100.0
                fee_rates_rt.append(rt_pct)
                # Maker+Maker <= ~0.045%, Maker+Taker ~0.07%, Taker+Taker ~0.10%
                if rt_pct >= 0.075:
                    taker_cnt += 1
                ratio = notional / max(1e-9, intended_notional)
                amp_ratios.append(ratio)
                if ratio > 1.35:
                    amp_cnt += 1

        n = len(recent)
        taker_ratio = taker_cnt / n if n else 0.0
        amp_rate = amp_cnt / len(amp_ratios) if amp_ratios else 0.0
        sum_fees = sum(all_fees)
        sum_win_gross = sum(win_gross_vals)
        gross_sum = sum(gross_vals)
        cost_to_win_edge = (sum_fees / sum_win_gross) if sum_win_gross > 1e-9 else (9.99 if sum_fees > 0 else 0.0)
        fee_to_gross_edge = (
            (sum_fees / gross_sum)
            if gross_sum > 1e-9
            else (cost_to_win_edge if sum_win_gross > 1e-9 else (9.99 if sum_fees > 0 else 0.0))
        )
        net_sum = sum(net_vals)
        avg_rt_fee_bps = round(float(np.mean(fee_rates_rt)) * 100.0, 2) if fee_rates_rt else 0.0

        per_bot[bid] = {
            "n": n,
            "prefer_maker": prefer_maker,
            "taker_fill_ratio": round(taker_ratio, 3),
            "avg_roundtrip_fee_bps": avg_rt_fee_bps,
            "cost_to_win_edge": round(cost_to_win_edge, 3),
            "fee_to_gross_edge": round(fee_to_gross_edge, 3),
            "rounding_amp_rate": round(amp_rate, 3),
            "avg_notional_vs_target": round(float(np.mean(amp_ratios)), 2) if amp_ratios else 1.0,
            "net_20": round(net_sum, 4),
        }

        if n >= 5 and (
            (cost_to_win_edge > 0.45 and net_sum <= 0)
            or (gross_sum > 1e-9 and fee_to_gross_edge > 0.60 and net_sum <= 0)
            or (taker_ratio >= 0.65 and net_sum <= 0)
            or amp_rate >= 0.35
        ):
            sev = (
                "CRITICAL"
                if (cost_to_win_edge > 0.80 and net_sum < 0)
                or (taker_ratio >= 0.80 and net_sum < 0)
                or amp_rate >= 0.50
                else "WARN"
            )
            alerts.append({
                "bot_id": bid,
                "key": "prof_m57_fee_edge_gate",
                "severity": sev,
                "title": f"M57 수수료·반올림 기대값 잠식 (Cost/WinEdge {cost_to_win_edge*100:.0f}%, Taker {taker_ratio*100:.0f}%)",
                "details": (
                    f"최근 {n}건: 왕복수수료 {avg_rt_fee_bps:.1f}bps | Cost/WinEdge={cost_to_win_edge:.2f} | "
                    f"Taker비중={taker_ratio*100:.0f}% | 반올림과대비율={amp_rate*100:.0f}% | Net=${net_sum:+.4f}"
                ),
                "recommendation": "R38 Post-Only/Maker 우선 활성화 및 최소 기대목표 게이트 보강",
            })

    return {"per_bot": per_bot, "alerts": alerts}


# ── [M58] Bulk-Volume VPIN & Order-Book Imbalance (OBI) Toxic Flow Filter ───────────

def _fetch_vpin_obi_for_symbol(ex: str, sym: str) -> Dict[str, Any]:
    """Compute 5m Bulk-Volume VPIN and top-5 depth OBI using public REST endpoints."""
    vpin = 0.0
    obi = 0.0
    bars: List[Tuple[float, float, float]] = []  # (open, close, vol)

    if ex == "binance":
        sid = sym_to_binance_inst(sym)
        kl, _ = http_get_json(f"https://fapi.binance.com/fapi/v1/klines?symbol={sid}&interval=5m&limit=40", timeout=5.0)
        if isinstance(kl, list):
            for r in kl:
                try:
                    bars.append((float(r[1]), float(r[4]), float(r[5])))
                except (TypeError, ValueError, IndexError):
                    continue
        dp, _ = http_get_json(f"https://fapi.binance.com/fapi/v1/depth?symbol={sid}&limit=5", timeout=5.0)
        if isinstance(dp, dict):
            bv = sum(float(x[1]) for x in (dp.get("bids") or [])[:5])
            av = sum(float(x[1]) for x in (dp.get("asks") or [])[:5])
            if bv + av > 0:
                obi = (bv - av) / (bv + av)
    else:
        iid = sym_to_okx_inst(sym)
        kl, _ = http_get_json(f"https://www.okx.com/api/v5/market/candles?instId={iid}&bar=5m&limit=40", timeout=5.0)
        rows = (kl or {}).get("data") if isinstance(kl, dict) else None
        if isinstance(rows, list):
            for r in reversed(rows):
                try:
                    bars.append((float(r[1]), float(r[4]), float(r[5])))
                except (TypeError, ValueError, IndexError):
                    continue
        dp, _ = http_get_json(f"https://www.okx.com/api/v5/market/books?instId={iid}&sz=5", timeout=5.0)
        bdata = ((dp or {}).get("data") or [None])[0] if isinstance(dp, dict) else None
        if isinstance(bdata, dict):
            bv = sum(float(x[1]) for x in (bdata.get("bids") or [])[:5])
            av = sum(float(x[1]) for x in (bdata.get("asks") or [])[:5])
            if bv + av > 0:
                obi = (bv - av) / (bv + av)

    if len(bars) >= 15:
        dps = [c - o for o, c, _ in bars]
        sigma = max(1e-9, float(np.std(dps)))
        imb_ratios: List[float] = []
        for o, c, v in bars[-12:]:
            if v <= 0:
                continue
            z = (c - o) / sigma
            vb = v * _norm_cdf(z)
            vs = v - vb
            imb_ratios.append(abs(vb - vs) / v)
        if imb_ratios:
            vpin = float(np.mean(imb_ratios))

    return {"vpin": round(vpin, 3), "obi": round(obi, 3), "ts": time.time()}


def audit_vpin_obi_toxic_flow(bots: List[str]) -> Dict[str, Any]:
    """[M58] Detect high-VPIN / extreme-OBI toxic order flow endangering Mean Reversion entries."""
    cache = _load_json(VPIN_CACHE_FILE, {}) or {}
    now_ts = time.time()

    # Collect priority symbols (held positions + top whitelist core pairs, max 10 network fetches per cycle)
    pair_targets: List[Tuple[str, str]] = []
    bot_info: Dict[str, Dict[str, Any]] = {}
    for bid in [str(b) for b in bots]:
        cfg = _bot_cfg(bid)
        ex = _bot_exchange(bid, cfg)
        strat = str(cfg.get("STRATEGY_NAME") or ((cfg.get("DASHBOARD_META") or {}).get("strategy")) or "")
        act = _load_json(os.path.join(BASE_PROJECT, bid, "data", "active_positions.json"), {}) or {}
        held = list(act.keys()) if isinstance(act, dict) else []
        wl = list(cfg.get("SYMBOL_WHITELIST") or [])[:3]
        bot_info[bid] = {"exchange": ex, "strategy": strat, "held": held, "watch": list(dict.fromkeys(held + wl))}
        for s in held:
            if (ex, s) not in pair_targets:
                pair_targets.append((ex, s))
    for bid, info in bot_info.items():
        for s in info["watch"]:
            if len(pair_targets) >= 10:
                break
            if (info["exchange"], s) not in pair_targets:
                pair_targets.append((info["exchange"], s))

    updated_cache = dict(cache)
    for ex, sym in pair_targets[:10]:
        ck = f"{ex}:{sym}"
        rec = cache.get(ck)
        if isinstance(rec, dict) and (now_ts - _safe_float(rec.get("ts"), 0.0)) < 180:
            continue
        try:
            updated_cache[ck] = _fetch_vpin_obi_for_symbol(ex, sym)
        except Exception:
            pass
    _atomic_write_json(VPIN_CACHE_FILE, updated_cache)

    toxic_symbols: List[Dict[str, Any]] = []
    for ex, sym in pair_targets:
        rec = updated_cache.get(f"{ex}:{sym}") or {}
        vpin = _safe_float(rec.get("vpin"), 0.0)
        obi = _safe_float(rec.get("obi"), 0.0)
        if vpin >= 0.62 or abs(obi) >= 0.68:
            toxic_symbols.append({"exchange": ex, "symbol": sym, "vpin": vpin, "obi": obi})

    per_bot: Dict[str, Any] = {}
    alerts: List[Dict[str, Any]] = []
    for bid, info in bot_info.items():
        _s_low = info["strategy"].lower()
        _is_pure_trend = any(k in _s_low for k in ("bbts", "trend", "추세", "don", "kc", "sqz"))
        is_mr = (not _is_pure_trend) and any(k in _s_low for k in ("mean", "mr", "퓨전", "fusion", "ensemble"))
        bot_toxic = [x for x in toxic_symbols if x["exchange"] == info["exchange"] and x["symbol"] in info["watch"]]
        held_toxic = [x for x in bot_toxic if x["symbol"] in info["held"]]
        per_bot[bid] = {
            "is_mean_reversion": is_mr,
            "toxic_watch_count": len(bot_toxic),
            "toxic_held": held_toxic,
        }
        if is_mr and (held_toxic or len(bot_toxic) >= 2):
            desc = ", ".join(f"{x['symbol']}(VPIN={x['vpin']:.2f},OBI={x['obi']:+.2f})" for x in (held_toxic or bot_toxic)[:3])
            alerts.append({
                "bot_id": bid,
                "key": "prof_m58_vpin_toxic_flow",
                "severity": "WARN",
                "title": f"M58 독성 주문흐름(VPIN/OBI) 역추세 경보 ({len(held_toxic or bot_toxic)}종목)",
                "details": f"세력 일방향 쏠림 감지: {desc} — 역추세 지정가 역선택(물림) 주의",
                "recommendation": "R39 독성 구간 역추세 SL/진입 보수화 검토",
            })

    return {"per_bot": per_bot, "toxic_symbols": toxic_symbols, "alerts": alerts}


# ── [M59] Shadow Paper Twin Execution Alpha Leakage Audit ─────────────────────────────

def audit_shadow_paper_twin_leakage(
    bots: List[str],
    m37_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """[M59] Compare realized net PnL vs frictionless paper gross PnL + Post-Only reject chasing drag."""
    m37_pb = (m37_report or {}).get("per_bot") or {}
    per_bot: Dict[str, Any] = {}
    alerts: List[Dict[str, Any]] = []

    for bid in [str(b) for b in bots]:
        trades = [t for t in load_paired_trades(bid, lookback_days=30) if t.get("has_entry")]
        if len(trades) < 5:
            per_bot[bid] = {"n": len(trades)}
            continue

        cfg = _bot_cfg(bid)
        margin_cfg = max(0.5, _safe_float(cfg.get("MARGIN_USDT"), 2.0))
        lev_cfg = max(1.0, _safe_float(cfg.get("LEVERAGE"), 3.0))
        avg_is_bps = _safe_float((m37_pb.get(bid) or {}).get("avg_is_bps"), 0.0)

        gross_total = sum(_safe_float(t.get("pnl"), 0.0) for t in trades)
        fee_total = sum(_safe_float(t.get("fee"), 0.0) for t in trades)
        net_total = sum(_safe_float(t.get("net_pnl"), _safe_float(t.get("pnl"), 0.0) - _safe_float(t.get("fee"), 0.0)) for t in trades)
        est_slip_usdt = max(0.0, avg_is_bps) / 10000.0 * (margin_cfg * lev_cfg) * len(trades)
        paper_twin_pnl = gross_total + est_slip_usdt
        leakage_usdt = fee_total + est_slip_usdt

        lines = _tail_log_lines(bid, 196608)
        po_rej = sum(1 for ln in lines if _POST_ONLY_REJ_RE.search(ln))
        strategy_ok_exec_bad = (paper_twin_pnl > 0.05 and net_total <= 0.0)

        per_bot[bid] = {
            "n": len(trades),
            "paper_twin_pnl": round(paper_twin_pnl, 4),
            "realized_net_pnl": round(net_total, 4),
            "leakage_usdt": round(leakage_usdt, 4),
            "avg_is_bps": round(avg_is_bps, 2),
            "post_only_rejects_recent": po_rej,
            "strategy_ok_exec_bad": strategy_ok_exec_bad,
        }

        if strategy_ok_exec_bad or (avg_is_bps > 18.0 and len(trades) >= 5) or po_rej >= 15:
            sev = "CRITICAL" if strategy_ok_exec_bad else "WARN"
            alerts.append({
                "bot_id": bid,
                "key": "prof_m59_shadow_exec_leakage",
                "severity": sev,
                "title": f"M59 실행 알파 누수 감지 (이론 ${paper_twin_pnl:+.2f} vs 실전 ${net_total:+.2f})",
                "details": (
                    f"수수료+슬리피지 누수 ${leakage_usdt:.2f} | IS={avg_is_bps:+.1f}bps | "
                    f"Post-Only 거절 {po_rej}회"
                ),
                "recommendation": "R40 지정가 대기시간(POST_ONLY_WAIT_SEC)/체결 파라미터 조정",
            })

    return {"per_bot": per_bot, "alerts": alerts}


# ── [M60] Deflated Sharpe Ratio (DSR) & Probabilistic Sharpe Ratio (PSR) ────────────────

def _sample_moments(xs: List[float]) -> Tuple[float, float, float, float]:
    """Return (mean, std, skewness, pearson_kurtosis) safely."""
    arr = np.asarray(xs, dtype=float)
    n = len(arr)
    if n < 2:
        return (float(arr[0]) if n == 1 else 0.0), 0.0, 0.0, 3.0
    mu = float(np.mean(arr))
    sd = float(np.std(arr, ddof=1))
    if sd <= 1e-12:
        return mu, 0.0, 0.0, 3.0
    z = (arr - mu) / sd
    skew = float(np.mean(z ** 3))
    kurt = float(np.mean(z ** 4))
    return mu, sd, skew, max(1.0, kurt)


def _psr(sr: float, sr_star: float, n: int, skew: float, kurt: float) -> float:
    """Bailey & López de Prado Probabilistic Sharpe Ratio."""
    if n < 3:
        return 0.5
    denom_sq = max(1e-6, 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr ** 2))
    z = ((sr - sr_star) * math.sqrt(n - 1.0)) / math.sqrt(denom_sq)
    return _norm_cdf(z)


def audit_deflated_probabilistic_sharpe(bots: List[str]) -> Dict[str, Any]:
    """[M60] Compute PSR(0), PSR(4%/mo), and multi-trial Deflated Sharpe Ratio (DSR) per bot."""
    bot_strs = [str(b) for b in bots]
    raw_stats: Dict[str, Dict[str, Any]] = {}
    sr_list: List[float] = []

    for bid in bot_strs:
        seed = _bot_seed(bid)
        trades = load_paired_trades(bid, lookback_days=30)
        rets = [_safe_float(t.get("net_pnl"), 0.0) / seed for t in trades]
        n = len(rets)
        mu, sd, skew, kurt = _sample_moments(rets)
        sr = (mu / sd) if sd > 1e-12 else 0.0
        # Monthly target (+4%/mo) translated to per-trade target SR* using realized monthly trade count
        n_eff = max(n, 15)
        target_ret_per_trade = 0.04 / n_eff
        sr_4pct = (target_ret_per_trade / sd) if sd > 1e-12 else 0.0
        if n >= 5:
            sr_list.append(sr)
        raw_stats[bid] = {
            "n": n,
            "mean_ret": mu,
            "std_ret": sd,
            "skew": skew,
            "kurtosis": kurt,
            "sr_trade": sr,
            "sr_4pct": sr_4pct,
            "psr_0": _psr(sr, 0.0, n, skew, kurt),
            "psr_4pct": _psr(sr, sr_4pct, n, skew, kurt),
            "net_30d": round(sum(_safe_float(t.get("net_pnl"), 0.0) for t in trades), 4),
        }

    # Cross-bot variance of SR across K=len(bots) trials for DSR (Bailey & López de Prado 2014)
    k_trials = max(2, len(bot_strs))
    var_sr = float(np.var(sr_list, ddof=1)) if len(sr_list) >= 2 else 0.01
    euler_g = 0.5772156649
    sr_star_dsr = math.sqrt(max(1e-6, var_sr)) * (
        (1.0 - euler_g) * _norm_ppf(1.0 - 1.0 / k_trials)
        + euler_g * _norm_ppf(1.0 - 1.0 / (k_trials * math.e))
    )

    per_bot: Dict[str, Any] = {}
    alerts: List[Dict[str, Any]] = []
    for bid in bot_strs:
        st = raw_stats[bid]
        n = st["n"]
        dsr = _psr(st["sr_trade"], sr_star_dsr, n, st["skew"], st["kurtosis"]) if n >= 5 else 0.5
        psr_0 = st["psr_0"]
        if n >= 20 and psr_0 >= 0.85 and (dsr >= 0.40 or st["psr_4pct"] >= 0.75):
            tier = "VERIFIED_ALPHA"
        elif n >= 15 and psr_0 <= 0.30:
            tier = "NEGATIVE_EDGE"
        elif n >= 8 and st["sr_trade"] > 0:
            tier = "LUCKY_OR_EMERGING"
        else:
            tier = "INSUFFICIENT_OR_FLAT"

        cfg = _bot_cfg(bid)
        use_cmp = bool(cfg.get("USE_AUTO_COMPOUND", False))
        per_bot[bid] = {
            "n": n,
            "sr_trade": round(st["sr_trade"], 4),
            "skew": round(st["skew"], 3),
            "kurtosis": round(st["kurtosis"], 2),
            "psr_0": round(psr_0, 3),
            "psr_4pct": round(st["psr_4pct"], 3),
            "dsr": round(dsr, 3),
            "dsr_threshold_sr": round(sr_star_dsr, 4),
            "stat_tier": tier,
            "net_30d": st["net_30d"],
        }

        if tier == "VERIFIED_ALPHA" and not use_cmp:
            alerts.append({
                "bot_id": bid,
                "key": "prof_m60_dsr_psr",
                "severity": "INFO",
                "title": f"M60 통계적 진성 알파 검증 완료 (PSR={psr_0*100:.0f}%, DSR={dsr*100:.0f}%)",
                "details": f"N={n}건 다중검정·왜도({st['skew']:+.2f})·첨도({st['kurtosis']:.1f}) 보정 통과 (월4%달성확률 {st['psr_4pct']*100:.0f}%)",
                "recommendation": "R41 진성 알파 봇 자동복리(USE_AUTO_COMPOUND) 승격 후보",
            })
        elif tier == "NEGATIVE_EDGE" and use_cmp and get_fixed_compound_pct(bid) is None:
            alerts.append({
                "bot_id": bid,
                "key": "prof_m60_dsr_psr",
                "severity": "WARN",
                "title": f"M60 통계적 음(-)의 기대값 봇 복리 차단 필요 (PSR={psr_0*100:.0f}%, DSR={dsr*100:.0f}%)",
                "details": f"N={n}건 30일 순손익 ${st['net_30d']:+.2f} — 우위 미검증 상태에서 복리 가동 중",
                "recommendation": "R41 미검증/음(-) 기대값 봇 복리 해제 및 고정 최소마진 전환",
            })

    return {"per_bot": per_bot, "sr_star_dsr": round(sr_star_dsr, 4), "alerts": alerts}


# ── [M61] Volatility-Managed Sizing & Fractional Kelly Risk Efficiency ──────────────────

def audit_vol_managed_fractional_kelly(
    bots: List[str],
    m60_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """[M61] Moreira & Muir (2017) 1/sigma^2 volatility scaling + 0.25-Fractional Kelly check."""
    m60_pb = (m60_report or {}).get("per_bot") or {}
    per_bot: Dict[str, Any] = {}
    alerts: List[Dict[str, Any]] = []

    for bid in [str(b) for b in bots]:
        seed = _bot_seed(bid)
        cfg = _bot_cfg(bid)
        cur_cmp = _safe_float(cfg.get("AUTO_COMPOUND_PCT"), 18.0)
        cur_margin = _safe_float(cfg.get("MARGIN_USDT"), 2.0)
        trades = load_paired_trades(bid, lookback_days=30)
        rets = [_safe_float(t.get("net_pnl"), 0.0) / seed for t in trades]
        n = len(rets)
        if n < 8:
            per_bot[bid] = {"n": n, "vol_scale": 1.0, "frac_kelly_pct": None}
            continue

        arr = np.asarray(rets, dtype=float)
        var_base = max(1e-8, float(np.var(arr, ddof=1)))
        recent_arr = arr[-min(7, n):]
        var_recent = max(1e-8, float(np.var(recent_arr, ddof=1)) if len(recent_arr) >= 3 else var_base)
        vol_ratio = var_recent / var_base
        vol_scale = max(0.50, min(1.40, var_base / var_recent))

        mu = float(np.mean(arr))
        full_kelly = max(0.0, min(1.0, mu / var_base)) if mu > 0 else 0.0
        frac_kelly = 0.25 * full_kelly
        # Map fractional kelly * vol_scale onto safe AUTO_COMPOUND_PCT [10%, 28%]
        target_cmp = max(10.0, min(28.0, round(10.0 + frac_kelly * 45.0 * vol_scale, 1)))
        stat_tier = (m60_pb.get(bid) or {}).get("stat_tier") or ""

        per_bot[bid] = {
            "n": n,
            "cur_compound_pct": cur_cmp,
            "cur_margin_usdt": cur_margin,
            "vol_ratio_recent_vs_base": round(vol_ratio, 2),
            "vol_scale": round(vol_scale, 2),
            "full_kelly_pct": round(full_kelly * 100.0, 1),
            "frac_kelly_025_pct": round(frac_kelly * 100.0, 1),
            "target_compound_pct": target_cmp,
            "stat_tier": stat_tier,
        }

        if vol_ratio >= 1.90 and cur_cmp >= 20.0 and mu <= 0 and get_fixed_compound_pct(bid) is None:
            alerts.append({
                "bot_id": bid,
                "key": "prof_m61_vol_kelly",
                "severity": "WARN",
                "title": f"M61 전략 변동성 급증 대비 복리 과다 (분산 {vol_ratio:.1f}배, 복리 {cur_cmp:.0f}%)",
                "details": f"최근 7건 변동성이 30일 기준 대비 {vol_ratio:.2f}배 확대 | 0.25-Kelly 적정복리 {target_cmp:.1f}%",
                "recommendation": "R42 변동성 역비례(1/σ²) 리스크 축소 권고",
            })
        elif stat_tier == "VERIFIED_ALPHA" and vol_scale >= 1.05 and target_cmp >= cur_cmp + 3.0:
            alerts.append({
                "bot_id": bid,
                "key": "prof_m61_vol_kelly",
                "severity": "INFO",
                "title": f"M61 저변동·검증알파 비중 확대 여력 ({cur_cmp:.0f}%→{target_cmp:.0f}%)",
                "details": f"안정적 분산비({vol_ratio:.2f}x) + 0.25-Kelly={frac_kelly*100:.1f}% — 월 4%+ 가속 적합",
                "recommendation": "R42 검증 알파 봇 목표 복리 비율 상향",
            })

    return {"per_bot": per_bot, "alerts": alerts}


# ── [M62] Multi-Armed Bandit (Thompson Sampling CVaR-Adjusted) Dynamic Allocator ────────

def audit_bandit_capital_allocation(
    bots: List[str],
    m60_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """[M62] Hourly-seeded Thompson Sampling over CVaR-penalized per-trade returns."""
    bot_strs = [str(b) for b in bots]
    m60_pb = (m60_report or {}).get("per_bot") or {}
    posteriors: Dict[str, Dict[str, Any]] = {}
    samples_by_bot: Dict[str, np.ndarray] = {}

    # Seed RNG by current hour so scores stay stable across 5-minute watchdog cycles
    rng = np.random.default_rng(int(time.time() // 3600))
    n_draws = 500

    for bid in bot_strs:
        seed = _bot_seed(bid)
        trades = load_paired_trades(bid, lookback_days=30)
        # CVaR-penalized trade utility: penalize single-trade loss exceeding 1.5% of seed
        utils: List[float] = []
        for t in trades:
            r = _safe_float(t.get("net_pnl"), 0.0) / seed
            tail_pen = 0.35 * max(0.0, (-r) - 0.015)
            utils.append(r - tail_pen)

        n = len(utils)
        # Weakly informative Normal prior (mu0=0.0, n0=6)
        n0 = 6.0
        if n >= 2:
            arr = np.asarray(utils, dtype=float)
            mu_hat = float(np.mean(arr))
            sd_hat = max(0.004, float(np.std(arr, ddof=1)))
            post_mu = (n * mu_hat) / (n + n0)
            post_se = sd_hat / math.sqrt(n + n0)
        elif n == 1:
            post_mu = utils[0] / (1.0 + n0)
            post_se = 0.015 / math.sqrt(1.0 + n0)
        else:
            post_mu = 0.0
            post_se = 0.015 / math.sqrt(n0)

        # Monthly frequency scaling so Thompson Sampling ranks expected 30-day return (>= 4%/mo goal)
        raw_draw = rng.normal(loc=post_mu, scale=post_se, size=n_draws)
        monthly_freq = float(max(1, n))
        samples_by_bot[bid] = raw_draw * monthly_freq
        posteriors[bid] = {
            "n": n,
            "post_mean_pct": round(post_mu * 100.0, 3),
            "post_monthly_pct": round(post_mu * monthly_freq * 100.0, 2),
            "post_se_pct": round(post_se * 100.0, 3),
            "psr_0": (m60_pb.get(bid) or {}).get("psr_0"),
            "net_30d": (m60_pb.get(bid) or {}).get("net_30d"),
        }

    mat = np.vstack([samples_by_bot[b] for b in bot_strs])  # (K, n_draws)
    winners = np.argmax(mat, axis=0)
    win_probs: Dict[str, float] = {}
    for idx, bid in enumerate(bot_strs):
        prob = float(np.mean(winners == idx))
        win_probs[bid] = round(prob, 3)
        posteriors[bid]["bandit_win_prob"] = win_probs[bid]

    _atomic_write_json(BANDIT_STATE_FILE, {
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "posteriors": posteriors,
    })

    alerts: List[Dict[str, Any]] = []
    top_bots = [
        b for b, p in sorted(win_probs.items(), key=lambda x: -x[1])
        if p >= 0.16 and _safe_float(posteriors[b].get("net_30d"), 0.0) > 0 and posteriors[b]["n"] >= 15
    ]
    weak_bots = [
        b for b, p in win_probs.items()
        if p <= 0.03 and _safe_float(posteriors[b].get("net_30d"), 0.0) < 0 and posteriors[b]["n"] >= 15
    ]

    if top_bots:
        desc = ", ".join(f"{b}({win_probs[b]*100:.0f}%)" for b in top_bots[:3])
        for tb in top_bots[:2]:
            tb_cfg = _bot_cfg(tb)
            tb_cmp = _safe_float(tb_cfg.get("AUTO_COMPOUND_PCT"), 18.0)
            if (not tb_cfg.get("USE_AUTO_COMPOUND", False)) or tb_cmp < 22.0:
                alerts.append({
                    "bot_id": tb,
                    "key": "prof_m62_bandit_allocation",
                    "severity": "INFO",
                    "title": f"M62 Bandit 승자 예산 집중 권장 [{desc}]",
                    "details": f"Thompson Sampling 500회 추출 승률 상위({win_probs[tb]*100:.0f}%) | 하위 탐색군: {','.join(weak_bots) or '없음'}",
                    "recommendation": "R43 승자 봇 복리/예산 집중 및 부진 봇 최소 탐색 유지",
                    "meta": {"role": "winner", "top_bots": top_bots, "weak_bots": weak_bots, "win_probs": win_probs},
                })
    for wb in weak_bots:
        if get_fixed_compound_pct(wb) is not None:
            continue
        wb_cfg = _bot_cfg(wb)
        if wb_cfg.get("USE_AUTO_COMPOUND", False) or int(_safe_float(wb_cfg.get("MAX_POSITIONS"), 1)) > 1:
            alerts.append({
                "bot_id": wb,
                "key": "prof_m62_bandit_allocation",
                "severity": "WARN",
                "title": f"M62 Bandit 부진 봇 최소 탐색 슬롯 압축 ({win_probs[wb]*100:.0f}%)",
                "details": f"Thompson Sampling 승률 {win_probs[wb]*100:.1f}% · 30일 순손익 ${_safe_float(posteriors[wb].get('net_30d'), 0):+.2f} — 복리 해제 및 1슬롯 탐색 유지",
                "recommendation": "R43 부진 봇 자동복리 해제 및 최소 1슬롯 탐색 유지",
                "meta": {"role": "weak", "top_bots": top_bots, "weak_bots": weak_bots, "win_probs": win_probs},
            })

    return {"per_bot": posteriors, "win_probs": win_probs, "top_bots": top_bots, "weak_bots": weak_bots, "alerts": alerts}


# ── [M63] Zero-Trade Starvation & Over-Filtering Conjunction Trap Detector ──────────────

def audit_zero_trade_starvation(bots: List[str]) -> Dict[str, Any]:
    """[M63] Detect multi-filter signal starvation (>72h idle with high filter block rate)."""
    now_dt = datetime.now()
    per_bot: Dict[str, Any] = {}
    alerts: List[Dict[str, Any]] = []

    for bid in [str(b) for b in bots]:
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue
        cfg = _bot_cfg(bid)
        stats_doc = _load_json(os.path.join(bdir, "data", "stats.json"), {}) or {}
        _perf_dt = None
        try:
            _ps = str(stats_doc.get("perf_start_time") or "").strip()
            if _ps:
                _perf_dt = datetime.strptime(_ps[:19], "%Y-%m-%d %H:%M:%S")
        except Exception:
            _perf_dt = None
        trades = [t for t in load_paired_trades(bid, lookback_days=30) if t.get("has_entry")]
        last_entry_dt = max((t["entry_ts"] for t in trades if t.get("entry_ts")), default=None)
        if last_entry_dt is not None:
            idle_hours = (now_dt - last_entry_dt).total_seconds() / 3600.0
        elif _perf_dt is not None:
            idle_hours = max(0.0, (now_dt - _perf_dt).total_seconds() / 3600.0)
        else:
            idle_hours = 999.0

        scan_doc = _load_json(os.path.join(bdir, "scan_results.json"), {}) or {}
        scan_rows = scan_doc.get("results") or []
        scan_blocked = 0
        scan_raw_sig = 0
        block_reasons: Dict[str, int] = {}
        for row in scan_rows:
            if not isinstance(row, dict):
                continue
            reason = str(row.get("reason") or "")
            sig = str(row.get("signal") or "none").lower()
            is_blocked = "차단" in reason or (row.get("stage1_ok") is False and ("LONG" in reason or "SHORT" in reason))
            if sig != "none" or is_blocked:
                scan_raw_sig += 1
            if is_blocked:
                scan_blocked += 1
                m = _BLOCK_REASON_RE.search(reason)
                tag = m.group(1) if m else "필터차단"
                block_reasons[tag] = block_reasons.get(tag, 0) + 1

        # Also inspect recent engine log for blocked signals / cooldowns
        log_lines = _tail_log_lines(bid, 131072)
        log_blocks = sum(1 for ln in log_lines if "차단" in ln or "쿨다운" in ln or "SKIP" in ln)
        cooldown_h = _safe_float(cfg.get("COOLDOWN_HOURS"), 0.0)
        reentry_min = _safe_float(cfg.get("REENTRY_BLOCK_MIN"), 0.0)
        temp_bl = cfg.get("TEMP_SYMBOL_BLACKLIST") or []
        static_bl = cfg.get("SYMBOL_BLACKLIST") or []
        wl = cfg.get("SYMBOL_WHITELIST") or []
        wl_set = {str(s) for s in wl if isinstance(s, str)}
        active_bl = [s for s in list(temp_bl) + list(static_bl) if (not wl_set) or (str(s) in wl_set)]
        bl_ratio = (len(set(active_bl)) / max(1, len(wl))) if wl else 0.0

        total_raw = scan_raw_sig + log_blocks
        total_blk = scan_blocked + log_blocks
        block_rate = (total_blk / total_raw) if total_raw > 0 else 0.0

        per_bot[bid] = {
            "idle_hours": round(idle_hours, 1),
            "trades_30d": len(trades),
            "scan_raw_signals": scan_raw_sig,
            "scan_blocked": scan_blocked,
            "log_blocks_recent": log_blocks,
            "block_rate": round(block_rate, 3),
            "cooldown_hours": cooldown_h,
            "reentry_block_min": reentry_min,
            "symbol_blacklist_count": len(temp_bl),
            "top_block_reasons": sorted(block_reasons.items(), key=lambda x: -x[1])[:3],
        }

        over_throttled = (
            (block_rate >= 0.80 and total_blk >= 3)
            or bl_ratio >= 0.25
            or (cooldown_h >= 7.5 and reentry_min >= 480.0)
        )
        if idle_hours >= 72.0 and over_throttled:
            sev = "CRITICAL" if idle_hours >= 120.0 and (block_rate >= 0.85 or bl_ratio >= 0.35) else "WARN"
            top_tag = per_bot[bid]["top_block_reasons"][0][0] if per_bot[bid]["top_block_reasons"] else "장기재진입차단/쿨다운"
            alerts.append({
                "bot_id": bid,
                "key": "prof_m63_zero_trade_starvation",
                "severity": sev,
                "title": f"M63 기회 기근(과도 필터링) 감지 ({idle_hours:.0f}h 무진입, 차단률 {block_rate*100:.0f}%)",
                "details": (
                    f"최근 진입 경과 {idle_hours:.1f}h | 주 차단원인: {top_tag} | "
                    f"쿨다운={cooldown_h:.1f}h | 재진입차단={reentry_min:.0f}m | 제외={len(temp_bl)}종목"
                ),
                "recommendation": "R44 과도 쿨다운·재진입차단·블랙리스트 필터 단계적 완화 검토",
            })

    return {"per_bot": per_bot, "alerts": alerts}


def run_quant_alpha_suite(
    bots: List[Any],
    m37_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run M57 ~ M63 cohesively with per-module isolation and return alerts + summaries."""
    bot_strs = [str(b) for b in bots]
    errors: Dict[str, str] = {}
    alerts: List[Dict[str, Any]] = []

    def _safe(name: str, fn, *args, **kwargs) -> Dict[str, Any]:
        try:
            res = fn(*args, **kwargs) or {}
            alerts.extend(res.get("alerts") or [])
            return res
        except Exception as exc:
            errors[name] = str(exc)
            return {"per_bot": {}, "alerts": [], "error": str(exc)}

    m57 = _safe("M57", audit_small_account_fee_edge_gate, bot_strs)
    m58 = _safe("M58", audit_vpin_obi_toxic_flow, bot_strs)
    m59 = _safe("M59", audit_shadow_paper_twin_leakage, bot_strs, m37_report=m37_report)
    m60 = _safe("M60", audit_deflated_probabilistic_sharpe, bot_strs)
    m61 = _safe("M61", audit_vol_managed_fractional_kelly, bot_strs, m60_report=m60)
    m62 = _safe("M62", audit_bandit_capital_allocation, bot_strs, m60_report=m60)
    m63 = _safe("M63", audit_zero_trade_starvation, bot_strs)

    return {
        "m57_fee_edge_gate": m57,
        "m58_vpin_obi_toxic": m58,
        "m59_shadow_exec_leakage": m59,
        "m60_dsr_psr": m60,
        "m61_vol_kelly": m61,
        "m62_bandit_allocation": m62,
        "m63_zero_trade_starvation": m63,
        "errors": errors,
        "alerts": alerts,
    }


