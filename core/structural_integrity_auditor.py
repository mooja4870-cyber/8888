#!/usr/bin/env python3
"""
8888 — Aegis V13 Structural Integrity & Watchdog Meta-Self-Auditor (`core/structural_integrity_auditor.py`)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Prevents silent strategy-killing bugs, config inversions, watchdog ping-pong, and directional pile-ups:
  - M66: Same-symbol revenge re-entry loop & trader.py cooldown code invariant audit
  - M67: Config invariant (TS/BE inversion, SL floor vs baseline, stale vol_baselines, twin overlap) audit
  - M68: Watchdog self-conflict / field oscillation / excessive restart ping-pong audit
  - M69: Fleet-wide directional concentration (100% 1-way skew) & active-position symbol overlap audit
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import csv
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from core.profitability_phase1_auditor import (
    BASE_8888,
    BASE_PROJECT,
    _load_json,
    _parse_dt,
    _safe_float,
)

HISTORY_FILE = os.path.join(BASE_8888, "data", "auto_remediation_history.json")
FOUR_SEASON_STATE_FILE = os.path.join(BASE_8888, "data", "four_season_state.json")
# Baseline timestamp after v1.26.0 structural fix so pre-fix Dec 13 afternoon UNI loops aren't re-flagged forever
REVENGE_AUDIT_EPOCH = "2026-12-13 14:35:00"


def _load_bot_cfg(bid: str) -> Dict[str, Any]:
    cfg = _load_json(os.path.join(BASE_PROJECT, str(bid), "config.json"), {}) or {}
    return cfg if isinstance(cfg, dict) else {}


# ── [M66] Revenge Re-entry Loop & Cooldown Code-Invariant Audit ─────────────────────────────
def audit_revenge_loop_and_code_invariants(
    bots: List[str],
    baselines_doc: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Detect rapid same-symbol re-entry after SL closes and scan trader.py for cooldown-bypass bugs."""
    per_bot: Dict[str, Dict[str, Any]] = {}
    alerts: List[Dict[str, Any]] = []
    cutoff_dt = max(
        _parse_dt(REVENGE_AUDIT_EPOCH) or datetime.min,
        datetime.now() - timedelta(days=3),
    )

    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue

        cfg = _load_bot_cfg(bid)
        reentry_min = _safe_float(cfg.get("REENTRY_BLOCK_MIN"), 60.0)
        trader_p = os.path.join(bdir, "core", "trader.py")
        trader_txt = ""
        if os.path.exists(trader_p):
            try:
                with open(trader_p, "r", encoding="utf-8", errors="ignore") as f:
                    trader_txt = f.read()
            except Exception:
                trader_txt = ""

        # 1) Static code-invariant check on trader.py
        has_quarantine_pop = (
            "QUARANTINE RELEASE" in trader_txt
            and "self.symbol_cooldown_until.pop" in trader_txt
        )
        # Ensure trigger_symbol_cooldown checks existing longer cooldown before overwriting
        trig_match = re.search(r"def trigger_symbol_cooldown\(.*?(?=\n    def |\Z)", trader_txt, re.S)
        lacks_monotonic_cd = bool(
            trig_match and ("_cur > _new" not in trig_match.group(0) and "max(" not in trig_match.group(0))
        )

        # 2) Live trade_history.csv scan for rapid re-entry (< min(120, REENTRY_BLOCK_MIN)*0.75 min after SL)
        revenge_hits: List[Dict[str, Any]] = []
        csv_p = os.path.join(bdir, "data", "trade_history.csv")
        stats_p = os.path.join(bdir, "data", "stats.json")
        perf_start = _parse_dt(str((_load_json(stats_p, {}) or {}).get("perf_start_time") or ""))
        eff_cutoff = max(cutoff_dt, perf_start or datetime.min)
        req_gap_min = max(30.0, min(180.0, reentry_min * 0.75))

        if os.path.exists(csv_p):
            try:
                last_loss_close: Dict[str, Tuple[datetime, float]] = {}
                with open(csv_p, "r", encoding="utf-8-sig", errors="ignore") as f:
                    for row in csv.DictReader(f):
                        ts_dt = _parse_dt(row.get("시간") or row.get("timestamp") or "")
                        if ts_dt is None or ts_dt < eff_cutoff:
                            continue
                        sym = str(row.get("심볼") or row.get("symbol") or "").strip()
                        typ = str(row.get("유형") or row.get("type") or "").strip()
                        pnl = _safe_float(row.get("수익(USDT)") or row.get("pnl"), 0.0)
                        if not sym:
                            continue
                        if "청산" in typ:
                            if pnl < -1e-6:
                                last_loss_close[sym] = (ts_dt, pnl)
                        elif "진입" in typ and sym in last_loss_close:
                            prev_dt, prev_pnl = last_loss_close[sym]
                            gap_min = (ts_dt - prev_dt).total_seconds() / 60.0
                            if 0.0 <= gap_min < req_gap_min:
                                revenge_hits.append({
                                    "symbol": sym,
                                    "gap_min": round(gap_min, 1),
                                    "prev_pnl": round(prev_pnl, 4),
                                    "reentry_at": ts_dt.strftime("%Y-%m-%d %H:%M:%S"),
                                })
                            last_loss_close.pop(sym, None)
            except Exception:
                pass

        issues = []
        if has_quarantine_pop:
            issues.append("QUARANTINE_RELEASE 쿨다운 조기삭제 코드 잔존")
        if lacks_monotonic_cd:
            issues.append("trigger_symbol_cooldown 단기덮어쓰기 위험")
        if revenge_hits:
            last_h = revenge_hits[-1]
            issues.append(
                f"손절 후 {last_h['gap_min']:.1f}분 만에 동일종목({last_h['symbol']}) 재진입 ({len(revenge_hits)}회)"
            )
        if reentry_min < 120.0:
            issues.append(f"REENTRY_BLOCK_MIN={reentry_min:.0f}분(<120분) 취약")

        per_bot[bid] = {
            "has_quarantine_pop": has_quarantine_pop,
            "lacks_monotonic_cd": lacks_monotonic_cd,
            "reentry_block_min": reentry_min,
            "revenge_hits_count": len(revenge_hits),
            "revenge_hits": revenge_hits[-5:],
            "issues": issues,
        }

        if issues:
            alerts.append({
                "bot_id": bid,
                "key": "prof_m66_revenge_reentry",
                "severity": "CRITICAL" if (has_quarantine_pop or lacks_monotonic_cd or revenge_hits) else "WARN",
                "title": f"M66 손절 후 재진입 쿨다운·코드 방어선 결함 ({len(issues)}건)",
                "details": " | ".join(issues),
                "recommendation": "R45 쿨다운 조기해제 코드 제거 및 재진입 금지 하한(>=180분) 자율 복구",
                "meta": per_bot[bid],
            })

    return {"per_bot": per_bot, "alerts": alerts}


