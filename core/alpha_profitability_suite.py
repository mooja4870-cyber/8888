#!/usr/bin/env python3
"""
8888 — Aegis V10 Profitability & Microstructure Unified Orchestrator (`core/alpha_profitability_suite.py`)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Executes Phase 1 (M36~M38), Phase 2 (M39, M40, M43), and Phase 3 (M41, M42, M44) safely with
per-module exception isolation, persists `data/alpha_profitability_report.json`, and returns
unified alerts and per-bot scorecards for Level 2+ autonomous remediation.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import os
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from core.profitability_phase1_auditor import (
    _atomic_write_json,
    _load_json,
    audit_cusum_sprt_edge_decay,
    audit_mae_mfe_exit_efficiency,
    audit_slippage_and_spread_atr,
)
from core.profitability_phase2_auditor import (
    audit_directional_expectancy_skew,
    audit_funding_carry_and_settlement_whipsaw,
    audit_intraday_weekend_seasonality,
)
from core.profitability_phase3_auditor import (
    audit_live_correlation_and_hrp_budget,
    audit_oi_basis_crowding,
    audit_shadow_signals_and_post_exit_drift,
)
from core.profitability_phase4_auditor import run_four_season_maintenance_audit
from core.quant_alpha_auditor import run_quant_alpha_suite
from core.structural_integrity_auditor import run_structural_integrity_suite
from core.monthly_alpha_edge_auditor import run_monthly_alpha_edge_suite
from watchdog_common import BASE_8888

ALPHA_REPORT_FILE = os.path.join(BASE_8888, "data", "alpha_profitability_report.json")


def run_alpha_profitability_suite(
    bots: List[Any],
    baselines_doc: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run M36~M44 profitability diagnostics cleanly and persist report JSON."""
    t0 = time.time()
    bot_strs = [str(b) for b in bots]
    if baselines_doc is None:
        baselines_doc = _load_json(os.path.join(BASE_8888, "strategy_baselines.json"), {}) or {}

    errors: Dict[str, str] = {}
    alerts: List[Dict[str, Any]] = []

    def _safe_call(name: str, fn, *args, **kwargs) -> Dict[str, Any]:
        try:
            res = fn(*args, **kwargs) or {}
            alerts.extend(res.get("alerts") or [])
            return res
        except Exception as exc:
            errors[name] = str(exc)
            return {"per_bot": {}, "alerts": [], "error": str(exc)}

    m36 = _safe_call("M36", audit_mae_mfe_exit_efficiency, bot_strs)
    m37 = _safe_call("M37", audit_slippage_and_spread_atr, bot_strs)
    m38 = _safe_call("M38", audit_cusum_sprt_edge_decay, bot_strs, baselines_doc)

    m39 = _safe_call("M39", audit_funding_carry_and_settlement_whipsaw, bot_strs)
    m40 = _safe_call("M40", audit_intraday_weekend_seasonality, bot_strs)
    m43 = _safe_call("M43", audit_directional_expectancy_skew, bot_strs)

    m41 = _safe_call("M41", audit_oi_basis_crowding, bot_strs)
    m42 = _safe_call("M42", audit_live_correlation_and_hrp_budget, bot_strs)
    m44 = _safe_call("M44", audit_shadow_signals_and_post_exit_drift, bot_strs)
    p4 = _safe_call("M51_M54", run_four_season_maintenance_audit, bot_strs, m43_report=m43)
    qa = _safe_call("M57_M63", run_quant_alpha_suite, bot_strs, m37_report=m37)
    si = _safe_call("M66_M69", run_structural_integrity_suite, bot_strs, baselines_doc=baselines_doc)
    me = _safe_call(
        "M74_M78",
        run_monthly_alpha_edge_suite,
        bot_strs,
        m60_report=qa.get("m60_dsr_psr") or {},
    )

    per_bot_summary: Dict[str, Dict[str, Any]] = {}
    hrp_weights = m42.get("hrp_weights") or {}
    rec_risk = m42.get("recommended_risk_pct") or {}

    for bid in bot_strs:
        per_bot_summary[bid] = {
            "m36": (m36.get("per_bot") or {}).get(bid, {}),
            "m37": (m37.get("per_bot") or {}).get(bid, {}),
            "m38": (m38.get("per_bot") or {}).get(bid, {}),
            "m39": (m39.get("per_bot") or {}).get(bid, {}),
            "m40": (m40.get("per_bot") or {}).get(bid, {}),
            "m41": (m41.get("per_bot") or {}).get(bid, {}),
            "m42": {
                "hrp_weight": hrp_weights.get(bid),
                "recommended_risk_pct": rec_risk.get(bid),
            },
            "m43": (m43.get("per_bot") or {}).get(bid, {}),
            "m44": (m44.get("per_bot") or {}).get(bid, {}),
            "m57": ((qa.get("m57_fee_edge_gate") or {}).get("per_bot") or {}).get(bid, {}),
            "m58": ((qa.get("m58_vpin_obi_toxic") or {}).get("per_bot") or {}).get(bid, {}),
            "m59": ((qa.get("m59_shadow_exec_leakage") or {}).get("per_bot") or {}).get(bid, {}),
            "m60": ((qa.get("m60_dsr_psr") or {}).get("per_bot") or {}).get(bid, {}),
            "m61": ((qa.get("m61_vol_kelly") or {}).get("per_bot") or {}).get(bid, {}),
            "m62": ((qa.get("m62_bandit_allocation") or {}).get("per_bot") or {}).get(bid, {}),
            "m63": ((qa.get("m63_zero_trade_starvation") or {}).get("per_bot") or {}).get(bid, {}),
            "m74": ((me.get("m74_sadf_squeeze") or {}).get("per_bot") or {}).get(bid, {}),
            "m75": ((me.get("m75_payoff_clipping") or {}).get("per_bot") or {}).get(bid, {}),
            "m76": ((me.get("m76_monthly_4pct_shifter") or {}).get("per_bot") or {}).get(bid, {}),
            "m77": ((me.get("m77_liq_cascade") or {}).get("per_bot") or {}).get(bid, {}),
            "m78": ((me.get("m78_ledger_r7_integrity") or {}).get("per_bot") or {}).get(bid, {}),
        }

    elapsed = round(time.time() - t0, 2)
    report = {
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": elapsed,
        "modules": [
            "M36", "M37", "M38", "M39", "M40", "M41", "M42", "M43", "M44",
            "M51", "M52", "M53", "M54", "M55", "M56",
            "M57", "M58", "M59", "M60", "M61", "M62", "M63",
            "M66", "M67", "M68", "M69", "M70", "M71", "M72", "M73",
            "M74", "M75", "M76", "M77", "M78",
        ],
        "errors": errors,
        "m36_mae_mfe": m36,
        "m37_slippage_spread": m37,
        "m38_cusum_sprt": m38,
        "m39_funding_carry": m39,
        "m40_seasonality": m40,
        "m41_oi_crowding": m41,
        "m42_corr_hrp": m42,
        "m43_dir_skew": m43,
        "m44_shadow_drift": m44,
        "m51_m54_four_season": p4.get("state") or {},
        "m57_m63_quant_alpha": qa,
        "m66_m69_structural_integrity": si,
        "m74_m78_monthly_alpha_edge": me,
        "per_bot_summary": per_bot_summary,
        "alerts": alerts,
    }
    _atomic_write_json(ALPHA_REPORT_FILE, report)
    return report
