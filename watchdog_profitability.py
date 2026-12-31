#!/usr/bin/env python3
"""
8888 — Proactive Strategy Lifecycle & Threshold Monitor (watchdog_profitability.py)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
역할:
  1. strategy_baselines.json에 등록된 3~5년 실측 백테스트 기대치(MDD, 최대연패, 수수료 비중,
     최소 관측 표본일)와 실제 거래소/장부 데이터(snapshots.json, peak_assets.json, stats.json,
     trade_history.csv, config.json)를 5분 주기로 대조 감시한다.
  2. 임계치 초과, 수수료 잠식, 생존 설정 미비, 표본 검증 시점 도달 시 임의로 봇 코드나
     config.json을 수정하거나 강제 재기동하지 않고, data/lifecycle_status.json 기록 +
     data/proactive_alerts.json 등록 + Discord 사전 승인 제안 알림만 발송한다.

[보스 위임 운영 원칙 — Aegis V8 Level 2+ 완전 자율 적기 조치 (2026-11-27)]
  - 기존 5단계/2단계 다단계 승인 장벽은 전면 해제되었다.
  - Peak-MDD·수수료 적자·생존 설정 누락(config_gap) 등 감지 시 `core/auto_remediator.py`를 통해
    안전 클램프·쿨다운·사전 백업(.auto_bak)·공유 락 재기동을 거쳐 즉시 자율 적기 조치를 수행하고
    디스코드(discord_webhook_proactive.txt)로 사후 투명 보고한다.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import argparse
import csv
import fcntl
import json
import os
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta

BASE_8888 = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BASE_8888)
if BASE_8888 not in sys.path:
    sys.path.insert(0, BASE_8888)

from watchdog_common import (  # noqa: E402
    clear_proactive_alert,
    load_proactive_alerts,
    record_proactive_alert,
    setup_clean_logger,
    update_watchdog_heartbeat,
)
from core.auto_remediator import (  # noqa: E402
    audit_and_remediate_sudden_drawdown,
    dispatch_alpha_profitability_remediations,
    evaluate_and_rollback_remediations,
    flush_pending_restarts,
    remediate_bleeding_symbols,
    remediate_config_gaps,
    remediate_fee_or_alpha_decay,
    remediate_loss_streak_or_fee_warn,
    remediate_peak_mdd,
    remediate_recovery_scale_up,
    sync_peer_be_guard,
)
from core.alpha_profitability_suite import run_alpha_profitability_suite  # noqa: E402

ACTIVE_BOTS = ["8401", "8402", "8403", "8404", "8405", "8406", "8407", "8408", "8409", "8410"]
CHECK_INTERVAL_SEC = 300
LOCK_PATH = "/tmp/watchdog_profitability.lock"
LOG_PATH = os.path.join(BASE_8888, "watchdog_profitability.log")
BASELINES_PATH = os.path.join(BASE_8888, "strategy_baselines.json")
LIVE_BALANCES_PATH = os.path.join(BASE_8888, "data", "live_balances.json")
PEAK_ASSETS_PATH = os.path.join(BASE_8888, "peak_assets.json")
SNAPSHOTS_PATH = os.path.join(BASE_8888, "snapshots.json")
LIFECYCLE_STATUS_PATH = os.path.join(BASE_8888, "data", "lifecycle_status.json")

_log = setup_clean_logger(LOG_PATH)


def _atomic_save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=os.path.dirname(path), prefix=os.path.basename(path) + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def _load_json(path, default=None):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        bak = path + ".bak"
        if os.path.exists(bak):
            try:
                with open(bak, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return default


def _parse_dt(val):
    if not val or not isinstance(val, str):
        return None
    val = val.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(val[:19], fmt)
        except ValueError:
            continue
    return None


def _safe_float(val, default=0.0):
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _analyze_trade_history(csv_path, perf_start_dt, now_dt):
    """
    trade_history.csv를 읽어 perf_start_time 이후 누적 및 최근 7일 수수료·손익·연패를 집계한다.
    동일 주문ID의 분할 체결 청산은 1건의 청산 거래로 병합하여 연패 수 왜곡을 방지한다.
    """
    result = {
        "closed_trades_all": 0,
        "wins_all": 0,
        "losses_all": 0,
        "gross_pnl_all": 0.0,
        "fees_all": 0.0,
        "net_pnl_all": 0.0,
        "fee_ratio_all_pct": None,
        "fee_deficit_all": False,
        "closed_trades_7d": 0,
        "gross_pnl_7d": 0.0,
        "fees_7d": 0.0,
        "net_pnl_7d": 0.0,
        "fee_ratio_7d_pct": None,
        "fee_deficit_7d": False,
        "cur_loss_streak": 0,
        "max_loss_streak": 0,
        "first_trade_ts": None,
        "last_trade_ts": None,
    }
    if not os.path.exists(csv_path):
        return result

    cutoff_7d = now_dt - timedelta(days=7)
    grouped_closes = {}
    close_order = []
    anon_seq = 0

    try:
        with open(csv_path, "r", encoding="utf-8-sig", errors="replace") as f:
            reader = csv.DictReader(f)
            for row in reader:
                ts_str = (row.get("시간") or row.get("time") or "").strip()
                ts_dt = _parse_dt(ts_str)
                if ts_dt is None:
                    continue
                if perf_start_dt and ts_dt < perf_start_dt:
                    continue

                if result["first_trade_ts"] is None or ts_str < result["first_trade_ts"]:
                    result["first_trade_ts"] = ts_str
                if result["last_trade_ts"] is None or ts_str > result["last_trade_ts"]:
                    result["last_trade_ts"] = ts_str

                fee = abs(_safe_float(row.get("수수료(USDT)") or row.get("fee"), 0.0))
                result["fees_all"] += fee
                if ts_dt >= cutoff_7d:
                    result["fees_7d"] += fee

                row_type = (row.get("유형") or row.get("type") or "").strip()
                is_close = ("청산" in row_type) or (row_type.lower() == "close")
                if not is_close:
                    continue

                pnl = _safe_float(row.get("수익(USDT)") or row.get("pnl"), 0.0)
                sym = (row.get("심볼") or row.get("symbol") or "").strip()
                ord_id = (row.get("주문ID") or row.get("order_id") or "").strip()
                if ord_id and ord_id.lower() not in ("none", "null", "nan", "0"):
                    key = (ord_id, sym)
                else:
                    anon_seq += 1
                    key = (f"__row_{anon_seq}", sym)

                if key not in grouped_closes:
                    grouped_closes[key] = {
                        "ts": ts_dt,
                        "pnl": 0.0,
                        "close_fee": 0.0,
                        "in_7d": ts_dt >= cutoff_7d,
                    }
                    close_order.append(key)
                grouped_closes[key]["pnl"] += pnl
                grouped_closes[key]["close_fee"] += fee
                if ts_dt >= cutoff_7d:
                    grouped_closes[key]["in_7d"] = True
    except Exception as exc:
        _log(f"⚠️ CSV 파싱 오류 ({csv_path}): {exc}")
        return result

    cur_streak = 0
    max_streak = 0
    for key in sorted(close_order, key=lambda k: grouped_closes[k]["ts"]):
        item = grouped_closes[key]
        pnl = item["pnl"]
        result["closed_trades_all"] += 1
        result["gross_pnl_all"] += pnl
        if item["in_7d"]:
            result["closed_trades_7d"] += 1
            result["gross_pnl_7d"] += pnl

        # 청산가 기준 수익(또는 손익) 판별: 순수 가격차익 기준 손실(< 0) 시 연패 증가
        if pnl > 0:
            result["wins_all"] += 1
            cur_streak = 0
        elif pnl < 0:
            result["losses_all"] += 1
            cur_streak += 1
            if cur_streak > max_streak:
                max_streak = cur_streak

    result["gross_pnl_all"] = round(result["gross_pnl_all"], 4)
    result["fees_all"] = round(result["fees_all"], 4)
    result["net_pnl_all"] = round(result["gross_pnl_all"] - result["fees_all"], 4)
    result["gross_pnl_7d"] = round(result["gross_pnl_7d"], 4)
    result["fees_7d"] = round(result["fees_7d"], 4)
    result["net_pnl_7d"] = round(result["gross_pnl_7d"] - result["fees_7d"], 4)
    result["cur_loss_streak"] = cur_streak
    result["max_loss_streak"] = max_streak

    if result["closed_trades_all"] > 0:
        if result["gross_pnl_all"] > 0:
            result["fee_ratio_all_pct"] = round(
                (result["fees_all"] / result["gross_pnl_all"]) * 100.0, 1
            )
        elif result["fees_all"] > 0:
            result["fee_deficit_all"] = True
        else:
            result["fee_ratio_all_pct"] = 0.0

    if result["closed_trades_7d"] > 0:
        if result["gross_pnl_7d"] > 0:
            result["fee_ratio_7d_pct"] = round(
                (result["fees_7d"] / result["gross_pnl_7d"]) * 100.0, 1
            )
        elif result["fees_7d"] > 0:
            result["fee_deficit_7d"] = True
        else:
            result["fee_ratio_7d_pct"] = 0.0

    return result


def _fetch_live_8888_balances(timeout_sec=20):
    """data/live_balances.json(거래소 실측 캐시, <=300s) 또는 8888 /api/status에서 실시간 잔고를 조회한다."""
    doc = _load_json(LIVE_BALANCES_PATH, {}) or {}
    ts_epoch = _safe_float(doc.get("ts"), 0.0)
    bots_map = doc.get("bots") or {}
    if bots_map and ts_epoch > 0 and (time.time() - ts_epoch) <= 300:
        live = {}
        for bid, val in bots_map.items():
            fv = _safe_float(val, 0.0)
            if fv > 0:
                live[str(bid)] = fv
        if live:
            return live

    live = {}
    try:
        req = urllib.request.urlopen("http://127.0.0.1:8888/api/status", timeout=timeout_sec)
        data = json.loads(req.read().decode("utf-8"))
        for b in data.get("bots") or []:
            bid = str(b.get("name") or "")
            bal = _safe_float(b.get("ex_balance"), 0.0)
            if bid and b.get("ex_ok") and bal > 0:
                live[bid] = bal
    except Exception:
        pass
    return live


def _eval_bot(bot_id, bot_baseline, live_ex_bots, latest_snap_bots, peak_assets_map, now_dt):
    bot_dir = os.path.join(PROJECT_ROOT, bot_id)
    if os.path.exists(os.path.join(bot_dir, ".stopped")):
        return None

    stats = _load_json(os.path.join(bot_dir, "data", "stats.json"), {}) or {}
    cfg = _load_json(os.path.join(bot_dir, "config.json"), {}) or {}
    backtest = bot_baseline.get("backtest", {})
    thresholds = bot_baseline.get("thresholds", {})
    tier = int(bot_baseline.get("approval_tier", 2))
    tier_label = "Level 2+ 자율 조치"

    seed = _safe_float(stats.get("seed_money"), 0.0)
    perf_start_str = stats.get("perf_start_time")
    perf_start_dt = _parse_dt(perf_start_str)
    sample_days = 0.0
    if perf_start_dt:
        sample_days = round(max(0.0, (now_dt - perf_start_dt).total_seconds() / 86400.0), 1)

    trade_stats = _analyze_trade_history(
        os.path.join(bot_dir, "data", "trade_history.csv"), perf_start_dt, now_dt
    )

    live_bal = live_ex_bots.get(bot_id)
    snap_bal = latest_snap_bots.get(bot_id)
    if live_bal is not None and _safe_float(live_bal, 0.0) > 0:
        current_asset = round(_safe_float(live_bal, 0.0), 4)
        asset_source = "exchange_live"
    elif seed > 0:
        current_asset = round(seed + _safe_float(trade_stats.get("net_pnl_all"), 0.0), 4)
        asset_source = "csv_net_fallback"
    elif snap_bal is not None and _safe_float(snap_bal, 0.0) > 0:
        current_asset = round(_safe_float(snap_bal, 0.0), 4)
        asset_source = "snapshot_fallback"
    else:
        current_asset = None
        asset_source = "unknown"

    peak_entry = peak_assets_map.get(bot_id) or {}
    raw_peak = _safe_float(peak_entry.get("peak_asset"), 0.0)
    peak_ts = peak_entry.get("peak_ts")
    fs_state_eval = _load_json(os.path.join(BASE_8888, "data", "four_season_state.json"), {}) or {}
    fs_withdrawn = _safe_float(((fs_state_eval.get("withdrawn_by_bot") or {}).get(bot_id)), 0.0)
    withdrawn_total = max(
        _safe_float(cfg.get("WITHDRAWN_TOTAL_USDT"), 0.0),
        _safe_float(stats.get("withdrawn_total_usdt"), 0.0),
        fs_withdrawn,
    )
    mdd_eval_asset = round(current_asset + withdrawn_total, 4) if current_asset is not None else None
    if mdd_eval_asset is not None and mdd_eval_asset > raw_peak:
        peak_asset = round(mdd_eval_asset, 4)
        peak_ts = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    elif raw_peak > 0:
        peak_asset = round(raw_peak, 4)
    else:
        peak_asset = mdd_eval_asset

    peak_dd_pct = None
    abs_peak_dd = 0.0
    if peak_asset and peak_asset > 0 and mdd_eval_asset is not None:
        raw_dd = ((mdd_eval_asset - peak_asset) / peak_asset) * 100.0
        peak_dd_pct = round(min(0.0, raw_dd), 2)
        abs_peak_dd = round(max(0.0, -peak_dd_pct), 2)

    active_alerts = []

    # 1) Peak-to-Current MDD vs Survival Thresholds
    mdd_warn = float(thresholds.get("peak_mdd_warn_pct", 12.0))
    mdd_kill = float(thresholds.get("peak_mdd_kill_pct", 20.0))
    if peak_dd_pct is not None and abs_peak_dd >= mdd_kill:
        r2 = remediate_peak_mdd(bot_id, bot_dir, peak_dd_pct, True, mdd_warn, mdd_kill)
        msg = (
            f"전고점(${peak_asset:.2f}, {peak_ts or '?'}) 대비 현재자산 ${current_asset:.2f} "
            f"({peak_dd_pct:.2f}% / 허용 킬선 -{mdd_kill:.1f}% 초과)"
        )
        act_note = (
            f"자율 긴급방어 완료: {', '.join(r2['actions'])}"
            if r2.get("applied")
            else f"자율 방어 이미 적용됨/대기({r2.get('skipped')})"
        )
        record_proactive_alert(
            bot_id, "peak_mdd", "CRITICAL", f"Peak-MDD 한계 초과 ({peak_dd_pct:.1f}%)",
            msg, recommendation=act_note, cooldown_sec=21600, notify_discord=True
        )
        active_alerts.append({"key": "peak_mdd", "severity": "CRITICAL", "title": f"Peak-MDD 한계 초과 ({peak_dd_pct:.1f}%)"})
    elif peak_dd_pct is not None and abs_peak_dd >= mdd_warn:
        r2 = remediate_peak_mdd(bot_id, bot_dir, peak_dd_pct, False, mdd_warn, mdd_kill)
        msg = (
            f"전고점(${peak_asset:.2f}) 대비 현재자산 ${current_asset:.2f} "
            f"({peak_dd_pct:.2f}% / 주의 -{mdd_warn:.1f}%, 킬선 -{mdd_kill:.1f}%)"
        )
        act_note = (
            f"자율 비중축소 완료: {', '.join(r2['actions'])}"
            if r2.get("applied")
            else f"자율 방어 이미 적용됨/대기({r2.get('skipped')})"
        )
        record_proactive_alert(
            bot_id, "peak_mdd", "WARN", f"Peak-MDD 주의 구간 ({peak_dd_pct:.1f}%)",
            msg, recommendation=act_note, cooldown_sec=21600, notify_discord=True
        )
        active_alerts.append({"key": "peak_mdd", "severity": "WARN", "title": f"Peak-MDD 주의 구간 ({peak_dd_pct:.1f}%)"})
    else:
        clear_proactive_alert(bot_id, "peak_mdd")

    # 2) Fee-to-Gross Ratio Monitoring (누적 기준 우선 + 7d 충분표본 보조 감시)
    fee_warn = float(thresholds.get("max_fee_ratio_warn_pct", 50.0))
    fee_kill = float(thresholds.get("max_fee_ratio_kill_pct", 100.0))
    fr_7d = trade_stats["fee_ratio_7d_pct"]
    fr_all = trade_stats["fee_ratio_all_pct"]
    fd_7d = bool(trade_stats.get("fee_deficit_7d"))
    fd_all = bool(trade_stats.get("fee_deficit_all"))
    closed_7d = trade_stats["closed_trades_7d"]
    closed_all = trade_stats["closed_trades_all"]

    fr_7d_txt = "적자(Gross<=0)" if fd_7d else (f"{fr_7d:.1f}%" if fr_7d is not None else "—")
    fr_all_txt = "적자(Gross<=0)" if fd_all else (f"{fr_all:.1f}%" if fr_all is not None else "—")

    if closed_all >= 20 and (fd_all or (fr_all is not None and fr_all >= fee_kill)):
        lbl = "Gross<=0 적자" if fd_all else f"{fr_all:.0f}%"
        r3 = remediate_fee_or_alpha_decay(bot_id, bot_dir, f"수수료적자({lbl})", closed_all, sample_days)
        msg = (
            f"누적 수수료 비중 {fr_all_txt} (누적 Gross ${trade_stats['gross_pnl_all']:+.2f}/Fee ${trade_stats['fees_all']:.2f}, "
            f"7d {fr_7d_txt} Gross ${trade_stats['gross_pnl_7d']:+.2f}/Fee ${trade_stats['fees_7d']:.2f})"
        )
        rec = (
            f"자율 튜닝 완료: {', '.join(r3['actions'])}"
            if r3.get("applied")
            else f"수익 대비 수수료 잠식 >=100% (자율 튜닝 대기/유예: {r3.get('skipped')})"
        )
        record_proactive_alert(
            bot_id, "fee_ratio", "CRITICAL", f"누적 수수료 적자 ({lbl})",
            msg, recommendation=rec, cooldown_sec=21600, notify_discord=True
        )
        active_alerts.append({"key": "fee_ratio", "severity": "CRITICAL", "title": f"수수료 적자 ({lbl})"})
    elif (closed_all >= 20 and fr_all is not None and fr_all >= fee_warn) or (
        closed_7d >= 20 and (fd_7d or (fr_7d is not None and fr_7d >= fee_kill))
    ):
        pct_str = f"누적 {fr_all:.0f}%" if (fr_all is not None and fr_all >= fee_warn) else f"7d {fr_7d_txt}"
        r11_fee = remediate_loss_streak_or_fee_warn(
            bot_id, bot_dir, f"수수료주의({pct_str})", is_kill=False, is_fee_warn=True, closed_all=closed_all
        )
        msg = (
            f"수수료 비중 주의 ({pct_str} | 7d {fr_7d_txt} Fee ${trade_stats['fees_7d']:.2f} / "
            f"누적 {fr_all_txt} Fee ${trade_stats['fees_all']:.2f})"
        )
        rec = (
            f"Level 2+ R11/R3 자율 튜닝 완료: {', '.join(r11_fee['actions'])}"
            if r11_fee.get("applied")
            else f"Level 2+ R11/R3 자율 감시 유지 ({r11_fee.get('skipped')})"
        )
        record_proactive_alert(
            bot_id, "fee_ratio", "WARN", f"수수료 비중 주의 ({pct_str})",
            msg, recommendation=rec, cooldown_sec=21600, notify_discord=True
        )
        active_alerts.append({"key": "fee_ratio", "severity": "WARN", "title": f"수수료 비중 주의 ({pct_str})"})
    else:
        clear_proactive_alert(bot_id, "fee_ratio")

    # 3) Active Loss Streak vs Expected Max Loss Streak
    ls_warn = int(thresholds.get("max_loss_streak_warn", 8))
    ls_kill = int(thresholds.get("max_loss_streak_kill", 12))
    cur_ls = int(trade_stats["cur_loss_streak"])
    max_ls = int(trade_stats["max_loss_streak"])
    if cur_ls >= ls_kill:
        r11_ls = remediate_loss_streak_or_fee_warn(
            bot_id, bot_dir, f"{cur_ls}연패임계초과", is_kill=True, is_fee_warn=False, closed_all=closed_all
        )
        msg = f"현재 {cur_ls}연패 진행 중 (역대 기대 한계 {ls_kill}연패 도달/초과)"
        rec = (
            f"Level 2+ R11 연패 킬선 자율 방어 완료: {', '.join(r11_ls['actions'])}"
            if r11_ls.get("applied")
            else f"Level 2+ R11 연패 방어 적용 상태 유지 ({r11_ls.get('skipped')})"
        )
        record_proactive_alert(
            bot_id, "loss_streak", "CRITICAL", f"최대 연패 임계 초과 ({cur_ls}연패)",
            msg, recommendation=rec, cooldown_sec=21600, notify_discord=True
        )
        active_alerts.append({"key": "loss_streak", "severity": "CRITICAL", "title": f"{cur_ls}연패 임계 초과"})
    elif cur_ls >= ls_warn:
        r11_ls = remediate_loss_streak_or_fee_warn(
            bot_id, bot_dir, f"{cur_ls}연패주의", is_kill=False, is_fee_warn=False, closed_all=closed_all
        )
        msg = f"현재 {cur_ls}연패 진행 중 (주의 {ls_warn}연패 이상, 킬선 {ls_kill}연패)"
        rec = (
            f"Level 2+ R11 연패 주의 자율 방어 완료: {', '.join(r11_ls['actions'])}"
            if r11_ls.get("applied")
            else f"Level 2+ R11 연패 방어 감시 유지 ({r11_ls.get('skipped')})"
        )
        record_proactive_alert(
            bot_id, "loss_streak", "WARN", f"연패 주의 구간 ({cur_ls}연패)",
            msg, recommendation=rec, cooldown_sec=21600, notify_discord=True
        )
        active_alerts.append({"key": "loss_streak", "severity": "WARN", "title": f"{cur_ls}연패 주의"})
    else:
        clear_proactive_alert(bot_id, "loss_streak")

    # 4) Sample Observation Milestones (30d / 60d)
    min_days = int(thresholds.get("min_sample_days", 30))
    target_days = int(thresholds.get("review_target_days", 60))
    if sample_days >= target_days:
        msg = f"운용 표본 {sample_days:.1f}일 / 청산 {closed_all}건 (목표 검증 {target_days}일 도달)"
        rec = f"[{tier_label}] 충분한 표본 확보 완료 — R8 사후 검증 및 R9/R10 자율 최적화 자동 판정 가동 중."
        record_proactive_alert(
            bot_id, "sample_review", "WARN", f"표본 {sample_days:.0f}일 도달 (최종 검토 시점)",
            msg, recommendation=rec, cooldown_sec=86400, notify_discord=True
        )
        active_alerts.append({"key": "sample_review", "severity": "WARN", "title": f"표본 {sample_days:.0f}일 도달"})
    elif sample_days >= min_days:
        msg = f"운용 표본 {sample_days:.1f}일 / 청산 {closed_all}건 (최소 {min_days}일 충족, 목표 {target_days}일)"
        rec = f"[{tier_label}] 최소 표본 충족 — R8/R10 자율 성과 추적 활성 상태."
        record_proactive_alert(
            bot_id, "sample_review", "INFO", f"최소 표본 {min_days}일 충족 ({sample_days:.1f}일)",
            msg, recommendation=rec, cooldown_sec=86400, notify_discord=False
        )
        active_alerts.append({"key": "sample_review", "severity": "INFO", "title": f"표본 {sample_days:.0f}일 충족"})
    else:
        clear_proactive_alert(bot_id, "sample_review")

    # 5) Survival Config Gaps (Read-Only Detection + Approval Request)
    gaps = []
    cfg_mdd = _safe_float(cfg.get("MAX_DRAWDOWN_PCT"), 0.5)
    rec_mdd = float(thresholds.get("recommend_max_drawdown_pct", 0.20))
    if cfg_mdd >= 0.45:
        gaps.append(f"MAX_DRAWDOWN_PCT={cfg_mdd:.2f}(초기자본-50% 방치 → 고점기준 -{rec_mdd*100:.0f}% 킬스위치 필요)")

    cfg_dll = _safe_float(cfg.get("DAILY_LOSS_LIMIT_USDT"), 999.0)
    ref_cap = max(seed, current_asset or 0.0, 10.0)
    if cfg_dll >= 500.0 or cfg_dll > ref_cap * 0.25:
        rec_dll = round(ref_cap * float(thresholds.get("recommend_daily_loss_limit_pct_of_seed", 0.06)), 2)
        gaps.append(f"DAILY_LOSS_LIMIT_USDT={cfg_dll:.0f}(실질 무력 → 약 ${rec_dll:.2f} 현실화 필요)")

    if bool(thresholds.get("require_dynamic_regime", True)) and not bool(cfg.get("USE_DYNAMIC_REGIME", False)):
        gaps.append("USE_DYNAMIC_REGIME=False(연패 시 비중 50% 축소 미작동)")

    risk_pct = _safe_float(cfg.get("RISK_PER_TRADE_PCT"), 0.0)
    comp_pct = _safe_float(cfg.get("AUTO_COMPOUND_PCT"), 0.0)
    if risk_pct == 0.0 and not bool(cfg.get("USE_AUTO_COMPOUND", False)) and comp_pct <= 0.0:
        gaps.append("포지션 사이징 비활성(RISK_PER_TRADE_PCT=0 & USE_AUTO_COMPOUND=False)")

    mp_cap = int(_safe_float(thresholds.get("max_positions_cap"), 2 if bot_id == "8402" else 3))
    cur_mp = int(_safe_float(cfg.get("MAX_POSITIONS"), 3))
    if cur_mp > mp_cap:
        gaps.append(f"MAX_POSITIONS={cur_mp}(허용 상한 {mp_cap}개 초과)")

    if gaps:
        r4 = remediate_config_gaps(bot_id, bot_dir, thresholds, ref_cap)
        msg = "생존 안전장치 미비 항목: " + " | ".join(gaps)
        rec = (
            f"자율 복구 완료: {', '.join(r4['actions'])}"
            if r4.get("applied")
            else f"생존 설정 점검 결과 ({r4.get('skipped')})"
        )
        record_proactive_alert(
            bot_id, "config_gap", "WARN", f"생존 설정 미비 {len(gaps)}건 감지",
            msg, recommendation=rec, cooldown_sec=43200, notify_discord=True
        )
        active_alerts.append({"key": "config_gap", "severity": "WARN", "title": f"생존 설정 {len(gaps)}건 미비"})
    else:
        clear_proactive_alert(bot_id, "config_gap")

    # 6) R9 Recovery Scale-Up (방어 축소 후 수익·MDD 회복 시 단계적 복구)
    try:
        r9 = remediate_recovery_scale_up(
            bot_id, bot_dir, abs_peak_dd if peak_dd_pct is not None else None, mdd_warn
        )
        if r9.get("applied"):
            _log(f"📈 [{bot_id}] R9 회복 스케일업 완료: {', '.join(r9.get('actions') or [])}")
    except Exception as exc:
        _log(f"⚠️ [{bot_id}] R9 회복 스케일업 예외: {exc}")

    # 7) R10 Per-Symbol Bleed Pruner (최근 14일 만성 손실 종목 제외)
    try:
        r10 = remediate_bleeding_symbols(bot_id, bot_dir)
        if r10.get("applied"):
            _log(f"✂️ [{bot_id}] R10 손실 종목 제외 완료: {', '.join(r10.get('actions') or [])}")
    except Exception as exc:
        _log(f"⚠️ [{bot_id}] R10 손실 종목 제외 예외: {exc}")

    return {
        "bot_id": bot_id,
        "strategy_id": bot_baseline.get("strategy_id"),
        "timeframe": cfg.get("TIMEFRAME") or bot_baseline.get("timeframe"),
        "approval_tier": tier,
        "approval_label": tier_label,
        "seed_money": round(seed, 4),
        "current_asset": current_asset,
        "asset_source": asset_source,
        "peak_asset": peak_asset,
        "peak_ts": peak_ts,
        "peak_dd_pct": peak_dd_pct,
        "expected_mdd_pct": backtest.get("expected_mdd_pct"),
        "peak_mdd_warn_pct": mdd_warn,
        "peak_mdd_kill_pct": mdd_kill,
        "sample_days": sample_days,
        "min_sample_days": min_days,
        "review_target_days": target_days,
        "closed_trades": closed_all,
        "closed_trades_7d": closed_7d,
        "gross_pnl_all": trade_stats["gross_pnl_all"],
        "fees_all": trade_stats["fees_all"],
        "fee_ratio_all_pct": fr_all,
        "fee_deficit_all": fd_all,
        "gross_pnl_7d": trade_stats["gross_pnl_7d"],
        "fees_7d": trade_stats["fees_7d"],
        "fee_ratio_7d_pct": fr_7d,
        "fee_deficit_7d": fd_7d,
        "cur_loss_streak": cur_ls,
        "max_loss_streak": max_ls,
        "expected_max_loss_streak": backtest.get("expected_max_loss_streak"),
        "max_loss_streak_warn": ls_warn,
        "max_loss_streak_kill": ls_kill,
        "config_gaps": gaps,
        "active_alerts": active_alerts,
        "checked_at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _sync_prof_alerts(alerts):
    """Sync M36~M54 `prof_*` & `season_*` alerts cleanly without touching other alert namespaces."""
    detected = set()
    for a in (alerts or []):
        bid = str(a.get("bot_id") or "8888")
        akey = str(a.get("key") or "")
        if not (akey.startswith("prof_") or akey.startswith("season_")):
            continue
        detected.add((bid, akey))
        sev = str(a.get("severity") or "WARN").upper()
        rec_str = str(a.get("recommendation") or "")
        # 이미 자율 조치가 끝난(쿨다운 대기 또는 최적상태) 항목은 30분마다 재알림(도배)하지 않고 24시간 주기로 진정
        already_handled = (
            "cooldown_" in rec_str
            or "already_optimal" in rec_str
            or "already_hardened" in rec_str
            or "자율 조치 완료" in rec_str
        )
        eff_sev = "WARN" if (sev == "CRITICAL" and already_handled) else sev
        cd = 86400 if already_handled else (1800 if eff_sev == "CRITICAL" else 14400)
        record_proactive_alert(
            bid,
            akey,
            eff_sev,
            str(a.get("title") or akey),
            str(a.get("details") or ""),
            rec_str,
            cooldown_sec=cd,
            escalation_sec=86400 if already_handled else 7200,
            notify_discord=True,
        )
    try:
        active = load_proactive_alerts().get("active") or {}
        for _, entry in list(active.items()):
            bid = str((entry or {}).get("bot_id") or "")
            akey = str((entry or {}).get("alert_key") or "")
            if (akey.startswith("prof_") or akey.startswith("season_")) and (bid, akey) not in detected:
                clear_proactive_alert(bid, akey)
    except Exception:
        pass


def run_once(run_alpha_suite: bool = True):
    now_dt = datetime.now()
    baselines_doc = _load_json(BASELINES_PATH, {}) or {}
    bots_baselines = baselines_doc.get("bots", {})
    peak_assets_map = _load_json(PEAK_ASSETS_PATH, {}) or {}
    live_ex_bots = _fetch_live_8888_balances()
    snapshots = _load_json(SNAPSHOTS_PATH, []) or []
    latest_snap_bots = {}
    if isinstance(snapshots, list) and snapshots:
        last_snap = snapshots[-1]
        if isinstance(last_snap, dict):
            latest_snap_bots = last_snap.get("bots") or {}

    status_bots = {}
    all_alerts_summary = []

    try:
        r8_res = evaluate_and_rollback_remediations(ACTIVE_BOTS)
        for item in r8_res:
            _log(f"🔎 [{item['bot_id']}] R8 사후 검증({item['playbook']}): {item['status']}")
    except Exception as exc:
        _log(f"⚠️ R8 사후 검증 예외: {exc}")

    for bot_id in ACTIVE_BOTS:
        bot_bl = bots_baselines.get(bot_id)
        if not bot_bl:
            continue
        res = _eval_bot(bot_id, bot_bl, live_ex_bots, latest_snap_bots, peak_assets_map, now_dt)
        if res is None:
            continue
        status_bots[bot_id] = res
        if res["active_alerts"]:
            titles = ", ".join(a["title"] for a in res["active_alerts"])
            all_alerts_summary.append(f"{bot_id}: {titles}")

    # M79: Every 5-min cycle, detect rapid 6~8h sudden drawdown (-1.25%+ fleet / -2.5%+ bot) & auto-protect
    try:
        m79_res = audit_and_remediate_sudden_drawdown(
            ACTIVE_BOTS, snapshots=snapshots if isinstance(snapshots, list) else None, live_ex_bots=live_ex_bots
        )
        if m79_res.get("triggered"):
            _log(
                f"🚨 [M79 단기 급락 자율방어] 8h 플릿={m79_res.get('fleet_drop_pct'):+.2f}% "
                f"({m79_res.get('fleet_drop_usd'):+.2f}$) | 최악봇={m79_res.get('worst_bot_drop_pct'):+.2f}% | "
                f"조치={len(m79_res.get('applied_bots') or [])}건"
            )
    except Exception as exc:
        _log(f"⚠️ M79 단기 급락 감시 예외: {exc}")

    alpha_suite_summary = {}
    if run_alpha_suite:
        try:
            suite_rep = run_alpha_profitability_suite(ACTIVE_BOTS, baselines_doc=baselines_doc)
            prof_alerts = dispatch_alpha_profitability_remediations(
                suite_rep.get("alerts") or [], ACTIVE_BOTS, suite_report=suite_rep
            )
            _sync_prof_alerts(prof_alerts)
            m42 = suite_rep.get("m42_corr_hrp") or {}
            fs = suite_rep.get("m51_m54_four_season") or {}
            alpha_suite_summary = {
                "updated": suite_rep.get("updated"),
                "elapsed_sec": suite_rep.get("elapsed_sec"),
                "alerts_count": len(prof_alerts),
                "avg_corr": m42.get("avg_corr"),
                "hrp_weights": m42.get("hrp_weights"),
                "season_label": fs.get("season_label"),
                "vol_regime": fs.get("vol_regime"),
                "total_reserved_usdt": fs.get("total_reserved_usdt"),
                "total_withdrawn_usdt": fs.get("total_withdrawn_usdt"),
                "errors": suite_rep.get("errors") or {},
            }
            _log(
                f"🧠 [Aegis V12 수익·퀀트알파감사 M36~M63] {suite_rep.get('elapsed_sec', 0):.2f}s | "
                f"경보 {len(prof_alerts)}건 | 플릿평균상관 ρ={m42.get('avg_corr', 0):.3f} | "
                f"날씨={fs.get('season_code', '?')}/{fs.get('vol_regime', '?')} | "
                f"금고=${fs.get('total_reserved_usdt', 0.0):.2f}·회수=${fs.get('total_withdrawn_usdt', 0.0):.2f} | "
                f"오류 {len(suite_rep.get('errors') or {})}건"
            )
        except Exception as exc:
            _log(f"⚠️ Aegis V10 알파수익감사(M36~M44) 예외: {exc}")

    try:
        peer_sync = sync_peer_be_guard(ACTIVE_BOTS, baselines_doc=baselines_doc)
        for item in peer_sync:
            _log(f"🔗 [{item['bot_id']}] 피어 BE가드 동기화({item['strategy_id']}): BE +{item['be']*100:.1f}%")
    except Exception as exc:
        _log(f"⚠️ 피어 BE가드 동기화 예외: {exc}")

    try:
        def_res = flush_pending_restarts(ACTIVE_BOTS)
        for item in def_res:
            _log(f"🔄 [{item['bot_id']}] 지연 설정 자동 반영 완료 ({item['playbook']}): {item['detail']}")
    except Exception as exc:
        _log(f"⚠️ 지연 설정 반영 예외: {exc}")

    payload = {
        "updated": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "baselines_version": (baselines_doc.get("_meta") or {}).get("version", "1.0.0"),
        "bots": status_bots,
        "alpha_suite_summary": alpha_suite_summary,
        "proactive_alerts_snapshot": load_proactive_alerts().get("active", {}),
    }
    _atomic_save_json(LIFECYCLE_STATUS_PATH, payload)

    if all_alerts_summary:
        _log(f"📊 수명·임계치 점검 완료 (경고/제안 {len(all_alerts_summary)}봇): " + " | ".join(all_alerts_summary))
    else:
        _log("✅ 전 봇 수명·임계치 점검 완료 — 이상 없음")
    try:
        update_watchdog_heartbeat(
            "watchdog_profitability",
            {"bots": len(status_bots), "alerts": len(all_alerts_summary), "alpha_alerts": alpha_suite_summary.get("alerts_count", 0)},
        )
    except Exception:
        pass
    return payload


def main():
    parser = argparse.ArgumentParser(description="8888 Proactive Strategy Lifecycle Monitor")
    parser.add_argument("--once", action="store_true", help="Run a single lifecycle inspection cycle and exit")
    args = parser.parse_args()

    if args.once:
        run_once(run_alpha_suite=True)
        return

    lock_fd = open(LOCK_PATH, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        _log("⚠️ watchdog_profitability.py 이미 실행 중 (fcntl.flock 충돌) — 중복 기동 종료")
        return
    lock_fd.write(f"{os.getpid()}\n")
    lock_fd.flush()

    _log(f"🛡️ watchdog_profitability.py 가동 (PID {os.getpid()}, Aegis V10 알파수익감사 M36~M44 + R1~R23 완전자율, 주기 {CHECK_INTERVAL_SEC}s)")
    _watch_mtimes = {}
    _watch_files = [
        os.path.abspath(__file__),
        os.path.join(BASE_8888, "watchdog_common.py"),
        os.path.join(BASE_8888, "tests_watchdog_contracts.py"),
        os.path.join(BASE_8888, "hourly_self_audit.py"),
    ]
    _core_dir = os.path.join(BASE_8888, "core")
    if os.path.isdir(_core_dir):
        for _fn in sorted(os.listdir(_core_dir)):
            if _fn.endswith(".py"):
                _watch_files.append(os.path.join(_core_dir, _fn))
    for _wf in _watch_files:
        try:
            _watch_mtimes[_wf] = os.path.getmtime(_wf)
        except OSError:
            pass
    cycle = 0
    while True:
        # 소스 변경 시 스탈 바이트코드 덮어쓰기 방지를 위해 락 해제 후 깨끗하게 자가 재기동
        _changed_src = None
        for _wf, _prev_mt in _watch_mtimes.items():
            try:
                if os.path.getmtime(_wf) != _prev_mt:
                    _changed_src = os.path.basename(_wf)
                    break
            except OSError:
                pass
        if _changed_src:
            _log(f"🔄 [AUTO-RELOAD] {_changed_src} 소스 변경 감지 — 최신 모듈 반영을 위해 자가 재기동합니다.")
            try:
                fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
                lock_fd.close()
            except Exception:
                pass
            os.execv(sys.executable, [sys.executable] + sys.argv)
        cycle += 1
        try:
            run_once(run_alpha_suite=(cycle == 1 or cycle % 2 == 1))
        except Exception as exc:
            _log(f"❌ 점검 루프 예외: {exc}")
        try:
            import hourly_self_audit as _hsa_roi
            _rp_iss, _rp_heal, _rp_note = _hsa_roi.audit_live_dashboard_roi_parity(auto_heal=True)
            if _rp_iss or _rp_heal:
                _log(f"🔎 [5분 ROI 정합성 감사] {_rp_note} | heal={_rp_heal} | issues={_rp_iss}")
        except Exception as _rpe:
            _log(f"⚠️ 5분 ROI 정합성 감사 예외: {_rpe}")
        if cycle == 1 or cycle % 12 == 0:
            try:
                import hourly_self_audit
                hres = hourly_self_audit.run_hourly_cycle(auto_heal=True, notify_on_action=True)
                _log(f"🕒 [1시간 정기 자가점검] score={hres.get('score')} | healed={len(hres.get('healed') or [])} | issues={len(hres.get('issues') or [])}")
            except Exception as hexc:
                _log(f"⚠️ 1시간 정기 자가점검 예외: {hexc}")
        time.sleep(CHECK_INTERVAL_SEC)


if __name__ == "__main__":
    main()