# ── [M67] Config Invariant, Vol-Baseline Epoch & Duplicate Strategy Audit ───────────────────
def audit_config_and_baseline_invariants(
    bots: List[str],
    baselines_doc: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Check TS>BE inversion, stale R30 vol_baselines, SL/TP floor violations, and same-exchange twins."""
    per_bot: Dict[str, Dict[str, Any]] = {}
    alerts: List[Dict[str, Any]] = []
    bl_bots = (baselines_doc or {}).get("bots") if isinstance(baselines_doc, dict) else {}
    fs_doc = _load_json(FOUR_SEASON_STATE_FILE, {}) or {}
    vol_baselines = fs_doc.get("vol_baselines") if isinstance(fs_doc.get("vol_baselines"), dict) else {}

    twin_buckets: Dict[Tuple[str, str, str, int], List[str]] = {}

    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue

        cfg = _load_bot_cfg(bid)
        exch = str(cfg.get("EXCHANGE_ID") or ("okx" if int(bid) <= 8406 else "binance")).lower()
        tf = str(cfg.get("TIMEFRAME") or "1h").lower()
        strat = str(cfg.get("STRATEGY_NAME") or (cfg.get("DASHBOARD_META") or {}).get("strategy") or "")
        key_len = int(_safe_float(cfg.get("DON_LEN") or cfg.get("BB_PERIOD") or cfg.get("ROC_LEN"), 0))
        if strat:
            fam = re.sub(r"\s*\(.*?\)", "", strat).strip()
            twin_buckets.setdefault((exch, fam, tf, key_len), []).append(bid)

        issues: List[str] = []
        ts_act = _safe_float(cfg.get("TRAILING_ACTIVATE_PCT"), 0.0)
        be_trig = _safe_float(cfg.get("BE_GUARD_TRIGGER_PCT"), 0.0)
        ts_be_inverted = bool(cfg.get("USE_BE_GUARD") and cfg.get("USE_TRAILING_STOP") and ts_act > be_trig + 0.0005 and be_trig > 0)
        # Intentional wide trend runner (Donchian/EMA 4h with TS>=3.0% and BE=2.4~2.6%) is normal; flag tight 1h Fusion/MR inversions
        is_fusion_or_mr = ("퓨전" in strat or "BB MR" in strat or (cfg.get("BBTS_SL_ATR_MULT") is not None and not cfg.get("DON_LEN")))
        if ts_be_inverted and is_fusion_or_mr:
            issues.append(f"TS({ts_act*100:.1f}%) > BE({be_trig*100:.1f}%) 본절 선차단 역전")

        don_sl = _safe_float(cfg.get("DON_SL_ATR_MULT"), 0.0)
        if "Donchian" in strat and 0 < don_sl < 1.8:
            issues.append(f"DON_SL_ATR_MULT={don_sl:.2f}(<1.8 과도축소)")

        # Check stale vol_baselines mismatch vs strategy_effective_since
        stale_vb = False
        if bid in vol_baselines and isinstance(vol_baselines[bid], dict):
            vb = vol_baselines[bid]
            if "Donchian" in strat and _safe_float(vb.get("DON_SL_ATR_MULT"), 2.0) < 1.8:
                stale_vb = True
                issues.append("구전략 vol_baselines 잔존(R30 덮어쓰기 위험)")

        per_bot[bid] = {
            "ts_be_inverted": bool(ts_be_inverted and is_fusion_or_mr),
            "don_sl_low": bool("Donchian" in strat and 0 < don_sl < 1.8),
            "stale_vol_baseline": stale_vb,
            "issues": issues,
        }
        if issues:
            alerts.append({
                "bot_id": bid,
                "key": "prof_m67_config_invariant",
                "severity": "CRITICAL" if (stale_vb or per_bot[bid]["don_sl_low"]) else "WARN",
                "title": f"M67 설정 불변식 위반 감지 ({len(issues)}건)",
                "details": " | ".join(issues),
                "recommendation": "R46 트레일링/본절 역전 교정 및 구전략 vol_baselines 정화",
                "meta": per_bot[bid],
            })

    # Same-exchange identical twin strategy check
    twins_found = {str(k): v for k, v in twin_buckets.items() if len(v) >= 2}
    if twins_found:
        desc = "; ".join(f"{k}: {', '.join(v)}" for k, v in twins_found.items())
        alerts.append({
            "bot_id": "8888",
            "key": "prof_m67_twin_overlap",
            "severity": "WARN",
            "title": f"M67 동일 거래소·동일 전략 중복 봇 감지 ({len(twins_found)}쌍)",
            "details": desc,
            "recommendation": "동일 파라미터 쌍둥이 봇의 주기(DON_LEN/BB) 또는 종목 차별화 권장",
            "meta": {"twins": twins_found},
        })

    return {"per_bot": per_bot, "twins": twins_found, "alerts": alerts}


# ── [M68] Watchdog Self-Conflict / Ping-Pong & Restart Storm Audit ─────────────────────────
def audit_watchdog_pingpong(bots: List[str]) -> Dict[str, Any]:
    """Detect opposing mutations on the same bot+field within 24h or >=3 restarts in 2h."""
    hdoc = _load_json(HISTORY_FILE, {}) or {}
    events = hdoc.get("events") if isinstance(hdoc.get("events"), list) else []
    now = time.time()

    field_ops: Dict[Tuple[str, str], List[Tuple[float, str, str]]] = {}
    restarts_2h: Dict[str, List[float]] = {}

    for ev in events:
        if not isinstance(ev, dict):
            continue
        ts = _safe_float(ev.get("ts"), 0.0)
        bid = str(ev.get("bot_id") or "")
        pb = str(ev.get("playbook") or "")
        if not bid or ts <= 0 or (now - ts) > 86400 or pb in ("R8_auto_rollback",):
            continue

        # Count autonomous restarts (exclude R00 manual boss audits)
        acts_txt = " ".join(str(a) for a in (ev.get("actions") or []))
        if not pb.startswith("R00_boss") and ("재기동 완료" in acts_txt or pb == "deferred_apply"):
            if (now - ts) <= 7200:
                restarts_2h.setdefault(bid, []).append(ts)

        for a in (ev.get("actions") or []):
            m = re.match(r"([A-Z0-9_]+)\s*:\s*([^→\s]+)\s*→\s*([^\s(]+)", str(a).strip())
            if not m:
                continue
            fld, old_s, new_s = m.group(1), m.group(2), m.group(3)
            # Determine numeric direction when possible
            try:
                ov = float(re.sub(r"[^0-9.+-]", "", old_s))
                nv = float(re.sub(r"[^0-9.+-]", "", new_s))
                direction = "UP" if nv > ov else ("DOWN" if nv < ov else "SAME")
            except Exception:
                direction = f"{old_s}->{new_s}"
            if direction != "SAME":
                field_ops.setdefault((bid, fld), []).append((ts, direction, pb))

    alerts: List[Dict[str, Any]] = []
    per_bot: Dict[str, Dict[str, Any]] = {}

    oscillating: Dict[str, List[Dict[str, Any]]] = {}
    for (bid, fld), ops in field_ops.items():
        dirs = {o[1] for o in ops}
        if ("UP" in dirs and "DOWN" in dirs) or len(ops) >= 3:
            oscillating.setdefault(bid, []).append({
                "field": fld,
                "count_24h": len(ops),
                "directions": [o[1] for o in ops],
                "playbooks": sorted({o[2] for o in ops}),
            })

    for b in bots:
        bid = str(b)
        osc = oscillating.get(bid) or []
        r2h = len(restarts_2h.get(bid) or [])
        per_bot[bid] = {"oscillating_fields": osc, "restarts_2h": r2h}
        if osc or r2h >= 3:
            parts = []
            if osc:
                parts.append(
                    "설정 핑퐁: " + ", ".join(f"{x['field']}({'/'.join(x['directions'])}, {'·'.join(x['playbooks'])})" for x in osc)
                )
            if r2h >= 3:
                parts.append(f"2시간 내 과다 재기동 {r2h}회")
            alerts.append({
                "bot_id": bid,
                "key": "prof_m68_watchdog_pingpong",
                "severity": "CRITICAL",
                "title": f"M68 워치독 자가충돌·핑퐁 감지 ({bid}봇)",
                "details": " | ".join(parts),
                "recommendation": "R47 진동 설정키 48시간 동결 잠금(Ping-Pong Lock)",
                "meta": per_bot[bid],
            })

    return {"per_bot": per_bot, "alerts": alerts}


# ── [M69] Fleet 1-Way Directional Concentration & Same-Coin Overlap Audit ───────────────────
def audit_fleet_direction_and_overlap(bots: List[str]) -> Dict[str, Any]:
    """Monitor 7d fleet directional skew (e.g. 100% Short) and live symbol overlaps."""
    cutoff_7d = datetime.now() - timedelta(days=7)
    long_cnt = 0
    short_cnt = 0
    sym_holders: Dict[str, List[str]] = {}
    ex_sym_holders: Dict[Tuple[str, str], List[str]] = {}

    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue

        cfg = _load_bot_cfg(bid)
        exch = str(cfg.get("EXCHANGE_ID") or ("okx" if int(bid) <= 8406 else "binance")).lower()

        # Closed trades direction count (7d)
        csv_p = os.path.join(bdir, "data", "trade_history.csv")
        if os.path.exists(csv_p):
            try:
                with open(csv_p, "r", encoding="utf-8-sig", errors="ignore") as f:
                    for row in csv.DictReader(f):
                        ts_dt = _parse_dt(row.get("시간") or row.get("timestamp") or "")
                        if ts_dt is None or ts_dt < cutoff_7d:
                            continue
                        typ = str(row.get("유형") or row.get("type") or "")
                        side = str(row.get("방향") or row.get("side") or "").lower()
                        if "청산" in typ:
                            if side == "sell":
                                long_cnt += 1
                            elif side == "buy":
                                short_cnt += 1
            except Exception:
                pass

        # Live open positions symbol overlap
        ap_p = os.path.join(bdir, "data", "active_positions.json")
        ap = _load_json(ap_p, {}) or {}
        if isinstance(ap, dict):
            for sym in ap.keys():
                sym_holders.setdefault(sym, []).append(bid)
                ex_sym_holders.setdefault((exch, sym), []).append(bid)

    tot_7d = long_cnt + short_cnt
    dom_ratio = (max(long_cnt, short_cnt) / tot_7d) if tot_7d > 0 else 0.0
    dom_dir = "SHORT" if short_cnt >= long_cnt else "LONG"

    fs_doc = _load_json(FOUR_SEASON_STATE_FILE, {}) or {}
    er = _safe_float(fs_doc.get("er"), 1.0)
    heavy_overlaps = {s: v for s, v in sym_holders.items() if len(v) >= 3}

    alerts: List[Dict[str, Any]] = []
    if (tot_7d >= 20 and dom_ratio >= 0.95 and er < 0.22) or heavy_overlaps:
        det_parts = [f"7일 방향쏠림: LONG {long_cnt}건 vs SHORT {short_cnt}건 ({dom_dir} {dom_ratio*100:.0f}%), 시장효율(ER)={er:.3f}"]
        if heavy_overlaps:
            det_parts.append("3봇+ 동일종목 동시보유: " + ", ".join(f"{s}({','.join(v)})" for s, v in heavy_overlaps.items()))
        alerts.append({
            "bot_id": "8888",
            "key": "prof_m69_fleet_concentration",
            "severity": "WARN",
            "title": f"M69 전 플릿 단일방향·종목 쏠림 경보 ({dom_dir} {dom_ratio*100:.0f}%)",
            "details": " | ".join(det_parts),
            "recommendation": "R48 횡보 노이즈(ER<0.22) + 단일방향 쏠림 구간 고비중 과열 압축",
            "meta": {
                "long_7d": long_cnt,
                "short_7d": short_cnt,
                "dom_ratio": round(dom_ratio, 3),
                "dom_dir": dom_dir,
                "er": er,
                "heavy_overlaps": heavy_overlaps,
            },
        })

    return {
        "long_7d": long_cnt,
        "short_7d": short_cnt,
        "dom_ratio": round(dom_ratio, 3),
        "dom_dir": dom_dir,
        "heavy_overlaps": heavy_overlaps,
        "alerts": alerts,
    }


def run_structural_integrity_suite(
    bots: List[Any],
    baselines_doc: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run M66~M69 structural self-audit checks."""
    bot_strs = [str(b) for b in bots]
    m66 = audit_revenge_loop_and_code_invariants(bot_strs, baselines_doc)
    m67 = audit_config_and_baseline_invariants(bot_strs, baselines_doc)
    m68 = audit_watchdog_pingpong(bot_strs)
    m69 = audit_fleet_direction_and_overlap(bot_strs)
    alerts = (
        (m66.get("alerts") or [])
        + (m67.get("alerts") or [])
        + (m68.get("alerts") or [])
        + (m69.get("alerts") or [])
    )
    return {
        "m66_revenge_invariants": m66,
        "m67_config_invariants": m67,
        "m68_watchdog_pingpong": m68,
        "m69_fleet_concentration": m69,
        "alerts": alerts,
    }
