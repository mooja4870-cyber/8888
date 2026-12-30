"""
core/auto_remediator.py — Aegis V9 Full Autonomous Alert Remediation 자율 적기 조치 엔진 (보스 위임 2026-11-27)

워치독 감시 활동에서 포착된 모든 문제점 및 선제 경보에 대해 보스 사전 승인 대기 없이
안전한 클램프·쿨다운·사전 백업(.auto_bak)·공유 락 재기동(bot_restart_locked)·
디스코드 사후 보고·사후 수익성 검증 및 자동 롤백을 결합하여 수익성 향상 방향으로 자율 조치를 수행한다.

Playbooks:
  - R1: 진입 사이징/최소명목가 오류(NOTIONAL_MIN_ERROR 등) 자동 보정 (6h 쿨다운)
  - R2: Peak-MDD 주의/킬선 도달 시 자동 비중 축소·방향고정·킬선 진입정지 (12h 쿨다운)
  - R3: 수수료 적자/조기 알파 감쇠 시 단계적 파라미터·타임프레임 자율 튜닝 (24h 쿨다운)
  - R4: 생존 설정 누락(config_gap) 자동 복구 (12h 쿨다운)
  - R8: R3/R10 자율 변경 사후 수익성 검증 및 성과 악화 시 자동 롤백 + 7일 재적용 차단
  - R9: R2/R3/R11/R14 방어 축소 이후 수익 회복 시 원래 기준치까지 단계적 복구 스케일업 (24h 쿨다운)
  - R10: 최근 14일 만성 손실 종목 화이트리스트 자율 제외 (최소 16종목·보유포지션 보호, 24h 쿨다운)
  - R11: 연패(WARN/CRITICAL)·수수료 주의 시 동적비중/쿨다운/동시보유·R3 자율 방어
  - R12: .env 권한(chmod 600), 손상 JSON 복원, 좀비 스크립트 정리, 디스크 청소, 메모리/FD/피드 동결 재기동
  - R13: 상장폐지·레버리지 상한 하향·과다 펀딩비 자율 방어
  - R14: 포트폴리오 쏠림·24h 급락·USDT 디페깅·BTC 쇼크 시 전 봇 단계적 방어 및 회복 후 R9 복구
  - R15: TCA 체결품질 저하 R3 연계 및 OTR 주문 폭주 즉시 제어
  - R16: AI 14대 자율감사 이상 자동 완결 및 중복 경보 억제
  - Deferred Apply: 보유 포지션 청산 직후 유예된 config 재기동 자동 완결
  - Helper: 외부 모듈(bot_sentinel R6/R7, autonomous_auditor R5/R16) 이력 기록 및 보고
"""
import ast
import copy
import csv
import datetime as dt
import fcntl
import json
import os
import py_compile
import re
import shutil
import signal
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple

from watchdog_common import (
    BASE_8888,
    BASE_PROJECT,
    bot_restart_locked,
    clear_proactive_alert,
    load_proactive_alerts,
    record_proactive_alert,
    send_autonomous_action_report,
)

HISTORY_FILE = os.path.join(BASE_8888, "data", "auto_remediation_history.json")
HISTORY_LOCK = "/tmp/watchdog_auto_remediation.lock"

MIN_WHITELIST_SIZE = 16
R8_MIN_POST_TRADES = 10
R8_MAX_WAIT_SEC = 72 * 3600
R8_MIN_TRADES_AFTER_WAIT = 4
R8_EXPIRE_SEC = 14 * 86400
R8_BLOCK_SEC = 7 * 86400

EXTERNAL_ONLY_ALERT_PREFIXES = (
    "infra_api_auth_error",
    "infra_api_key_expiry",
    "infra_exchange_maintenance",
    "infra_clock_latency_",
    "host_external_network_down",
    "host_public_ip_changed",
    "host_ac_sleep_enabled",
    "host_mac_sleep_wake",
    "canary_",
)


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _parse_local_dt(val: str) -> Optional[dt.datetime]:
    if not val or not isinstance(val, str):
        return None
    s = val.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    return None


def _read_bot_trade_rows(cwd: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Read perf_start_time-filtered fee rows and order-grouped closed trades from trade_history.csv."""
    stats = _load_json(os.path.join(cwd, "data", "stats.json"), {}) or {}
    perf_start_dt = _parse_local_dt(str(stats.get("perf_start_time") or ""))
    csv_path = os.path.join(cwd, "data", "trade_history.csv")
    all_fee_rows: List[Dict[str, Any]] = []
    grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}
    if not os.path.exists(csv_path):
        return all_fee_rows, []

    anon_seq = 0
    try:
        with open(csv_path, "r", encoding="utf-8-sig", errors="replace") as f:
            reader = csv.DictReader(f)
            for row in reader:
                ts_str = (row.get("시간") or row.get("time") or "").strip()
                ts_dt = _parse_local_dt(ts_str)
                if ts_dt is None:
                    continue
                if perf_start_dt and ts_dt < perf_start_dt:
                    continue
                ts_epoch = ts_dt.timestamp()
                sym = (row.get("심볼") or row.get("symbol") or "").strip()
                fee = abs(_safe_float(row.get("수수료(USDT)") or row.get("fee"), 0.0))
                all_fee_rows.append({"ts": ts_epoch, "symbol": sym, "fee": fee})

                row_type = (row.get("유형") or row.get("type") or "").strip()
                is_close = ("청산" in row_type) or (row_type.lower() == "close")
                if not is_close:
                    continue

                pnl = _safe_float(row.get("수익(USDT)") or row.get("pnl"), 0.0)
                ord_id = (row.get("주문ID") or row.get("order_id") or "").strip()
                if ord_id and ord_id.lower() not in ("none", "null", "nan", "0"):
                    key = (ord_id, sym)
                else:
                    anon_seq += 1
                    key = (f"__row_{anon_seq}", sym)

                if key not in grouped:
                    grouped[key] = {
                        "ts": ts_epoch,
                        "ts_str": ts_str,
                        "symbol": sym,
                        "pnl": 0.0,
                        "close_fee": 0.0,
                    }
                grouped[key]["pnl"] += pnl
                grouped[key]["close_fee"] += fee
    except Exception:
        return all_fee_rows, []

    closes = sorted(grouped.values(), key=lambda x: x["ts"])
    return all_fee_rows, closes


def _compute_window_metrics(
    cwd: str, since_ts: Optional[float] = None, last_n: Optional[int] = None
) -> Dict[str, Any]:
    """Compute order-grouped closed trade metrics for a time window or last N trades."""
    all_fee_rows, closes = _read_bot_trade_rows(cwd)
    if since_ts is not None:
        closes = [c for c in closes if c["ts"] >= since_ts]
    if last_n is not None and last_n > 0:
        closes = closes[-last_n:]

    n = len(closes)
    if n == 0:
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "win_rate": 0.0,
            "gross_pnl": 0.0,
            "fees": 0.0,
            "net_pnl": 0.0,
            "pf": 0.0,
            "expectancy": 0.0,
        }

    close_fee_sum = sum(c["close_fee"] for c in closes)
    if since_ts is not None:
        win_fees = sum(r["fee"] for r in all_fee_rows if r["ts"] >= since_ts)
    else:
        entry_cutoff = closes[0]["ts"] - 3600.0
        win_fees = max(
            close_fee_sum,
            sum(r["fee"] for r in all_fee_rows if r["ts"] >= entry_cutoff),
        )

    wins = sum(1 for c in closes if c["pnl"] > 0)
    losses = sum(1 for c in closes if c["pnl"] < 0)
    gross_win = sum(c["pnl"] for c in closes if c["pnl"] > 0)
    gross_loss = abs(sum(c["pnl"] for c in closes if c["pnl"] < 0))
    gross_pnl = round(sum(c["pnl"] for c in closes), 4)
    fees = round(win_fees, 4)
    net_pnl = round(gross_pnl - fees, 4)
    if gross_loss > 0:
        pf = round(gross_win / gross_loss, 3)
    elif gross_win > 0:
        pf = 9.99
    else:
        pf = 0.0
    win_rate = round((wins / n) * 100.0, 1)
    expectancy = round(net_pnl / n, 4)
    return {
        "trades": n,
        "wins": wins,
        "losses": losses,
        "win_rate": win_rate,
        "gross_pnl": gross_pnl,
        "fees": fees,
        "net_pnl": net_pnl,
        "pf": pf,
        "expectancy": expectancy,
    }


def _load_json(path: str, default: Any = None) -> Any:
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return default if default is not None else {}


def _atomic_write_json(path: str, data: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _ensure_history_shape(doc: Any) -> Dict[str, Any]:
    if not isinstance(doc, dict):
        doc = {}
    doc.setdefault("last_runs", {})
    doc.setdefault("events", [])
    doc.setdefault("pre_defense_baseline", {})
    doc.setdefault("pending_restarts", {})
    doc.setdefault("blocked_actions", {})
    return doc


def _is_action_blocked(bot_id: str, sig: str) -> bool:
    now = time.time()
    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    with open(HISTORY_LOCK, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
            blocked = doc.get("blocked_actions") or {}
            exp = _safe_float(blocked.get(f"{bot_id}:{sig}"), 0.0)
            return exp > now
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _record_pre_defense_baseline(
    bot_id: str, orig_values: Dict[str, Any], keys: List[str]
) -> None:
    if not keys or not orig_values:
        return
    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    with open(HISTORY_LOCK, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
            pre_map = doc["pre_defense_baseline"].setdefault(str(bot_id), {})
            changed = False
            for k in keys:
                if k in orig_values and k not in pre_map:
                    pre_map[k] = copy.deepcopy(orig_values[k])
                    changed = True
            if changed:
                _atomic_write_json(HISTORY_FILE, doc)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _check_and_mark_cooldown(
    bot_id: str, playbook: str, cooldown_sec: int, dry_run: bool = False
) -> Tuple[bool, float]:
    """Return (allowed, remaining_sec)."""
    now = time.time()
    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    with open(HISTORY_LOCK, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
            last_runs = doc["last_runs"]
            key = f"{bot_id}:{playbook}"
            last_ts = float(last_runs.get(key) or 0.0)
            elapsed = now - last_ts
            if elapsed < cooldown_sec:
                return False, round(cooldown_sec - elapsed, 1)
            if not dry_run:
                last_runs[key] = now
                _atomic_write_json(HISTORY_FILE, doc)
            return True, 0.0
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _append_history_event(
    bot_id: str,
    playbook: str,
    title: str,
    actions: List[str],
    reason: str,
    severity: str = "INFO",
    notify_discord: bool = True,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    now = time.time()
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    with open(HISTORY_LOCK, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
            last_runs = doc["last_runs"]
            events = doc["events"]
            last_runs[f"{bot_id}:{playbook}"] = now
            ev: Dict[str, Any] = {
                "ts": now,
                "ts_str": now_str,
                "bot_id": str(bot_id),
                "playbook": playbook,
                "severity": severity,
                "title": title,
                "actions": list(actions),
                "reason": str(reason)[:240],
            }
            if extra and isinstance(extra, dict):
                ev.update(copy.deepcopy(extra))
            events.append(ev)
            doc["events"] = events[-200:]
            doc["updated"] = now_str
            _atomic_write_json(HISTORY_FILE, doc)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    if notify_discord and actions:
        send_autonomous_action_report(
            str(bot_id), title, actions, reason, severity=severity
        )


def record_external_remediation(
    bot_id: str,
    playbook: str,
    title: str,
    actions: List[str],
    reason: str,
    severity: str = "INFO",
    notify_discord: bool = True,
) -> None:
    """Record remediation performed by bot_sentinel or autonomous_auditor."""
    _append_history_event(
        bot_id, playbook, title, actions, reason, severity=severity, notify_discord=notify_discord
    )


def _load_bot_config_with_backup(cwd: str) -> Tuple[str, Dict[str, Any]]:
    cfg_path = os.path.join(cwd, "config.json")
    cfg = _load_json(cfg_path, {})
    if not isinstance(cfg, dict):
        cfg = {}
    return cfg_path, cfg


def _save_bot_config_with_backup(cfg_path: str, cfg: Dict[str, Any]) -> None:
    if os.path.exists(cfg_path):
        shutil.copy2(cfg_path, f"{cfg_path}.auto_bak")
    tmp = f"{cfg_path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=4)
    os.replace(tmp, cfg_path)


def _sync_ver_md(bot_dir: str, headline: str, bullets: List[str]) -> None:
    """Append concise autonomous remediation log into bot/ver.md (non-fatal)."""
    ver_path = os.path.join(bot_dir, "ver.md")
    if not os.path.exists(ver_path):
        return
    try:
        with open(ver_path, "r", encoding="utf-8") as f:
            old = f.read()
        today = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entry = (
            f"\n<!-- Aegis V8 Autonomous Action {today} -->\n"
            f"- **[자율 조치 {today}]** {headline}\n"
            + "".join(f"  - {b}\n" for b in bullets)
        )
        marker = "## v"
        idx = old.find(marker)
        if idx != -1:
            new_txt = entry.lstrip("\n") + "\n" + old if idx == 0 else old[:idx] + entry + "\n" + old[idx:]
        else:
            new_txt = entry + "\n" + old
        with open(ver_path, "w", encoding="utf-8") as f:
            f.write(new_txt)
    except Exception:
        pass


def _should_hold_restart_for_positions(cwd: str) -> bool:
    act_path = os.path.join(cwd, "data", "active_positions.json")
    act = _load_json(act_path, {})
    return isinstance(act, dict) and len(act) > 0


def _update_pending_restart(
    bot_id: str, restarted: bool, playbook: str, title: str, cwd: str
) -> None:
    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    now = time.time()
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(HISTORY_LOCK, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
            pend = doc["pending_restarts"]
            bid = str(bot_id)
            if restarted:
                changed = False
                if bid in pend:
                    pend.pop(bid, None)
                    changed = True
                for ev in doc["events"]:
                    if (
                        str(ev.get("bot_id")) == bid
                        and ev.get("eval_status") == "pending"
                        and not ev.get("activated_ts")
                    ):
                        ev["activated_ts"] = now
                        changed = True
                if changed:
                    _atomic_write_json(HISTORY_FILE, doc)
            else:
                pend[bid] = {
                    "ts": now,
                    "ts_str": now_str,
                    "playbook": playbook,
                    "reason": str(title)[:200],
                    "cwd": cwd,
                }
                _atomic_write_json(HISTORY_FILE, doc)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _bot_30d_score_and_bal(bot_id: str) -> Tuple[Dict[str, Any], float, float, float, bool]:
    """Return (scorecard_30d, pf30, net30, live_bal, is_ace_30d) from four_season_state.json."""
    fs = _load_json(_FOUR_SEASON_STATE_FILE, {}) or {}
    sc = (((fs.get("m55_monthly_scorecard") or {}).get("per_bot") or {}).get(str(bot_id)) or {})
    bal = _safe_float(((fs.get("vault_per_bot") or {}).get(str(bot_id)) or {}).get("live_bal"), 10.0)
    pf30 = _safe_float(sc.get("pf_30d"), 0.0)
    net30 = _safe_float(sc.get("net_30d_usdt"), 0.0)
    is_ace = (str(sc.get("tier") or "") == "WINNER") or (pf30 >= 1.30 and net30 >= 1.0)
    return sc, pf30, net30, bal, is_ace


def _safe_floor_max_positions(bot_id: str, cfg: Dict[str, Any]) -> int:
    """Return unified floor for MAX_POSITIONS so no defense rule crushes proven multi-slot winners or $25+ seeds."""
    from core.profitability_phase4_auditor import compute_winter_max_positions
    sc, _, _, bal, _ = _bot_30d_score_and_bal(bot_id)
    return compute_winter_max_positions(cfg, sc, bal)


def _apply_and_restart(
    bot_id: str,
    cwd: str,
    playbook: str,
    title: str,
    actions: List[str],
    reason: str,
    cfg_path: str,
    cfg: Dict[str, Any],
    severity: str = "INFO",
    force_restart_with_pos: bool = False,
    prev_values: Optional[Dict[str, Any]] = None,
    baseline_metrics: Optional[Dict[str, Any]] = None,
    eval_status: str = "skipped_na",
    block_sigs: Optional[List[str]] = None,
    record_defense_baseline_keys: Optional[List[str]] = None,
) -> Dict[str, Any]:
    if record_defense_baseline_keys and prev_values:
        _record_pre_defense_baseline(bot_id, prev_values, record_defense_baseline_keys)

    _save_bot_config_with_backup(cfg_path, cfg)
    _sync_ver_md(cwd, title, actions)

    has_pos = _should_hold_restart_for_positions(cwd)
    restarted = False
    restart_detail = "deferred_active_position"
    if (not has_pos) or force_restart_with_pos:
        ok, detail = bot_restart_locked(
            str(bot_id), cwd, source=f"aegis_v8_{playbook}", reason=title, cooldown_sec=60
        )
        restarted = bool(ok)
        restart_detail = detail
        if restarted:
            actions.append(f"엔진 안전 재기동 완료 ({detail})")
        else:
            actions.append(f"설정 디스크 반영 완료 (재기동 보류: {detail})")
    else:
        actions.append("설정 디스크 반영 완료 (보유 포지션 보호로 재기동 유예)")

    _update_pending_restart(str(bot_id), restarted, playbook, title, cwd)

    extra: Dict[str, Any] = {"eval_status": eval_status}
    if prev_values:
        extra["prev_values"] = copy.deepcopy(prev_values)
    if baseline_metrics:
        extra["baseline_metrics"] = copy.deepcopy(baseline_metrics)
    if block_sigs:
        extra["block_sigs"] = list(block_sigs)
    if restarted:
        extra["activated_ts"] = time.time()

    _append_history_event(
        str(bot_id), playbook, title, actions, reason, severity=severity, notify_discord=True, extra=extra
    )
    return {"applied": True, "restarted": restarted, "restart_detail": restart_detail, "actions": actions}


def _disable_auto_switch(cfg: Dict[str, Any], actions: List[str]) -> bool:
    changed = False
    if cfg.get("USE_AUTO_MODE_SWITCH"):
        cfg["USE_AUTO_MODE_SWITCH"] = False
        actions.append("USE_AUTO_MODE_SWITCH: True→False (엇박자 반전 차단)")
        changed = True
    if cfg.get("USE_BLUEFROG"):
        cfg["USE_BLUEFROG"] = False
        actions.append("USE_BLUEFROG: True→False (순방향 고정)")
        changed = True
    meta = cfg.get("DASHBOARD_META")
    if isinstance(meta, dict) and meta.get("auto_switch"):
        meta["auto_switch"] = False
        changed = True
    return changed


def remediate_entry_sizing_error(bot_id: str, cwd: str, err_type: str) -> Dict[str, Any]:
    """[Playbook R1] NOTIONAL_MIN_ERROR / MARGIN_SETTING_ERROR 자동 복구."""
    if err_type not in ("NOTIONAL_MIN_ERROR", "MARGIN_SETTING_ERROR"):
        return {"applied": False, "skipped": "unsupported_err_type"}

    allowed, rem = _check_and_mark_cooldown(bot_id, "R1_sizing", cooldown_sec=21600, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []
    lev = max(float(cfg.get("LEVERAGE", 3.0) or 3.0), 1.0)
    ex_id = str(cfg.get("EXCHANGE_ID", "")).lower()

    if float(cfg.get("EQUITY_SCALE_FACTOR", 1.0) or 1.0) < 1.0:
        old_s = cfg.get("EQUITY_SCALE_FACTOR")
        prev_values["EQUITY_SCALE_FACTOR"] = orig_cfg.get("EQUITY_SCALE_FACTOR")
        cfg["EQUITY_SCALE_FACTOR"] = 1.0
        actions.append(f"EQUITY_SCALE_FACTOR: {old_s}→1.0")
    if ex_id == "binance" and cfg.get("USE_EQUITY_OVERLAY", False) is not False:
        prev_values["USE_EQUITY_OVERLAY"] = orig_cfg.get("USE_EQUITY_OVERLAY")
        cfg["USE_EQUITY_OVERLAY"] = False
        actions.append("USE_EQUITY_OVERLAY: False")

    min_safe_margin = min(3.5, round(5.5 / lev, 2))
    cur_margin = float(cfg.get("MARGIN_USDT", 1.5) or 1.5)
    if cur_margin < min_safe_margin:
        prev_values["MARGIN_USDT"] = orig_cfg.get("MARGIN_USDT")
        cfg["MARGIN_USDT"] = min_safe_margin
        actions.append(f"MARGIN_USDT: ${cur_margin:.2f}→${min_safe_margin:.2f} (명목가≥$5.5 보장)")

    if not actions:
        return {"applied": False, "skipped": "already_safe"}

    return _apply_and_restart(
        bot_id,
        cwd,
        "R1_sizing",
        f"진입 주문 규격 오류({err_type}) 자율 보정",
        actions,
        reason=f"{err_type} 감지로 최소 주문 명목가 충족 보정",
        cfg_path=cfg_path,
        cfg=cfg,
        severity="WARN",
        force_restart_with_pos=False,
        prev_values=prev_values,
        eval_status="skipped_na",
    )


def remediate_peak_mdd(
    bot_id: str,
    cwd: str,
    peak_dd_pct: float,
    is_kill: bool,
    mdd_warn: float,
    mdd_kill: float,
) -> Dict[str, Any]:
    """[Playbook R2] Peak-MDD 주의/킬선 자동 방어 (비중 축소·방향 고정·킬선 진입정지)."""
    playbook = "R2_mdd_kill" if is_kill else "R2_mdd_warn"
    allowed, rem = _check_and_mark_cooldown(bot_id, playbook, cooldown_sec=43200, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []
    ex_id = str(cfg.get("EXCHANGE_ID", "")).lower()
    min_cmp = 22.0 if ex_id == "binance" else 18.0

    if cfg.get("USE_AUTO_COMPOUND"):
        cur_cmp = float(cfg.get("AUTO_COMPOUND_PCT", 25.0) or 25.0)
        new_cmp = max(min_cmp, round(cur_cmp * 0.80, 1))
        if new_cmp < cur_cmp - 0.5:
            prev_values["AUTO_COMPOUND_PCT"] = orig_cfg.get("AUTO_COMPOUND_PCT")
            cfg["AUTO_COMPOUND_PCT"] = new_cmp
            actions.append(f"AUTO_COMPOUND_PCT: {cur_cmp:.1f}%→{new_cmp:.1f}% (MDD 방어 감축)")

    if not cfg.get("USE_DYNAMIC_REGIME", False):
        prev_values["USE_DYNAMIC_REGIME"] = orig_cfg.get("USE_DYNAMIC_REGIME", False)
        cfg["USE_DYNAMIC_REGIME"] = True
        actions.append("USE_DYNAMIC_REGIME: False→True (연패 시드 50% 축소 활성)")

    if _disable_auto_switch(cfg, actions):
        for mk in ("USE_AUTO_MODE_SWITCH", "USE_BLUEFROG", "DASHBOARD_META"):
            if mk in orig_cfg and orig_cfg.get(mk) != cfg.get(mk):
                prev_values[mk] = copy.deepcopy(orig_cfg.get(mk))

    cur_max_pos = int(float(cfg.get("MAX_POSITIONS", 2) or 2))
    target_max_pos = 1 if is_kill else max(2, _safe_floor_max_positions(bot_id, cfg))
    if cur_max_pos > target_max_pos:
        prev_values["MAX_POSITIONS"] = orig_cfg.get("MAX_POSITIONS")
        cfg["MAX_POSITIONS"] = target_max_pos
        actions.append(f"MAX_POSITIONS: {cur_max_pos}→{target_max_pos}")

    if is_kill and cfg.get("AUTO_TRADING", True):
        prev_values["AUTO_TRADING"] = orig_cfg.get("AUTO_TRADING", True)
        cfg["AUTO_TRADING"] = False
        actions.append("AUTO_TRADING: True→False (Peak-MDD 킬선 초과로 신규 진입 긴급 차단)")

    if not actions:
        return {"applied": False, "skipped": "already_hardened"}

    sev = "CRITICAL" if is_kill else "WARN"
    title = (
        f"Peak-MDD 킬선({peak_dd_pct:.1f}% ≤ -{mdd_kill:.1f}%) 긴급 진입 차단 및 비중 축소"
        if is_kill
        else f"Peak-MDD 주의({peak_dd_pct:.1f}% ≤ -{mdd_warn:.1f}%) 자율 리스크 감축"
    )
    return _apply_and_restart(
        bot_id,
        cwd,
        playbook,
        title,
        actions,
        reason=f"Peak-MDD {peak_dd_pct:.2f}% 도달에 따른 R2 자율 방어",
        cfg_path=cfg_path,
        cfg=cfg,
        severity=sev,
        force_restart_with_pos=is_kill,
        prev_values=prev_values,
        eval_status="skipped_na",
        record_defense_baseline_keys=["AUTO_COMPOUND_PCT", "MAX_POSITIONS", "AUTO_TRADING"],
    )


def _sync_meta_tf(cfg: Dict[str, Any], old_tf: str, new_tf: str) -> None:
    meta = cfg.get("DASHBOARD_META")
    if not isinstance(meta, dict):
        return
    strat = str(meta.get("strategy") or "")
    if f"({old_tf})" in strat:
        meta["strategy"] = strat.replace(f"({old_tf})", f"({new_tf})")


def _sync_meta_be(cfg: Dict[str, Any], new_be_pct: float) -> None:
    meta = cfg.get("DASHBOARD_META")
    if not isinstance(meta, dict):
        return
    pct_txt = f"+{new_be_pct * 100:.1f}%"
    for k in ("indicators", "tp_str"):
        val = str(meta.get(k) or "")
        if val:
            val = re.sub(r"본절\(\+?[0-9.]+%\)", f"본절({pct_txt})", val)
            val = re.sub(r"BE\s*\(\+?[0-9.]+%\)", f"BE({pct_txt})", val)
            val = re.sub(r"BE\s*\+[0-9.]+%", f"BE {pct_txt}", val)
            meta[k] = val


def remediate_fee_or_alpha_decay(
    bot_id: str,
    cwd: str,
    reason_tag: str,
    closed_all: int,
    sample_days: float = 0.0,
) -> Dict[str, Any]:
    """[Playbook R3] 누적 수수료 적자 / 알파 감쇠 시 단계적 파라미터·타임프레임 자율 튜닝 (24h 쿨다운)."""
    if closed_all < 20:
        return {"applied": False, "skipped": "insufficient_trades"}

    allowed, rem = _check_and_mark_cooldown(bot_id, "R3_alpha_tune", cooldown_sec=86400, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    base_metrics = _compute_window_metrics(cwd, last_n=20)
    prev_values: Dict[str, Any] = {}
    block_sigs: List[str] = []
    actions: List[str] = []

    cur_tf = str(cfg.get("TIMEFRAME") or "1h").strip()
    ts_act = float(cfg.get("TRAILING_ACTIVATE_PCT", 0.03) or 0.03)
    cur_be = float(cfg.get("BE_GUARD_TRIGGER_PCT", 0.0) or 0.0)
    safe_be_cap = min(0.022, round(max(cur_be, ts_act - 0.002), 3))

    # Bounded 1-step tuning ladder (1 step per 24h max, skipping R8-blocked steps)
    if cur_tf in ("5m", "15m") and not _is_action_blocked(bot_id, "R3_alpha_tune:TIMEFRAME"):
        next_tf = "15m" if cur_tf == "5m" else "1h"
        prev_values["TIMEFRAME"] = orig_cfg.get("TIMEFRAME")
        if "DASHBOARD_META" in orig_cfg:
            prev_values["DASHBOARD_META"] = copy.deepcopy(orig_cfg["DASHBOARD_META"])
        cfg["TIMEFRAME"] = next_tf
        _sync_meta_tf(cfg, cur_tf, next_tf)
        block_sigs.append("TIMEFRAME")
        actions.append(f"TIMEFRAME: {cur_tf}→{next_tf} (수수료 잠식 완화 및 신호 품질 상향)")
    elif cfg.get("USE_AUTO_MODE_SWITCH") and not _is_action_blocked(
        bot_id, "R3_alpha_tune:USE_AUTO_MODE_SWITCH"
    ):
        if _disable_auto_switch(cfg, actions):
            for mk in ("USE_AUTO_MODE_SWITCH", "USE_BLUEFROG", "DASHBOARD_META"):
                if mk in orig_cfg and orig_cfg.get(mk) != cfg.get(mk):
                    prev_values[mk] = copy.deepcopy(orig_cfg.get(mk))
            block_sigs.append("USE_AUTO_MODE_SWITCH")
    elif (
        "BE_GUARD_TRIGGER_PCT" in cfg
        and bool(cfg.get("USE_BE_GUARD", True))
        and cur_be < safe_be_cap - 1e-4
        and not _is_action_blocked(bot_id, "R3_alpha_tune:BE_GUARD_TRIGGER_PCT")
        and not _is_action_blocked(bot_id, "R58_sudden_drawdown_guard:BE_GUARD_TRIGGER_PCT")
        and not _is_action_blocked(bot_id, "R33_four_season_mode:BE_GUARD_TRIGGER_PCT")
        and not _has_recent_playbook_field(
            bot_id,
            ("R58_sudden_drawdown_guard", "R33_four_season_mode"),
            "BE_GUARD_TRIGGER_PCT",
            hours=48.0,
        )
    ):
        prev_values["BE_GUARD_TRIGGER_PCT"] = orig_cfg.get("BE_GUARD_TRIGGER_PCT")
        if "DASHBOARD_META" in orig_cfg:
            prev_values["DASHBOARD_META"] = copy.deepcopy(orig_cfg["DASHBOARD_META"])
        cfg["BE_GUARD_TRIGGER_PCT"] = safe_be_cap
        _sync_meta_be(cfg, safe_be_cap)
        block_sigs.append("BE_GUARD_TRIGGER_PCT")
        actions.append(f"BE_GUARD_TRIGGER_PCT: +{cur_be*100:.1f}%→+{safe_be_cap*100:.1f}% (미세 본절청산 방지)")
    else:
        changed = False
        cur_cd = float(cfg.get("COOLDOWN_HOURS", 4.0) or 4.0)
        if cur_cd < 6.0 and not _is_action_blocked(bot_id, "R3_alpha_tune:COOLDOWN_HOURS"):
            prev_values["COOLDOWN_HOURS"] = orig_cfg.get("COOLDOWN_HOURS")
            cfg["COOLDOWN_HOURS"] = 6.0
            block_sigs.append("COOLDOWN_HOURS")
            actions.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→6.0h (연패 재진입 억제)")
            changed = True
        cur_mp = int(float(cfg.get("MAX_POSITIONS", 2) or 2))
        _fs3 = _load_json(_FOUR_SEASON_STATE_FILE, {}) or {}
        _sc3 = (((_fs3.get("m55_monthly_scorecard") or {}).get("per_bot") or {}).get(str(bot_id)) or {})
        _bal3 = _safe_float(((_fs3.get("vault_per_bot") or {}).get(str(bot_id)) or {}).get("live_bal"), 10.0)
        from core.profitability_phase4_auditor import compute_winter_max_positions
        _floor_mp3 = compute_winter_max_positions(cfg, _sc3, _bal3)
        if (
            cur_mp > _floor_mp3
            and (float(base_metrics.get("pf", 1.0) or 1.0) < 1.1 or float(base_metrics.get("net_pnl", 0.0) or 0.0) < 0)
            and not _is_action_blocked(bot_id, "R3_alpha_tune:MAX_POSITIONS")
        ):
            prev_values["MAX_POSITIONS"] = orig_cfg.get("MAX_POSITIONS")
            cfg["MAX_POSITIONS"] = max(_floor_mp3, cur_mp - 1)
            block_sigs.append("MAX_POSITIONS")
            actions.append(f"MAX_POSITIONS: {cur_mp}→{cfg['MAX_POSITIONS']} (저품질 동시진입 축소)")
            changed = True
        if (
            not changed
            and bool(cfg.get("USE_AUTO_COMPOUND", False))
            and cfg.get("AUTO_COMPOUND_PCT")
            and not _is_action_blocked(bot_id, "R3_alpha_tune:AUTO_COMPOUND_PCT")
        ):
            ex_id = str(cfg.get("EXCHANGE_ID", "")).lower()
            min_cmp = 22.0 if ex_id == "binance" else 18.0
            cur_cmp = float(cfg.get("AUTO_COMPOUND_PCT", 25.0) or 25.0)
            if cur_cmp > min_cmp + 1.0:
                new_cmp = max(min_cmp, round(cur_cmp * 0.85, 1))
                prev_values["AUTO_COMPOUND_PCT"] = orig_cfg.get("AUTO_COMPOUND_PCT")
                cfg["AUTO_COMPOUND_PCT"] = new_cmp
                block_sigs.append("AUTO_COMPOUND_PCT")
                actions.append(f"AUTO_COMPOUND_PCT: {cur_cmp:.1f}%→{new_cmp:.1f}% (적자 방어 비중 축소)")
                changed = True
        if not changed:
            return {"applied": False, "skipped": "no_further_safe_tuning"}

    def_keys = [k for k in ("AUTO_COMPOUND_PCT", "MAX_POSITIONS") if k in prev_values]
    return _apply_and_restart(
        bot_id,
        cwd,
        "R3_alpha_tune",
        f"수익성/수수료 방어 자율 튜닝 ({reason_tag})",
        actions,
        reason=f"{reason_tag} (청산 {closed_all}건 / {sample_days:.1f}일)",
        cfg_path=cfg_path,
        cfg=cfg,
        severity="WARN",
        force_restart_with_pos=False,
        prev_values=prev_values,
        baseline_metrics=base_metrics,
        eval_status="pending",
        block_sigs=block_sigs,
        record_defense_baseline_keys=def_keys or None,
    )


def remediate_config_gaps(
    bot_id: str, cwd: str, thresholds: Dict[str, Any], ref_cap: float
) -> Dict[str, Any]:
    """[Playbook R4] 생존 설정(MAX_DRAWDOWN_PCT, DAILY_LOSS_LIMIT_USDT, USE_DYNAMIC_REGIME) 자동 복구."""
    allowed, rem = _check_and_mark_cooldown(bot_id, "R4_config_gap", cooldown_sec=43200, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []
    cfg_mdd = float(cfg.get("MAX_DRAWDOWN_PCT", 0.5) or 0.5)
    rec_mdd = float(thresholds.get("recommend_max_drawdown_pct", 0.20))
    if cfg_mdd >= 0.45:
        prev_values["MAX_DRAWDOWN_PCT"] = orig_cfg.get("MAX_DRAWDOWN_PCT")
        cfg["MAX_DRAWDOWN_PCT"] = rec_mdd
        actions.append(f"MAX_DRAWDOWN_PCT: {cfg_mdd:.2f}→{rec_mdd:.2f}")

    cfg_dll = float(cfg.get("DAILY_LOSS_LIMIT_USDT", 999.0) or 999.0)
    if cfg_dll >= 500.0 or cfg_dll > ref_cap * 0.25:
        rec_dll = round(ref_cap * float(thresholds.get("recommend_daily_loss_limit_pct_of_seed", 0.06)), 2)
        prev_values["DAILY_LOSS_LIMIT_USDT"] = orig_cfg.get("DAILY_LOSS_LIMIT_USDT")
        cfg["DAILY_LOSS_LIMIT_USDT"] = rec_dll
        actions.append(f"DAILY_LOSS_LIMIT_USDT: ${cfg_dll:.2f}→${rec_dll:.2f}")

    if bool(thresholds.get("require_dynamic_regime", True)) and not bool(cfg.get("USE_DYNAMIC_REGIME", False)):
        prev_values["USE_DYNAMIC_REGIME"] = orig_cfg.get("USE_DYNAMIC_REGIME", False)
        cfg["USE_DYNAMIC_REGIME"] = True
        actions.append("USE_DYNAMIC_REGIME: False→True")

    if not actions:
        return {"applied": False, "skipped": "no_actionable_gap"}

    return _apply_and_restart(
        bot_id,
        cwd,
        "R4_config_gap",
        "생존 안전장치(config_gap) 자율 복구",
        actions,
        reason="생존 설정 누락 자동 보강",
        cfg_path=cfg_path,
        cfg=cfg,
        severity="WARN",
        force_restart_with_pos=False,
        prev_values=prev_values,
        eval_status="skipped_na",
    )


def _update_history_event_match(
    bot_id: str,
    playbook: str,
    ev_ts: float,
    updates: Dict[str, Any],
    block_keys: Optional[List[str]] = None,
    block_until: float = 0.0,
) -> None:
    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    with open(HISTORY_LOCK, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
            for ev in doc["events"]:
                if (
                    str(ev.get("bot_id")) == str(bot_id)
                    and ev.get("playbook") == playbook
                    and abs(float(ev.get("ts") or 0.0) - float(ev_ts)) < 1e-3
                ):
                    ev.update(copy.deepcopy(updates))
                    break
            if block_keys and block_until > 0:
                blocked = doc["blocked_actions"]
                for bk in block_keys:
                    blocked[bk] = block_until
            doc["updated"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _atomic_write_json(HISTORY_FILE, doc)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def evaluate_and_rollback_remediations(bots: List[Any]) -> List[Dict[str, Any]]:
    """[Playbook R8] R3/R10 자율 변경 사후 수익성 검증 및 악화 시 자동 롤백 + 7일 차단."""
    results: List[Dict[str, Any]] = []
    allowed_bots = {str(b) for b in bots}
    now = time.time()

    with open(HISTORY_LOCK, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
            events_snap = copy.deepcopy(doc["events"])
            pending_restarts_snap = copy.deepcopy(doc["pending_restarts"])
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    for ev in events_snap:
        bid = str(ev.get("bot_id") or "")
        pb = str(ev.get("playbook") or "")
        if bid not in allowed_bots:
            continue
        if ev.get("eval_status") != "pending":
            continue
        if pb not in ("R3_alpha_tune", "R10_symbol_prune", "R18_mae_mfe_tune", "R21_dir_skew", "R23_shadow_relax"):
            continue
        prev_vals = ev.get("prev_values")
        if not isinstance(prev_vals, dict) or not prev_vals:
            continue
        if bid in pending_restarts_snap:
            continue

        cwd = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(cwd, ".stopped")):
            continue

        since_ts = float(ev.get("activated_ts") or ev.get("ts") or 0.0)
        if since_ts <= 0:
            continue
        age_sec = max(0.0, now - since_ts)
        post = _compute_window_metrics(cwd, since_ts=since_ts)

        if post["trades"] < R8_MIN_POST_TRADES:
            if age_sec >= R8_EXPIRE_SEC and post["trades"] < R8_MIN_TRADES_AFTER_WAIT:
                _update_history_event_match(
                    bid, pb, float(ev["ts"]),
                    {"eval_status": "expired_low_sample", "post_metrics": post, "eval_detail": "14일 표본 부족 만료"},
                )
                results.append({"bot_id": bid, "playbook": pb, "status": "expired_low_sample"})
                continue
            if not (age_sec >= R8_MAX_WAIT_SEC and post["trades"] >= R8_MIN_TRADES_AFTER_WAIT):
                continue

        base = ev.get("baseline_metrics") or {}
        base_exp = _safe_float(base.get("expectancy"), 0.0)
        base_pf = _safe_float(base.get("pf"), 1.0)
        base_n = int(base.get("trades") or 0)

        if base_n > 0:
            degraded = (
                post["expectancy"] < base_exp - 0.005
                and (post["pf"] < max(base_pf, 1.0) or post["net_pnl"] < -0.15)
            )
        else:
            degraded = post["net_pnl"] < -0.15 and post["pf"] < 0.85

        if degraded:
            cfg_path, cfg = _load_bot_config_with_backup(cwd)
            if not cfg:
                continue
            restored_actions: List[str] = []
            for k, old_v in prev_vals.items():
                cur_v = cfg.get(k)
                cfg[k] = copy.deepcopy(old_v)
                if k == "SYMBOL_WHITELIST" and isinstance(old_v, list) and isinstance(cur_v, list):
                    restored_actions.append(f"SYMBOL_WHITELIST: {len(cur_v)}종목→{len(old_v)}종목 복원")
                elif k != "DASHBOARD_META":
                    restored_actions.append(f"{k}: {cur_v}→{old_v} (원복)")

            _save_bot_config_with_backup(cfg_path, cfg)
            rb_title = f"⏪ [8888 자율 롤백 완료] {pb} 성과 악화로 원복"
            _sync_ver_md(cwd, rb_title, restored_actions)

            has_pos = _should_hold_restart_for_positions(cwd)
            restarted = False
            if not has_pos:
                ok, detail = bot_restart_locked(
                    bid, cwd, source="aegis_v8_R8_auto_rollback", reason=rb_title, cooldown_sec=60
                )
                restarted = bool(ok)
                if restarted:
                    restored_actions.append(f"엔진 안전 재기동 완료 ({detail})")
                else:
                    restored_actions.append(f"설정 원복 반영 (재기동 보류: {detail})")
            else:
                restored_actions.append("설정 원복 반영 (보유 포지션 보호로 재기동 유예)")

            _update_pending_restart(bid, restarted, "R8_auto_rollback", rb_title, cwd)

            sigs = [f"{bid}:{pb}:{s}" for s in (ev.get("block_sigs") or [])]
            eval_detail = (
                f"성과 악화(PF {post['pf']:.2f}, Exp ${post['expectancy']:+.4f}, "
                f"Net ${post['net_pnl']:+.2f}) → 자동 롤백"
            )
            _update_history_event_match(
                bid, pb, float(ev["ts"]),
                {"eval_status": "rolled_back", "post_metrics": post, "eval_detail": eval_detail},
                block_keys=sigs,
                block_until=now + R8_BLOCK_SEC,
            )
            _append_history_event(
                bid,
                "R8_auto_rollback",
                rb_title,
                restored_actions,
                reason=f"사후 {post['trades']}건 검증: PF {post['pf']:.2f}, 순손익 ${post['net_pnl']:+.2f} (기준 Exp ${base_exp:+.4f} → ${post['expectancy']:+.4f})",
                severity="WARN",
                notify_discord=True,
                extra={"eval_status": "skipped_na", "rolled_back_from_ts": ev["ts"]},
            )
            results.append({"bot_id": bid, "playbook": pb, "status": "rolled_back", "post": post})
        else:
            status = (
                "verified_improved"
                if (post["expectancy"] >= base_exp or post["net_pnl"] >= 0.0)
                else "verified_neutral"
            )
            eval_detail = (
                f"사후 {post['trades']}건 검증({status}): 승률 {post['win_rate']:.1f}%, "
                f"PF {post['pf']:.2f}, Net ${post['net_pnl']:+.2f}"
            )
            _update_history_event_match(
                bid, pb, float(ev["ts"]),
                {"eval_status": status, "post_metrics": post, "eval_detail": eval_detail},
            )
            if status == "verified_improved":
                send_autonomous_action_report(
                    bid,
                    f"자율 튜닝({pb}) 성과 검증 통과",
                    [
                        f"사후 {post['trades']}건: 승률 {post['win_rate']:.1f}%, PF {post['pf']:.2f}, 순손익 ${post['net_pnl']:+.2f} (기대값 ${post['expectancy']:+.4f}/건)"
                    ],
                    reason=f"기준 기대값 ${base_exp:+.4f} → 사후 ${post['expectancy']:+.4f} 유지 확정",
                    severity="INFO",
                )
            results.append({"bot_id": bid, "playbook": pb, "status": status, "post": post})

    return results


def remediate_recovery_scale_up(
    bot_id: str,
    cwd: str,
    abs_peak_dd: Optional[float],
    mdd_warn: float,
) -> Dict[str, Any]:
    """[Playbook R9] R2/R3 방어 축소 후 수익·MDD 회복 확인 시 원래 기준치로 단계적 복구 스케일업."""
    allowed, rem = _check_and_mark_cooldown(bot_id, "R9_recovery_scale_up", cooldown_sec=86400, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    with open(HISTORY_LOCK, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
            base = copy.deepcopy(doc["pre_defense_baseline"].get(str(bot_id)) or {})
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    if not base:
        return {"applied": False, "skipped": "no_defense_baseline"}

    if abs_peak_dd is None or abs_peak_dd >= mdd_warn * 0.65:
        return {"applied": False, "skipped": "mdd_not_recovered"}

    recent = _compute_window_metrics(cwd, last_n=10)
    if recent["trades"] < 8 or recent["pf"] < 1.3 or recent["net_pnl"] <= 0.0:
        return {"applied": False, "skipped": "recent_profit_insufficient"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []

    fs_state_r9 = _load_json(_FOUR_SEASON_STATE_FILE, {}) or {}
    r9_pa = load_proactive_alerts().get("active") or {}
    winter_cash_cap = (
        str(fs_state_r9.get("season_code") or "") == "WINTER_BEAR"
        or str(bot_id) in (fs_state_r9.get("winter_baselines") or {})
        or str(cfg.get("VOL_REGIME_MODE") or "NORMAL") in ("HIGH_EXPLOSION", "MACRO_EVENT")
        or "8888:sudden_drawdown_8h" in r9_pa
        or _has_recent_playbook_field(bot_id, ("R33_four_season_mode", "R58_sudden_drawdown_guard"), "MAX_POSITIONS", hours=48.0)
    )

    if "AUTO_COMPOUND_PCT" in base and bool(cfg.get("USE_AUTO_COMPOUND", False)) and not _is_action_blocked(bot_id, "R9_recovery_scale_up:AUTO_COMPOUND_PCT"):
        base_cmp = float(base["AUTO_COMPOUND_PCT"])
        cur_cmp = float(cfg.get("AUTO_COMPOUND_PCT", base_cmp) or base_cmp)
        if cur_cmp < base_cmp - 0.5:
            step = max(2.0, round((base_cmp - cur_cmp) * 0.5, 1))
            new_cmp = min(base_cmp, round(cur_cmp + step, 1))
            prev_values["AUTO_COMPOUND_PCT"] = orig_cfg.get("AUTO_COMPOUND_PCT")
            cfg["AUTO_COMPOUND_PCT"] = new_cmp
            actions.append(f"AUTO_COMPOUND_PCT: {cur_cmp:.1f}%→{new_cmp:.1f}% (회복 단계 상향, 목표 {base_cmp:.1f}%)")

    if "MAX_POSITIONS" in base and not winter_cash_cap and not _is_action_blocked(bot_id, "R9_recovery_scale_up:MAX_POSITIONS"):
        base_mp = int(float(base["MAX_POSITIONS"]))
        cur_mp = int(float(cfg.get("MAX_POSITIONS", base_mp) or base_mp))
        if cur_mp < base_mp:
            new_mp = min(base_mp, cur_mp + 1)
            prev_values["MAX_POSITIONS"] = orig_cfg.get("MAX_POSITIONS")
            cfg["MAX_POSITIONS"] = new_mp
            actions.append(f"MAX_POSITIONS: {cur_mp}→{new_mp} (목표 {base_mp})")

    if base.get("AUTO_TRADING") is True and cfg.get("AUTO_TRADING") is False and abs_peak_dd < mdd_warn * 0.50:
        prev_values["AUTO_TRADING"] = False
        cfg["AUTO_TRADING"] = True
        actions.append("AUTO_TRADING: False→True (회복 확인으로 자동 진입 재개)")

    if not actions:
        with open(HISTORY_LOCK, "w") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
                if str(bot_id) in doc["pre_defense_baseline"]:
                    doc["pre_defense_baseline"].pop(str(bot_id), None)
                    _atomic_write_json(HISTORY_FILE, doc)
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        return {"applied": False, "skipped": "already_at_baseline"}

    res = _apply_and_restart(
        bot_id,
        cwd,
        "R9_recovery_scale_up",
        "수익 회복 확인 — 방어 축소 비중 단계적 복구",
        actions,
        reason=(
            f"Peak-MDD {abs_peak_dd:.1f}% (<{mdd_warn*0.65:.1f}%) 및 "
            f"최근 {recent['trades']}건 PF {recent['pf']:.2f} / 순손익 ${recent['net_pnl']:+.2f}"
        ),
        cfg_path=cfg_path,
        cfg=cfg,
        severity="INFO",
        force_restart_with_pos=False,
        prev_values=prev_values,
        eval_status="skipped_na",
    )

    fully_restored = True
    if "AUTO_COMPOUND_PCT" in base and float(cfg.get("AUTO_COMPOUND_PCT", 0) or 0) < float(base["AUTO_COMPOUND_PCT"]) - 0.5:
        fully_restored = False
    if "MAX_POSITIONS" in base and int(float(cfg.get("MAX_POSITIONS", 0) or 0)) < int(float(base["MAX_POSITIONS"])):
        fully_restored = False
    if base.get("AUTO_TRADING") is True and not bool(cfg.get("AUTO_TRADING", True)):
        fully_restored = False
    if fully_restored:
        with open(HISTORY_LOCK, "w") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
                doc["pre_defense_baseline"].pop(str(bot_id), None)
                _atomic_write_json(HISTORY_FILE, doc)
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    return res


def remediate_bleeding_symbols(bot_id: str, cwd: str) -> Dict[str, Any]:
    """[Playbook R10] 최근 14일 만성 손실 종목 화이트리스트 자율 제외 (최소 16종목·보유포지션 보호)."""
    allowed, rem = _check_and_mark_cooldown(bot_id, "R10_symbol_prune", cooldown_sec=86400, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    wl = cfg.get("SYMBOL_WHITELIST")
    if not isinstance(wl, list) or len(wl) <= MIN_WHITELIST_SIZE:
        return {"applied": False, "skipped": "whitelist_at_floor"}

    act = _load_json(os.path.join(cwd, "data", "active_positions.json"), {})
    open_syms = set(act.keys()) if isinstance(act, dict) else set()

    cutoff_14d = time.time() - 14 * 86400
    all_fee_rows, closes = _read_bot_trade_rows(cwd)

    sym_stats: Dict[str, Dict[str, Any]] = {}
    for c in closes:
        if c["ts"] < cutoff_14d:
            continue
        sym = c["symbol"]
        st = sym_stats.setdefault(sym, {"trades": 0, "wins": 0, "gross_pnl": 0.0, "fees": 0.0})
        st["trades"] += 1
        if c["pnl"] > 0:
            st["wins"] += 1
        st["gross_pnl"] += c["pnl"]

    for r in all_fee_rows:
        if r["ts"] < cutoff_14d:
            continue
        sym = r["symbol"]
        if sym in sym_stats:
            sym_stats[sym]["fees"] += r["fee"]

    wl_set = set(wl)
    candidates: List[Dict[str, Any]] = []
    for sym, st in sym_stats.items():
        if sym not in wl_set or sym in open_syms:
            continue
        if _is_action_blocked(bot_id, f"R10_symbol_prune:{sym}"):
            continue
        trades = st["trades"]
        if trades < 4:
            continue
        wr = st["wins"] / trades
        net_pnl = round(st["gross_pnl"] - st["fees"], 4)
        if wr <= 0.20 and net_pnl <= -0.30:
            candidates.append({"symbol": sym, "trades": trades, "wr_pct": round(wr * 100.0, 1), "net_pnl": net_pnl})

    if not candidates:
        return {"applied": False, "skipped": "no_bleeding_symbols"}

    candidates.sort(key=lambda x: x["net_pnl"])
    max_prune = min(2, len(wl) - MIN_WHITELIST_SIZE)
    if max_prune <= 0:
        return {"applied": False, "skipped": "whitelist_at_floor"}
    chosen = candidates[:max_prune]
    prune_set = {c["symbol"] for c in chosen}

    prev_values = {"SYMBOL_WHITELIST": list(wl)}
    base_metrics = _compute_window_metrics(cwd, last_n=20)
    block_sigs = [c["symbol"] for c in chosen]
    cfg["SYMBOL_WHITELIST"] = [s for s in wl if s not in prune_set]

    detail_str = ", ".join(
        f"{c['symbol']}({c['trades']}건/승률{c['wr_pct']:.0f}%/순${c['net_pnl']:+.2f})"
        for c in chosen
    )
    actions = [
        f"SYMBOL_WHITELIST: {len(wl)}종목→{len(cfg['SYMBOL_WHITELIST'])}종목",
        f"제외 종목: {detail_str}",
    ]
    return _apply_and_restart(
        bot_id,
        cwd,
        "R10_symbol_prune",
        f"만성 손실 종목 {len(chosen)}개 화이트리스트 자율 제외",
        actions,
        reason=f"최근 14일 만성 손실(>=4건·승률<=20%·순손실<=-$0.30): {detail_str}",
        cfg_path=cfg_path,
        cfg=cfg,
        severity="WARN",
        force_restart_with_pos=False,
        prev_values=prev_values,
        baseline_metrics=base_metrics,
        eval_status="pending",
        block_sigs=block_sigs,
    )


def flush_pending_restarts(bots: List[Any]) -> List[Dict[str, Any]]:
    """[Deferred Apply] 보유 포지션 청산 확인 시 유예된 config 변경 재기동을 즉시 완결한다."""
    completed: List[Dict[str, Any]] = []
    allowed_bots = {str(b) for b in bots}

    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    with open(HISTORY_LOCK, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
            pend_snap = copy.deepcopy(doc["pending_restarts"])
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    for bid, info in pend_snap.items():
        if str(bid) not in allowed_bots:
            continue
        info = info if isinstance(info, dict) else {}
        cwd = str(info.get("cwd") or os.path.join(BASE_PROJECT, str(bid)))
        if os.path.exists(os.path.join(cwd, ".stopped")):
            with open(HISTORY_LOCK, "w") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                try:
                    doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
                    doc["pending_restarts"].pop(str(bid), None)
                    _atomic_write_json(HISTORY_FILE, doc)
                finally:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            continue

        if _should_hold_restart_for_positions(cwd):
            continue

        pb = str(info.get("playbook") or "deferred")
        ok, detail = bot_restart_locked(
            str(bid), cwd, source="aegis_v8_deferred_apply", reason=f"지연 설정 자동 반영({pb})", cooldown_sec=60
        )
        if ok:
            now = time.time()
            with open(HISTORY_LOCK, "w") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                try:
                    doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
                    doc["pending_restarts"].pop(str(bid), None)
                    for ev in doc["events"]:
                        if (
                            str(ev.get("bot_id")) == str(bid)
                            and ev.get("eval_status") == "pending"
                            and not ev.get("activated_ts")
                        ):
                            ev["activated_ts"] = now
                    _atomic_write_json(HISTORY_FILE, doc)
                finally:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

            _append_history_event(
                str(bid),
                "deferred_apply",
                f"🔄 지연 설정 자동 반영 완료 ({pb})",
                [f"포지션 청산 확인 → 안전 재기동 완료 ({detail})"],
                reason=str(info.get("reason") or "보유 포지션 청산 후 지연 설정 반영"),
                severity="INFO",
                notify_discord=True,
                extra={"eval_status": "skipped_na"},
            )
            completed.append({"bot_id": str(bid), "playbook": pb, "detail": detail})

    return completed


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Aegis V9 Playbooks R11 ~ R15 + Universal Alert Dispatcher
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


def remediate_loss_streak_or_fee_warn(
    bot_id: str,
    cwd: str,
    reason_tag: str,
    is_kill: bool = False,
    is_fee_warn: bool = False,
    closed_all: int = 0,
) -> Dict[str, Any]:
    """[Playbook R11] 연패(주의/킬선) 및 수수료 비중 주의(WARN) 시 자율 방어·튜닝."""
    if is_fee_warn:
        return remediate_fee_or_alpha_decay(
            bot_id, cwd, reason_tag, closed_all=max(int(closed_all or 0), 20)
        )

    playbook = "R11_loss_streak_kill" if is_kill else "R11_loss_streak_warn"
    allowed, rem = _check_and_mark_cooldown(bot_id, playbook, cooldown_sec=43200, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []

    if not cfg.get("USE_DYNAMIC_REGIME", False):
        prev_values["USE_DYNAMIC_REGIME"] = False
        cfg["USE_DYNAMIC_REGIME"] = True
        actions.append("USE_DYNAMIC_REGIME: False→True (연패 시드 50% 축소 활성)")

    if _disable_auto_switch(cfg, actions):
        for mk in ("USE_AUTO_MODE_SWITCH", "USE_BLUEFROG", "DASHBOARD_META"):
            if mk in orig_cfg and orig_cfg.get(mk) != cfg.get(mk):
                prev_values[mk] = copy.deepcopy(orig_cfg.get(mk))

    cur_cd = float(cfg.get("COOLDOWN_HOURS", 4.0) or 4.0)
    _r11_target_cd = 6.0 if is_kill else 5.0
    if cur_cd < _r11_target_cd:
        prev_values["COOLDOWN_HOURS"] = orig_cfg.get("COOLDOWN_HOURS")
        cfg["COOLDOWN_HOURS"] = _r11_target_cd
        actions.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→{_r11_target_cd:.1f}h (연패 과매매 억제)")

    if is_kill:
        cur_mp = int(float(cfg.get("MAX_POSITIONS", 2) or 2))
        floor_mp = _safe_floor_max_positions(bot_id, cfg)
        if cur_mp > floor_mp:
            prev_values["MAX_POSITIONS"] = orig_cfg.get("MAX_POSITIONS")
            cfg["MAX_POSITIONS"] = floor_mp
            actions.append(f"MAX_POSITIONS: {cur_mp}→{floor_mp} (최대 연패 방어)")

        if cfg.get("USE_AUTO_COMPOUND"):
            ex_id = str(cfg.get("EXCHANGE_ID", "")).lower()
            min_cmp = 22.0 if ex_id == "binance" else 18.0
            cur_cmp = float(cfg.get("AUTO_COMPOUND_PCT", 25.0) or 25.0)
            new_cmp = max(min_cmp, round(cur_cmp * 0.80, 1))
            if new_cmp < cur_cmp - 0.5:
                prev_values["AUTO_COMPOUND_PCT"] = orig_cfg.get("AUTO_COMPOUND_PCT")
                cfg["AUTO_COMPOUND_PCT"] = new_cmp
                actions.append(f"AUTO_COMPOUND_PCT: {cur_cmp:.1f}%→{new_cmp:.1f}% (연패 킬선 비중 감축)")

    if not actions:
        return {"applied": False, "skipped": "already_hardened"}

    sev = "CRITICAL" if is_kill else "WARN"
    title = (
        f"최대 연패 임계 방어 자율 조치 ({reason_tag})"
        if is_kill
        else f"연패 주의 구간 자율 방어 ({reason_tag})"
    )
    return _apply_and_restart(
        bot_id,
        cwd,
        playbook,
        title,
        actions,
        reason=f"{reason_tag} 감지에 따른 R11 자율 리스크 축소",
        cfg_path=cfg_path,
        cfg=cfg,
        severity=sev,
        force_restart_with_pos=False,
        prev_values=prev_values,
        eval_status="skipped_na",
        record_defense_baseline_keys=["AUTO_COMPOUND_PCT", "MAX_POSITIONS"],
    )


def remediate_infra_or_security_alert(alert: Dict[str, Any], bots: List[Any]) -> Dict[str, Any]:
    """[Playbook R12] .env 권한 600, 손상 JSON 복원, 좀비 정리, 디스크 청소, 메모리/FD/피드 동결 재기동."""
    bid = str(alert.get("bot_id") or "8888")
    key = str(alert.get("key") or "")
    sev = str(alert.get("severity") or "WARN").upper()
    details = str(alert.get("details") or "")
    allowed_bots = {str(b) for b in bots}

    # a) .env permission hardening
    if key in ("security_env_writable", "security_env_readable"):
        env_path = os.path.join(BASE_8888, ".env") if bid == "8888" else os.path.join(BASE_PROJECT, bid, ".env")
        if not os.path.exists(env_path):
            return {"applied": False, "skipped": "env_missing"}
        try:
            mode = os.stat(env_path).st_mode & 0o777
            if (mode & 0o066) == 0:
                return {"applied": False, "skipped": "already_600", "suppress_alert": (sev == "INFO")}
            os.chmod(env_path, 0o600)
            act = [f"chmod 600 {env_path} ({oct(mode)[2:]}→600)"]
            _append_history_event(
                bid,
                "R12_env_chmod",
                ".env API 키 파일 권한 600 자율 복구",
                act,
                reason=details or f".env 권한 {oct(mode)[2:]} 감지",
                severity="INFO",
                notify_discord=(sev == "CRITICAL"),
                extra={"eval_status": "skipped_na"},
            )
            return {"applied": True, "actions": act, "suppress_alert": (sev == "INFO")}
        except Exception as exc:
            return {"applied": False, "skipped": f"chmod_err:{exc}"}

    # b) JSON corruption auto-restore from backups
    if key == "security_json_corrupted":
        if bid not in allowed_bots:
            return {"applied": False, "skipped": "unsupported_target"}
        allowed, rem = _check_and_mark_cooldown(bid, "R12_json_restore", cooldown_sec=3600, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        cwd = os.path.join(BASE_PROJECT, bid)
        restored: List[str] = []
        backup_root = os.path.join(BASE_8888, "backups")
        for rel in ("config.json", "data/stats.json", "data/active_positions.json"):
            jp = os.path.join(cwd, rel)
            if not os.path.exists(jp):
                continue
            try:
                with open(jp, "r", encoding="utf-8") as f:
                    json.load(f)
                continue
            except Exception:
                pass

            cands = [jp + ".auto_bak", jp + ".bak"]
            if os.path.isdir(backup_root):
                for day_dir in sorted(os.listdir(backup_root), reverse=True):
                    cands.append(os.path.join(backup_root, day_dir, bid, os.path.basename(rel)))
            for cand in cands:
                if not os.path.exists(cand):
                    continue
                try:
                    with open(cand, "r", encoding="utf-8") as cf:
                        json.load(cf)
                    tmp = f"{jp}.restore.{os.getpid()}"
                    shutil.copy2(cand, tmp)
                    os.replace(tmp, jp)
                    restored.append(f"{rel} 자동 복원 ({os.path.basename(cand)})")
                    break
                except Exception:
                    continue

        if not restored:
            return {"applied": False, "skipped": "no_valid_backup"}

        has_pos = _should_hold_restart_for_positions(cwd)
        restarted = False
        if not has_pos:
            ok, detail = bot_restart_locked(
                bid, cwd, source="aegis_v9_R12_json_restore", reason="손상 JSON 복원 후 안전 재기동", cooldown_sec=60
            )
            restarted = bool(ok)
            if restarted:
                restored.append(f"엔진 안전 재기동 완료 ({detail})")
        _update_pending_restart(bid, restarted, "R12_json_restore", "손상 JSON 복원", cwd)
        _append_history_event(
            bid,
            "R12_json_restore",
            "손상 JSON 백업 자동 복원",
            restored,
            reason=details or "JSON 구문 손상 감지",
            severity="WARN",
            notify_discord=True,
            extra={"eval_status": "skipped_na"},
        )
        return {"applied": True, "actions": restored}

    # c) Orphan helper processes cleanup
    if key == "infra_orphan_helpers":
        allowed, rem = _check_and_mark_cooldown("8888", "R12_orphan_cleanup", cooldown_sec=1800, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        pids = re.findall(r"PID\s+(\d+)", details)
        killed: List[str] = []
        for pid_s in pids:
            try:
                cmd = subprocess.check_output(["ps", "-p", pid_s, "-o", "command="], text=True, timeout=3).strip()
                if "/Users/l/project/8888/lab/" in cmd or "/tmp/test_" in cmd:
                    os.kill(int(pid_s), signal.SIGTERM)
                    killed.append(f"PID {pid_s} 종료 ({cmd.split()[-1]})")
            except Exception:
                continue
        if not killed:
            return {"applied": False, "skipped": "no_safe_orphan_pid"}
        _append_history_event(
            "8888",
            "R12_orphan_cleanup",
            f"장기 상주 보조 스크립트 {len(killed)}건 자율 종료",
            killed,
            reason=details,
            severity="INFO",
            notify_discord=True,
            extra={"eval_status": "skipped_na"},
        )
        return {"applied": True, "actions": killed}

    # d) Disk cleanup
    if key == "infra_disk_full":
        allowed, rem = _check_and_mark_cooldown("8888", "R12_disk_cleanup", cooldown_sec=21600, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        freed_bytes = 0
        actions: List[str] = []
        try:
            for fn in os.listdir(BASE_8888):
                if fn.endswith((".log.2", ".log.3")):
                    fp = os.path.join(BASE_8888, fn)
                    freed_bytes += os.path.getsize(fp)
                    os.remove(fp)
        except Exception:
            pass
        backup_root = os.path.join(BASE_8888, "backups")
        if os.path.isdir(backup_root):
            cutoff = (dt.datetime.now() - dt.timedelta(days=7)).strftime("%Y-%m-%d")
            for name in sorted(os.listdir(backup_root)):
                if re.match(r"^\d{4}-\d{2}-\d{2}$", name) and name < cutoff:
                    full = os.path.join(backup_root, name)
                    if os.path.isdir(full):
                        try:
                            for root, _, files in os.walk(full):
                                for ff in files:
                                    freed_bytes += os.path.getsize(os.path.join(root, ff))
                            shutil.rmtree(full)
                        except Exception:
                            pass
        for b in allowed_bots:
            bak_lp = os.path.join(BASE_PROJECT, b, "bot_engine.log.bak")
            try:
                if os.path.exists(bak_lp) and os.path.getsize(bak_lp) > 10 * 1024 * 1024:
                    freed_bytes += os.path.getsize(bak_lp)
                    os.remove(bak_lp)
            except Exception:
                pass
        if freed_bytes <= 0:
            return {"applied": False, "skipped": "no_reclaimable_files"}
        actions.append(f"구형 로그·백업 자동 정리 ({freed_bytes / (1024 * 1024):.1f}MB 확보)")
        _append_history_event(
            "8888",
            "R12_disk_cleanup",
            "디스크 용량 확보 자율 청소",
            actions,
            reason=details,
            severity="WARN",
            notify_discord=True,
            extra={"eval_status": "skipped_na"},
        )
        return {"applied": True, "actions": actions}

    # e) Memory leak / FD leak / Frozen feed / Stale scan / M64-M65 -> safe restart (or defer)
    if key in (
        "infra_memory_leak",
        "infra_fd_leak",
        "feed_stale_scan",
        "feed_frozen_prices",
        "infra_feed_idempotency",
        "infra_clock_bot_sync",
    ):
        if key in ("infra_memory_leak", "feed_stale_scan", "feed_frozen_prices", "infra_feed_idempotency", "infra_clock_bot_sync") and sev != "CRITICAL":
            return {"applied": False, "skipped": f"{sev.lower()}_monitoring"}
        if bid not in allowed_bots:
            return {"applied": False, "skipped": "non_bot_target"}
        cwd = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(cwd, ".stopped")):
            return {"applied": False, "skipped": "bot_stopped"}

        pb = f"R12_restart_{key}"
        allowed, rem = _check_and_mark_cooldown(bid, pb, cooldown_sec=3600, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}

        if _should_hold_restart_for_positions(cwd):
            _update_pending_restart(bid, False, pb, f"{key} 해소 안전 재기동 예약", cwd)
            actions = ["보유 포지션 보호 — 청산 직후 안전 재기동 자동 예약"]
            _append_history_event(
                bid,
                pb,
                f"{key} 감지 — 청산 후 재기동 예약",
                actions,
                reason=details,
                severity=sev,
                notify_discord=True,
                extra={"eval_status": "skipped_na"},
            )
            return {"applied": True, "actions": actions}

        ok, detail = bot_restart_locked(
            bid, cwd, source=f"aegis_v9_{key}", reason=f"R12 {key} 자가복구", cooldown_sec=120
        )
        if not ok:
            return {"applied": False, "skipped": detail}
        _update_pending_restart(bid, True, pb, f"{key} 자가복구", cwd)
        actions = [f"엔진 안전 재기동 완료 ({detail})"]
        _append_history_event(
            bid,
            pb,
            f"{key} 감지 — 엔진 안전 재기동 완료",
            actions,
            reason=details,
            severity=sev,
            notify_discord=True,
            extra={"eval_status": "skipped_na"},
        )
        return {"applied": True, "actions": actions}

    return {"applied": False, "skipped": "unsupported_r12_key"}


def _extract_symbol_from_alert(alert: Dict[str, Any]) -> Optional[str]:
    text = f"{alert.get('title') or ''} {alert.get('details') or ''}"
    m = re.search(r"([A-Z0-9]+/USDT:USDT)", text)
    if m:
        return m.group(1)
    m = re.search(r"([A-Z0-9]+)-USDT-SWAP", text)
    if m:
        return f"{m.group(1)}/USDT:USDT"
    m = re.search(r"\b([A-Z0-9]{2,12})USDT\b", text)
    if m:
        return f"{m.group(1)}/USDT:USDT"
    return None


def remediate_delisting_or_funding(
    bot_id: str, cwd: str, alert: Dict[str, Any]
) -> Dict[str, Any]:
    """[Playbook R13] 상장폐지·레버리지 상한 하향·극단적 불리 펀딩비 자율 방어."""
    key = str(alert.get("key") or "")
    sev = str(alert.get("severity") or "WARN").upper()
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    if key in ("infra_delisting_risk", "infra_leverage_tier"):
        pb = f"R13_{key}"
        allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=43200, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        if not cfg:
            return {"applied": False, "skipped": "missing_config"}
        orig_cfg = copy.deepcopy(cfg)
        prev_values: Dict[str, Any] = {}
        actions: List[str] = []

        sym = _extract_symbol_from_alert(alert)
        act = _load_json(os.path.join(cwd, "data", "active_positions.json"), {})
        open_syms = set(act.keys()) if isinstance(act, dict) else set()
        wl = cfg.get("SYMBOL_WHITELIST")

        if key == "infra_delisting_risk":
            if sym and isinstance(wl, list) and sym in wl and sym not in open_syms and len(wl) > 10:
                prev_values["SYMBOL_WHITELIST"] = list(wl)
                cfg["SYMBOL_WHITELIST"] = [s for s in wl if s != sym]
                actions.append(f"SYMBOL_WHITELIST에서 상폐/만기 위험 종목 {sym} 자동 제외")
        else:
            if sym and isinstance(wl, list) and sym in wl and sym not in open_syms and len(wl) > MIN_WHITELIST_SIZE:
                prev_values["SYMBOL_WHITELIST"] = list(wl)
                cfg["SYMBOL_WHITELIST"] = [s for s in wl if s != sym]
                actions.append(f"레버리지 하향 종목 {sym} 화이트리스트 자동 제외")
            else:
                m = re.search(r"거래소 상한\s*([0-9.]+)x", str(alert.get("details") or ""))
                if m:
                    max_l = max(1, int(float(m.group(1))))
                    cur_l = int(float(cfg.get("LEVERAGE", 3) or 3))
                    if max_l < cur_l:
                        prev_values["LEVERAGE"] = orig_cfg.get("LEVERAGE")
                        cfg["LEVERAGE"] = max_l
                        actions.append(f"LEVERAGE: {cur_l}x→{max_l}x (거래소 상한 일치)")

        if not actions:
            return {"applied": False, "skipped": "open_pos_or_no_safe_change"}

        return _apply_and_restart(
            bot_id,
            cwd,
            pb,
            f"상장/레버리지 규격 리스크 자율 방어 ({sym or key})",
            actions,
            reason=str(alert.get("details") or key),
            cfg_path=cfg_path,
            cfg=cfg,
            severity=sev,
            force_restart_with_pos=False,
            prev_values=prev_values,
            eval_status="skipped_na",
        )

    if key == "infra_funding_drain":
        if sev != "CRITICAL":
            return {"applied": False, "skipped": "warn_monitoring"}
        allowed, rem = _check_and_mark_cooldown(bot_id, "R13_funding_defense", cooldown_sec=43200, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        if not cfg:
            return {"applied": False, "skipped": "missing_config"}
        cur_cd = float(cfg.get("COOLDOWN_HOURS", 4.0) or 4.0)
        if cur_cd >= 6.0:
            return {"applied": False, "skipped": "already_hardened"}
        prev_values = {"COOLDOWN_HOURS": cfg.get("COOLDOWN_HOURS")}
        cfg["COOLDOWN_HOURS"] = 6.0
        actions = [f"COOLDOWN_HOURS: {cur_cd:.1f}h→6.0h (고율 불리 펀딩 종목 재진입 억제)"]
        return _apply_and_restart(
            bot_id,
            cwd,
            "R13_funding_defense",
            "극단적 불리 펀딩비 재진입 차단 쿨다운 상향",
            actions,
            reason=str(alert.get("details") or key),
            cfg_path=cfg_path,
            cfg=cfg,
            severity="WARN",
            force_restart_with_pos=False,
            prev_values=prev_values,
            eval_status="skipped_na",
        )

    return {"applied": False, "skipped": "unsupported_r13_key"}


def _protect_live_counter_positions_on_squeeze(bots: List[Any], ret_1h: float) -> List[str]:
    """Immediately tighten live trailing/BE thresholds on engine_states.json for counter-trend open positions during a 1h BTC shock."""
    if abs(ret_1h) < 2.0:
        return []
    counter_side = "short" if ret_1h > 0 else "long"
    sent_bots = ((_load_json(os.path.join(BASE_8888, "data", "sentinel_live_cache.json"), {}) or {}).get("bots") or {})
    tightened: List[str] = []
    for b in bots:
        bid = str(b)
        bdir = os.path.join(BASE_PROJECT, bid)
        ap_path = os.path.join(bdir, "data", "active_positions.json")
        es_path = os.path.join(bdir, "data", "engine_states.json")
        ap = _load_json(ap_path, {}) or {}
        if not isinstance(ap, dict) or not ap:
            continue
        es = _load_json(es_path, {}) or {}
        if not isinstance(es, dict):
            continue
        sent_sides: Dict[str, str] = {}
        s_rec = sent_bots.get(bid) if isinstance(sent_bots, dict) else None
        if isinstance(s_rec, dict):
            for sp in (s_rec.get("positions") or []):
                if isinstance(sp, dict) and sp.get("symbol"):
                    ss = str(sp.get("side") or "").lower()
                    if ss in ("buy", "long"):
                        sent_sides[sp["symbol"]] = "long"
                    elif ss in ("sell", "short"):
                        sent_sides[sp["symbol"]] = "short"
        acts_map = es.setdefault("position_atr_activations", {})
        cbs_map = es.setdefault("position_atr_callbacks", {})
        changed = False
        syms_hit = []
        for sym, meta in ap.items():
            if not isinstance(meta, dict):
                continue
            d_norm = sent_sides.get(sym, "")
            if not d_norm:
                sd = str(meta.get("side") or meta.get("direction") or "").lower()
                d_norm = "long" if sd in ("buy", "long") else ("short" if sd in ("sell", "short") else "")
            if d_norm == counter_side:
                cur_a = _safe_float(acts_map.get(sym), 0.025)
                cur_c = _safe_float(cbs_map.get(sym), 0.012)
                if cur_a > 0.015 or cur_c > 0.008:
                    acts_map[sym] = min(cur_a, 0.015)
                    cbs_map[sym] = min(cur_c, 0.008)
                    changed = True
                    syms_hit.append(sym.split("/")[0])
        if changed:
            _atomic_write_json(es_path, es)
            tightened.append(f"{bid}({','.join(syms_hit)} TS 1.5%/0.8% 긴급압축)")
    return tightened


def remediate_portfolio_or_blackswan(
    alert: Dict[str, Any], bots: List[Any]
) -> Dict[str, Any]:
    """[Playbook R14] 포트폴리오 쏠림·24h 급락·USDT 디페깅·BTC 급변동 시 전 봇 자율 방어."""
    key = str(alert.get("key") or "")
    sev = str(alert.get("severity") or "WARN").upper()
    meta = alert.get("meta") if isinstance(alert.get("meta"), dict) else {}
    ret_1h = _safe_float(meta.get("ret_1h_pct"), 0.0)
    if sev != "CRITICAL":
        if key == "market_regime_shock" and abs(ret_1h) >= 2.0:
            try:
                from core.fleet_guard import refresh_fleet_guard_state
                refresh_fleet_guard_state(bots)
            except Exception:
                pass
            t_acts = _protect_live_counter_positions_on_squeeze(bots, ret_1h)
            if t_acts:
                return {"applied": True, "actions": t_acts}
        return {"applied": False, "skipped": "warn_monitoring"}
    if key not in ("portfolio_net_exposure", "portfolio_24h_drawdown", "blackswan_usdt_depeg", "market_regime_shock"):
        return {"applied": False, "skipped": "unsupported_r14_key"}

    pb = f"R14_{key}"
    allowed, rem = _check_and_mark_cooldown("8888", pb, cooldown_sec=21600, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    hardened: List[str] = []
    if key == "market_regime_shock" and abs(ret_1h) >= 2.0:
        hardened.extend(_protect_live_counter_positions_on_squeeze(bots, ret_1h))
    for b in bots:
        bid = str(b)
        cwd = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(cwd, ".stopped")):
            continue
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        if not cfg:
            continue
        orig_cfg = copy.deepcopy(cfg)
        b_acts: List[str] = []

        cur_mp = int(float(cfg.get("MAX_POSITIONS", 2) or 2))
        floor_mp = _safe_floor_max_positions(bid, cfg)
        if cur_mp > floor_mp:
            cfg["MAX_POSITIONS"] = floor_mp
            b_acts.append(f"MP {cur_mp}→{floor_mp}")

        if cfg.get("USE_AUTO_COMPOUND"):
            ex_id = str(cfg.get("EXCHANGE_ID", "")).lower()
            min_cmp = 22.0 if ex_id == "binance" else 18.0
            cur_cmp = float(cfg.get("AUTO_COMPOUND_PCT", 25.0) or 25.0)
            new_cmp = max(min_cmp, round(cur_cmp * 0.80, 1))
            if new_cmp < cur_cmp - 0.5:
                cfg["AUTO_COMPOUND_PCT"] = new_cmp
                b_acts.append(f"CMP {cur_cmp:.1f}%→{new_cmp:.1f}%")

        if key == "blackswan_usdt_depeg" and cfg.get("AUTO_TRADING", True):
            cfg["AUTO_TRADING"] = False
            b_acts.append("AUTO_TRADING→False")

        if not b_acts:
            continue

        _record_pre_defense_baseline(bid, orig_cfg, ["AUTO_COMPOUND_PCT", "MAX_POSITIONS", "AUTO_TRADING"])
        _save_bot_config_with_backup(cfg_path, cfg)
        _sync_ver_md(cwd, f"전 계좌 블랙스완/레짐 긴급 방어 ({key})", b_acts)

        has_pos = _should_hold_restart_for_positions(cwd)
        restarted = False
        if not has_pos:
            ok, _ = bot_restart_locked(
                bid, cwd, source=f"aegis_v9_{pb}", reason=f"전 계좌 자율 방어({key})", cooldown_sec=60
            )
            restarted = bool(ok)
        _update_pending_restart(bid, restarted, pb, f"R14 긴급 방어({key})", cwd)
        state_lbl = "재기동완료" if restarted else "재기동예약"
        hardened.append(f"{bid}({', '.join(b_acts)} / {state_lbl})")

    if not hardened:
        return {"applied": False, "skipped": "fleet_already_hardened"}

    _append_history_event(
        "8888",
        pb,
        f"전 계좌 시스템 방어 자율 발동 ({key})",
        hardened,
        reason=str(alert.get("details") or alert.get("title") or key),
        severity="CRITICAL",
        notify_discord=True,
        extra={"eval_status": "skipped_na"},
    )
    return {"applied": True, "actions": hardened}


def remediate_tca_or_otr(
    bot_id: str, cwd: str, alert: Dict[str, Any]
) -> Dict[str, Any]:
    """[Playbook R15] TCA 체결 품질 저하(R3 연계) 및 OTR 주문 폭주 즉시 제어."""
    key = str(alert.get("key") or "")
    sev = str(alert.get("severity") or "WARN").upper()
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    if key in ("tca_fee_slippage_spike", "tca_maker_fill_low", "tca_adverse_selection"):
        if key == "tca_fee_slippage_spike" or sev == "CRITICAL":
            return remediate_fee_or_alpha_decay(bot_id, cwd, f"R15_{key}", closed_all=25)
        return {"applied": False, "skipped": "warn_monitoring"}

    if key == "otr_runaway_algo":
        if sev != "CRITICAL":
            return {"applied": False, "skipped": "warn_monitoring"}
        allowed, rem = _check_and_mark_cooldown(bot_id, "R15_otr_throttle", cooldown_sec=3600, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        if not cfg:
            return {"applied": False, "skipped": "missing_config"}
        prev_values: Dict[str, Any] = {}
        actions: List[str] = []
        cur_cd = float(cfg.get("COOLDOWN_HOURS", 4.0) or 4.0)
        if cur_cd < 6.0:
            prev_values["COOLDOWN_HOURS"] = cfg.get("COOLDOWN_HOURS")
            cfg["COOLDOWN_HOURS"] = 6.0
            actions.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→6.0h (OTR 폭주 차단)")
        else:
            actions.append("OTR 주문 루프 해소를 위한 즉시 안전 재기동")
        return _apply_and_restart(
            bot_id,
            cwd,
            "R15_otr_throttle",
            "OTR 주문 폭주 감지 — 즉시 억제 및 재기동",
            actions,
            reason=str(alert.get("details") or key),
            cfg_path=cfg_path,
            cfg=cfg,
            severity="CRITICAL",
            force_restart_with_pos=True,
            prev_values=prev_values or None,
            eval_status="skipped_na",
        )

    return {"applied": False, "skipped": "unsupported_r15_key"}


def dispatch_aegis_alert_remediations(
    alerts: List[Dict[str, Any]],
    bots: List[Any],
    portfolio_summary: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    [Universal Alert Dispatcher] M16~M34 전 선제 경보 항목을 해당 자율 조치 플레이북(R3/R12~R15)으로 라우팅하고,
    수동 확인 권고 문구 대신 실제 자율 조치 결과 또는 외부 개입 필요 여부를 기록한다.
    """
    allowed_bots = {str(b) for b in bots}
    per_bot_alpha = ((portfolio_summary or {}).get("m22_alpha") or {}).get("per_bot_alpha") or {}
    kept_alerts: List[Dict[str, Any]] = []

    for a in (alerts or []):
        if not isinstance(a, dict):
            continue
        bid = str(a.get("bot_id") or "8888")
        key = str(a.get("key") or "")
        cwd = os.path.join(BASE_PROJECT, bid)
        res: Optional[Dict[str, Any]] = None

        if key == "alpha_decay_early" and bid in allowed_bots:
            sample_n = int((per_bot_alpha.get(bid) or {}).get("sample_n") or 30)
            res = remediate_fee_or_alpha_decay(
                bid, cwd, f"M22조기알파감쇠({a.get('severity', 'WARN')})", closed_all=max(sample_n, 25)
            )
        elif key in (
            "security_env_writable",
            "security_env_readable",
            "security_json_corrupted",
            "infra_orphan_helpers",
            "infra_disk_full",
            "infra_memory_leak",
            "infra_fd_leak",
            "feed_stale_scan",
            "feed_frozen_prices",
        ):
            res = remediate_infra_or_security_alert(a, bots)
            if res.get("suppress_alert"):
                continue
        elif key in ("infra_delisting_risk", "infra_leverage_tier", "infra_funding_drain") and bid in allowed_bots:
            res = remediate_delisting_or_funding(bid, cwd, a)
        elif key in ("portfolio_net_exposure", "portfolio_24h_drawdown", "blackswan_usdt_depeg", "market_regime_shock"):
            res = remediate_portfolio_or_blackswan(a, bots)
        elif key in ("tca_fee_slippage_spike", "tca_maker_fill_low", "tca_adverse_selection", "otr_runaway_algo") and bid in allowed_bots:
            res = remediate_tca_or_otr(bid, cwd, a)
        elif key.startswith("portfolio_crowding_"):
            a["recommendation"] = "Level 2+ 포트폴리오 집중 감시 중 (Peak-MDD/R14 방어 자동 연동)"
            kept_alerts.append(a)
            continue
        elif any(key.startswith(pref) for pref in EXTERNAL_ONLY_ALERT_PREFIXES):
            rec_old = str(a.get("recommendation") or "")
            if "[외부 계정/OS 개입 필요]" not in rec_old:
                a["recommendation"] = f"[외부 계정/OS 개입 필요] {rec_old}".strip()
            kept_alerts.append(a)
            continue

        if res is not None:
            if res.get("applied"):
                a["recommendation"] = f"Level 2+ 자율 조치 완료: {', '.join(res.get('actions') or [])}"
            else:
                a["recommendation"] = f"Level 2+ 자율 감시 유지 ({res.get('skipped') or '정상 대기'})"
        kept_alerts.append(a)

    return kept_alerts


def remediate_execution_parity_defects(
    bot_id: str, cwd: str, detail_msg: str
) -> Dict[str, Any]:
    """[Playbook R17] 실행 정합성 결함(DYNAMIC_SL_CAP_PCT < MAX_SL_PCT 등) 자율 보정."""
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    allowed, rem = _check_and_mark_cooldown(bot_id, "R17_exec_parity", cooldown_sec=21600, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []

    cap_val = cfg.get("DYNAMIC_SL_CAP_PCT")
    max_sl = cfg.get("MAX_SL_PCT")
    sl_str = str(((cfg.get("DASHBOARD_META") or {}).get("sl_str")) or "")
    if cap_val is not None and max_sl is not None:
        f_cap = float(cap_val)
        f_max = float(max_sl)
        if f_cap < f_max - 1e-4 and ("캡1.5%" not in sl_str) and (f"{f_max*100:.1f}%" in sl_str):
            prev_values["DYNAMIC_SL_CAP_PCT"] = orig_cfg.get("DYNAMIC_SL_CAP_PCT")
            cfg["DYNAMIC_SL_CAP_PCT"] = f_max
            actions.append(f"DYNAMIC_SL_CAP_PCT: {f_cap:.3f}→{f_max:.3f} (설계 SL 상한 일치)")

    if not actions:
        return {"applied": False, "skipped": "requires_code_fix_or_already_synced"}

    return _apply_and_restart(
        bot_id,
        cwd,
        "R17_exec_parity",
        "실행 정합성(SL_CAP) 불일치 자율 보정",
        actions,
        reason=detail_msg,
        cfg_path=cfg_path,
        cfg=cfg,
        severity="WARN",
        force_restart_with_pos=False,
        prev_values=prev_values,
        eval_status="skipped_na",
    )


def sync_peer_be_guard(bots: List[Any], baselines_doc: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """동일 전략군(strategy_id + timeframe) 내 검증 상향된 BE_GUARD_TRIGGER_PCT를 후행 피어 봇에 동기화한다."""
    synced: List[Dict[str, Any]] = []
    if not baselines_doc:
        baselines_doc = _load_json(os.path.join(BASE_8888, "strategy_baselines.json"), {}) or {}
    bl_bots = baselines_doc.get("bots") or {}

    # Group non-stopped bots by (strategy_id, timeframe)
    groups: Dict[Tuple[str, str], List[Tuple[str, str, Dict[str, Any]]]] = {}
    for b in bots:
        bid = str(b)
        cwd = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(cwd, ".stopped")):
            continue
        cfg = _load_json(os.path.join(cwd, "config.json"), {}) or {}
        if not isinstance(cfg, dict) or not cfg:
            continue
        sid = str((bl_bots.get(bid) or {}).get("strategy_id") or "")
        tf = str(cfg.get("TIMEFRAME") or "").strip()
        if not sid or not tf:
            continue
        groups.setdefault((sid, tf), []).append((bid, cwd, cfg))

    for (sid, tf), members in groups.items():
        if len(members) < 2:
            continue
        be_vals = [
            float(c.get("BE_GUARD_TRIGGER_PCT", 0.0) or 0.0)
            for _, _, c in members
            if "BE_GUARD_TRIGGER_PCT" in c and bool(c.get("USE_BE_GUARD", True))
        ]
        if len(be_vals) < 2:
            continue
        max_be = max(be_vals)
        min_be = min(be_vals)
        if max_be - min_be < 0.002:
            continue

        for bid, cwd, cfg in members:
            if "BE_GUARD_TRIGGER_PCT" not in cfg or not bool(cfg.get("USE_BE_GUARD", True)):
                continue
            if (
                _is_action_blocked(bid, "R17_peer_be_sync:BE_GUARD_TRIGGER_PCT")
                or _is_action_blocked(bid, "R58_sudden_drawdown_guard:BE_GUARD_TRIGGER_PCT")
                or _is_action_blocked(bid, "R33_four_season_mode:BE_GUARD_TRIGGER_PCT")
                or _has_recent_playbook_field(
                    bid,
                    (
                        "R58_sudden_drawdown_guard",
                        "R33_four_season_mode",
                        "R54_m75_payoff_unclip",
                        "R18_mae_mfe_tune",
                        "R3_alpha_tune",
                        "R23_shadow_relax",
                    ),
                    "BE_GUARD_TRIGGER_PCT",
                    hours=48.0,
                )
            ):
                continue
            cur_be = float(cfg.get("BE_GUARD_TRIGGER_PCT", 0.0) or 0.0)
            ts_act = float(cfg.get("TRAILING_ACTIVATE_PCT", 0.03) or 0.03)
            safe_target = min(max_be, round(ts_act - 0.002, 3))
            if cur_be >= safe_target - 1e-4:
                continue
            allowed, _ = _check_and_mark_cooldown(bid, "R17_peer_be_sync", cooldown_sec=86400, dry_run=True)
            if not allowed:
                continue
            cfg_path, latest_cfg = _load_bot_config_with_backup(cwd)
            if not latest_cfg:
                continue
            prev_vals = {"BE_GUARD_TRIGGER_PCT": latest_cfg.get("BE_GUARD_TRIGGER_PCT")}
            if "DASHBOARD_META" in latest_cfg:
                prev_vals["DASHBOARD_META"] = copy.deepcopy(latest_cfg["DASHBOARD_META"])
            latest_cfg["BE_GUARD_TRIGGER_PCT"] = safe_target
            _sync_meta_be(latest_cfg, safe_target)
            res = _apply_and_restart(
                bid,
                cwd,
                "R17_peer_be_sync",
                f"동일 전략군({sid}) BE가드 자율 동기화",
                [f"BE_GUARD_TRIGGER_PCT: +{cur_be*100:.1f}%→+{safe_target*100:.1f}% (피어 기준 일치)"],
                reason=f"동일 전략군({sid}/{tf}) 피어 봇 BE가드 기준(+{safe_target*100:.1f}%) 정렬",
                cfg_path=cfg_path,
                cfg=latest_cfg,
                severity="INFO",
                force_restart_with_pos=False,
                prev_values=prev_vals,
                eval_status="skipped_na",
            )
            if res.get("applied"):
                synced.append({"bot_id": bid, "strategy_id": sid, "be": safe_target})

    return synced


# ── [Aegis V10 Playbooks R18 ~ R23: 9-Module Profitability Suite Remediations] ─────
def remediate_mae_mfe_exit_efficiency(
    bot_id: str, cwd: str, m36_info: Dict[str, Any], detail_msg: str = ""
) -> Dict[str, Any]:
    """[Playbook R18] M36 MAE/MFE 청산효율 저하 시 본절가드/트레일링 발동선 미세 상향 (R8 추적)."""
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    pb = "R18_mae_mfe_tune"
    allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=86400, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []
    block_sigs: List[str] = []

    premature = _safe_float(m36_info.get("premature_be_ratio"), 0.0)
    avg_eff = _safe_float(m36_info.get("avg_exit_efficiency"), 0.5)

    if (
        cfg.get("USE_BE_GUARD")
        and "BE_GUARD_TRIGGER_PCT" in cfg
        and not _is_action_blocked(bot_id, f"{pb}:BE_GUARD_TRIGGER_PCT")
        and not _is_action_blocked(bot_id, "R58_sudden_drawdown_guard:BE_GUARD_TRIGGER_PCT")
        and not _has_recent_playbook_field(bot_id, ("R58_sudden_drawdown_guard",), "BE_GUARD_TRIGGER_PCT", hours=48.0)
    ):
        cur_be = _safe_float(cfg.get("BE_GUARD_TRIGGER_PCT"), 0.016)
        _ts_act18 = _safe_float(cfg.get("TRAILING_ACTIVATE_PCT"), 0.0) if cfg.get("USE_TRAILING_STOP", True) else 0.0
        _be_ceil18 = min(0.025, round(_ts_act18 - 0.002, 4)) if _ts_act18 > 0.004 else 0.025
        if cur_be < _be_ceil18 and (premature >= 0.45 or avg_eff < 0.35):
            new_be = min(_be_ceil18, round(cur_be + 0.002, 4))
            if new_be > cur_be + 1e-4:
                prev_values["BE_GUARD_TRIGGER_PCT"] = orig_cfg.get("BE_GUARD_TRIGGER_PCT")
                if "DASHBOARD_META" in orig_cfg:
                    prev_values["DASHBOARD_META"] = copy.deepcopy(orig_cfg["DASHBOARD_META"])
                cfg["BE_GUARD_TRIGGER_PCT"] = new_be
                _sync_meta_be(cfg, new_be)
                block_sigs.append("BE_GUARD_TRIGGER_PCT")
                actions.append(f"BE_GUARD_TRIGGER_PCT: +{cur_be*100:.1f}%→+{new_be*100:.1f}% (조기본절 완화)")

    if not actions and cfg.get("USE_TRAILING_STOP") and "TRAILING_ACTIVATE_PCT" in cfg and not _is_action_blocked(bot_id, f"{pb}:TRAILING_ACTIVATE_PCT"):
        cur_ts = _safe_float(cfg.get("TRAILING_ACTIVATE_PCT"), 0.018)
        if cur_ts < 0.040 and avg_eff < 0.35:
            new_ts = min(0.040, round(cur_ts + 0.003, 4))
            if new_ts > cur_ts + 1e-4:
                prev_values["TRAILING_ACTIVATE_PCT"] = orig_cfg.get("TRAILING_ACTIVATE_PCT")
                cfg["TRAILING_ACTIVATE_PCT"] = new_ts
                block_sigs.append("TRAILING_ACTIVATE_PCT")
                actions.append(f"TRAILING_ACTIVATE_PCT: +{cur_ts*100:.1f}%→+{new_ts*100:.1f}% (수익 뻗음 여유 확대)")

    if not actions:
        return {"applied": False, "skipped": "already_tuned_or_blocked"}

    base_metrics = _compute_window_metrics(cwd, since_ts=time.time() - 7 * 86400)
    return _apply_and_restart(
        bot_id,
        cwd,
        pb,
        "M36 청산효율 기반 BE/TS 발동선 자율 최적화",
        actions,
        reason=detail_msg or "M36 MAE/MFE 청산효율 저하",
        cfg_path=cfg_path,
        cfg=cfg,
        severity="WARN",
        force_restart_with_pos=False,
        prev_values=prev_values,
        baseline_metrics=base_metrics,
        eval_status="pending",
        block_sigs=block_sigs,
    )


def remediate_illiquid_spread_symbols(
    bot_id: str, cwd: str, bad_symbols: List[Dict[str, Any]], detail_msg: str = ""
) -> Dict[str, Any]:
    """[Playbook R19] M37 고스프레드·저유동성 비보유 종목 화이트리스트 자율 제외."""
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    pb = "R19_spread_prune"
    allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=86400, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    wl = cfg.get("SYMBOL_WHITELIST")
    if not isinstance(wl, list) or len(wl) <= MIN_WHITELIST_SIZE:
        return {"applied": False, "skipped": "whitelist_min_floor"}

    act = _load_json(os.path.join(cwd, "data", "active_positions.json"), {})
    open_syms = set(act.keys()) if isinstance(act, dict) else set()

    prune_candidates = [
        x["symbol"] for x in (bad_symbols or [])
        if isinstance(x, dict) and x.get("symbol") in wl and x.get("symbol") not in open_syms
    ]
    max_rm = max(0, len(wl) - MIN_WHITELIST_SIZE)
    to_remove = prune_candidates[: min(2, max_rm)]
    if not to_remove:
        return {"applied": False, "skipped": "no_safe_unheld_illiquid_symbol"}

    prev_values = {"SYMBOL_WHITELIST": list(wl)}
    cfg["SYMBOL_WHITELIST"] = [s for s in wl if s not in set(to_remove)]
    actions = [f"고스프레드/저유동성 종목 제외: {', '.join(to_remove)} ({len(wl)}→{len(cfg['SYMBOL_WHITELIST'])}개)"]

    return _apply_and_restart(
        bot_id,
        cwd,
        pb,
        "M37 고스프레드·저유동성 종목 자율 제외",
        actions,
        reason=detail_msg or "M37 Spread/ATR 과다",
        cfg_path=cfg_path,
        cfg=cfg,
        severity="WARN",
        force_restart_with_pos=False,
        prev_values=prev_values,
        eval_status="skipped_na",
    )


def remediate_cusum_sprt_edge_decay(
    bot_id: str, cwd: str, m38_info: Dict[str, Any], sev: str = "WARN", detail_msg: str = ""
) -> Dict[str, Any]:
    """[Playbook R20] M38 CUSUM/SPRT 조기 알파 감쇠 감지 시 비중 축소·동적레짐 방어."""
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    pb = "R20_cusum_decay"
    allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=86400, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []

    if not cfg.get("USE_DYNAMIC_REGIME", False):
        prev_values["USE_DYNAMIC_REGIME"] = orig_cfg.get("USE_DYNAMIC_REGIME", False)
        cfg["USE_DYNAMIC_REGIME"] = True
        actions.append("USE_DYNAMIC_REGIME: False→True (연패 시드 방어 활성)")

    if cfg.get("USE_AUTO_COMPOUND"):
        _fs20 = _load_json(_FOUR_SEASON_STATE_FILE, {}) or {}
        _sc20 = (((_fs20.get("m55_monthly_scorecard") or {}).get("per_bot") or {}).get(str(bot_id)) or {})
        _ace_30d = (_safe_float(_sc20.get("pf_30d"), 0.0) >= 1.30 and _safe_float(_sc20.get("net_30d_usdt"), 0.0) >= 1.0)
        ex_id = str(cfg.get("EXCHANGE_ID", "")).lower()
        min_cmp = 22.0 if ex_id == "binance" else 18.0
        cur_cmp = _safe_float(cfg.get("AUTO_COMPOUND_PCT"), 25.0)
        new_cmp = max(min_cmp, round(cur_cmp * 0.80, 1))
        if (sev == "CRITICAL" or not _ace_30d) and new_cmp < cur_cmp - 0.5:
            prev_values["AUTO_COMPOUND_PCT"] = orig_cfg.get("AUTO_COMPOUND_PCT")
            cfg["AUTO_COMPOUND_PCT"] = new_cmp
            actions.append(f"AUTO_COMPOUND_PCT: {cur_cmp:.1f}%→{new_cmp:.1f}% (CUSUM/SPRT 감쇠 방어)")
    elif "RISK_PER_TRADE_PCT" in cfg:
        cur_r = _safe_float(cfg.get("RISK_PER_TRADE_PCT"), 0.01)
        new_r = max(0.006, round(cur_r * 0.75, 4))
        if new_r < cur_r - 0.0005:
            prev_values["RISK_PER_TRADE_PCT"] = orig_cfg.get("RISK_PER_TRADE_PCT")
            cfg["RISK_PER_TRADE_PCT"] = new_r
            actions.append(f"RISK_PER_TRADE_PCT: {cur_r*100:.2f}%→{new_r*100:.2f}% (M4 알파감쇠 선제 감축)")

    floor_mp20 = _safe_floor_max_positions(bot_id, cfg)
    if sev == "CRITICAL" and int(_safe_float(cfg.get("MAX_POSITIONS"), 2)) > floor_mp20:
        cur_mp = int(_safe_float(cfg.get("MAX_POSITIONS"), 2))
        prev_values["MAX_POSITIONS"] = orig_cfg.get("MAX_POSITIONS")
        cfg["MAX_POSITIONS"] = floor_mp20
        actions.append(f"MAX_POSITIONS: {cur_mp}→{floor_mp20} (CRITICAL 감쇠 동시노출 축소)")

    if not actions:
        return {"applied": False, "skipped": "already_at_defensive_floor"}

    def_keys = [k for k in ("AUTO_COMPOUND_PCT", "RISK_PER_TRADE_PCT", "MAX_POSITIONS") if k in prev_values]
    return _apply_and_restart(
        bot_id,
        cwd,
        pb,
        f"M38 CUSUM/SPRT 알파 감쇠 선제 방어 ({sev})",
        actions,
        reason=detail_msg or f"CUSUM={m38_info.get('cusum')} SPRT={m38_info.get('sprt')}",
        cfg_path=cfg_path,
        cfg=cfg,
        severity=sev,
        force_restart_with_pos=False,
        prev_values=prev_values,
        eval_status="skipped_na",
        record_defense_baseline_keys=def_keys or None,
    )


def remediate_funding_seasonality_or_skew(
    bot_id: str, cwd: str, alert: Dict[str, Any], suite_report: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """[Playbook R21] M39 펀딩 유출 · M40 취약세션 · M43 방향 비대칭 자율 보정."""
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    key = str(alert.get("key") or "")
    pb = "R21_dir_skew" if key == "prof_dir_expectancy_skew" else f"R21_{key}"
    allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=86400, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []
    block_sigs: List[str] = []
    eval_st = "skipped_na"

    if key in ("prof_funding_carry_drain", "prof_session_seasonality"):
        _, pf30_21, net30_21, _, ace_21 = _bot_30d_score_and_bal(bot_id)
        _pa21 = load_proactive_alerts().get("active") or {}
        _starved_21 = f"{bot_id}:prof_m63_zero_trade_starvation" in _pa21
        if (key == "prof_session_seasonality" and ace_21) or _starved_21:
            pass
        else:
            cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 4.0)
            cd_cap = 5.5 if (pf30_21 >= 1.12 and net30_21 >= 0.30) else 6.0
            target_cd = 5.5 if key == "prof_funding_carry_drain" else min(cd_cap, cur_cd + 1.5)
            if cur_cd < target_cd - 0.1:
                prev_values["COOLDOWN_HOURS"] = orig_cfg.get("COOLDOWN_HOURS")
                cfg["COOLDOWN_HOURS"] = target_cd
                actions.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→{target_cd:.1f}h ({key} 재진입 억제)")
    elif key == "prof_dir_expectancy_skew":
        m43_bot = (((suite_report or {}).get("m43_dir_skew") or {}).get("per_bot") or {}).get(str(bot_id)) or {}
        weak_side = m43_bot.get("weak_side")
        btc_trend = int(_safe_float(m43_bot.get("btc_4h_ema200_trend"), 0))
        is_trend_bot = str(bot_id) in ("8401", "8402", "8403", "8405", "8407", "8408", "8409", "8410")
        if weak_side == "short" and (not is_trend_bot) and not _is_action_blocked(bot_id, f"{pb}:ASYMMETRIC_SHORT_TP"):
            cur_asym = _safe_float(cfg.get("ASYMMETRIC_SHORT_TP"), 1.0)
            if cur_asym > 0.85:
                prev_values["ASYMMETRIC_SHORT_TP"] = orig_cfg.get("ASYMMETRIC_SHORT_TP", 1.0)
                cfg["ASYMMETRIC_SHORT_TP"] = 0.85
                block_sigs.append("ASYMMETRIC_SHORT_TP")
                actions.append(f"ASYMMETRIC_SHORT_TP: {cur_asym:.2f}→0.85 (비추세 봇 숏 손익비 보수화)")
                eval_st = "pending"
        elif (
            weak_side == "long"
            and btc_trend < 0
            and str(cfg.get("BTC_GOLDEN_CROSS_MODE") or "none").lower() not in ("gc_long", "gc_dual")
            and "FUSION" not in str(cfg.get("STRATEGY_NAME") or "")
            and not _is_action_blocked(bot_id, f"{pb}:BLOCK_COUNTER_TREND_LONG_IN_BEAR")
        ):
            cfg_py_path = os.path.join(cwd, "core", "config.py")
            supports_bear_long_guard = False
            if os.path.exists(cfg_py_path):
                try:
                    supports_bear_long_guard = "BLOCK_COUNTER_TREND_LONG_IN_BEAR" in open(cfg_py_path, "r", encoding="utf-8", errors="ignore").read()
                except Exception:
                    supports_bear_long_guard = False
            if supports_bear_long_guard and cfg.get("BLOCK_COUNTER_TREND_LONG_IN_BEAR") is not True:
                prev_values["BLOCK_COUNTER_TREND_LONG_IN_BEAR"] = orig_cfg.get("BLOCK_COUNTER_TREND_LONG_IN_BEAR", False)
                cfg["BLOCK_COUNTER_TREND_LONG_IN_BEAR"] = True
                block_sigs.append("BLOCK_COUNTER_TREND_LONG_IN_BEAR")
                actions.append("BLOCK_COUNTER_TREND_LONG_IN_BEAR: False→True (하락장 역추세 LONG 편향 손실 자율 차단)")
                eval_st = "pending"
        if not cfg.get("USE_DYNAMIC_REGIME", False):
            prev_values["USE_DYNAMIC_REGIME"] = orig_cfg.get("USE_DYNAMIC_REGIME", False)
            cfg["USE_DYNAMIC_REGIME"] = True
            actions.append("USE_DYNAMIC_REGIME: False→True (편향 연패 방어)")

    if not actions:
        return {"applied": False, "skipped": "already_hardened_or_no_safe_change"}

    base_metrics = _compute_window_metrics(cwd, since_ts=time.time() - 7 * 86400) if eval_st == "pending" else None
    return _apply_and_restart(
        bot_id,
        cwd,
        pb,
        f"펀딩/세션/방향 비대칭 자율 보정 ({key})",
        actions,
        reason=str(alert.get("details") or key),
        cfg_path=cfg_path,
        cfg=cfg,
        severity="WARN",
        force_restart_with_pos=False,
        prev_values=prev_values,
        baseline_metrics=base_metrics,
        eval_status=eval_st,
        block_sigs=block_sigs or None,
    )


def remediate_corr_spike_and_hrp_budget(
    alert: Dict[str, Any], bots: List[Any], m42_info: Dict[str, Any]
) -> Dict[str, Any]:
    """[Playbook R22] M42 플릿 상관관계 CRITICAL 급등 시 전 봇 리스크 예산 동시 압축."""
    sev = str(alert.get("severity") or "WARN").upper()
    if sev != "CRITICAL":
        return {"applied": False, "skipped": "warn_hrp_monitoring_only"}

    pb = "R22_corr_spike"
    allowed, rem = _check_and_mark_cooldown("8888", pb, cooldown_sec=86400, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    hardened: List[str] = []
    for b in bots:
        bid = str(b)
        cwd = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(cwd, ".stopped")):
            continue
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        if not cfg:
            continue
        orig_cfg = copy.deepcopy(cfg)
        b_acts: List[str] = []

        cur_mp = int(_safe_float(cfg.get("MAX_POSITIONS"), 2))
        floor_mp22 = _safe_floor_max_positions(bid, cfg)
        if cur_mp > floor_mp22:
            cfg["MAX_POSITIONS"] = floor_mp22
            b_acts.append(f"MP {cur_mp}→{floor_mp22}")

        if cfg.get("USE_AUTO_COMPOUND"):
            ex_id = str(cfg.get("EXCHANGE_ID", "")).lower()
            min_cmp = 22.0 if ex_id == "binance" else 18.0
            cur_cmp = _safe_float(cfg.get("AUTO_COMPOUND_PCT"), 25.0)
            new_cmp = max(min_cmp, round(cur_cmp * 0.80, 1))
            if new_cmp < cur_cmp - 0.5:
                cfg["AUTO_COMPOUND_PCT"] = new_cmp
                b_acts.append(f"CMP {cur_cmp:.1f}%→{new_cmp:.1f}%")
        elif "RISK_PER_TRADE_PCT" in cfg:
            cur_r = _safe_float(cfg.get("RISK_PER_TRADE_PCT"), 0.01)
            new_r = max(0.006, round(cur_r * 0.80, 4))
            if new_r < cur_r - 0.0005:
                cfg["RISK_PER_TRADE_PCT"] = new_r
                b_acts.append(f"M4 {cur_r*100:.2f}%→{new_r*100:.2f}%")

        if not b_acts:
            continue

        _record_pre_defense_baseline(bid, orig_cfg, ["AUTO_COMPOUND_PCT", "RISK_PER_TRADE_PCT", "MAX_POSITIONS"])
        _save_bot_config_with_backup(cfg_path, cfg)
        _sync_ver_md(cwd, f"M42 상관급등(ρ={m42_info.get('avg_corr')}) 리스크 압축", b_acts)
        has_pos = _should_hold_restart_for_positions(cwd)
        restarted = False
        if not has_pos:
            ok, _ = bot_restart_locked(bid, cwd, source=f"aegis_v10_{pb}", reason="M42 상관급등 방어", cooldown_sec=60)
            restarted = bool(ok)
        _update_pending_restart(bid, restarted, pb, "R22 상관급등 리스크 압축", cwd)
        hardened.append(f"{bid}({', '.join(b_acts)})")

    if not hardened:
        return {"applied": False, "skipped": "fleet_already_compressed"}

    _append_history_event(
        "8888",
        pb,
        f"M42 플릿 상관급등(ρ={m42_info.get('avg_corr')}) 리스크 동시 압축",
        hardened,
        reason=str(alert.get("details") or pb),
        severity="CRITICAL",
        notify_discord=True,
        extra={"eval_status": "skipped_na"},
    )
    return {"applied": True, "actions": hardened}


def remediate_oi_crowding_or_shadow_filter(
    bot_id: str, cwd: str, alert: Dict[str, Any]
) -> Dict[str, Any]:
    """[Playbook R23] M41 OI/베이시스 과열 쿨다운 보수화 및 M44 과도 쿨다운 필터 완화."""
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    key = str(alert.get("key") or "")
    pb = "R23_shadow_relax" if key == "prof_shadow_opp_cost" else "R23_oi_crowding"
    allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=86400, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []
    block_sigs: List[str] = []
    eval_st = "skipped_na"

    if key == "prof_oi_basis_crowding":
        cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 4.0)
        if cur_cd < 6.0:
            prev_values["COOLDOWN_HOURS"] = orig_cfg.get("COOLDOWN_HOURS")
            cfg["COOLDOWN_HOURS"] = 6.0
            actions.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→6.0h (OI/베이시스 과열 추격 억제)")
    elif key == "prof_shadow_opp_cost":
        meta = alert.get("meta") if isinstance(alert.get("meta"), dict) else {}
        if meta.get("opp_hit") and meta.get("dominant_filter") == "쿨다운" and not _is_action_blocked(bot_id, f"{pb}:COOLDOWN_HOURS"):
            if _has_cooldown_defense_lock(bot_id, hours=48.0):
                return {"applied": False, "skipped": "cooldown_hardened_recently"}
            cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 4.0)
            if cur_cd > 4.0:
                new_cd = max(4.0, round(cur_cd - 2.0, 1))
                prev_values["COOLDOWN_HOURS"] = orig_cfg.get("COOLDOWN_HOURS")
                cfg["COOLDOWN_HOURS"] = new_cd
                block_sigs.append("COOLDOWN_HOURS")
                actions.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→{new_cd:.1f}h (M44 탈락 알파 회수)")
                eval_st = "pending"
        elif (
            bool(cfg.get("USE_BE_GUARD", True))
            and meta.get("drift_hit")
            and not _is_action_blocked(bot_id, f"{pb}:BE_GUARD_TRIGGER_PCT")
            and not _is_action_blocked(bot_id, "R58_sudden_drawdown_guard:BE_GUARD_TRIGGER_PCT")
            and not _is_action_blocked(bot_id, "R33_four_season_mode:BE_GUARD_TRIGGER_PCT")
            and not _has_recent_playbook_field(
                bot_id,
                ("R58_sudden_drawdown_guard", "R33_four_season_mode"),
                "BE_GUARD_TRIGGER_PCT",
                hours=48.0,
            )
        ):
            cur_be = _safe_float(cfg.get("BE_GUARD_TRIGGER_PCT"), 0.015)
            if 0.005 <= cur_be < 0.025:
                new_be = min(0.026, round(cur_be + 0.002, 4))
                if new_be > cur_be + 1e-5:
                    prev_values["BE_GUARD_TRIGGER_PCT"] = orig_cfg.get("BE_GUARD_TRIGGER_PCT")
                    cfg["BE_GUARD_TRIGGER_PCT"] = new_be
                    block_sigs.append("BE_GUARD_TRIGGER_PCT")
                    actions.append(f"BE_GUARD_TRIGGER_PCT: +{cur_be*100:.2f}%→+{new_be*100:.2f}% (M44 청산후 순방향 표류 완화)")
                    eval_st = "pending"
        if not actions:
            return {"applied": False, "skipped": "no_safe_drift_or_filter_adjustment"}

    if not actions:
        return {"applied": False, "skipped": "no_safe_adjustment"}

    base_metrics = _compute_window_metrics(cwd, since_ts=time.time() - 7 * 86400) if eval_st == "pending" else None
    return _apply_and_restart(
        bot_id,
        cwd,
        pb,
        f"OI 과열/섀도우 알파 기회비용 보정 ({key})",
        actions,
        reason=str(alert.get("details") or key),
        cfg_path=cfg_path,
        cfg=cfg,
        severity="WARN",
        force_restart_with_pos=False,
        prev_values=prev_values,
        baseline_metrics=base_metrics,
        eval_status=eval_st,
        block_sigs=block_sigs or None,
    )


def dispatch_alpha_profitability_remediations(
    alerts: List[Dict[str, Any]],
    bots: List[Any],
    suite_report: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """[Aegis V10 Alpha Dispatcher] M36~M44(`prof_*`) 경보를 R18~R23 플레이북에 자율 라우팅."""
    allowed_bots = {str(b) for b in bots}
    rep = suite_report or {}
    kept: List[Dict[str, Any]] = []
    mutated_bots = set()

    for a in (alerts or []):
        if not isinstance(a, dict):
            continue
        bid = str(a.get("bot_id") or "8888")
        key = str(a.get("key") or "")
        sev = str(a.get("severity") or "WARN").upper()
        cwd = os.path.join(BASE_PROJECT, bid)
        res: Optional[Dict[str, Any]] = None

        if bid in mutated_bots and bid in allowed_bots:
            a["recommendation"] = "Level 2+ 금회 사이클 이미 1건 자율 조치 완료 (핑퐁 방지)"
            kept.append(a)
            continue

        if key == "prof_mae_mfe_exit_eff" and bid in allowed_bots:
            m36_info = ((rep.get("m36_mae_mfe") or {}).get("per_bot") or {}).get(bid) or {}
            res = remediate_mae_mfe_exit_efficiency(bid, cwd, m36_info, detail_msg=str(a.get("details") or ""))
        elif key == "prof_slippage_spread_atr" and bid in allowed_bots:
            bad_syms = (((rep.get("m37_slippage_spread") or {}).get("per_bot") or {}).get(bid) or {}).get("illiquid_symbols") or []
            res = remediate_illiquid_spread_symbols(bid, cwd, bad_syms, detail_msg=str(a.get("details") or ""))
        elif key == "prof_cusum_sprt_decay" and bid in allowed_bots:
            m38_info = ((rep.get("m38_cusum_sprt") or {}).get("per_bot") or {}).get(bid) or {}
            res = remediate_cusum_sprt_edge_decay(bid, cwd, m38_info, sev=sev, detail_msg=str(a.get("details") or ""))
        elif key in ("prof_funding_carry_drain", "prof_session_seasonality", "prof_dir_expectancy_skew") and bid in allowed_bots:
            res = remediate_funding_seasonality_or_skew(bid, cwd, a, suite_report=rep)
        elif key == "prof_corr_spike_hrp":
            res = remediate_corr_spike_and_hrp_budget(a, bots, rep.get("m42_corr_hrp") or {})
        elif key in ("prof_oi_basis_crowding", "prof_shadow_opp_cost") and bid in allowed_bots:
            res = remediate_oi_crowding_or_shadow_filter(bid, cwd, a)
        elif key == "season_vol_spacing" and bid in allowed_bots:
            res = remediate_vol_spacing_adapt(bid, cwd, a)
        elif key == "season_range_breakout_reset":
            res = remediate_range_breakout_reset(a, bots)
        elif key == "season_profit_harvest" and bid in allowed_bots:
            res = remediate_profit_harvest_lock(bid, cwd, a)
        elif key == "season_four_season_mode" and bid in allowed_bots:
            res = remediate_four_season_mode(bid, cwd, a)
        elif key in ("season_monthly_scorecard", "season_monthly_meta_rebalance"):
            res = remediate_monthly_meta_rebalance(a, bots)
        elif key == "checkpoint_verdict" and bid in allowed_bots:
            res = remediate_checkpoint_verdict_and_transplant(bid, cwd, a, bots)
        elif key.startswith(("prof_m66_", "prof_m67_", "prof_m68_", "prof_m69_", "prof_m70_", "prof_m71_", "prof_m72_", "prof_m73_")):
            res = remediate_structural_integrity_alert(bid, cwd, a, suite_report=rep)
        elif key.startswith(("prof_m74_", "prof_m75_", "prof_m76_", "prof_m77_", "prof_m78_")):
            res = remediate_monthly_alpha_edge_alert(bid, cwd, a, suite_report=rep)
        elif key.startswith("prof_m5") or key.startswith("prof_m6"):
            res = remediate_quant_alpha_alert(bid, cwd, a, suite_report=rep)

        if res is not None:
            if res.get("applied"):
                mutated_bots.add(bid)
                a["recommendation"] = f"Level 2+ 자율 조치 완료: {', '.join(res.get('actions') or [])}"
            else:
                a["recommendation"] = f"Level 2+ 자율 감시 유지 ({res.get('skipped') or '정상 대기'})"
        kept.append(a)

    return kept


# ── [Aegis V10.5 Playbooks R24 ~ R29: Historical Incident Self-Healing] ──────────────
def remediate_bot_ui_only(bot_id: str, cwd: str, alert: Dict[str, Any]) -> Dict[str, Any]:
    """[Playbook R24] Restart ONLY the bot's Streamlit UI process without disturbing bot.py."""
    if os.path.exists(os.path.join(cwd, ".stopped")) or not str(bot_id).isdigit():
        return {"applied": False, "skipped": "bot_stopped_or_invalid"}

    pb = "R24_ui_only_restart"
    allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=900, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    py_bin = os.path.join(cwd, "venv", "bin", "python3")
    if not os.path.exists(py_bin):
        py_bin = "/usr/bin/python3"
    app_py = os.path.join(cwd, "app.py")
    if not os.path.exists(app_py):
        return {"applied": False, "skipped": "app_py_missing"}

    try:
        lsof_res = subprocess.run(["lsof", f"-tiTCP:{bot_id}", "-sTCP:LISTEN"], capture_output=True, text=True, timeout=3)
        for p in lsof_res.stdout.splitlines():
            p = p.strip()
            if p.isdigit():
                try:
                    os.kill(int(p), signal.SIGTERM)
                except Exception:
                    pass
        time.sleep(1.0)
        ui_log = os.path.join(cwd, "streamlit_server.log")
        with open(ui_log, "a", encoding="utf-8") as lf:
            proc = subprocess.Popen(
                [py_bin, "-m", "streamlit", "run", "app.py", "--server.port", str(bot_id), "--server.headless", "true"],
                cwd=cwd,
                stdout=lf,
                stderr=lf,
                start_new_session=True,
            )
        _check_and_mark_cooldown(bot_id, pb, cooldown_sec=900, dry_run=False)
        acts = [f"Streamlit UI 단독 재기동 완료 (PID {proc.pid}, 포트 {bot_id}, bot.py 무중단)"]
        _append_history_event(str(bot_id), pb, "M45 개별 봇 UI 단독 복구", acts, str(alert.get("details") or pb), severity="WARN", notify_discord=True, extra={"eval_status": "skipped_na"})
        return {"applied": True, "actions": acts}
    except Exception as exc:
        return {"applied": False, "skipped": f"ui_restart_err:{exc}"}


def remediate_cross_exchange_symbols(bot_id: str, cwd: str, alert: Dict[str, Any]) -> Dict[str, Any]:
    """[Playbook R25] Prune cross-exchange/unlisted symbols from SYMBOL_WHITELIST safely."""
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    pb = "R25_cross_exchange_prune"
    allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=43200, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    bad_syms = ((alert.get("meta") or {}).get("bad_symbols") if isinstance(alert.get("meta"), dict) else None) or []
    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg or not bad_syms:
        return {"applied": False, "skipped": "no_bad_symbols"}

    wl = cfg.get("SYMBOL_WHITELIST")
    if not isinstance(wl, list) or len(wl) <= MIN_WHITELIST_SIZE:
        return {"applied": False, "skipped": "whitelist_min_floor"}

    act = _load_json(os.path.join(cwd, "data", "active_positions.json"), {})
    open_syms = set(act.keys()) if isinstance(act, dict) else set()
    to_remove = [s for s in bad_syms if s in wl and s not in open_syms][: max(0, len(wl) - MIN_WHITELIST_SIZE)]
    if not to_remove:
        return {"applied": False, "skipped": "held_or_min_floor"}

    prev_values = {"SYMBOL_WHITELIST": list(wl)}
    cfg["SYMBOL_WHITELIST"] = [s for s in wl if s not in set(to_remove)]
    actions = [f"타거래소/미상장 종목 제외: {', '.join(to_remove)} ({len(wl)}→{len(cfg['SYMBOL_WHITELIST'])}개)"]
    return _apply_and_restart(
        bot_id, cwd, pb, "M46 타거래소 미상장 심볼 자율 정리", actions,
        reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
        severity="WARN", force_restart_with_pos=False, prev_values=prev_values, eval_status="skipped_na",
    )


def remediate_peak_assets_drift(alert: Dict[str, Any]) -> Dict[str, Any]:
    """[Playbook R26] Synchronize lagging peak_assets.json upward to live ATH balance."""
    pb = "R26_peak_assets_sync"
    allowed, rem = _check_and_mark_cooldown("8888", pb, cooldown_sec=3600, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    peak_lag = ((alert.get("meta") or {}).get("peak_lag") if isinstance(alert.get("meta"), dict) else None) or {}
    if not peak_lag:
        return {"applied": False, "skipped": "no_peak_lag"}

    peak_path = os.path.join(BASE_8888, "peak_assets.json")
    peak_doc = _load_json(peak_path, {}) or {}
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    updated_list: List[str] = []

    for bid, live_bal in peak_lag.items():
        val = _safe_float(live_bal, 0.0)
        cur = _safe_float((peak_doc.get(bid) or {}).get("peak_asset"), 0.0)
        if val > cur:
            peak_doc[bid] = {"peak_asset": round(val, 2), "peak_ts": now_str}
            updated_list.append(f"{bid}: ${cur:.2f}→${val:.2f}")

    if not updated_list:
        return {"applied": False, "skipped": "already_synced"}

    _atomic_write_json(peak_path, peak_doc)
    _check_and_mark_cooldown("8888", pb, cooldown_sec=3600, dry_run=False)
    _append_history_event("8888", pb, "M47 peak_assets 고점 자동 동기화", updated_list, str(alert.get("details") or pb), severity="INFO", notify_discord=False, extra={"eval_status": "skipped_na"})
    return {"applied": True, "actions": updated_list}


def remediate_epoch_perf_drift(bot_id: str, cwd: str, alert: Dict[str, Any]) -> Dict[str, Any]:
    """[Playbook R48] Auto-align stats.json perf_start_time & seed_money to strategy_effective_since without disturbing positions."""
    pb = "R48_m47_epoch_perf_sync"
    allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=3600, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    meta = (alert.get("meta") if isinstance(alert.get("meta"), dict) else None) or {}
    eff_since = str(meta.get("eff_since") or "").strip()[:19]
    if not eff_since:
        return {"applied": False, "skipped": "no_eff_since"}

    stats_p = os.path.join(cwd, "data", "stats.json")
    st_data = _load_json(stats_p, {}) or {}
    if not isinstance(st_data, dict) or not st_data:
        return {"applied": False, "skipped": "missing_stats"}

    old_ps = str(st_data.get("perf_start_time") or "").strip()[:19]
    old_seed = _safe_float(st_data.get("seed_money"), 10.0)
    new_sig = str(meta.get("new_strategy_sig") or "").strip()
    old_sig = str(st_data.get("perf_strategy_sig") or "").strip()
    new_entry_sig = str(meta.get("new_entry_sig") or "").strip()
    old_entry_sig = str(st_data.get("perf_entry_sig") or "").strip()
    sig_changed = bool(
        (new_sig and old_sig and new_sig != old_sig)
        or (new_entry_sig and old_entry_sig and new_entry_sig != old_entry_sig)
    )
    if (not sig_changed) and old_ps and old_ps >= eff_since:
        return {"applied": False, "skipped": "already_synced"}

    import csv
    csv_p = os.path.join(cwd, "data", "trade_history.csv")
    pre_net, post_net = 0.0, 0.0
    post_wins, post_losses = 0, 0
    if os.path.exists(csv_p):
        try:
            with open(csv_p, "r", encoding="utf-8") as cf:
                rows = list(csv.reader(cf))[1:]
            for r in rows:
                if len(r) < 7:
                    continue
                ts_r = str(r[0] or "").strip()[:19]
                if not ts_r:
                    continue
                typ = str(r[2] or "")
                is_close = "청산" in typ
                pnl = _safe_float(r[6], 0.0) if is_close else 0.0
                fee = _safe_float(r[12], 0.0) if len(r) > 12 else 0.0
                if ts_r >= eff_since:
                    post_net += pnl - fee
                    if is_close:
                        if pnl > 0:
                            post_wins += 1
                        elif pnl < 0:
                            post_losses += 1
                elif not old_ps or ts_r >= old_ps:
                    pre_net += pnl - fee
        except Exception:
            pass

    live_bal = None
    live_upnl = 0.0
    sent_cache = (_load_json(os.path.join(BASE_8888, "data", "sentinel_live_cache.json"), {}) or {}).get("bots") or {}
    if isinstance(sent_cache.get(str(bot_id)), dict) and sent_cache[str(bot_id)].get("balance") is not None:
        live_bal = _safe_float(sent_cache[str(bot_id)].get("balance"), 0.0)
        live_upnl = _safe_float(sent_cache[str(bot_id)].get("u_pnl"), 0.0)
    if live_bal is None or live_bal <= 0:
        try:
            import urllib.request
            req = urllib.request.Request("http://127.0.0.1:8888/api/status")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=3) as resp:
                api_st = json.loads(resp.read().decode("utf-8"))
            for b in (api_st.get("bots") or []):
                if str(b.get("name")) == str(bot_id) and b.get("ex_balance"):
                    live_bal = float(b["ex_balance"])
                    live_upnl = _safe_float(b.get("ex_upnl"), 0.0)
                    break
        except Exception:
            pass

    if live_bal is not None and live_bal > 0:
        new_seed = round(max(1.0, live_bal - live_upnl - post_net), 4)
    else:
        new_seed = round(max(1.0, old_seed + pre_net), 4)

    prev_values = {"perf_start_time": old_ps, "seed_money": old_seed}
    st_data["perf_start_time"] = eff_since
    st_data["seed_money"] = new_seed
    if sig_changed or _safe_float(st_data.get("peak_equity_usdt"), 0.0) > max(new_seed, 10.0) * 2.5 or _safe_float(st_data.get("peak_equity_usdt"), 0.0) <= 0.0:
        st_data["peak_equity_usdt"] = round(new_seed, 4)
        st_data["peak_equity"] = round(new_seed, 4)
    st_data["total_pnl_usdt"] = round(post_net, 4)
    st_data["total_wins"] = post_wins
    st_data["total_losses"] = post_losses
    st_data["total_trades"] = post_wins + post_losses
    if new_sig:
        st_data["perf_strategy_sig"] = new_sig
    if new_entry_sig:
        st_data["perf_entry_sig"] = new_entry_sig
    _atomic_write_json(stats_p, st_data)

    if sig_changed:
        bl_p = os.path.join(BASE_8888, "strategy_baselines.json")
        bl_doc = _load_json(bl_p, {}) or {}
        bot_bl = (bl_doc.get("bots") or {}).get(str(bot_id))
        if isinstance(bot_bl, dict):
            bot_bl["strategy_effective_since"] = eff_since
            if isinstance(bot_bl.get("checkpoint"), dict):
                bot_bl["checkpoint"]["since"] = eff_since
                try:
                    eff_dt_c = dt.datetime.strptime(eff_since[:19], "%Y-%m-%d %H:%M:%S")
                    bot_bl["checkpoint"]["eval_date"] = (eff_dt_c + dt.timedelta(days=30)).strftime("%Y-%m-%d")
                except Exception:
                    pass
            _atomic_write_json(bl_p, bl_doc)

    seeds_p = os.path.join(BASE_8888, "seeds.json")
    seeds_doc = _load_json(seeds_p, {}) or {}
    if isinstance(seeds_doc, dict):
        seeds_doc[str(bot_id)] = {"seed": new_seed, "perf_start": eff_since}
        _atomic_write_json(seeds_p, seeds_doc)

    _check_and_mark_cooldown(bot_id, pb, cooldown_sec=3600, dry_run=False)
    actions = [
        f"가동 시작일 자동 정렬: {old_ps}→{eff_since}",
        f"기준 시드 역산 동기화: ${old_seed:.4f}→${new_seed:.4f} (교체 후 순손익 ${post_net:+.4f}, {post_wins}W/{post_losses}L)",
    ]
    _append_history_event(
        bot_id, pb, "M47 전략 교체일 ↔ 가동일수 자동 동기화", actions,
        str(alert.get("details") or pb), severity="INFO", notify_discord=True,
        extra={"prev_values": prev_values, "eval_status": "skipped_na"},
    )
    return {"applied": True, "actions": actions}


def remediate_config_hazards(bot_id: str, cwd: str, alert: Dict[str, Any]) -> Dict[str, Any]:
    """[Playbook R27] Auto-heal USE_WEBSOCKET=True, small-account EQUITY_SCALE_FACTOR<1.0, stale halt."""
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    pb = "R27_config_hazard_fix"
    allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=43200, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    hazards = ((alert.get("meta") or {}).get("hazards") if isinstance(alert.get("meta"), dict) else None) or []
    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg or not hazards:
        return {"applied": False, "skipped": "no_hazards"}

    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []

    if "use_websocket_true" in hazards and cfg.get("USE_WEBSOCKET") is True:
        prev_values["USE_WEBSOCKET"] = True
        cfg["USE_WEBSOCKET"] = False
        actions.append("USE_WEBSOCKET: True→False (WS 크래시 부채 차단)")

    if "spread_unit_too_tight" in hazards and _safe_float(cfg.get("MAX_SPREAD_PCT"), 0.3) < 0.05:
        prev_values["MAX_SPREAD_PCT"] = orig_cfg.get("MAX_SPREAD_PCT")
        cfg["MAX_SPREAD_PCT"] = 0.3
        actions.append(f"MAX_SPREAD_PCT: {orig_cfg.get('MAX_SPREAD_PCT')}→0.3 (퍼센트 단위 오기입 0.002% 차단 복구)")

    if "small_account_equity_scale_lt1" in hazards or "small_account_overlay_unprotected" in hazards:
        if _safe_float(cfg.get("EQUITY_SCALE_FACTOR"), 1.0) < 0.99:
            prev_values["EQUITY_SCALE_FACTOR"] = orig_cfg.get("EQUITY_SCALE_FACTOR")
            cfg["EQUITY_SCALE_FACTOR"] = 1.0
            actions.append(f"EQUITY_SCALE_FACTOR: {orig_cfg.get('EQUITY_SCALE_FACTOR')}→1.0 (소액 최소주문 충돌 방지)")
        if cfg.get("USE_EQUITY_CURVE_OVERLAY") is not False:
            prev_values["USE_EQUITY_CURVE_OVERLAY"] = orig_cfg.get("USE_EQUITY_CURVE_OVERLAY")
            cfg["USE_EQUITY_CURVE_OVERLAY"] = False
            actions.append("USE_EQUITY_CURVE_OVERLAY: False 고정 (오버레이 재축소 원천 차단)")

    if "stale_auto_trading_false" in hazards and cfg.get("AUTO_TRADING") is False:
        prev_values["AUTO_TRADING"] = False
        cfg["AUTO_TRADING"] = True
        actions.append("AUTO_TRADING: False→True (정상 회복 후 장기 정지 해제)")

    if not actions:
        return {"applied": False, "skipped": "already_clean"}

    return _apply_and_restart(
        bot_id, cwd, pb, "M48 위험 설정(WS/스케일/장기정지) 자율 정규화", actions,
        reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
        severity="WARN", force_restart_with_pos=False, prev_values=prev_values, eval_status="skipped_na",
    )


def remediate_scanner_silent_drop(bot_id: str, cwd: str, alert: Dict[str, Any]) -> Dict[str, Any]:
    """[Playbook R28] Safely restart bot experiencing silent scanner drop (<50% results or 0-vol)."""
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    pb = "R28_scanner_silent_heal"
    allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=1800, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    has_pos = _should_hold_restart_for_positions(cwd)
    if has_pos:
        _update_pending_restart(str(bot_id), False, pb, "M49 스캐너 침묵 복구 재기동 예약", cwd)
        return {"applied": False, "skipped": "deferred_active_position"}

    ok, detail = bot_restart_locked(str(bot_id), cwd, source=f"aegis_v105_{pb}", reason="M49 스캐너 부분 침묵 복구", cooldown_sec=120)
    if not ok:
        return {"applied": False, "skipped": detail}
    _check_and_mark_cooldown(bot_id, pb, cooldown_sec=1800, dry_run=False)
    acts = [f"스캐너 부분 침묵 감지로 엔진 안전 재기동 완료 ({detail})"]
    _append_history_event(str(bot_id), pb, "M49 스캐너 부분 침묵 자율 복구", acts, str(alert.get("details") or pb), severity="WARN", notify_discord=True, extra={"eval_status": "skipped_na"})
    return {"applied": True, "actions": acts}


def remediate_8888_app_liveness(alert: Dict[str, Any]) -> Dict[str, Any]:
    """[Playbook R29] Safely restart 8888/app.py on HTTP down, stale code, or [DISCORD 1MIN] stall."""
    pb = "R29_8888_app_restart"
    allowed, rem = _check_and_mark_cooldown("8888", pb, cooldown_sec=900, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    app_py = os.path.join(BASE_8888, "app.py")
    app_log = os.path.join(BASE_8888, "app.log")
    app_pid = os.path.join(BASE_8888, "app.pid")
    try:
        res = subprocess.run(["pgrep", "-f", ".*8888/app.py"], capture_output=True, text=True, timeout=3)
        for p in res.stdout.splitlines():
            p = p.strip()
            if p.isdigit() and int(p) != os.getpid():
                try:
                    os.kill(int(p), signal.SIGTERM)
                except Exception:
                    pass
        time.sleep(1.5)
        with open(app_log, "a", encoding="utf-8") as lf:
            proc = subprocess.Popen(["/usr/bin/python3", app_py], cwd=BASE_8888, stdout=lf, stderr=lf, start_new_session=True)
        with open(app_pid, "w", encoding="utf-8") as pf:
            pf.write(str(proc.pid))
        _check_and_mark_cooldown("8888", pb, cooldown_sec=900, dry_run=False)
        reason_tag = ((alert.get("meta") or {}).get("reason") if isinstance(alert.get("meta"), dict) else None) or "liveness"
        acts = [f"8888/app.py 안전 재기동 완료 (PID {proc.pid}, 사유: {reason_tag})"]
        _append_history_event("8888", pb, "M50 8888 관제앱·디스코드 루프 자율 복구", acts, str(alert.get("details") or pb), severity=str(alert.get("severity") or "WARN"), notify_discord=True, extra={"eval_status": "skipped_na"})
        return {"applied": True, "actions": acts}
    except Exception as exc:
        return {"applied": False, "skipped": f"8888_restart_err:{exc}"}


def dispatch_historical_incident_remediations(
    alerts: List[Dict[str, Any]],
    bots: List[Any],
) -> List[Dict[str, Any]]:
    """[Aegis V10.5 Dispatcher] Route all `hist_*` alerts (M45~M50) to playbooks R24~R29."""
    allowed_bots = {str(b) for b in bots}
    kept: List[Dict[str, Any]] = []

    for a in (alerts or []):
        if not isinstance(a, dict):
            continue
        bid = str(a.get("bot_id") or "8888")
        key = str(a.get("key") or "")
        cwd = os.path.join(BASE_PROJECT, bid)
        res: Optional[Dict[str, Any]] = None

        if key == "hist_ui_down" and bid in allowed_bots:
            res = remediate_bot_ui_only(bid, cwd, a)
        elif key == "hist_cross_exchange_symbol" and bid in allowed_bots:
            res = remediate_cross_exchange_symbols(bid, cwd, a)
        elif key == "hist_registry_or_peak_drift" and isinstance(a.get("meta"), dict) and a["meta"].get("peak_lag"):
            res = remediate_peak_assets_drift(a)
        elif key == "hist_epoch_perf_drift" and bid in allowed_bots:
            res = remediate_epoch_perf_drift(bid, cwd, a)
        elif key == "hist_config_hazard" and bid in allowed_bots:
            res = remediate_config_hazards(bid, cwd, a)
        elif key == "hist_scanner_silent_drop" and bid in allowed_bots:
            res = remediate_scanner_silent_drop(bid, cwd, a)
        elif key == "hist_8888_app_stale_or_discord_halt":
            res = remediate_8888_app_liveness(a)
        elif key == "hist_duplicate_api_key":
            if str(a.get("severity") or "").upper() != "INFO":
                rec = str(a.get("recommendation") or "")
                if "[외부 계정/OS 개입 필요]" not in rec:
                    a["recommendation"] = f"[외부 계정/OS 개입 필요] {rec}".strip()
            kept.append(a)
            continue

        if res is not None:
            if res.get("applied"):
                a["recommendation"] = f"Level 2+ 자율 조치 완료: {', '.join(res.get('actions') or [])}"
            else:
                a["recommendation"] = f"Level 2+ 자율 감시 유지 ({res.get('skipped') or '정상 대기'})"
        kept.append(a)

    return kept


# ── [Aegis V11 Playbooks R30 ~ R33: Four-Season Long-Term Survival & Vault] ───────
_FOUR_SEASON_STATE_FILE = os.path.join(BASE_8888, "data", "four_season_state.json")


def _cfg_strategy_label(cfg: Dict[str, Any]) -> str:
    dm = cfg.get("DASHBOARD_META") if isinstance(cfg.get("DASHBOARD_META"), dict) else {}
    return str(dm.get("strategy") or cfg.get("STRATEGY_NAME") or "").upper()


def _sl_mult_keys_for_bot(cfg: Dict[str, Any]) -> List[str]:
    strat = _cfg_strategy_label(cfg)
    if "DONCHIAN" in strat:
        candidates = ("DON_SL_ATR_MULT", "SL_ATR_MULT")
    elif "FUSION" in strat or "BBTS" in strat or "유형" in strat:
        candidates = ("BBTS_SL_ATR_MULT", "SL_ATR_MULT")
    elif "BB MR" in strat or "평균회귀" in strat:
        candidates = ("MR_SL_ATR_MULT", "SL_ATR_MULT")
    elif bool(cfg.get("USE_REGIME_ROUTER", False)):
        candidates = ("SL_ATR_MULT", "BBTS_SL_ATR_MULT", "DON_SL_ATR_MULT")
    else:
        candidates = ("SL_ATR_MULT",)
    for k in candidates:
        if k in cfg and cfg.get(k) is not None:
            return [k]
    return ["SL_ATR_MULT"] if "SL_ATR_MULT" in cfg else []


def _tp_mult_keys_for_bot(cfg: Dict[str, Any]) -> List[str]:
    strat = _cfg_strategy_label(cfg)
    if "DONCHIAN" in strat:
        candidates = ("DON_TP_ATR_MULT", "TP_ATR_MULT")
    elif "FUSION" in strat or "BBTS" in strat or "유형" in strat:
        candidates = ("BBTS_TP_ATR_MULT", "TP_ATR_MULT")
    elif "BB MR" in strat or "평균회귀" in strat:
        return []
    elif bool(cfg.get("USE_REGIME_ROUTER", False)):
        candidates = ("TP_ATR_MULT", "BBTS_TP_ATR_MULT", "DON_TP_ATR_MULT")
    else:
        candidates = ("TP_ATR_MULT",)
    for k in candidates:
        if k in cfg and cfg.get(k) is not None:
            return [k]
    return ["TP_ATR_MULT"] if "TP_ATR_MULT" in cfg else []


def _bb_std_keys_for_bot(cfg: Dict[str, Any]) -> List[str]:
    return [k for k in ("BB_STD", "BB_STD_DEV") if k in cfg and cfg.get(k) is not None]


def remediate_vol_spacing_adapt(bot_id: str, cwd: str, alert: Dict[str, Any]) -> Dict[str, Any]:
    """[Playbook R30] Adapt volatility spacing/SL/TP asymmetrically across all 9 bots."""
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    meta = alert.get("meta") if isinstance(alert.get("meta"), dict) else {}
    target_mode = str(meta.get("vol_regime") or "NORMAL")
    if target_mode == "MACRO_EVENT" or "MACRO_EVENT" in str(alert.get("title") or ""):
        return {"applied": False, "skipped": "transient_macro_window"}
    pb = "R30_vol_spacing_adapt"
    cd_sec = 21600
    allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=cd_sec, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []

    fs_state = _load_json(_FOUR_SEASON_STATE_FILE, {}) or {}
    vol_baselines = fs_state.setdefault("vol_baselines", {})
    sl_keys = _sl_mult_keys_for_bot(cfg)
    tp_keys = _tp_mult_keys_for_bot(cfg)
    bb_keys = _bb_std_keys_for_bot(cfg)

    prev_mode = str(cfg.get("VOL_REGIME_MODE") or "NORMAL")
    _m51_allowed_keys = {"COOLDOWN_HOURS", "MAX_POSITIONS", "SL_ATR_MULT", "DON_SL_ATR_MULT", "BBTS_SL_ATR_MULT"}
    if prev_mode == "NORMAL" and target_mode != "NORMAL":
        snap = {}
        # [v1.55.0] Record ONLY safe timing/sl keys that M51 actually adapts; NEVER touch TP/BB_STD/BE_GUARD.
        for k in set(sl_keys + ["COOLDOWN_HOURS", "MAX_POSITIONS"]):
            if k in cfg and k in _m51_allowed_keys:
                snap[k] = cfg[k]
        vol_baselines[str(bot_id)] = snap

    prev_values["VOL_REGIME_MODE"] = orig_cfg.get("VOL_REGIME_MODE", "NORMAL")
    cfg["VOL_REGIME_MODE"] = target_mode
    actions.append(f"VOL_REGIME_MODE: {prev_mode}→{target_mode}")

    if target_mode == "ULTRA_LOW":
        # [v1.52.0] Keep backtest-proven BB_STD_DEV & trend TP_ATR_MULT intact (prevent M51 OOS/MDD degradation on FUSION/Donchian).
        # Only calibrate COOLDOWN_HOURS safely without clipping winning payoff tails or shrinking band z-scores.
        pass
        cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 4.0)
        _season_30 = str(fs_state.get("season_code") or "")
        _sc30 = (((fs_state.get("m55_monthly_scorecard") or {}).get("per_bot") or {}).get(str(bot_id)) or {})
        _cd_floor_30 = 3.0
        if _season_30 == "WINTER_BEAR":
            _cd_floor_30 = (
                4.5
                if (
                    str(cfg.get("TIMEFRAME") or "").lower() == "1h"
                    and (bool(cfg.get("BLOCK_COUNTER_TREND_LONG_IN_BEAR", False)) or int(_safe_float(_sc30.get("n_30d"), 0)) < 10)
                )
                else 5.0
            )
        if (
            cur_cd > _cd_floor_30 + 0.1
            and not _is_action_blocked(bot_id, f"{pb}:COOLDOWN_HOURS")
            and not _has_cooldown_defense_lock(bot_id, hours=48.0)
        ):
            new_cd = max(_cd_floor_30, round(cur_cd - 1.0, 1))
            if new_cd < cur_cd - 0.1:
                prev_values["COOLDOWN_HOURS"] = orig_cfg.get("COOLDOWN_HOURS")
                cfg["COOLDOWN_HOURS"] = new_cd
                actions.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→{new_cd:.1f}h (저변동 회전 보정)")

    elif target_mode in ("HIGH_EXPLOSION", "MACRO_EVENT"):
        for sk in sl_keys:
            if _is_action_blocked(bot_id, f"{pb}:{sk}"):
                continue
            cur_sl = _safe_float(cfg.get(sk), 2.0)
            new_sl = min(2.5, round(cur_sl + 0.2, 2))
            if new_sl > cur_sl + 0.05:
                prev_values[sk] = orig_cfg.get(sk)
                cfg[sk] = new_sl
                actions.append(f"{sk}: {cur_sl:.2f}→{new_sl:.2f} (고변동/이벤트 스톱헌팅 방어)")
                break
        # Asymmetric scaling: contract TP mult slightly to harvest before sharp high-vol reversal
        for tk in tp_keys:
            if _is_action_blocked(bot_id, f"{pb}:{tk}"):
                continue
            cur_tp = _safe_float(cfg.get(tk), 4.5)
            if cur_tp > 3.4:
                new_tp = max(3.2, round(cur_tp - 0.4, 2))
                prev_values[tk] = orig_cfg.get(tk)
                cfg[tk] = new_tp
                actions.append(f"{tk}: {cur_tp:.2f}→{new_tp:.2f} (고변동 비대칭 TP 조기수확)")
                break
        cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 4.0)
        if cur_cd < 6.0 and not _is_action_blocked(bot_id, f"{pb}:COOLDOWN_HOURS"):
            prev_values["COOLDOWN_HOURS"] = orig_cfg.get("COOLDOWN_HOURS")
            cfg["COOLDOWN_HOURS"] = 6.0
            actions.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→6.0h (과변동 뇌동체결 차단)")
        cur_mp = int(_safe_float(cfg.get("MAX_POSITIONS"), 1))
        floor_mp30 = _safe_floor_max_positions(bot_id, cfg)
        if cur_mp > floor_mp30 and not _is_action_blocked(bot_id, f"{pb}:MAX_POSITIONS"):
            prev_values["MAX_POSITIONS"] = orig_cfg.get("MAX_POSITIONS")
            cfg["MAX_POSITIONS"] = floor_mp30
            actions.append(f"MAX_POSITIONS: {cur_mp}→{floor_mp30} (고변동 노출 압축)")

    elif target_mode == "NORMAL":
        saved = vol_baselines.get(str(bot_id)) or {}
        for k, orig_v in saved.items():
            if k == "COOLDOWN_HOURS" and _has_cooldown_defense_lock(bot_id, hours=48.0):
                continue
            if k in _m51_allowed_keys and orig_v is not None and not _is_action_blocked(bot_id, f"{pb}:{k}"):
                cur_v = cfg.get(k)
                if cur_v != orig_v:
                    prev_values[k] = cur_v
                    cfg[k] = orig_v
                    actions.append(f"{k}: {cur_v}→{orig_v} (정상 변동성 복원)")
        vol_baselines.pop(str(bot_id), None)

    _atomic_write_json(_FOUR_SEASON_STATE_FILE, fs_state)
    if len(actions) == 1 and actions[0].startswith("VOL_REGIME_MODE:"):
        _save_bot_config_with_backup(cfg_path, cfg)
        _check_and_mark_cooldown(bot_id, pb, cooldown_sec=cd_sec, dry_run=False)
        _append_history_event(
            str(bot_id), pb, f"M51 변동성 상태 라벨 갱신 ({target_mode})",
            actions + ["라벨 전용 갱신 (엔진 재기동 생략)"],
            str(alert.get("details") or pb), severity="INFO", notify_discord=False,
            extra={"eval_status": "skipped_na", "prev_values": prev_values},
        )
        return {"applied": True, "restarted": False, "restart_detail": "label_only_no_restart", "actions": actions}

    return _apply_and_restart(
        bot_id, cwd, pb, f"M51 변동성 주기·비대칭 적응 ({target_mode})", actions,
        reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
        severity="INFO", force_restart_with_pos=False, prev_values=prev_values, eval_status="skipped_na",
    )


def remediate_range_breakout_reset(alert: Dict[str, Any], bots: List[Any]) -> Dict[str, Any]:
    """[Playbook R31] Re-anchor 60d range breakout baselines and activate 48h active-position profit harvest protection."""
    pb = "R31_range_breakout_reset"
    allowed, rem = _check_and_mark_cooldown("8888", pb, cooldown_sec=14 * 86400, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    meta = alert.get("meta") if isinstance(alert.get("meta"), dict) else {}
    now_dt = dt.datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    protect_hours = int(_safe_float(meta.get("harvest_protect_hours"), 48))
    protect_until = (now_dt + dt.timedelta(hours=protect_hours)).strftime("%Y-%m-%d %H:%M:%S")

    fs_state = _load_json(_FOUR_SEASON_STATE_FILE, {}) or {}
    fs_state["last_range_reset_ts"] = time.time()
    fs_state["last_range_reset_at"] = now_str
    fs_state["harvest_protect_until"] = protect_until
    if _safe_float(meta.get("btc_price"), 0.0) > 0:
        fs_state["anchor_btc_price"] = round(float(meta["btc_price"]), 2)
    _atomic_write_json(_FOUR_SEASON_STATE_FILE, fs_state)

    bl_path = os.path.join(BASE_8888, "strategy_baselines.json")
    bl_doc = _load_json(bl_path, {}) or {}
    if isinstance(bl_doc, dict):
        bl_meta = bl_doc.setdefault("_meta", {})
        bl_meta["last_range_reset"] = f"{now_str} ({meta.get('direction', 'BREAKOUT')}: BTC ${meta.get('btc_price', '?')})"
        bl_bots = bl_doc.setdefault("bots", {})
        for b in bots:
            if str(b) in bl_bots and isinstance(bl_bots[str(b)], dict):
                bl_bots[str(b)]["last_range_reanchor"] = now_str
        _atomic_write_json(bl_path, bl_doc)

    stamped: List[str] = []
    for b in bots:
        bid = str(b)
        cwd = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(cwd, ".stopped")):
            continue
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        if cfg:
            cfg["LAST_BASELINE_RESET_AT"] = now_str
            cfg["HARVEST_PROTECT_UNTIL"] = protect_until
            _save_bot_config_with_backup(cfg_path, cfg)
            _sync_ver_md(
                cwd,
                f"M52 박스권 이탈({meta.get('direction', '')}) 리셋·48h 수익확정",
                [f"LAST_BASELINE_RESET_AT={now_str}", f"HARVEST_PROTECT_UNTIL={protect_until}"],
            )
            stamped.append(bid)

    _check_and_mark_cooldown("8888", pb, cooldown_sec=14 * 86400, dry_run=False)
    acts = [f"BTC ${meta.get('btc_price', '?')} 박스권 이탈 리셋 + 48h 수익확정(BE 25% 조임) 발동 ({','.join(stamped)})"]
    _append_history_event("8888", pb, "M52 장기 박스권 이탈 수익확정·리셋", acts, str(alert.get("details") or pb), severity="WARN", notify_discord=True, extra={"eval_status": "skipped_na"})
    return {"applied": True, "actions": acts}


def remediate_profit_harvest_lock(bot_id: str, cwd: str, alert: Dict[str, Any]) -> Dict[str, Any]:
    """[Playbook R32] Isolate net profits into PROFIT_RESERVE_USDT and physically sweep Futures → Funding/Spot when enabled & flat."""
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    pb = "R32_profit_harvest_lock"
    allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=21600, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    meta = alert.get("meta") if isinstance(alert.get("meta"), dict) else {}
    target_reserve = max(0.0, round(_safe_float(meta.get("target_reserve"), 0.0), 2))
    new_watermark = round(_safe_float(meta.get("new_watermark"), 0.0), 2)
    cur_ym = str(meta.get("cur_ym") or dt.datetime.now().strftime("%Y-%m"))
    rec_pct = _safe_float(meta.get("principal_recovered_pct"), 0.0)
    exch = str(meta.get("exch") or ("okx" if int(bot_id) <= 8406 else "binance")).lower()
    min_seed_floor = _safe_float(meta.get("min_seed_floor"), 8.0 if exch == "binance" else 7.5)
    auto_sweep = bool(meta.get("auto_sweep", False))
    sweep_req_amt = round(_safe_float(meta.get("sweep_amt"), 0.0), 2)

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    cur_reserve = round(_safe_float(cfg.get("PROFIT_RESERVE_USDT"), 0.0), 2)
    cur_withdrawn = round(_safe_float(cfg.get("WITHDRAWN_TOTAL_USDT"), 0.0), 2)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []

    fs_state = _load_json(_FOUR_SEASON_STATE_FILE, {}) or {}
    swept_amt = 0.0
    sweep_dest = ""
    if auto_sweep and sweep_req_amt >= (1.00 if exch == "binance" else 0.50) and not meta.get("reconcile"):
        try:
            from core.wallet_sweeper import attempt_internal_wallet_sweep
            sw = attempt_internal_wallet_sweep(bot_id, exch, sweep_req_amt, min_seed_floor)
            if sw.get("swept"):
                swept_amt = round(_safe_float(sw.get("amount"), 0.0), 2)
                sweep_dest = str(sw.get("dest") or "funding_or_spot")
                fs_state.setdefault("sweep_perm_status", {})[str(bot_id)] = "active_ok"
            elif sw.get("perm_denied"):
                perm_map = fs_state.setdefault("sweep_perm_status", {})
                was_perm = perm_map.get(str(bot_id))
                perm_map[str(bot_id)] = "permission_needed"
                if was_perm != "permission_needed":
                    actions.append(f"내부자동이체 권한 미허용({sw.get('error', 'perm')}) → 장부금고 안전대체")
        except Exception as exc:
            actions.append(f"내부자동이체 예외({str(exc)[:60]}) → 장부금고 안전대체")

    if swept_amt > 0:
        new_withdrawn = round(cur_withdrawn + swept_amt, 2)
        new_reserve = max(0.0, round(target_reserve - swept_amt, 2))
        prev_values["WITHDRAWN_TOTAL_USDT"] = cur_withdrawn
        prev_values["PROFIT_RESERVE_USDT"] = cur_reserve
        cfg["WITHDRAWN_TOTAL_USDT"] = new_withdrawn
        cfg["PROFIT_RESERVE_USDT"] = new_reserve
        fs_state.setdefault("withdrawn_by_bot", {})[str(bot_id)] = new_withdrawn
        stats_p = os.path.join(cwd, "data", "stats.json")
        st_doc = _load_json(stats_p, {}) or {}
        if isinstance(st_doc, dict):
            st_doc["withdrawn_total_usdt"] = new_withdrawn
            _atomic_write_json(stats_p, st_doc)
        actions.append(
            f"실물 내부자동이체 완료: 선물→{sweep_dest} ${swept_amt:.2f} (누적회수 ${cur_withdrawn:.2f}→${new_withdrawn:.2f}, 원금회수 {rec_pct:.1f}%)"
        )
    elif abs(target_reserve - cur_reserve) >= 0.05:
        prev_values["PROFIT_RESERVE_USDT"] = orig_cfg.get("PROFIT_RESERVE_USDT", 0.0)
        cfg["PROFIT_RESERVE_USDT"] = target_reserve
        note = "재정렬" if meta.get("reconcile") else f"원금회수 {rec_pct:.1f}%"
        actions.append(f"PROFIT_RESERVE_USDT: ${cur_reserve:.2f}→${target_reserve:.2f} ({note}, 복리 제외 금고잠금)")
    elif not actions:
        _atomic_write_json(_FOUR_SEASON_STATE_FILE, fs_state)
        return {"applied": False, "skipped": "already_at_target_reserve"}

    hstate = fs_state.setdefault("harvest_state", {})
    hstate[str(bot_id)] = {
        "watermark": new_watermark,
        "last_month": cur_ym,
        "last_harvest_ts": time.time(),
    }
    _atomic_write_json(_FOUR_SEASON_STATE_FILE, fs_state)

    if not prev_values:
        _check_and_mark_cooldown(bot_id, pb, cooldown_sec=21600, dry_run=False)
        _append_history_event(bot_id, pb, "M53 실물이체 권한안내(장부금고 유지)", actions, str(alert.get("details") or pb), severity="INFO", notify_discord=True, extra={"eval_status": "skipped_na"})
        return {"applied": True, "actions": actions}

    return _apply_and_restart(
        bot_id, cwd, pb, "M53 수익금 기계적 격리·내부이체", actions,
        reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
        severity="INFO", force_restart_with_pos=False, prev_values=prev_values, eval_status="skipped_na",
    )


def remediate_four_season_mode(bot_id: str, cwd: str, alert: Dict[str, Any]) -> Dict[str, Any]:
    """[Playbook R33] Apply 4-season funding exit, entry gate, directional & winter Time-in-Cash selectivity."""
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    pb = "R33_four_season_mode"
    allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=14400, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    meta = alert.get("meta") if isinstance(alert.get("meta"), dict) else {}
    season_code = str(meta.get("season_code") or "AUTUMN_CHOP")
    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []

    if cfg.get("USE_FUNDING_EXIT") is not True:
        prev_values["USE_FUNDING_EXIT"] = orig_cfg.get("USE_FUNDING_EXIT")
        cfg["USE_FUNDING_EXIT"] = True
        actions.append("USE_FUNDING_EXIT: False→True (2단계 펀딩비 청산 활성화)")

    if cfg.get("USE_FUNDING_ENTRY_GATE") is not True:
        prev_values["USE_FUNDING_ENTRY_GATE"] = orig_cfg.get("USE_FUNDING_ENTRY_GATE")
        cfg["USE_FUNDING_ENTRY_GATE"] = True
        actions.append("USE_FUNDING_ENTRY_GATE: False→True (진입전 펀딩비 게이트 활성화)")

    desired_blk_long = bool(meta.get("desired_blk_long", cfg.get("BLOCK_COUNTER_TREND_LONG_IN_BEAR", False)))
    if season_code == "WINTER_BEAR" and bool(cfg.get("BLOCK_COUNTER_TREND_LONG_IN_BEAR", False)):
        desired_blk_long = True
    desired_blk_short = bool(meta.get("desired_blk_short", cfg.get("BLOCK_COUNTER_TREND_SHORT_IN_BULL", False)))

    if bool(cfg.get("BLOCK_COUNTER_TREND_LONG_IN_BEAR", False)) != desired_blk_long:
        prev_values["BLOCK_COUNTER_TREND_LONG_IN_BEAR"] = orig_cfg.get("BLOCK_COUNTER_TREND_LONG_IN_BEAR")
        cfg["BLOCK_COUNTER_TREND_LONG_IN_BEAR"] = desired_blk_long
        actions.append(f"BLOCK_COUNTER_TREND_LONG_IN_BEAR: {not desired_blk_long}→{desired_blk_long}")

    if bool(cfg.get("BLOCK_COUNTER_TREND_SHORT_IN_BULL", False)) != desired_blk_short:
        prev_values["BLOCK_COUNTER_TREND_SHORT_IN_BULL"] = orig_cfg.get("BLOCK_COUNTER_TREND_SHORT_IN_BULL")
        cfg["BLOCK_COUNTER_TREND_SHORT_IN_BULL"] = desired_blk_short
        actions.append(f"BLOCK_COUNTER_TREND_SHORT_IN_BULL: {not desired_blk_short}→{desired_blk_short}")

    fs_state = _load_json(_FOUR_SEASON_STATE_FILE, {}) or {}
    winter_baselines = fs_state.setdefault("winter_baselines", {})

    if meta.get("winter_cash_defense"):
        snap_w: Dict[str, Any] = dict(winter_baselines.get(str(bot_id)) or {})
        _sc33 = (((fs_state.get("m55_monthly_scorecard") or {}).get("per_bot") or {}).get(str(bot_id)) or {})
        live_bal = _safe_float(meta.get("live_bal") or ((fs_state.get("vault_per_bot") or {}).get(str(bot_id)) or {}).get("live_bal"), 10.0)
        from core.profitability_phase4_auditor import compute_winter_max_positions
        _max_winter_mp = compute_winter_max_positions(cfg, _sc33, live_bal)
        cur_mp = int(_safe_float(cfg.get("MAX_POSITIONS"), 1))
        if cur_mp > _max_winter_mp:
            snap_w.setdefault("MAX_POSITIONS", cur_mp)
            prev_values["MAX_POSITIONS"] = orig_cfg.get("MAX_POSITIONS")
            cfg["MAX_POSITIONS"] = _max_winter_mp
            actions.append(f"MAX_POSITIONS: {cur_mp}→{_max_winter_mp} (겨울 하락장 현금비중 확대)")
        cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 4.0)
        _pa_r33 = load_proactive_alerts().get("active") or {}
        _starved_r33 = (
            f"{bot_id}:prof_m63_zero_trade_starvation" in _pa_r33
            or _has_recent_playbook_field(bot_id, ("R44_m63_starvation", "R23_shadow_relax"), "COOLDOWN_HOURS", hours=24.0)
        )
        _w_cd_floor = 4.5 if (
            str(cfg.get("TIMEFRAME") or "").lower() == "1h"
            and (bool(cfg.get("BLOCK_COUNTER_TREND_LONG_IN_BEAR", False)) or int(_safe_float(_sc33.get("n_30d"), 0)) < 10)
        ) else 5.0
        if not _starved_r33 and cur_cd < _w_cd_floor:
            snap_w.setdefault("COOLDOWN_HOURS", cur_cd)
            prev_values["COOLDOWN_HOURS"] = orig_cfg.get("COOLDOWN_HOURS")
            cfg["COOLDOWN_HOURS"] = _w_cd_floor
            actions.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→{_w_cd_floor:.1f}h (하락장 신중 진입)")
        cur_eq_scale = _safe_float(cfg.get("EQUITY_SCALE_FACTOR"), 1.0)
        if live_bal >= 20.0 and cur_eq_scale > 0.85:
            snap_w.setdefault("EQUITY_SCALE_FACTOR", cur_eq_scale)
            prev_values["EQUITY_SCALE_FACTOR"] = orig_cfg.get("EQUITY_SCALE_FACTOR")
            cfg["EQUITY_SCALE_FACTOR"] = 0.80
            actions.append(f"EQUITY_SCALE_FACTOR: {cur_eq_scale:.2f}→0.80 (겨울 현금 유보 20% 확대)")

        # Selectivity tightening (increases Time-in-Cash safely even on MAX_POSITIONS=1 small accounts)
        _sname_w = str(cfg.get("STRATEGY_NAME") or (cfg.get("DASHBOARD_META") or {}).get("strategy") or "")
        if "Pullback" in _sname_w and "PB_ADX_MIN" in cfg and "PB_ADX_MIN" not in snap_w:
            v = _safe_float(cfg.get("PB_ADX_MIN"), 20.0)
            if v < 23.0:
                snap_w["PB_ADX_MIN"] = v
                prev_values["PB_ADX_MIN"] = v
                cfg["PB_ADX_MIN"] = 23.0
                actions.append(f"PB_ADX_MIN: {v:g}→23 (겨울 B급 진입 억제)")
        if "ROC" in _sname_w and "ROC_ADX_MIN" in cfg and "ROC_ADX_MIN" not in snap_w:
            v = _safe_float(cfg.get("ROC_ADX_MIN"), 22.0)
            if v < 25.0:
                snap_w["ROC_ADX_MIN"] = v
                prev_values["ROC_ADX_MIN"] = v
                cfg["ROC_ADX_MIN"] = 25.0
                actions.append(f"ROC_ADX_MIN: {v:g}→25 (겨울 B급 돌파 억제)")
        _v155_ml = bool(cfg.get("QUANT_MLP_ENABLED", False)) or bool(cfg.get("QUANT_ANTI_CHASE_ENABLED", False))
        if (not _v155_ml) and "DON_VOL_MULT" in cfg and "DON_VOL_MULT" not in snap_w:
            v = _safe_float(cfg.get("DON_VOL_MULT"), 1.2)
            if v < 1.40:
                snap_w["DON_VOL_MULT"] = v
                prev_values["DON_VOL_MULT"] = v
                cfg["DON_VOL_MULT"] = 1.40
                actions.append(f"DON_VOL_MULT: {v:.2f}→1.40 (겨울 가짜돌파 차단)")
        if str(bot_id) in ("8404", "8406") and "MR_MAX_ADX" in cfg and "MR_MAX_ADX" not in snap_w:
            v = _safe_float(cfg.get("MR_MAX_ADX"), 30.0)
            if v > 26.0:
                snap_w["MR_MAX_ADX"] = v
                prev_values["MR_MAX_ADX"] = v
                cfg["MR_MAX_ADX"] = 26.0
                actions.append(f"MR_MAX_ADX: {v:g}→26 (겨울 칼날받기 차단)")

        if snap_w:
            winter_baselines[str(bot_id)] = snap_w
    else:
        saved_w = winter_baselines.pop(str(bot_id), None)
        if isinstance(saved_w, dict):
            for wk, wv in saved_w.items():
                if wv is not None and cfg.get(wk) != wv:
                    prev_values[wk] = orig_cfg.get(wk)
                    cfg[wk] = wv
                    actions.append(f"{wk}: 복원 →{wv} (겨울방어 해제)")

    _atomic_write_json(_FOUR_SEASON_STATE_FILE, fs_state)

    if not actions:
        return {"applied": False, "skipped": "already_synced_with_season"}

    return _apply_and_restart(
        bot_id, cwd, pb, f"M54 4계절 펀딩·방향·현금방어 ({season_code})", actions,
        reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
        severity="WARN" if season_code == "WINTER_BEAR" else "INFO",
        force_restart_with_pos=False, prev_values=prev_values, eval_status="skipped_na",
    )


def remediate_monthly_meta_rebalance(alert: Dict[str, Any], bots: List[Any]) -> Dict[str, Any]:
    """[Playbook R34] Dispatch monthly KPI Discord summary and weekly winner/loser budget rebalancing."""
    key = str(alert.get("key") or "")
    meta = alert.get("meta") if isinstance(alert.get("meta"), dict) else {}

    if key == "season_monthly_scorecard":
        cur_ym = str(meta.get("cur_ym") or dt.datetime.now().strftime("%Y-%m"))
        fs_state = _load_json(_FOUR_SEASON_STATE_FILE, {}) or {}
        if fs_state.get("monthly_report_ym") == cur_ym:
            return {"applied": False, "skipped": "monthly_report_already_sent"}
        fs_state["monthly_report_ym"] = cur_ym
        _atomic_write_json(_FOUR_SEASON_STATE_FILE, fs_state)
        sc = meta.get("scorecard") or {}
        top_lines = []
        for bid in sorted(sc.keys()):
            r = sc[bid]
            top_lines.append(f"{bid}: {r.get('ret_30d_pct', 0):+.1f}% (PF {r.get('pf_30d', 0):.2f}, {r.get('tier', 'NEUTRAL')})")
        acts = [
            f"30일 플릿 수익률 {meta.get('fleet_ret_30d', 0):+.2f}% (${meta.get('tot_30d_net', 0):+.2f})",
            " | ".join(top_lines[:5]),
            " | ".join(top_lines[5:]) if len(top_lines) > 5 else "",
        ]
        acts = [x for x in acts if x]
        _append_history_event("8888", "R34_monthly_scorecard", f"M55 월간 적정수익 결산 ({cur_ym})", acts, str(alert.get("details") or key), severity="INFO", notify_discord=True, extra={"eval_status": "skipped_na"})
        return {"applied": True, "actions": acts[:1]}

    bid = str(alert.get("bot_id") or "")
    cwd = os.path.join(BASE_PROJECT, bid)
    if os.path.exists(os.path.join(cwd, ".stopped")) or not bid.isdigit():
        return {"applied": False, "skipped": "bot_stopped_or_invalid"}

    pb = "R34_monthly_meta_rebalance"
    allowed, rem = _check_and_mark_cooldown(bid, pb, cooldown_sec=7 * 86400, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}
    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []

    act_type = str(meta.get("action") or "")
    _pa_r34 = load_proactive_alerts().get("active") or {}
    _r34_carver_suppressed = (
        f"{bid}:prof_m71_carver_pace" in _pa_r34
        or _is_action_blocked(bid, "R50_m71_carver_pace:AUTO_COMPOUND_PCT")
        or _has_recent_playbook_field(bid, ("R50_m71_carver_pace", "R20_cusum_decay", "R58_sudden_drawdown_guard"), "AUTO_COMPOUND_PCT", hours=48.0)
    )
    if act_type == "boost" and not _r34_carver_suppressed and not _is_action_blocked(bid, f"{pb}:AUTO_COMPOUND_PCT"):
        cur_cmp = _safe_float(cfg.get("AUTO_COMPOUND_PCT"), 25.0)
        tgt_cmp = _safe_float(meta.get("target_cmp"), cur_cmp)
        if tgt_cmp > cur_cmp + 0.4:
            prev_values["AUTO_COMPOUND_PCT"] = orig_cfg.get("AUTO_COMPOUND_PCT")
            cfg["AUTO_COMPOUND_PCT"] = tgt_cmp
            actions.append(f"AUTO_COMPOUND_PCT: {cur_cmp:.1f}%→{tgt_cmp:.1f}% (M55 월간 승자 증액)")
    elif act_type == "compress":
        cur_cmp = _safe_float(cfg.get("AUTO_COMPOUND_PCT"), 25.0)
        tgt_cmp = _safe_float(meta.get("target_cmp"), cur_cmp)
        if cfg.get("USE_AUTO_COMPOUND") and tgt_cmp < cur_cmp - 0.4:
            prev_values["AUTO_COMPOUND_PCT"] = orig_cfg.get("AUTO_COMPOUND_PCT")
            cfg["AUTO_COMPOUND_PCT"] = tgt_cmp
            actions.append(f"AUTO_COMPOUND_PCT: {cur_cmp:.1f}%→{tgt_cmp:.1f}% (M55 월간 부진 압축)")
        cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 4.0)
        tgt_cd = _safe_float(meta.get("target_cd"), cur_cd)
        if tgt_cd > cur_cd + 0.4:
            prev_values["COOLDOWN_HOURS"] = orig_cfg.get("COOLDOWN_HOURS")
            cfg["COOLDOWN_HOURS"] = tgt_cd
            actions.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→{tgt_cd:.1f}h (M55 월간 적자 쿨다운)")

    if not actions:
        return {"applied": False, "skipped": "no_rebalance_change"}

    base_metrics = _compute_window_metrics(cwd, since_ts=time.time() - 7 * 86400)
    return _apply_and_restart(
        bid, cwd, pb, "M55 월간 성과기반 자본·쿨다운 재분배", actions,
        reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
        severity="WARN" if act_type == "compress" else "INFO",
        force_restart_with_pos=False, prev_values=prev_values,
        baseline_metrics=base_metrics, eval_status="pending",
    )


# ── [Playbook R35] Scheduled Checkpoint Verdict & Autonomous Strategy Transplant ─────────
_TRANSPLANT_STRATEGY_KEYS = (
    "TIMEFRAME", "STRATEGY_NAME",
    "LEVERAGE", "MARGIN_USDT", "AUTO_COMPOUND_PCT", "USE_AUTO_COMPOUND",
    "MAX_POSITIONS", "RISK_PER_TRADE_PCT",
    "PREFER_MAKER_ORDER", "PREFER_MAKER_EXIT", "MAKER_EXIT_WAIT_SEC",
    "COOLDOWN_LOSS_COUNT", "COOLDOWN_HOURS",
    "BB_PERIOD", "BB_STD_DEV", "BB_STD",
    "BBTS_SL_ATR_MULT", "BBTS_TP_ATR_MULT",
    "MR_SL_ATR_MULT", "MR_TP_MIN_RR", "MR_MAX_ADX", "ADX_TREND_THRESH",
    "KC_PERIOD", "KC_MULT", "HURST_MR_THRESH", "HURST_TREND_THRESH",
    "DON_LEN", "DON_VOL_LEN", "DON_VOL_MULT", "DON_SL_ATR_MULT", "DON_TP_ATR_MULT",
    "BTC_EMA_LEN", "USE_BTC_TREND_FILTER",
    "PB_ADX_MIN", "PB_VOL_MULT", "PB_TOUCH_TOL",
    "ROC_LEN", "ROC_LOOKBACK", "ROC_MIN_PCT", "ROC_ADX_MIN", "ROC_VOL_MULT",
    "SL_ATR_MULT", "TP_ATR_MULT", "DYNAMIC_SL_CAP_PCT", "MIN_SL_PCT",
    "USE_TRAILING_STOP", "TRAILING_MODE", "TRAILING_ACTIVATE_PCT", "TRAILING_CALLBACK_PCT",
    "USE_BE_GUARD", "BE_GUARD_TRIGGER_PCT", "BE_GUARD_PROTECT_PCT",
    "BREAKEVEN_TRIGGER_PCT", "BREAKEVEN_FEE_BUFFER_PCT",
    "GLOBAL_SL_PCT", "GLOBAL_TP_PCT", "STOP_LOSS_PCT", "TAKE_PROFIT_PCT",
    "TARGET_TP_PCT", "ATR_TP_MULT",
    "SCAN_INTERVAL_SEC", "REENTRY_BLOCK_MIN",
    "ALLOW_ADX_COUNTER", "USE_DYNAMIC_REGIME", "DASHBOARD_META",
)


def _sync_missing_dataclass_fields(src_cfg_py: str, dst_cfg_py: str) -> List[str]:
    """Copy missing TradingConfig dataclass fields from src/core/config.py into dst/core/config.py safely."""
    with open(src_cfg_py, "r", encoding="utf-8") as f:
        src_txt = f.read()
    with open(dst_cfg_py, "r", encoding="utf-8") as f:
        dst_txt = f.read()

    src_tree = ast.parse(src_txt)
    dst_tree = ast.parse(dst_txt)

    def _collect_fields(tree: ast.AST) -> Tuple[List[Tuple[str, str]], set]:
        pairs: List[Tuple[str, str]] = []
        names = set()
        for node in getattr(tree, "body", []):
            if isinstance(node, ast.ClassDef) and node.name == "TradingConfig":
                for item in node.body:
                    if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                        fname = item.target.id
                        seg = ast.get_source_segment(src_txt if tree is src_tree else dst_txt, item)
                        if seg:
                            pairs.append((fname, f"    {seg}"))
                        names.add(fname)
        return pairs, names

    src_fields, _ = _collect_fields(src_tree)
    _, dst_names = _collect_fields(dst_tree)

    missing_lines = [seg for fname, seg in src_fields if fname not in dst_names]
    if not missing_lines:
        return []

    marker = "class TradingConfig:"
    idx = dst_txt.find(marker)
    if idx == -1:
        return []
    line_end = dst_txt.find("\n", idx)
    if line_end == -1:
        line_end = len(dst_txt)
    block = "\n    # ── [R35 자율 이식 동기화 필드] ──\n" + "\n".join(missing_lines) + "\n"
    new_dst_txt = dst_txt[: line_end + 1] + block + dst_txt[line_end + 1 :]
    with open(dst_cfg_py, "w", encoding="utf-8") as f:
        f.write(new_dst_txt)
    return [fname for fname, _ in src_fields if fname not in dst_names]


def _strategy_family(strat_id: str) -> str:
    s = str(strat_id or "").split("_TRANSPLANT")[0]
    for suf in ("_OKX", "_BNC", "_BINANCE"):
        if s.endswith(suf):
            s = s[: -len(suf)]
    return s


def _select_best_donor(
    dst_id: str,
    candidates: List[str],
    bl_bots: Dict[str, Any],
    scorecard: Dict[str, Any],
) -> Optional[Tuple[str, float, int]]:
    """Select the strongest verified live winner donor with a different strategy family."""
    dst_fam = _strategy_family((bl_bots.get(dst_id) or {}).get("strategy_id") or "")
    ordered = []
    for c in list(candidates) + ["8404", "8407", "8405", "8402", "8401"]:
        sc = str(c)
        if sc not in ordered and sc != dst_id:
            ordered.append(sc)

    best: Optional[Tuple[float, str, float, int]] = None
    fs_doc = _load_json(_FOUR_SEASON_STATE_FILE, {}) or {}
    cp_map = fs_doc.get("m56_checkpoints") or {}
    sc_map = scorecard or ((fs_doc.get("m55_monthly_scorecard") or {}).get("per_bot") or {})

    for src in ordered:
        sdir = os.path.join(BASE_PROJECT, src)
        if os.path.exists(os.path.join(sdir, ".stopped")) or not os.path.exists(os.path.join(sdir, "core", "strategy.py")):
            continue
        src_bl = bl_bots.get(src) or {}
        src_fam = _strategy_family(src_bl.get("strategy_id") or "")
        if dst_fam and src_fam and src_fam == dst_fam:
            continue

        sc = sc_map.get(src) or {}
        cp = cp_map.get(src) or {}
        n_30d = int(_safe_float(sc.get("n_30d"), 0))
        pf_30d = _safe_float(sc.get("pf_30d"), 0.0)
        net_30d = _safe_float(sc.get("net_30d_usdt"), 0.0)
        n_cp = int(_safe_float(cp.get("n"), 0))
        pf_cp = _safe_float(cp.get("pf"), 0.0)
        net_cp = _safe_float(cp.get("net_usdt"), 0.0)

        # Prefer proven 30d rolling sample (N>=8); require at least N>=8 trades to be a donor
        if n_30d >= 8:
            pf, net, n = pf_30d, net_30d, n_30d
        elif n_cp >= 8:
            pf, net, n = pf_cp, net_cp, n_cp
        else:
            continue

        if pf < 1.02 or net <= 0.0:
            continue
        score = min(pf, 3.0) * (1.0 + 0.02 * min(n, 60)) + min(net, 5.0) * 0.25
        if best is None or score > best[0]:
            best = (score, src, pf, n)

    if best is None:
        return None
    return best[1], round(best[2], 2), best[3]


def _reset_elapsed_baseline_on_transplant(bot_id: str, dst_dir: str, now_str: str) -> float:
    """Reset bot elapsed days (perf_start_time -> now) and seed_money to live equity after strategy replacement."""
    stats_p = os.path.join(dst_dir, "data", "stats.json")
    st_data = _load_json(stats_p, {}) or {}
    live_bal = _safe_float(st_data.get("seed_money"), 10.0) + _safe_float(st_data.get("total_pnl_usdt"), 0.0)
    try:
        import urllib.request
        req = urllib.request.Request("http://127.0.0.1:8888/api/status")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=3) as resp:
            api_st = json.loads(resp.read().decode("utf-8"))
        for b in (api_st.get("bots") or []):
            if str(b.get("name")) == str(bot_id) and b.get("ex_balance"):
                live_bal = float(b["ex_balance"])
                break
    except Exception:
        pass
    live_bal = round(max(1.0, live_bal), 4)
    st_data["today_date"] = now_str[:10]
    st_data["orders_today"] = 0
    st_data["daily_pnl_usdt"] = 0.0
    st_data["total_pnl_usdt"] = 0.0
    st_data["total_trades"] = 0
    st_data["total_wins"] = 0
    st_data["total_losses"] = 0
    st_data["seed_money"] = live_bal
    st_data["peak_equity_usdt"] = live_bal
    st_data["perf_start_time"] = now_str
    _atomic_write_json(stats_p, st_data)

    seeds_p = os.path.join(BASE_8888, "seeds.json")
    seeds_doc = _load_json(seeds_p, {}) or {}
    if isinstance(seeds_doc, dict):
        seeds_doc[str(bot_id)] = {"seed": live_bal, "perf_start": now_str}
        _atomic_write_json(seeds_p, seeds_doc)

    peaks_p = os.path.join(BASE_8888, "peak_assets.json")
    peaks_doc = _load_json(peaks_p, {}) or {}
    if isinstance(peaks_doc, dict):
        peaks_doc[str(bot_id)] = {"peak_asset": round(live_bal, 2), "peak_ts": now_str}
        _atomic_write_json(peaks_p, peaks_doc)

    fs_doc = _load_json(_FOUR_SEASON_STATE_FILE, {}) or {}
    if isinstance(fs_doc, dict) and isinstance(fs_doc.get("vol_baselines"), dict) and str(bot_id) in fs_doc["vol_baselines"]:
        fs_doc["vol_baselines"].pop(str(bot_id), None)
        _atomic_write_json(_FOUR_SEASON_STATE_FILE, fs_doc)
    return live_bal


def _transplant_strategy_safely(
    src_id: str,
    dst_id: str,
    dst_dir: str,
    now_str: str,
) -> Dict[str, Any]:
    """Transplant winner strategy brain (strategy.py, regime_router.py, config keys, app.py UI) preserving dst identity."""
    src_dir = os.path.join(BASE_PROJECT, src_id)
    ts_tag = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    backups: List[Tuple[str, str]] = []

    def _backup(rel_p: str) -> str:
        full = os.path.join(dst_dir, rel_p)
        bak = f"{full}.auto_bak_r35_{ts_tag}"
        if os.path.exists(full):
            shutil.copy2(full, bak)
            backups.append((full, bak))
        return full

    def _rollback() -> None:
        for orig, bak in backups:
            if os.path.exists(bak):
                shutil.copy2(bak, orig)

    try:
        dst_strat = _backup("core/strategy.py")
        dst_router = _backup("core/regime_router.py")
        dst_cfg_py = _backup("core/config.py")
        dst_cfg_json = _backup("config.json")
        dst_app = _backup("app.py")

        shutil.copy2(os.path.join(src_dir, "core", "strategy.py"), dst_strat)
        if os.path.exists(os.path.join(src_dir, "core", "regime_router.py")):
            shutil.copy2(os.path.join(src_dir, "core", "regime_router.py"), dst_router)

        added_fields = _sync_missing_dataclass_fields(
            os.path.join(src_dir, "core", "config.py"), dst_cfg_py
        )

        with open(os.path.join(src_dir, "config.json"), "r", encoding="utf-8") as f:
            src_cfg = json.load(f)
        with open(dst_cfg_json, "r", encoding="utf-8") as f:
            dst_cfg = json.load(f)

        dst_ex = str(dst_cfg.get("EXCHANGE_ID") or ("okx" if int(dst_id) <= 8406 else "binance")).lower()
        src_ex = str(src_cfg.get("EXCHANGE_ID") or ("okx" if int(src_id) <= 8406 else "binance")).lower()

        for k in _TRANSPLANT_STRATEGY_KEYS:
            if k in src_cfg:
                dst_cfg[k] = copy.deepcopy(src_cfg[k])

        # Ensure DASHBOARD_META carries accurate timeframe tag & provenance
        tf_val = str(dst_cfg.get("TIMEFRAME") or "1h")
        meta_d = dict(dst_cfg.get("DASHBOARD_META") or {})
        meta_d["timeframe"] = tf_val
        meta_d["transplanted_from"] = src_id
        meta_d["transplanted_at"] = now_str
        dst_cfg["DASHBOARD_META"] = meta_d
        _atomic_write_json(dst_cfg_json, dst_cfg)

        # Transplant & adapt app.py UI + exchange identity
        src_app_path = os.path.join(src_dir, "app.py")
        if os.path.exists(src_app_path):
            with open(src_app_path, "r", encoding="utf-8") as f:
                app_txt = f.read()
            app_txt = app_txt.replace(f"--server.port {src_id}", f"--server.port {dst_id}")
            app_txt = app_txt.replace(f"{src_id} [", f"{dst_id} [")
            app_txt = app_txt.replace(f"{src_id} 봇", f"{dst_id} 봇")
            app_txt = app_txt.replace(f"[{src_id} 이식", f"[{dst_id} R35 이식")
            app_txt = re.sub(rf"\b{re.escape(src_id)}\b", dst_id, app_txt)
            if dst_ex != src_ex:
                if dst_ex == "okx":
                    app_txt = (
                        app_txt.replace("BINANCE_API_KEY", "OKX_API_KEY")
                        .replace("BINANCE_SECRET_KEY", "OKX_SECRET_KEY")
                        .replace("BINANCE_PASSPHRASE", "OKX_PASSPHRASE")
                        .replace("Binance 연결", "OKX 연결")
                    )
                else:
                    app_txt = (
                        app_txt.replace("OKX_API_KEY", "BINANCE_API_KEY")
                        .replace("OKX_SECRET_KEY", "BINANCE_SECRET_KEY")
                        .replace("OKX_PASSPHRASE", "BINANCE_PASSPHRASE")
                        .replace("OKX 연결", "Binance 연결")
                    )
            with open(dst_app, "w", encoding="utf-8") as f:
                f.write(app_txt)

        # Sync ui/*.py panels so sidebar widgets match the transplanted strategy
        src_ui_dir = os.path.join(src_dir, "ui")
        dst_ui_dir = os.path.join(dst_dir, "ui")
        ui_compiled: List[str] = []
        if os.path.isdir(src_ui_dir) and os.path.isdir(dst_ui_dir):
            for fn in os.listdir(src_ui_dir):
                if not fn.endswith(".py"):
                    continue
                src_ui_f = os.path.join(src_ui_dir, fn)
                dst_ui_f = _backup(os.path.join("ui", fn))
                with open(src_ui_f, "r", encoding="utf-8") as f:
                    ui_txt = f.read()
                ui_txt = re.sub(rf"\b{re.escape(src_id)}\b", dst_id, ui_txt)
                if dst_ex != src_ex:
                    if dst_ex == "okx":
                        ui_txt = ui_txt.replace("Binance", "OKX")
                    else:
                        ui_txt = ui_txt.replace("OKX", "Binance")
                with open(dst_ui_f, "w", encoding="utf-8") as f:
                    f.write(ui_txt)
                ui_compiled.append(dst_ui_f)

        # Compile check before finishing
        for pyf in [dst_strat, dst_router, dst_cfg_py, dst_app] + ui_compiled:
            if os.path.exists(pyf):
                py_compile.compile(pyf, doraise=True)

        return {
            "ok": True,
            "new_tf": tf_val,
            "new_strategy": meta_d.get("strategy", ""),
            "added_fields": added_fields,
        }
    except Exception as exc:
        _rollback()
        return {"ok": False, "error": str(exc)}


def remediate_checkpoint_verdict_and_transplant(
    bot_id: str,
    cwd: str,
    alert: Dict[str, Any],
    bots: List[Any],
) -> Dict[str, Any]:
    """[Playbook R35] Record M56 checkpoint verdict; auto-transplant verified winner strategy on FAIL."""
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    pb = "R35_checkpoint_verdict"
    meta = alert.get("meta") if isinstance(alert.get("meta"), dict) else {}
    verdict = str(meta.get("verdict") or "")
    since_str = str(meta.get("since") or "")
    if verdict not in ("PASS", "FAIL"):
        return {"applied": False, "skipped": "invalid_verdict"}

    bl_path = os.path.join(BASE_8888, "strategy_baselines.json")
    bl_doc = _load_json(bl_path, {}) or {}
    bl_bots = bl_doc.setdefault("bots", {})
    bl = bl_bots.get(str(bot_id))
    if not isinstance(bl, dict):
        return {"applied": False, "skipped": "missing_baseline"}
    cp = bl.setdefault("checkpoint", {})
    if cp.get("resolved_for_since") == since_str and cp.get("status") in ("PASSED", "TRANSPLANTED", "FAIL_DEFENDED"):
        return {"applied": False, "skipped": "already_resolved"}

    now_dt = dt.datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    n_val = int(_safe_float(meta.get("n"), 0))
    pf_val = _safe_float(meta.get("pf"), 0.0)
    net_val = _safe_float(meta.get("net_usdt"), 0.0)

    if verdict == "PASS":
        cp["status"] = "PASSED"
        cp["resolved_at"] = now_str
        cp["resolved_for_since"] = since_str
        cp["verdict_metrics"] = {"n": n_val, "pf": pf_val, "net_usdt": net_val, "wr_pct": meta.get("wr_pct")}
        _atomic_write_json(bl_path, bl_doc)
        acts = [
            f"M56 체크포인트 합격 확정: {cp.get('label', '')}",
            f"실적({since_str}~): N={n_val}건, PF={pf_val:.2f}, 순손익=${net_val:+.4f}",
        ]
        _append_history_event(
            bot_id, pb, f"M56 체크포인트 합격(PASS) — 현행 전략 유지", acts,
            str(alert.get("details") or pb), severity="INFO", notify_discord=True,
            extra={"eval_status": "skipped_na"},
        )
        return {"applied": True, "actions": acts}

    # verdict == "FAIL"
    on_fail = str(meta.get("on_fail") or "transplant_best_compatible")
    donor = None
    if on_fail == "transplant_best_compatible":
        donor = _select_best_donor(
            str(bot_id),
            [str(x) for x in (meta.get("candidate_sources") or [])],
            bl_bots,
            meta.get("scorecard") or {},
        )

    if donor is not None:
        if _should_hold_restart_for_positions(cwd):
            return {"applied": False, "skipped": "deferred_active_position"}

        src_id, donor_pf, donor_n = donor
        res_tr = _transplant_strategy_safely(src_id, str(bot_id), cwd, now_str)
        if not res_tr.get("ok"):
            _append_history_event(
                bot_id, pb, f"R35 자율 전략이식 실패 롤백 ({res_tr.get('error', '')[:80]})",
                [f"사유: {res_tr.get('error', '')}"], str(alert.get("details") or pb),
                severity="CRITICAL", notify_discord=True, extra={"eval_status": "skipped_na"},
            )
            return {"applied": False, "skipped": f"transplant_failed:{res_tr.get('error', '')[:40]}"}

        src_bl = copy.deepcopy(bl_bots.get(src_id) or {})
        old_strat = str(bl.get("strategy_id") or "")
        next_eval_date = (now_dt + dt.timedelta(days=30)).strftime("%Y-%m-%d")

        bl["previous_strategy_id"] = old_strat
        bl["strategy_id"] = f"{src_bl.get('strategy_id', src_id)}_TRANSPLANT_{src_id}"
        bl["timeframe"] = res_tr["new_tf"]
        bl["strategy_effective_since"] = now_str
        if isinstance(src_bl.get("backtest"), dict):
            bl["backtest"] = copy.deepcopy(src_bl["backtest"])
        bl["checkpoint"] = {
            "label": f"R35 승자({src_id}) 자율 이식 후 30일 검증",
            "since": now_str,
            "eval_date": next_eval_date,
            "grace_days": 7,
            "min_trades": 20,
            "pass_pf": 1.0,
            "pass_min_net_usdt": 0.0,
            "on_fail": "transplant_best_compatible",
            "candidate_sources": [c for c in ["8404", "8407", "8405", "8402", "8401"] if c not in (str(bot_id), src_id)],
            "status": "PENDING",
            "last_transplant": {
                "from_bot": src_id,
                "from_strategy": src_bl.get("strategy_id"),
                "donor_pf": donor_pf,
                "donor_n": donor_n,
                "replaced_strategy": old_strat,
                "failed_metrics": {"since": since_str, "n": n_val, "pf": pf_val, "net_usdt": net_val},
                "at": now_str,
            },
        }
        _atomic_write_json(bl_path, bl_doc)

        # Reset bot elapsed days (0일차) & seed baseline to live equity for fresh tracking
        reset_seed = _reset_elapsed_baseline_on_transplant(str(bot_id), cwd, now_str)

        # Restart bot.py AND Streamlit UI
        ok_bot, det_bot = bot_restart_locked(
            str(bot_id), cwd, source=f"aegis_v115_{pb}", reason=f"R35 승자({src_id}) 자율 이식", cooldown_sec=60
        )
        res_ui = remediate_bot_ui_only(str(bot_id), cwd, {"key": "r35_ui_sync", "details": f"R35 {src_id}->{bot_id}"})
        tag_mode = "조기 손절 후 자동 교체" if meta.get("early_fail") else "정기 판정 자동 교체"
        acts = [
            f"쉽게 설명: 기존 전략이 계속 마이너스(N={n_val}건, PF={pf_val:.2f}, ${net_val:+.2f})여서, 잘 벌고 있는 {src_id}번 봇의 전략으로 자동 교체했습니다({tag_mode}).",
            f"새 전략: {res_tr['new_strategy']}" + ("" if f"({res_tr['new_tf']})" in str(res_tr["new_strategy"]) else f" ({res_tr['new_tf']})") + f" | 경과일수 0일차·기준시드 ${reset_seed:.2f} 리셋 | 다음 확인일={next_eval_date}",
            f"재기동: 봇엔진={'완료' if ok_bot else det_bot}, 화면UI={'완료' if res_ui.get('applied') else res_ui.get('skipped')}",
        ]
        _sync_ver_md(cwd, f"R35 체크포인트 불합격 → {src_id} 승자 전략 자율 이식", acts)
        _sync_ver_md(BASE_8888, f"[{bot_id}] R35 {src_id} 승자 전략 자율 이식", acts)
        _append_history_event(
            bot_id, pb, f"M56 불합격 → R35 승자({src_id}) 자율 전략 교체 완료", acts,
            str(alert.get("details") or pb), severity="CRITICAL", notify_discord=True,
            extra={"eval_status": "skipped_na"},
        )
        return {"applied": True, "actions": acts}

    # Safe defensive compression fallback when on_fail=defend_and_alert or no positive donor exists
    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    actions: List[str] = []
    if cfg:
        orig_cfg = copy.deepcopy(cfg)
        prev_values: Dict[str, Any] = {}
        cur_mp = int(_safe_float(cfg.get("MAX_POSITIONS"), 1))
        floor_mp35 = _safe_floor_max_positions(bot_id, cfg)
        if cur_mp > floor_mp35:
            prev_values["MAX_POSITIONS"] = orig_cfg.get("MAX_POSITIONS")
            cfg["MAX_POSITIONS"] = floor_mp35
            actions.append(f"MAX_POSITIONS: {cur_mp}→{floor_mp35} (체크포인트 부진 방어 압축)")
        cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 4.0)
        if cur_cd < 10.0:
            prev_values["COOLDOWN_HOURS"] = orig_cfg.get("COOLDOWN_HOURS")
            cfg["COOLDOWN_HOURS"] = 10.0
            actions.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→10.0h (부진 진입 억제)")
        exch = str(cfg.get("EXCHANGE_ID") or ("okx" if int(bot_id) <= 8406 else "binance")).lower()
        min_cmp = 22.0 if exch == "binance" else 18.0
        cur_cmp = _safe_float(cfg.get("AUTO_COMPOUND_PCT"), min_cmp)
        if cfg.get("USE_AUTO_COMPOUND") and cur_cmp > min_cmp:
            prev_values["AUTO_COMPOUND_PCT"] = orig_cfg.get("AUTO_COMPOUND_PCT")
            cfg["AUTO_COMPOUND_PCT"] = min_cmp
            actions.append(f"AUTO_COMPOUND_PCT: {cur_cmp:.1f}%→{min_cmp:.1f}% (리스크 최소축소)")

    cp["status"] = "FAIL_DEFENDED"
    cp["resolved_at"] = now_str
    cp["resolved_for_since"] = since_str
    cp["verdict_metrics"] = {"n": n_val, "pf": pf_val, "net_usdt": net_val, "wr_pct": meta.get("wr_pct")}
    _atomic_write_json(bl_path, bl_doc)

    if actions and cfg:
        return _apply_and_restart(
            bot_id, cwd, pb, f"M56 체크포인트 부진 방어 압축 (적격 이식후보 부재/보존모드)", actions,
            reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
            severity="CRITICAL", force_restart_with_pos=False, prev_values=prev_values, eval_status="skipped_na",
        )

    acts = [f"M56 불합격(N={n_val}, PF={pf_val:.2f}, ${net_val:+.4f}) → 안전 방어 상태 유지(FAIL_DEFENDED)"]
    _append_history_event(
        bot_id, pb, "M56 체크포인트 불합격 방어 보고", acts,
        str(alert.get("details") or pb), severity="CRITICAL", notify_discord=True,
        extra={"eval_status": "skipped_na"},
    )
    return {"applied": True, "actions": acts}


# ── [Playbooks R38 ~ R44] Quant Microstructure, DSR, Vol-Kelly, Bandit & Starvation ──────
_QUANT_ALPHA_PB_MAP = {
    "prof_m57_fee_edge_gate": ("R38_m57_fee_gate", 86400, "M57 수수료·메이커 비중 자율 보정"),
    "prof_m58_vpin_toxic_flow": ("R39_m58_vpin_guard", 43200, "M58 독성흐름 역추세 방어 보정"),
    "prof_m59_shadow_exec_leakage": ("R40_m59_exec_leak", 86400, "M59 실행 알파 누수 개선 보정"),
    "prof_m60_dsr_psr": ("R41_m60_dsr_compound", 259200, "M60 통계 검증 기반 복리 게이트"),
    "prof_m61_vol_kelly": ("R42_m61_vol_kelly", 172800, "M61 변동성 관리 Fractional Kelly 보정"),
    "prof_m62_bandit_allocation": ("R43_m62_bandit_alloc", 172800, "M62 Bandit 승자 예산 집중"),
    "prof_m63_zero_trade_starvation": ("R44_m63_starvation", 172800, "M63 기회 기근 과도필터 완화"),
}


_DEFENSE_COOLDOWN_PBS = (
    "R58_sudden_drawdown_guard",
    "R33_four_season_mode",
    "R23_oi_crowding",
    "R3_alpha_tune",
    "R11_loss_streak_warn",
    "R11_loss_streak_kill",
    "R2_mdd_warn",
    "R2_mdd_kill",
    "R21_prof_session_seasonality",
    "R21_prof_funding_carry_drain",
    "R51_m72_stability_guard",
    "R53_m74_squeeze_shield",
)


def _has_any_field_blocked(bot_id: str, field_name: str) -> bool:
    """Return True if any active M68 ping-pong freeze covers `(bot_id, field_name)`."""
    now = time.time()
    prefix = f"{bot_id}:"
    suffix = f":{field_name}"
    try:
        doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
        blocked = doc.get("blocked_actions") or {}
        for k, exp in blocked.items():
            if k.startswith(prefix) and k.endswith(suffix) and _safe_float(exp, 0.0) > now:
                return True
    except Exception:
        pass
    return False


def _has_cooldown_defense_lock(bot_id: str, hours: float = 48.0) -> bool:
    """Return True if a defensive/regime playbook hardened COOLDOWN_HOURS recently or holds an active block."""
    if _has_recent_playbook_field(bot_id, _DEFENSE_COOLDOWN_PBS, "COOLDOWN_HOURS", hours=hours):
        return True
    return any(
        _is_action_blocked(bot_id, f"{dpb}:COOLDOWN_HOURS")
        for dpb in ("R58_sudden_drawdown_guard", "R33_four_season_mode", "R23_oi_crowding", "R3_alpha_tune")
    )


def _has_recent_playbook_field(
    bot_id: str, playbooks: Tuple[str, ...], field_name: str, hours: float = 24.0
) -> bool:
    """Return True if any listed playbook changed `field_name` for `bot_id` within `hours`."""
    cutoff = time.time() - hours * 3600.0
    try:
        doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
        for ev in reversed(doc.get("events") or []):
            if not isinstance(ev, dict):
                continue
            ev_ts = _safe_float(ev.get("ts"), 0.0)
            if ev_ts < cutoff:
                break
            if str(ev.get("bot_id")) != str(bot_id):
                continue
            if str(ev.get("playbook") or "") not in playbooks:
                continue
            acts = ev.get("actions") or []
            if any(field_name in str(a) for a in acts):
                return True
    except Exception:
        pass
    return False


def remediate_quant_alpha_alert(
    bot_id: str,
    cwd: str,
    alert: Dict[str, Any],
    suite_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """[Playbooks R38~R44] Safely apply bounded execution/capital fixes for M57~M63 alerts."""
    key = str(alert.get("key") or "")
    spec = _QUANT_ALPHA_PB_MAP.get(key)
    if not spec or os.path.exists(os.path.join(cwd, ".stopped")) or not str(bot_id).isdigit():
        return {"applied": False, "skipped": "unsupported_or_stopped"}

    pb, cd_sec, report_title = spec
    allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=cd_sec, dry_run=True)
    if not allowed:
        return {"applied": False, "skipped": f"cooldown_{rem}s"}

    cfg_path, cfg = _load_bot_config_with_backup(cwd)
    if not cfg:
        return {"applied": False, "skipped": "missing_config"}

    orig_cfg = copy.deepcopy(cfg)
    prev_values: Dict[str, Any] = {}
    actions: List[str] = []
    block_sigs: List[str] = []
    qa = (suite_report or {}).get("m57_m63_quant_alpha") or {}
    sev = str(alert.get("severity") or "INFO").upper()

    def _set_field(k: str, new_val: Any, note: str) -> None:
        if _is_action_blocked(bot_id, f"{pb}:{k}"):
            return
        if cfg.get(k) == new_val:
            return
        prev_values[k] = orig_cfg.get(k)
        cfg[k] = new_val
        block_sigs.append(k)
        actions.append(f"{k}: {orig_cfg.get(k)}→{new_val} ({note})")

    if key in ("prof_m57_fee_edge_gate", "prof_m59_shadow_exec_leakage"):
        if not cfg.get("PREFER_MAKER_ORDER", False):
            _set_field("PREFER_MAKER_ORDER", True, "수수료 절감 Maker 우선")
        if "POST_ONLY_WAIT_SEC" in cfg:
            cur_w = _safe_float(cfg.get("POST_ONLY_WAIT_SEC"), 20.0)
            if cur_w < 25.0:
                _set_field("POST_ONLY_WAIT_SEC", min(25.0, round(cur_w + 5.0, 1)), "지정가 체결 여유 확대")
        if key == "prof_m57_fee_edge_gate":
            m57_bot = ((qa.get("m57_fee_edge_gate") or {}).get("per_bot") or {}).get(bot_id) or {}
            _, pf30_38, net30_38, _, _ = _bot_30d_score_and_bal(bot_id)
            is_1h_38 = str(cfg.get("TIMEFRAME") or "").strip().lower() in ("5m", "15m", "1h")
            cd_cap_38 = 6.0 if (is_1h_38 and pf30_38 >= 1.12 and net30_38 >= 0.40) else 10.0
            if _safe_float(m57_bot.get("fee_to_gross_edge"), 0.0) > 1.0 and "COOLDOWN_HOURS" in cfg:
                cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 6.0)
                if cur_cd < cd_cap_38:
                    _set_field("COOLDOWN_HOURS", min(cd_cap_38, round(cur_cd + 1.5, 1)), "적자 빈도 억제")
        elif key == "prof_m59_shadow_exec_leakage":
            cur_ts = _safe_float(cfg.get("TRAILING_ACTIVATE_PCT"), 0.0)
            cur_be = _safe_float(cfg.get("BE_GUARD_TRIGGER_PCT"), 0.0)
            strat_59 = str(cfg.get("STRATEGY_NAME") or (cfg.get("DASHBOARD_META") or {}).get("strategy") or "")
            is_fusion_or_mr_59 = ("퓨전" in strat_59 or "BB MR" in strat_59 or (cfg.get("BBTS_SL_ATR_MULT") is not None and not cfg.get("DON_LEN")))
            if is_fusion_or_mr_59 and bool(cfg.get("USE_BE_GUARD", True)) and cur_ts > 0 and cur_be > 0 and cur_be >= cur_ts - 0.0005:
                _set_field("TRAILING_ACTIVATE_PCT", min(0.032, max(0.024, round(cur_be + 0.006, 4))), "본절 선행무장 후 트레일링 가동되도록 단계화")
            if "TP_ATR_MULT" in cfg and "SL_ATR_MULT" in cfg:
                cur_sl = _safe_float(cfg.get("SL_ATR_MULT"), 2.0)
                cur_tp = _safe_float(cfg.get("TP_ATR_MULT"), 3.5)
                if cur_sl > 2.2:
                    _set_field("SL_ATR_MULT", 2.0, "과대 손절배수 정상화")
                if cur_tp < 4.0:
                    _set_field("TP_ATR_MULT", min(4.5, round(cur_tp + 0.5, 2)), "기대 익절폭 회복(손익비 개선)")
            elif "TP_ATR_MULT" in cfg:
                cur_tp = _safe_float(cfg.get("TP_ATR_MULT"), 2.5)
                if cur_tp < 3.6:
                    _set_field("TP_ATR_MULT", min(3.6, round(cur_tp + 0.2, 2)), "기대 익절폭 소폭 상향")

    elif key == "prof_m58_vpin_toxic_flow":
        _fs58 = _load_json(_FOUR_SEASON_STATE_FILE, {}) or {}
        _sc58 = (((_fs58.get("m55_monthly_scorecard") or {}).get("per_bot") or {}).get(str(bot_id)) or {})
        _bal58 = _safe_float(((_fs58.get("vault_per_bot") or {}).get(str(bot_id)) or {}).get("live_bal"), 10.0)
        from core.profitability_phase4_auditor import compute_winter_max_positions
        _safe_mp58 = compute_winter_max_positions(cfg, _sc58, _bal58)
        if "MAX_POSITIONS" in cfg and int(_safe_float(cfg.get("MAX_POSITIONS"), 1)) > _safe_mp58:
            _set_field("MAX_POSITIONS", _safe_mp58, f"독성 흐름 구간 동시 포지션 {_safe_mp58}개 방어")
        for sl_k in _sl_mult_keys_for_bot(cfg):
            cur_sl = _safe_float(cfg.get(sl_k), 2.0)
            if cur_sl < 2.8:
                _set_field(sl_k, min(2.8, round(cur_sl + 0.2, 2)), "독성 급변 휩쏘 방어 여유")
                break

    elif key == "prof_m60_dsr_psr":
        m60_bot = ((qa.get("m60_dsr_psr") or {}).get("per_bot") or {}).get(bot_id) or {}
        tier = m60_bot.get("stat_tier")
        active_pa = load_proactive_alerts().get("active") or {}
        has_pace_or_decay = (
            "8888:sudden_drawdown_8h" in active_pa
            or any(
                f"{bot_id}:{ak}" in active_pa
                for ak in ("prof_m71_carver_pace", "alpha_decay_early", "prof_cusum_sprt_decay", "loss_streak", "fee_ratio")
            )
            or _is_action_blocked(bot_id, "R50_m71_carver_pace:USE_AUTO_COMPOUND")
            or _has_recent_playbook_field(
                bot_id,
                ("R50_m71_carver_pace", "R43_m62_bandit_alloc", "R20_cusum_decay", "R58_sudden_drawdown_guard", "R11_loss_streak_kill"),
                "USE_AUTO_COMPOUND",
                hours=48.0,
            )
        )
        if tier == "VERIFIED_ALPHA" and not cfg.get("USE_AUTO_COMPOUND", False) and not has_pace_or_decay:
            _set_field("USE_AUTO_COMPOUND", True, "PSR/DSR 검증 진성 알파 자동복리 승격")
        elif (
            tier == "NEGATIVE_EDGE"
            and cfg.get("USE_AUTO_COMPOUND", False)
            and not _has_recent_playbook_field(bot_id, ("R43_m62_bandit_alloc",), "USE_AUTO_COMPOUND", hours=48.0)
        ):
            _set_field("USE_AUTO_COMPOUND", False, "통계적 음의 기대값 복리 차단")

    elif key in ("prof_m61_vol_kelly", "prof_m62_bandit_allocation"):
        cur_cmp = _safe_float(cfg.get("AUTO_COMPOUND_PCT"), 18.0)
        active_pa = load_proactive_alerts().get("active") or {}
        _, pf30_42, net30_42, bal_42, is_ace_42 = _bot_30d_score_and_bal(bot_id)
        has_decay = any(
            (f"{bot_id}:{ak}" in active_pa)
            and (
                (not is_ace_42)
                or str((active_pa.get(f"{bot_id}:{ak}") or {}).get("severity") or "").upper() == "CRITICAL"
            )
            for ak in ("alpha_decay_early", "prof_cusum_sprt_decay", "prof_m71_carver_pace", "loss_streak", "fee_ratio")
        )
        has_def_cut = (
            "8888:sudden_drawdown_8h" in active_pa
            or _is_action_blocked(bot_id, "R50_m71_carver_pace:USE_AUTO_COMPOUND")
            or _has_recent_playbook_field(
                bot_id,
                (
                    "R20_cusum_decay", "R3_alpha_tune", "R58_sudden_drawdown_guard",
                    "R50_m71_carver_pace", "R2_safety_guard", "R11_loss_streak_kill",
                    "R34_monthly_meta_rebalance",
                ),
                "AUTO_COMPOUND_PCT",
                hours=48.0,
            )
            or _has_recent_playbook_field(
                bot_id,
                ("R50_m71_carver_pace", "R41_m60_dsr_compound"),
                "USE_AUTO_COMPOUND",
                hours=48.0,
            )
        )
        if key == "prof_m61_vol_kelly":
            m61_bot = ((qa.get("m61_vol_kelly") or {}).get("per_bot") or {}).get(bot_id) or {}
            tgt = _safe_float(m61_bot.get("target_compound_pct"), cur_cmp)
            step = max(10.0, min(26.0, round(cur_cmp + max(-3.0, min(3.0, tgt - cur_cmp)), 1)))
            if abs(step - cur_cmp) >= 1.5 and not ((has_decay or has_def_cut) and step > cur_cmp):
                _set_field("AUTO_COMPOUND_PCT", step, "M61 1/σ² Fractional Kelly 비중 조정")
        else:
            meta = alert.get("meta") if isinstance(alert.get("meta"), dict) else {}
            if bot_id in (meta.get("top_bots") or []):
                if not has_decay and not has_def_cut:
                    if not cfg.get("USE_AUTO_COMPOUND", False):
                        _set_field("USE_AUTO_COMPOUND", True, "Bandit 최상위 승자 복리 가동")
                    if cur_cmp < 22.0:
                        _set_field("AUTO_COMPOUND_PCT", min(24.0, round(cur_cmp + 2.0, 1)), "Bandit 승자 기본 예산 집중")
            elif bot_id in (meta.get("weak_bots") or []):
                floor_mp43 = _safe_floor_max_positions(bot_id, cfg)
                if cfg.get("USE_AUTO_COMPOUND", False) and not (bal_42 >= 25.0 and pf30_42 >= 1.0) and not (pf30_42 >= 1.12 and net30_42 >= 0.40):
                    _set_field("USE_AUTO_COMPOUND", False, "Bandit 부진 봇 복리 해제(탐색 슬롯)")
                if "MAX_POSITIONS" in cfg and int(_safe_float(cfg.get("MAX_POSITIONS"), 1)) > floor_mp43:
                    _set_field("MAX_POSITIONS", floor_mp43, f"Bandit 부진 봇 최소 {floor_mp43}슬롯 탐색 제한")

    elif key == "prof_m63_zero_trade_starvation":
        if "REENTRY_BLOCK_MIN" in cfg and _safe_float(cfg.get("REENTRY_BLOCK_MIN"), 0.0) > 360.0:
            _set_field("REENTRY_BLOCK_MIN", 240.0, "과도한 장기 재진입 차단 완화(최소 4h 방어 유지)")
        elif "COOLDOWN_HOURS" in cfg and _safe_float(cfg.get("COOLDOWN_HOURS"), 0.0) > 6.0:
            # Never lower defensive COOLDOWN_HOURS while fee-deficit/decay protection is active (prevents R38<->R44 ping-pong)
            active_pa = load_proactive_alerts().get("active") or {}
            has_fee_def = any(
                f"{bot_id}:{ak}" in active_pa
                for ak in ("fee_ratio", "alpha_decay_early", "prof_m57_fee_edge_gate")
            )
            m57_net = _safe_float((((qa.get("m57_fee_edge_gate") or {}).get("per_bot") or {}).get(bot_id) or {}).get("net_20"), 0.0)
            if not has_fee_def and m57_net >= 0.0 and not _has_cooldown_defense_lock(bot_id, hours=48.0):
                cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 6.0)
                _set_field("COOLDOWN_HOURS", max(4.0, round(cur_cd - 2.0, 1)), "과도 쿨다운 2h 완화")

    if not actions:
        return {"applied": False, "skipped": "already_optimal_or_blocked"}

    base_metrics = _compute_window_metrics(cwd, since_ts=time.time() - 7 * 86400)
    return _apply_and_restart(
        bot_id,
        cwd,
        pb,
        report_title,
        actions,
        reason=str(alert.get("details") or pb),
        cfg_path=cfg_path,
        cfg=cfg,
        severity=sev,
        force_restart_with_pos=False,
        prev_values=prev_values,
        baseline_metrics=base_metrics,
        eval_status="pending",
        block_sigs=block_sigs,
    )


# ── [Playbooks R45 ~ R48] Structural Integrity, Revenge-Loop & Ping-Pong Auto-Healing ───
def remediate_structural_integrity_alert(
    bot_id: str,
    cwd: str,
    alert: Dict[str, Any],
    suite_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """[Playbooks R45~R48] Auto-patch cooldown bypass bugs, fix config inversions, and freeze ping-pong."""
    key = str(alert.get("key") or "")
    meta = alert.get("meta") if isinstance(alert.get("meta"), dict) else {}
    sev = str(alert.get("severity") or "WARN").upper()

    if key == "prof_m68_watchdog_pingpong":
        pb = "R47_m68_pingpong_freeze"
        allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=43200, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        osc_fields = meta.get("oscillating_fields") or []
        now_ts = time.time()
        freeze_until = now_ts + 48 * 3600
        locked_items: List[str] = []
        skipped_already_frozen = False
        os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
        with open(HISTORY_LOCK, "w") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                doc = _ensure_history_shape(_load_json(HISTORY_FILE, {}))
                blocked = doc.setdefault("blocked_actions", {})
                _emerg_pbs = {"R11_loss_streak_kill", "R58_sudden_drawdown_guard", "R2_safety_guard", "R50_m71_carver_pace"}
                target_sigs = []
                for item in osc_fields:
                    fld_name = str(item.get("field") or "")
                    pbs_item = list(item.get("playbooks") or [])
                    non_emerg = [p for p in pbs_item if p not in _emerg_pbs]
                    freeze_pbs = non_emerg if non_emerg else pbs_item
                    for conflict_pb in freeze_pbs:
                        target_sigs.append((f"{bot_id}:{conflict_pb}:{fld_name}", f"{conflict_pb}:{fld_name}"))
                if target_sigs and int(meta.get("restarts_2h", 0) or 0) < 3 and all(_safe_float(blocked.get(s), 0.0) > now_ts for s, _ in target_sigs):
                    skipped_already_frozen = True
                else:
                    for sig, label in target_sigs:
                        blocked[sig] = max(_safe_float(blocked.get(sig), 0.0), freeze_until)
                        locked_items.append(label)
                    _atomic_write_json(HISTORY_FILE, doc)
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        if skipped_already_frozen:
            return {"applied": False, "skipped": "already_frozen"}
        _check_and_mark_cooldown(bot_id, pb, cooldown_sec=43200, dry_run=False)
        acts = (
            [f"핑퐁 진동 설정 48시간 상호 동결 완료: {', '.join(locked_items)}"]
            if locked_items
            else [f"2시간 내 과다 재기동({meta.get('restarts_2h', 0)}회) 경보 기록 및 진정"]
        )
        _append_history_event(bot_id, pb, "M68 워치독 자가충돌·핑퐁 자동 동결", acts, str(alert.get("details") or pb), severity="WARN", notify_discord=True, extra={"eval_status": "skipped_na"})
        return {"applied": True, "actions": acts}

    if key in ("prof_m67_twin_overlap", "prof_m69_fleet_concentration"):
        pb = "R48_m69_fleet_concentration"
        allowed, rem = _check_and_mark_cooldown("8888", pb, cooldown_sec=43200, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        acts = [f"플릿 구조 점검: {alert.get('details', '')[:160]}"]
        # Active protection when 3+ bots hold the exact same coin or >=90% single-direction bias
        overlaps = meta.get("multi_bot_symbols") or []
        short_pct = _safe_float(meta.get("short_pct_7d"), 0.0)
        long_pct = _safe_float(meta.get("long_pct_7d"), 0.0)
        if overlaps or short_pct >= 90.0 or long_pct >= 90.0:
            target_bots_r48: List[str] = []
            for ov in overlaps:
                if isinstance(ov, dict):
                    for ob in (ov.get("bots") or [])[-2:]:
                        if str(ob).isdigit() and str(ob) not in target_bots_r48:
                            target_bots_r48.append(str(ob))
            if not target_bots_r48:
                target_bots_r48 = ["8402", "8405", "8410"]
            for tb in target_bots_r48[:3]:
                tb_cwd = os.path.join(BASE_PROJECT, tb)
                if os.path.exists(os.path.join(tb_cwd, ".stopped")):
                    continue
                tb_allowed, _ = _check_and_mark_cooldown(tb, pb, cooldown_sec=43200, dry_run=True)
                if not tb_allowed:
                    continue
                tb_cfg_p, tb_cfg = _load_bot_config_with_backup(tb_cwd)
                if not tb_cfg:
                    continue
                tb_orig = copy.deepcopy(tb_cfg)
                tb_prev: Dict[str, Any] = {}
                tb_acts: List[str] = []
                cur_cd = _safe_float(tb_cfg.get("COOLDOWN_HOURS"), 4.0)
                if cur_cd < 9.0 and not _is_action_blocked(tb, f"{pb}:COOLDOWN_HOURS"):
                    new_cd = min(9.5, round(cur_cd + 1.0, 1))
                    tb_prev["COOLDOWN_HOURS"] = tb_orig.get("COOLDOWN_HOURS")
                    tb_cfg["COOLDOWN_HOURS"] = new_cd
                    tb_acts.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→{new_cd:.1f}h (M69 동일방향·동일종목 쏠림 완충)")
                if tb_acts and tb_cfg_p:
                    _apply_and_restart(
                        tb, tb_cwd, pb, "M69 전 플릿 과밀·동일방향 쏠림 선제 완충", tb_acts,
                        reason=str(alert.get("details") or pb), cfg_path=tb_cfg_p, cfg=tb_cfg,
                        severity="WARN", force_restart_with_pos=False, prev_values=tb_prev, eval_status="skipped_na",
                    )
                    acts.append(f"{tb}: {', '.join(tb_acts)}")
        _check_and_mark_cooldown("8888", pb, cooldown_sec=43200, dry_run=False)
        _append_history_event("8888", pb, str(alert.get("title") or pb), acts, str(alert.get("details") or pb), severity="WARN", notify_discord=True, extra={"eval_status": "skipped_na"})
        return {"applied": True, "actions": acts}

    if os.path.exists(os.path.join(cwd, ".stopped")) or not str(bot_id).isdigit():
        return {"applied": False, "skipped": "bot_stopped_or_invalid"}

    if key == "prof_m66_revenge_reentry":
        pb = "R45_m66_revenge_guard"
        allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=21600, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}

        actions: List[str] = []
        trader_p = os.path.join(cwd, "core", "trader.py")
        trader_patched = False
        if os.path.exists(trader_p):
            try:
                with open(trader_p, "r", encoding="utf-8", errors="ignore") as f:
                    txt = f.read()
                orig_txt = txt
                bak = f"{trader_p}.auto_bak_r45_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}"
                backed_up = False
                if "QUARANTINE RELEASE" in txt and "self.symbol_cooldown_until.pop" in txt:
                    shutil.copy2(trader_p, bak)
                    backed_up = True
                    txt = re.sub(
                        r'([ \t]*)if (?:False and )?getattr\(self\.cfg,\s*"USE_DYNAMIC_QUARANTINE".*?return False,\s*f"\{sig\.symbol\} 종목별 쿨다운/격리 진행 중 \(남은 시간: \{remaining:\.1f\}초\)"',
                        r'\1remaining = (until - now).total_seconds()\n\1return False, f"{sig.symbol} 종목별 쿨다운 진행 중 (남은 시간: {remaining:.1f}초)"',
                        txt,
                        flags=re.S,
                    )
                    if txt != orig_txt:
                        actions.append("QUARANTINE_RELEASE 쿨다운 조기삭제 버그 자동 패치")
                trig_pat = re.compile(
                    r"(    def trigger_symbol_cooldown\(self, symbol: str, seconds: int = 60\):\n)"
                    r"        self\.symbol_cooldown_until\[symbol\] = datetime\.now\(\) \+ timedelta\(seconds=seconds\)\n",
                )
                if trig_pat.search(txt):
                    if not backed_up:
                        shutil.copy2(trader_p, bak)
                        backed_up = True
                    txt = trig_pat.sub(
                        r"\1"
                        "        _new = datetime.now() + timedelta(seconds=seconds)\n"
                        "        _cur = self.symbol_cooldown_until.get(symbol)\n"
                        "        if _cur and _cur > _new:\n"
                        "            return\n"
                        "        self.symbol_cooldown_until[symbol] = _new\n",
                        txt,
                        count=1,
                    )
                    actions.append("trigger_symbol_cooldown 단기 덮어쓰기 차단(단조 증가 패치)")
                if txt != orig_txt:
                    with open(trader_p, "w", encoding="utf-8") as f:
                        f.write(txt)
                    try:
                        py_compile.compile(trader_p, doraise=True)
                        trader_patched = True
                    except Exception:
                        shutil.copy2(bak, trader_p)
                        actions = [a for a in actions if "QUARANTINE_RELEASE" not in a and "trigger_symbol_cooldown" not in a]
            except Exception:
                pass

        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        prev_values: Dict[str, Any] = {}
        _pa45 = load_proactive_alerts().get("active") or {}
        _starved_45 = f"{bot_id}:prof_m63_zero_trade_starvation" in _pa45
        if cfg and not _starved_45:
            cur_rb = _safe_float(cfg.get("REENTRY_BLOCK_MIN"), 60.0)
            if cur_rb < 180.0 or meta.get("revenge_hits_count", 0) > 0:
                new_rb = max(240.0, round(cur_rb * 2.0, 0)) if cur_rb < 240.0 else cur_rb
                if new_rb > cur_rb + 1.0:
                    prev_values["REENTRY_BLOCK_MIN"] = cur_rb
                    cfg["REENTRY_BLOCK_MIN"] = new_rb
                    actions.append(f"REENTRY_BLOCK_MIN: {cur_rb:.0f}→{new_rb:.0f}분 (손절 후 뇌동 재진입 차단 강화)")
        if not actions:
            return {"applied": False, "skipped": "no_safe_patch_needed"}
        if prev_values and cfg:
            return _apply_and_restart(
                bot_id, cwd, pb, "M66 손절 후 재진입 쿨다운·코드 방어선 자율 복구", actions,
                reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
                severity=sev, force_restart_with_pos=False, prev_values=prev_values, eval_status="skipped_na",
            )
        _check_and_mark_cooldown(bot_id, pb, cooldown_sec=21600, dry_run=False)
        _append_history_event(bot_id, pb, "M66 손절 쿨다운 코드 버그 자동 복구", actions, str(alert.get("details") or pb), severity=sev, notify_discord=True, extra={"eval_status": "skipped_na"})
        return {"applied": True, "actions": actions}

    if key == "prof_m67_config_invariant":
        pb = "R46_m67_config_invariant"
        allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=21600, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        if not cfg:
            return {"applied": False, "skipped": "missing_config"}
        orig_cfg = copy.deepcopy(cfg)
        prev_values = {}
        actions = []
        if meta.get("ts_be_inverted") and bool(cfg.get("USE_BE_GUARD", True)):
            be_t = _safe_float(cfg.get("BE_GUARD_TRIGGER_PCT"), 0.016)
            new_ts = min(0.055, max(0.024, round(be_t + 0.006, 4)))
            prev_values["TRAILING_ACTIVATE_PCT"] = orig_cfg.get("TRAILING_ACTIVATE_PCT")
            cfg["TRAILING_ACTIVATE_PCT"] = new_ts
            actions.append(f"TRAILING_ACTIVATE_PCT: {orig_cfg.get('TRAILING_ACTIVATE_PCT')}→{new_ts} (BE≥TS 역전 자동 교정)")
        if meta.get("don_sl_low"):
            prev_values["DON_SL_ATR_MULT"] = orig_cfg.get("DON_SL_ATR_MULT")
            cfg["DON_SL_ATR_MULT"] = 2.0
            actions.append(f"DON_SL_ATR_MULT: {orig_cfg.get('DON_SL_ATR_MULT')}→2.0 (손절폭 과도축소 복원)")
        if meta.get("stale_vol_baseline"):
            fs_doc = _load_json(_FOUR_SEASON_STATE_FILE, {}) or {}
            if isinstance(fs_doc.get("vol_baselines"), dict) and str(bot_id) in fs_doc["vol_baselines"]:
                fs_doc["vol_baselines"].pop(str(bot_id), None)
                _atomic_write_json(_FOUR_SEASON_STATE_FILE, fs_doc)
                actions.append("구전략 vol_baselines 정화 완료")
        if not actions:
            return {"applied": False, "skipped": "already_clean"}
        if prev_values:
            return _apply_and_restart(
                bot_id, cwd, pb, "M67 설정 불변식 위반 자율 교정", actions,
                reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
                severity=sev, force_restart_with_pos=False, prev_values=prev_values, eval_status="skipped_na",
            )
        _check_and_mark_cooldown(bot_id, pb, cooldown_sec=21600, dry_run=False)
        _append_history_event(bot_id, pb, "M67 구전략 기준선 정화 완료", actions, str(alert.get("details") or pb), severity=sev, notify_discord=True, extra={"eval_status": "skipped_na"})
        return {"applied": True, "actions": actions}

    if key == "prof_m70_exec_funnel":
        pb = "R49_m70_exec_funnel"
        allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=21600, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        if not cfg:
            return {"applied": False, "skipped": "missing_config"}
        orig_cfg = copy.deepcopy(cfg)
        prev_values = {}
        actions = []
        skip_syms = set(meta.get("skipped_min_symbols") or [])
        wl = list(cfg.get("SYMBOL_WHITELIST") or [])
        if skip_syms and wl:
            new_wl = [s for s in wl if s not in skip_syms]
            if len(new_wl) < len(wl) and len(new_wl) >= 10:
                prev_values["SYMBOL_WHITELIST"] = orig_cfg.get("SYMBOL_WHITELIST")
                cfg["SYMBOL_WHITELIST"] = new_wl
                actions.append(f"소액 주문단위 스킵 종목 자동 제외: {', '.join(sorted(skip_syms))} ({len(wl)}→{len(new_wl)}개)")
        if meta.get("post_only_cancels", 0) >= 4 and meta.get("orders", 0) == 0 and "POST_ONLY_WAIT_SEC" in cfg:
            cur_w = _safe_float(cfg.get("POST_ONLY_WAIT_SEC"), 20.0)
            if cur_w < 28.0:
                prev_values["POST_ONLY_WAIT_SEC"] = orig_cfg.get("POST_ONLY_WAIT_SEC")
                cfg["POST_ONLY_WAIT_SEC"] = min(28.0, round(cur_w + 5.0, 1))
                actions.append(f"POST_ONLY_WAIT_SEC: {cur_w}→{cfg['POST_ONLY_WAIT_SEC']}s (지정가 미체결 완화)")
        if not actions:
            return {"applied": False, "skipped": "already_pruned_or_no_safe_change"}
        return _apply_and_restart(
            bot_id, cwd, pb, "M70 소액 주문이탈 종목 자동 정리 및 체결 보강", actions,
            reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
            severity=sev, force_restart_with_pos=False, prev_values=prev_values, eval_status="skipped_na",
        )

    if key == "prof_m71_carver_pace":
        pb = "R50_m71_carver_pace"
        allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=43200, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        if not cfg:
            return {"applied": False, "skipped": "missing_config"}
        orig_cfg = copy.deepcopy(cfg)
        prev_values = {}
        actions = []
        if bool(cfg.get("USE_AUTO_COMPOUND", False)) and not _is_action_blocked(bot_id, "R20_cusum_decay:AUTO_COMPOUND_PCT") and not _is_action_blocked(bot_id, f"{pb}:AUTO_COMPOUND_PCT"):
            cur_cmp = _safe_float(cfg.get("AUTO_COMPOUND_PCT"), 25.0)
            if cur_cmp > 18.0:
                new_cmp = max(18.0, round(cur_cmp - 5.0, 1))
                prev_values["AUTO_COMPOUND_PCT"] = orig_cfg.get("AUTO_COMPOUND_PCT")
                cfg["AUTO_COMPOUND_PCT"] = new_cmp
                actions.append(f"AUTO_COMPOUND_PCT: {cur_cmp:.1f}%→{new_cmp:.1f}% (Carver 낙폭 감속 방어)")
        if _safe_float(meta.get("ret_14d_pct"), 0.0) <= -4.0 and cfg.get("USE_AUTO_COMPOUND", False) and not _is_action_blocked(bot_id, f"{pb}:USE_AUTO_COMPOUND"):
            prev_values["USE_AUTO_COMPOUND"] = orig_cfg.get("USE_AUTO_COMPOUND")
            cfg["USE_AUTO_COMPOUND"] = False
            actions.append("USE_AUTO_COMPOUND: True→False (14일 -4% 이하 감속 복리 차단)")
        if not actions:
            return {"applied": False, "skipped": "already_curtailed_or_frozen"}
        return _apply_and_restart(
            bot_id, cwd, pb, "M71 월 4% 궤도 이탈 Carver 자산곡선 감속 방어", actions,
            reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
            severity=sev, force_restart_with_pos=False, prev_values=prev_values, eval_status="pending",
            baseline_metrics=_compute_window_metrics(cwd, since_ts=time.time() - 7 * 86400),
        )

    if key == "prof_m73_sl_slippage_outlier":
        pb = "R52_m73_sl_outlier_guard"
        allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=43200, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        if not cfg:
            return {"applied": False, "skipped": "missing_config"}
        orig_cfg = copy.deepcopy(cfg)
        prev_values = {}
        actions = []
        cur_sp = _safe_float(cfg.get("MAX_SPREAD_PCT"), 0.3)
        if cur_sp > 0.2:
            prev_values["MAX_SPREAD_PCT"] = orig_cfg.get("MAX_SPREAD_PCT")
            cfg["MAX_SPREAD_PCT"] = 0.2
            actions.append(f"MAX_SPREAD_PCT: {cur_sp:.2f}%→0.20% (과대 슬리피지 손절 방어)")
        if not actions:
            return {"applied": False, "skipped": "already_tightened"}
        return _apply_and_restart(
            bot_id, cwd, pb, "M73 과대 슬리피지 손절 방어 강화", actions,
            reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
            severity=sev, force_restart_with_pos=False, prev_values=prev_values, eval_status="skipped_na",
        )

    return {"applied": False, "skipped": "unhandled_structural_key"}


# ── [Aegis V10.7 Playbooks R53 ~ R57: Monthly +4% & Structural Alpha Edge] ─────────────
def remediate_monthly_alpha_edge_alert(
    bot_id: str,
    cwd: str,
    alert: Dict[str, Any],
    suite_report: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """[Playbooks R53~R57] Autonomous fixes for M74~M78 while preventing ping-pong conflicts."""
    key = str(alert.get("key") or "")
    sev = str(alert.get("severity") or "WARN").upper()
    meta = alert.get("meta") if isinstance(alert.get("meta"), dict) else {}

    if not str(bot_id).isdigit():
        return {"applied": False, "skipped": "fleet_advisory_only"}
    if os.path.exists(os.path.join(cwd, ".stopped")):
        return {"applied": False, "skipped": "bot_stopped"}

    if key == "prof_m74_sadf_squeeze":
        pb = "R53_m74_squeeze_shield"
        allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=43200, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        if not cfg:
            return {"applied": False, "skipped": "missing_config"}
        orig_cfg = copy.deepcopy(cfg)
        prev_values: Dict[str, Any] = {}
        actions: List[str] = []
        if not _is_action_blocked(bot_id, f"{pb}:COOLDOWN_HOURS") and not _is_action_blocked(bot_id, "R3_alpha_tune:COOLDOWN_HOURS"):
            cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 2.0)
            if cur_cd < 6.0:
                prev_values["COOLDOWN_HOURS"] = orig_cfg.get("COOLDOWN_HOURS")
                cfg["COOLDOWN_HOURS"] = 6.0
                actions.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→6.0h (SADF 급등 스퀴즈 방어)")
        if "MIN_ATR_PCT" in cfg and not _is_action_blocked(bot_id, f"{pb}:MIN_ATR_PCT"):
            cur_atr = _safe_float(cfg.get("MIN_ATR_PCT"), 0.0)
            if cur_atr < 0.004:
                prev_values["MIN_ATR_PCT"] = orig_cfg.get("MIN_ATR_PCT")
                cfg["MIN_ATR_PCT"] = 0.004
                actions.append(f"MIN_ATR_PCT: {cur_atr:.4f}→0.0040 (저변동 역추세 숏 억제)")
        if not actions:
            return {"applied": False, "skipped": "already_shielded_or_blocked"}
        return _apply_and_restart(
            bot_id, cwd, pb, "M74 SADF 급등 스퀴즈 방어 상향", actions,
            reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
            severity=sev, force_restart_with_pos=False, prev_values=prev_values, eval_status="skipped_na",
        )

    if key == "prof_m75_payoff_clipping":
        pb = "R54_m75_payoff_unclip"
        allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=43200, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        if not cfg:
            return {"applied": False, "skipped": "missing_config"}
        orig_cfg = copy.deepcopy(cfg)
        prev_values = {}
        actions = []
        if (
            "BE_GUARD_TRIGGER_PCT" in cfg
            and bool(cfg.get("USE_BE_GUARD", True))
            and not _is_action_blocked(bot_id, "R20_cusum_decay:BE_GUARD_TRIGGER_PCT")
            and not _is_action_blocked(bot_id, "R3_alpha_tune:BE_GUARD_TRIGGER_PCT")
            and not _is_action_blocked(bot_id, "R58_sudden_drawdown_guard:BE_GUARD_TRIGGER_PCT")
            and not _is_action_blocked(bot_id, "R33_four_season_mode:BE_GUARD_TRIGGER_PCT")
            and not _is_action_blocked(bot_id, f"{pb}:BE_GUARD_TRIGGER_PCT")
            and not _has_recent_playbook_field(
                bot_id,
                ("R58_sudden_drawdown_guard", "R33_four_season_mode"),
                "BE_GUARD_TRIGGER_PCT",
                hours=48.0,
            )
        ):
            _bl54_doc = (_load_json(os.path.join(BASE_8888, "strategy_baselines.json"), {}) or {}).get("bots", {}).get(str(bot_id)) or {}
            _eff54 = _parse_local_dt(str(_bl54_doc.get("strategy_effective_since") or ""))
            _eff54_age_d = ((dt.datetime.now() - _eff54).total_seconds() / 86400.0) if _eff54 else 99.0
            cur_be = _safe_float(cfg.get("BE_GUARD_TRIGGER_PCT"), 0.015)
            _ts_act54 = _safe_float(cfg.get("TRAILING_ACTIVATE_PCT"), 0.0) if cfg.get("USE_TRAILING_STOP", True) else 0.0
            _be_ceil54 = min(0.036, round(_ts_act54 - 0.002, 4)) if _ts_act54 > 0.004 else 0.036
            new_be = min(_be_ceil54, round(cur_be + 0.003, 4))
            if _eff54_age_d >= 7.0 and new_be > cur_be + 0.0005:
                prev_values["BE_GUARD_TRIGGER_PCT"] = orig_cfg.get("BE_GUARD_TRIGGER_PCT")
                cfg["BE_GUARD_TRIGGER_PCT"] = new_be
                _sync_meta_be(cfg, new_be)
                actions.append(f"BE_GUARD_TRIGGER_PCT: {cur_be*100:.2f}%→{new_be*100:.2f}% (조기 본절 익절 잘림 완화)")
        for tp_key, cap in (("TP_ATR_MULT", 3.8), ("DON_TP_ATR_MULT", 4.0)):
            if tp_key in cfg and not _is_action_blocked(bot_id, f"{pb}:{tp_key}"):
                cur_tp = _safe_float(cfg.get(tp_key), 0.0)
                if 0 < cur_tp < cap - 0.1:
                    new_tp = min(cap, round(cur_tp + 0.3, 2))
                    prev_values[tp_key] = orig_cfg.get(tp_key)
                    cfg[tp_key] = new_tp
                    actions.append(f"{tp_key}: {cur_tp:.2f}→{new_tp:.2f} (손익비 확대)")
                    break
        if not actions:
            return {"applied": False, "skipped": "already_unclipped_or_blocked"}
        return _apply_and_restart(
            bot_id, cwd, pb, "M75 손익비 개선(조기 익절 잘림 완화)", actions,
            reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
            severity=sev, force_restart_with_pos=False, prev_values=prev_values, eval_status="pending",
            baseline_metrics=_compute_window_metrics(cwd, since_ts=time.time() - 7 * 86400),
        )

    if key in ("prof_m76_winner_scale_up", "prof_m76_bleeder_throttle"):
        pb = "R55_m76_capital_shifter"
        allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=86400, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        if not cfg:
            return {"applied": False, "skipped": "missing_config"}
        orig_cfg = copy.deepcopy(cfg)
        prev_values = {}
        actions = []
        stats = _load_json(os.path.join(cwd, "data", "stats.json"), {}) or {}
        bal = _safe_float(meta.get("balance"), 0.0)
        if bal <= 0:
            seed_m = _safe_float(stats.get("seed_money") or stats.get("initial_balance"), 10.0)
            bal = max(0.01, seed_m + _safe_float(stats.get("total_pnl_usdt"), 0.0) - _safe_float(stats.get("withdrawn_total_usdt"), 0.0))
        cur_mp = int(float(cfg.get("MAX_POSITIONS", 1) or 1))
        cur_margin = _safe_float(cfg.get("MARGIN_USDT"), 1.5)
        fs_state_r55 = _load_json(_FOUR_SEASON_STATE_FILE, {}) or {}
        winter_cap_r55 = (
            str(fs_state_r55.get("season_code") or "") == "WINTER_BEAR"
            or str(bot_id) in (fs_state_r55.get("winter_baselines") or {})
        )
        mp_blocked = (
            _is_action_blocked(bot_id, f"{pb}:MAX_POSITIONS")
            or _is_action_blocked(bot_id, "R2_peak_mdd:MAX_POSITIONS")
            or _is_action_blocked(bot_id, "R3_alpha_tune:MAX_POSITIONS")
            or _is_action_blocked(bot_id, "R33_four_season_mode:MAX_POSITIONS")
        )
        _bl55_th = ((_load_json(os.path.join(BASE_8888, "strategy_baselines.json"), {}) or {}).get("bots", {}).get(str(bot_id)) or {}).get("thresholds") or {}
        _mp55_cap = int(float(_bl55_th.get("max_positions_cap") or 99))
        if key == "prof_m76_winner_scale_up":
            _use_cmp = bool(cfg.get("USE_AUTO_COMPOUND", False))
            _cur_cmp = _safe_float(cfg.get("AUTO_COMPOUND_PCT"), 25.0)
            _safe_2slot = (_cur_cmp <= 28.0) if _use_cmp else ((cur_margin * 2.0) <= (bal * 0.85))
            if not mp_blocked and _mp55_cap >= 2 and cur_mp == 1 and bal >= 10.0 and _safe_2slot:
                prev_values["MAX_POSITIONS"] = orig_cfg.get("MAX_POSITIONS")
                cfg["MAX_POSITIONS"] = 2
                actions.append(f"MAX_POSITIONS: 1→2 (검증 에이스 승자 자본가동률 상향, 잔고 ${bal:.2f})")
            elif _use_cmp and _cur_cmp < 25.0 and not _is_action_blocked(bot_id, f"{pb}:AUTO_COMPOUND_PCT"):
                new_cmp = min(26.0, round(_cur_cmp + 2.5, 1))
                prev_values["AUTO_COMPOUND_PCT"] = orig_cfg.get("AUTO_COMPOUND_PCT")
                cfg["AUTO_COMPOUND_PCT"] = new_cmp
                actions.append(f"AUTO_COMPOUND_PCT: {_cur_cmp:.1f}%→{new_cmp:.1f}% (검증 승자 복리 효율 상향)")
            elif (not _use_cmp) and not _is_action_blocked(bot_id, f"{pb}:MARGIN_USDT"):
                target_margin = min(3.5, round(bal * 0.25, 2))
                if target_margin >= round(cur_margin + 0.35, 2) and (target_margin * max(1, cur_mp)) <= (bal * 0.85):
                    prev_values["MARGIN_USDT"] = orig_cfg.get("MARGIN_USDT")
                    cfg["MARGIN_USDT"] = target_margin
                    actions.append(f"MARGIN_USDT: ${cur_margin:.2f}→${target_margin:.2f} (검증 승자 자본 효율 상향)")
        else:
            floor_mp55 = _safe_floor_max_positions(bot_id, cfg)
            if (not mp_blocked) and (not winter_cap_r55) and cur_mp > floor_mp55:
                prev_values["MAX_POSITIONS"] = orig_cfg.get("MAX_POSITIONS")
                cfg["MAX_POSITIONS"] = floor_mp55
                actions.append(f"MAX_POSITIONS: {cur_mp}→{floor_mp55} (부진 봇 최소 탐색 슬롯 압축)")
        if not actions:
            return {"applied": False, "skipped": "already_allocated_or_blocked"}
        return _apply_and_restart(
            bot_id, cwd, pb, "M76 월 4%+ 목표 승자/부진 봇 자본효율 재배치", actions,
            reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
            severity=sev, force_restart_with_pos=False, prev_values=prev_values, eval_status="pending",
            baseline_metrics=_compute_window_metrics(cwd, since_ts=time.time() - 7 * 86400),
        )

    if key == "prof_m77_liq_cascade":
        pb = "R56_m77_cascade_shield"
        allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=43200, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        if not cfg:
            return {"applied": False, "skipped": "missing_config"}
        orig_cfg = copy.deepcopy(cfg)
        prev_values = {}
        actions = []
        cur_sp = _safe_float(cfg.get("MAX_SPREAD_PCT"), 0.3)
        if cur_sp > 0.22 and not _is_action_blocked(bot_id, f"{pb}:MAX_SPREAD_PCT"):
            prev_values["MAX_SPREAD_PCT"] = orig_cfg.get("MAX_SPREAD_PCT")
            cfg["MAX_SPREAD_PCT"] = 0.2
            actions.append(f"MAX_SPREAD_PCT: {cur_sp:.2f}%→0.20% (연쇄청산 호가공백 방어)")
        if "MIN_ATR_PCT" in cfg and not _is_action_blocked(bot_id, f"{pb}:MIN_ATR_PCT"):
            cur_atr = _safe_float(cfg.get("MIN_ATR_PCT"), 0.0)
            if cur_atr < 0.0035:
                prev_values["MIN_ATR_PCT"] = orig_cfg.get("MIN_ATR_PCT")
                cfg["MIN_ATR_PCT"] = 0.0035
                actions.append(f"MIN_ATR_PCT: {cur_atr:.4f}→0.0035 (급변장 미세진입 차단)")
        if not actions:
            return {"applied": False, "skipped": "already_shielded"}
        return _apply_and_restart(
            bot_id, cwd, pb, "M77 연쇄청산·펀딩 왜곡장 방어막 강화", actions,
            reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
            severity=sev, force_restart_with_pos=False, prev_values=prev_values, eval_status="skipped_na",
        )

    if key == "prof_m78_ledger_r7_integrity":
        pb = "R57_m78_ledger_heal"
        allowed, rem = _check_and_mark_cooldown(bot_id, pb, cooldown_sec=21600, dry_run=True)
        if not allowed:
            return {"applied": False, "skipped": f"cooldown_{rem}s"}
        actions = []
        ap_path = os.path.join(cwd, "data", "active_positions.json")
        ap = _load_json(ap_path, {}) or {}
        if isinstance(ap, dict) and ap:
            cleaned = {
                sym: m for sym, m in ap.items()
                if isinstance(m, dict) and abs(_safe_float(m.get("qty") or m.get("amount"), 1.0)) > 1e-12
            }
            if len(cleaned) < len(ap):
                _atomic_write_json(ap_path, cleaned)
                actions.append(f"잔여 0수량 유령포지션 {len(ap) - len(cleaned)}건 자동 정화")
        cfg_path, cfg = _load_bot_config_with_backup(cwd)
        orig_cfg = copy.deepcopy(cfg) if cfg else {}
        prev_values = {}
        if cfg and (meta.get("r7_emergency_48h", 0) >= 2 or meta.get("timeout_24h", 0) >= 6):
            cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 2.0)
            if cur_cd < 6.0 and not _is_action_blocked(bot_id, f"{pb}:COOLDOWN_HOURS"):
                prev_values["COOLDOWN_HOURS"] = orig_cfg.get("COOLDOWN_HOURS")
                cfg["COOLDOWN_HOURS"] = min(6.0, round(cur_cd + 1.0, 1))
                actions.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→{cfg['COOLDOWN_HOURS']:.1f}h (보호실패/지연 재진입 완충)")
        if prev_values and cfg_path:
            return _apply_and_restart(
                bot_id, cwd, pb, "M78 실전장부·보호주문 안정성 자율 복구", actions,
                reason=str(alert.get("details") or pb), cfg_path=cfg_path, cfg=cfg,
                severity=sev, force_restart_with_pos=False, prev_values=prev_values, eval_status="skipped_na",
            )
        if actions:
            _check_and_mark_cooldown(bot_id, pb, cooldown_sec=21600, dry_run=False)
            _append_history_event(bot_id, pb, "M78 유령포지션 장부 정화", actions, str(alert.get("details") or pb), severity=sev, notify_discord=True, extra={"eval_status": "skipped_na"})
            return {"applied": True, "actions": actions}
        return {"applied": False, "skipped": "no_safe_config_change"}

    return {"applied": False, "skipped": "unhandled_monthly_alpha_key"}


# ── [M79 / Playbook R58] 8-Hour Sudden Intra-Day / Overnight Drawdown Sentinel ───────────
def audit_and_remediate_sudden_drawdown(
    bots: List[Any],
    snapshots: Optional[List[Dict[str, Any]]] = None,
    live_ex_bots: Optional[Dict[str, Dict[str, Any]]] = None,
    window_hours: float = 8.0,
) -> Dict[str, Any]:
    """
    [M79 / Playbook R58] Detect rapid 6~8h fleet (>=1.25%) or single-bot (>=2.5%) equity drops,
    attribute realized + open unrealized + directional crowding causes, apply safe throttling,
    and alert Boss proactively via Discord before manual check is ever needed.
    """
    now_ts = time.time()
    cutoff_dt = dt.datetime.now() - dt.timedelta(hours=window_hours)
    cutoff_str = cutoff_dt.strftime("%Y-%m-%d %H:%M")
    bot_strs = [str(b) for b in bots if not os.path.exists(os.path.join(BASE_PROJECT, str(b), ".stopped"))]

    # Clamp M79 drawdown window at post-reset epoch boundaries so manual flatten/reset never emits phantom crashes
    seeds_doc = _load_json(os.path.join(BASE_8888, "seeds.json"), {}) or {}
    bot_cutoff_map: Dict[str, str] = {}
    for bid in bot_strs:
        ps = str(((seeds_doc.get(bid) or {}) if isinstance(seeds_doc, dict) else {}).get("perf_start") or "").strip()[:16]
        bot_cutoff_map[bid] = max(cutoff_str, ps) if len(ps) >= 16 else cutoff_str
    all_reset_recent = bool(bot_strs) and all(
        bid in seeds_doc and str((seeds_doc[bid] or {}).get("perf_start") or "").strip()[:16] > cutoff_str
        for bid in bot_strs
    )
    fleet_cutoff_str = max(cutoff_str, min(bot_cutoff_map.values())) if all_reset_recent else cutoff_str

    # 1) Measure fleet rolling 8h peak-to-latest drop from asset_history.json (clamped to epoch reset)
    ah_path = os.path.join(BASE_8888, "asset_history.json")
    ah_rows = _load_json(ah_path, []) or []
    recent_pts = [
        (str(r.get("ts") or ""), _safe_float(r.get("v"), 0.0))
        for r in ah_rows
        if isinstance(r, dict) and str(r.get("ts") or "") >= fleet_cutoff_str and _safe_float(r.get("v"), 0.0) > 0
    ]
    fleet_drop_pct = 0.0
    fleet_drop_usd = 0.0
    fleet_peak_val = 0.0
    fleet_cur_val = 0.0
    fleet_peak_ts = ""
    if len(recent_pts) >= 2:
        peak_pt = max(recent_pts, key=lambda x: x[1])
        fleet_peak_ts, fleet_peak_val = peak_pt[0], peak_pt[1]
        fleet_cur_val = recent_pts[-1][1]
        if fleet_peak_val > 0:
            fleet_drop_usd = fleet_cur_val - fleet_peak_val
            fleet_drop_pct = (fleet_drop_usd / fleet_peak_val) * 100.0

    # 2) Measure per-bot 8h peak-to-latest drop from snapshots.json + live_ex_bots (clamped per bot epoch)
    if snapshots is None:
        snapshots = _load_json(os.path.join(BASE_8888, "snapshots.json"), []) or []
    bot_peak: Dict[str, float] = {}
    bot_cur: Dict[str, float] = {}
    for sn in snapshots:
        if not isinstance(sn, dict):
            continue
        sn_ts = str(sn.get("ts") or "")
        if sn_ts < cutoff_str:
            continue
        bmap = sn.get("bots") or {}
        for bid in bot_strs:
            if sn_ts < bot_cutoff_map.get(bid, cutoff_str):
                continue
            v = bmap.get(bid)
            val = _safe_float(v.get("ex_balance") or v.get("asset") if isinstance(v, dict) else v, 0.0)
            if val > 0:
                if val > bot_peak.get(bid, 0.0):
                    bot_peak[bid] = val
                bot_cur[bid] = val
    if isinstance(live_ex_bots, dict):
        for bid in bot_strs:
            _lraw = live_ex_bots.get(bid)
            lv = _safe_float(
                (_lraw.get("total") or _lraw.get("ex_balance") or _lraw.get("asset")) if isinstance(_lraw, dict) else _lraw,
                0.0,
            )
            if lv > 0:
                if lv > bot_peak.get(bid, 0.0):
                    bot_peak[bid] = lv
                bot_cur[bid] = lv

    bot_drops: Dict[str, Dict[str, float]] = {}
    worst_bot_drop_pct = 0.0
    for bid in bot_strs:
        pk = bot_peak.get(bid, 0.0)
        cur = bot_cur.get(bid, 0.0)
        if pk > 0 and cur > 0:
            dp_pct = ((cur - pk) / pk) * 100.0
            bot_drops[bid] = {"peak": round(pk, 2), "cur": round(cur, 2), "diff_usd": round(cur - pk, 2), "diff_pct": round(dp_pct, 2)}
            if dp_pct < worst_bot_drop_pct:
                worst_bot_drop_pct = dp_pct

    dd_state_path = os.path.join(BASE_8888, "data", "sudden_drawdown_state.json")

    # Clear alert automatically once recovered near 8h peak
    if fleet_drop_pct > -0.75 and worst_bot_drop_pct > -1.8:
        clear_proactive_alert("8888", "sudden_drawdown_8h")
        if os.path.exists(dd_state_path):
            try:
                os.remove(dd_state_path)
            except Exception:
                pass
        return {"triggered": False, "fleet_drop_pct": round(fleet_drop_pct, 2), "worst_bot_drop_pct": round(worst_bot_drop_pct, 2)}

    # Require substantive 8h drop to trigger remediation & alert
    if fleet_drop_pct > -1.25 and worst_bot_drop_pct > -2.50:
        return {"triggered": False, "fleet_drop_pct": round(fleet_drop_pct, 2), "worst_bot_drop_pct": round(worst_bot_drop_pct, 2)}

    # 3) Root-cause attribution across realized trades (8h), open positions & directional crowding
    realized_hits: List[Tuple[float, str]] = []
    sym_loss_orders: Dict[Tuple[str, str, str], float] = {}
    open_side_cnt = {"LONG": 0, "SHORT": 0}
    open_sym_map: Dict[str, List[str]] = {}
    open_upnl_hits: List[Tuple[float, str]] = []
    for bid in bot_strs:
        bdir = os.path.join(BASE_PROJECT, bid)
        csv_p = os.path.join(bdir, "data", "trade_history.csv")
        last_entry_side: Dict[str, str] = {}
        if os.path.exists(csv_p):
            try:
                with open(csv_p, "r", encoding="utf-8-sig", errors="ignore") as f:
                    for r in csv.DictReader(f):
                        ts_s = str(r.get("시간") or r.get("timestamp") or "")
                        typ = str(r.get("유형") or r.get("type") or "")
                        sym_r = str(r.get("심볼") or r.get("symbol") or "")
                        if "진입" in typ and sym_r:
                            raw_sd = str(r.get("방향") or r.get("side") or "").lower()
                            last_entry_side[sym_r] = "LONG" if raw_sd in ("buy", "long") else ("SHORT" if raw_sd in ("sell", "short") else "")
                        bot_cut_s = bot_cutoff_map.get(bid, cutoff_str)
                        if ts_s >= bot_cut_s and "청산" in typ:
                            pnl = _safe_float(r.get("수익(USDT)") or r.get("pnl"), 0.0)
                            if pnl < -0.05:
                                sym = sym_r.replace("/USDT:USDT", "")
                                realized_hits.append((pnl, f"{bid}({sym} {pnl:+.2f}$)"))
                            if pnl < -1e-6 and sym_r:
                                oid = str(r.get("주문ID") or r.get("order_id") or ts_s[:16]).strip()
                                okey = (bid, sym_r, oid)
                                sym_loss_orders[okey] = sym_loss_orders.get(okey, 0.0) + pnl
            except Exception:
                pass
        ap = _load_json(os.path.join(bdir, "data", "active_positions.json"), {}) or {}
        if isinstance(ap, dict):
            for sym, meta in ap.items():
                if not isinstance(meta, dict):
                    continue
                sd = str(meta.get("side") or meta.get("direction") or last_entry_side.get(sym) or "").upper()
                if "LONG" in sd or sd == "BUY":
                    open_side_cnt["LONG"] += 1
                elif "SHORT" in sd or sd == "SELL":
                    open_side_cnt["SHORT"] += 1
                s_short = sym.replace("/USDT:USDT", "")
                open_sym_map.setdefault(s_short, []).append(bid)
                upnl = _safe_float(meta.get("unrealized_pnl") or meta.get("upnl"), 0.0)
                if upnl < -0.05:
                    open_upnl_hits.append((upnl, f"{bid}({s_short} {upnl:+.2f}$)"))

    realized_hits.sort(key=lambda x: x[0])
    open_upnl_hits.sort(key=lambda x: x[0])
    tot_open = open_side_cnt["LONG"] + open_side_cnt["SHORT"]
    dom_side = "SHORT" if open_side_cnt["SHORT"] >= open_side_cnt["LONG"] else "LONG"
    dom_pct = (max(open_side_cnt["LONG"], open_side_cnt["SHORT"]) / max(1, tot_open)) * 100.0 if tot_open else 0.0
    dup_syms = [f"{s}({','.join(bs)})" for s, bs in open_sym_map.items() if len(bs) >= 2]

    # 4) Safe autonomous protective adjustments (R58_sudden_drawdown_guard, 6h cooldown per bot)
    pb = "R58_sudden_drawdown_guard"
    applied_bots: List[str] = []
    worst_ranked = sorted(bot_drops.items(), key=lambda kv: kv[1]["diff_pct"])
    for bid, info in worst_ranked:
        dp = info["diff_pct"]
        if dp > -1.0:
            continue
        bdir = os.path.join(BASE_PROJECT, bid)
        allowed, _ = _check_and_mark_cooldown(bid, pb, cooldown_sec=21600, dry_run=True)
        if not allowed:
            continue
        cfg_path, cfg = _load_bot_config_with_backup(bdir)
        if not cfg:
            continue
        orig_cfg = copy.deepcopy(cfg)
        prev_values: Dict[str, Any] = {}
        actions: List[str] = []

        # Cap single-trade compounding only when fixed-compound sizing is active (M4 RISK_PER_TRADE_PCT > 0 overrides margin)
        if (
            dp <= -2.0
            and _safe_float(cfg.get("RISK_PER_TRADE_PCT"), 0.0) <= 0.0
            and bool(cfg.get("USE_AUTO_COMPOUND", False))
            and not _is_action_blocked(bid, f"{pb}:AUTO_COMPOUND_PCT")
        ):
            cur_cmp = _safe_float(cfg.get("AUTO_COMPOUND_PCT"), 25.0)
            if cur_cmp > 18.0:
                new_cmp = max(16.0, round(cur_cmp - 3.0, 1))
                prev_values["AUTO_COMPOUND_PCT"] = orig_cfg.get("AUTO_COMPOUND_PCT")
                cfg["AUTO_COMPOUND_PCT"] = new_cmp
                actions.append(f"AUTO_COMPOUND_PCT: {cur_cmp:.1f}%→{new_cmp:.1f}% (단기 급락 1회 손실폭 억제)")

        # Tighten BE guard slightly only when R54/R18/R3/R17/R33/R23 is NOT actively managing BE_GUARD_TRIGGER_PCT
        if (
            bool(cfg.get("USE_BE_GUARD", True))
            and not _is_action_blocked(bid, f"{pb}:BE_GUARD_TRIGGER_PCT")
            and not _is_action_blocked(bid, "R17_peer_be_sync:BE_GUARD_TRIGGER_PCT")
            and not _is_action_blocked(bid, "R54_m75_payoff_unclip:BE_GUARD_TRIGGER_PCT")
            and not _is_action_blocked(bid, "R18_mae_mfe_tune:BE_GUARD_TRIGGER_PCT")
            and not _is_action_blocked(bid, "R33_four_season_mode:BE_GUARD_TRIGGER_PCT")
            and not _has_recent_playbook_field(
                bid,
                (
                    "R17_peer_be_sync",
                    "R54_m75_payoff_unclip",
                    "R18_mae_mfe_tune",
                    "R3_alpha_tune",
                    "R33_four_season_mode",
                    "R23_shadow_relax",
                ),
                "BE_GUARD_TRIGGER_PCT",
                hours=48.0,
            )
        ):
            cur_be = _safe_float(cfg.get("BE_GUARD_TRIGGER_PCT"), 0.025)
            _tf58 = str(cfg.get("TIMEFRAME") or "1h").lower()
            be_floor = 0.036 if _tf58 == "4h" else (0.028 if _tf58 == "2h" else 0.024)
            if cur_be >= be_floor + 0.003:
                new_be = max(be_floor, round(cur_be - 0.003, 4))
                prev_values["BE_GUARD_TRIGGER_PCT"] = orig_cfg.get("BE_GUARD_TRIGGER_PCT")
                cfg["BE_GUARD_TRIGGER_PCT"] = new_be
                _sync_meta_be(cfg, new_be)
                actions.append(f"BE_GUARD_TRIGGER_PCT: +{cur_be*100:.2f}%→+{new_be*100:.2f}% (반등 휩쏘 본절 방어)")

        # Slow down re-entry crowding on lagging bots during 85%+ same-direction squeeze (cap 6.5h)
        # Never bump COOLDOWN_HOURS while M68 frozen or R44/R30 recently relaxed it (prevents ping-pong).
        if (
            dom_pct >= 85.0
            and not _is_action_blocked(bid, f"{pb}:COOLDOWN_HOURS")
            and not _has_any_field_blocked(bid, "COOLDOWN_HOURS")
            and not _has_recent_playbook_field(
                bid,
                ("R44_m63_starvation", "R30_vol_spacing_adapt", "R23_shadow_relax"),
                "COOLDOWN_HOURS",
                hours=48.0,
            )
        ):
            cur_cd = _safe_float(cfg.get("COOLDOWN_HOURS"), 4.0)
            if cur_cd < 6.5:
                new_cd = min(6.5, round(cur_cd + 1.0, 1))
                prev_values["COOLDOWN_HOURS"] = orig_cfg.get("COOLDOWN_HOURS")
                cfg["COOLDOWN_HOURS"] = new_cd
                actions.append(f"COOLDOWN_HOURS: {cur_cd:.1f}h→{new_cd:.1f}h ({dom_side} {dom_pct:.0f}% 동시쏠림 과열 완충)")

        if actions and cfg_path:
            res = _apply_and_restart(
                bid, bdir, pb, "M79 야간·단기 급락(-1.5%+) 선제 방어 조치", actions,
                reason=f"8h 플릿 {fleet_drop_pct:+.2f}% / {bid}봇 {dp:+.2f}% 하락 대응",
                cfg_path=cfg_path, cfg=cfg, severity="WARN", force_restart_with_pos=False,
                prev_values=prev_values, eval_status="pending",
                baseline_metrics=_compute_window_metrics(bdir, since_ts=now_ts - 7 * 86400),
            )
            if res.get("applied"):
                applied_bots.append(f"{bid}({', '.join(actions)})")

    # 4.5) Fleet-wide repeat stop-out symbol shield during one-way crowding / squeeze
    # Group by distinct order ID per bot & require >= 2 distinct bots so single-bot partial fills don't lock all 10 bots.
    sym_loss_hits: Dict[str, List[Tuple[str, float]]] = {}
    for (obid, osym, _oid), opnl in sym_loss_orders.items():
        sym_loss_hits.setdefault(osym, []).append((obid, opnl))
    repeat_losers = [
        s for s, hits in sym_loss_hits.items()
        if len({b for b, _ in hits}) >= 2 and sum(p for _, p in hits) <= -0.10
    ]
    shielded_syms: List[str] = []
    if repeat_losers:
        cd_until_dt = dt.datetime.now() + dt.timedelta(hours=2)
        fg_path = os.path.join(BASE_8888, "data", "fleet_guard_state.json")
        fg_obj = _load_json(fg_path, {}) or {}
        fg_rep = fg_obj.get("blocked_repeat_symbols")
        if not isinstance(fg_rep, dict):
            fg_rep = {}
        fg_rep = {k: float(v) for k, v in fg_rep.items() if float(v or 0.0) > now_ts}
        fg_changed = False
        for bid, _info in worst_ranked:
            bdir = os.path.join(BASE_PROJECT, bid)
            st_p = os.path.join(bdir, "data", "stats.json")
            ap_p = os.path.join(bdir, "data", "active_positions.json")
            if not os.path.exists(st_p):
                continue
            held_syms = set((_load_json(ap_p, {}) or {}).keys()) if os.path.exists(ap_p) else set()
            st_obj = _load_json(st_p, {}) or {}
            cd_map = st_obj.get("symbol_cooldown_until")
            if not isinstance(cd_map, dict):
                cd_map = {}
            m79_map = st_obj.get("m79_shield_until")
            if not isinstance(m79_map, dict):
                m79_map = {}
            m79_recent = st_obj.get("m79_recent_shield_ts")
            if not isinstance(m79_recent, dict):
                m79_recent = {}
            now_dt_cur = dt.datetime.now()
            m79_map = {
                k: v for k, v in m79_map.items()
                if k in cd_map and dt.datetime.fromisoformat(str(v).split("+")[0]) > now_dt_cur
            } if m79_map else {}
            m79_recent = {
                k: float(v) for k, v in m79_recent.items()
                if (now_ts - float(v)) < 21600
            } if m79_recent else {}
            changed_cd = False
            for rsym in repeat_losers:
                if rsym in held_syms:
                    continue
                # Prevent rolling 30m extensions on the same 8h stop-out events (1x 2h shield per 6h)
                if rsym in m79_map or (rsym in m79_recent and (now_ts - float(m79_recent[rsym])) < 21600):
                    continue
                cur_iso = cd_map.get(rsym)
                cur_dt = None
                if cur_iso:
                    try:
                        cur_dt = dt.datetime.fromisoformat(str(cur_iso).split("+")[0])
                    except Exception:
                        cur_dt = None
                if cur_dt is None or cur_dt <= now_dt_cur:
                    iso_str = cd_until_dt.isoformat()
                    cd_map[rsym] = iso_str
                    m79_map[rsym] = iso_str
                    m79_recent[rsym] = now_ts
                    changed_cd = True
                    short_sym = rsym.split("/")[0]
                    if short_sym not in shielded_syms:
                        shielded_syms.append(short_sym)
                if float(fg_rep.get(rsym) or 0.0) <= now_ts and not (rsym in m79_recent and (now_ts - float(m79_recent[rsym])) < 21600):
                    fg_rep[rsym] = round(now_ts + 7200.0, 2)
                    fg_changed = True
            if changed_cd:
                st_obj["symbol_cooldown_until"] = cd_map
                st_obj["m79_shield_until"] = m79_map
                st_obj["m79_recent_shield_ts"] = m79_recent
                _atomic_write_json(st_p, st_obj)
        if fg_changed:
            fg_obj["blocked_repeat_symbols"] = fg_rep
            _atomic_write_json(fg_path, fg_obj)
        if shielded_syms:
            applied_bots.append(f"다중손절심볼 2h차단({','.join(shielded_syms)})")

    top_drop_str = ", ".join(f"{b}({d['diff_pct']:+.2f}%/${d['diff_usd']:+.2f})" for b, d in worst_ranked[:4] if d["diff_pct"] < -0.5)
    realized_str = ", ".join(x[1] for x in realized_hits[:3]) or "없음"
    dir_str = f"{dom_side} {dom_pct:.0f}% ({tot_open}포지션)" + (f" · 중복종목[{', '.join(dup_syms[:3])}]" if dup_syms else "")
    act_summary = " | ".join(applied_bots) if applied_bots else "쿨다운/기강화 완료(감시 유지)"

    # Re-escalate immediately when drawdown worsens >= 0.5%p, crosses -2.0%, or >=2 new stop-outs arrive
    dd_prev = _load_json(dd_state_path, {}) or {}
    prev_alert_ts = _safe_float(dd_prev.get("last_alert_ts"), 0.0)
    prev_drop_pct = _safe_float(dd_prev.get("last_drop_pct"), 0.0)
    prev_loss_cnt = int(_safe_float(dd_prev.get("realized_loss_count"), 0))
    worsened = bool(
        prev_alert_ts > 0
        and (now_ts - prev_alert_ts) >= 900
        and (
            fleet_drop_pct <= prev_drop_pct - 0.50
            or (prev_drop_pct > -2.0 >= fleet_drop_pct)
            or len(realized_hits) >= prev_loss_cnt + 2
        )
    )
    alert_cd = 0 if worsened else 21600
    sev = "CRITICAL" if fleet_drop_pct <= -2.5 or worst_bot_drop_pct <= -5.0 else "WARN"
    tag = "심화" if worsened else "감지"
    title = f"M79 단기 {window_hours:.0f}h 자산 급락 {tag} ({fleet_drop_pct:+.2f}%, {fleet_drop_usd:+.2f}$)"
    details = (
        f"고점(${fleet_peak_val:.2f}, {fleet_peak_ts[11:16]})→현재(${fleet_cur_val:.2f}) | "
        f"하락 기여: {top_drop_str} | 손절청산: {realized_str} | 방향쏠림: {dir_str}"
    )
    record_proactive_alert(
        "8888",
        "sudden_drawdown_8h",
        sev,
        title,
        details,
        recommendation=f"R58 자율 방어 조치: {act_summary}",
        cooldown_sec=alert_cd,
        escalation_sec=10800,
        notify_discord=True,
    )
    if prev_alert_ts == 0.0 or worsened or (now_ts - prev_alert_ts) >= 21600:
        _atomic_write_json(
            dd_state_path,
            {
                "last_alert_ts": now_ts,
                "last_drop_pct": round(fleet_drop_pct, 2),
                "last_worst_bot_pct": round(worst_bot_drop_pct, 2),
                "realized_loss_count": len(realized_hits),
                "updated": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            },
        )
    return {
        "triggered": True,
        "worsened": worsened,
        "fleet_drop_pct": round(fleet_drop_pct, 2),
        "fleet_drop_usd": round(fleet_drop_usd, 2),
        "worst_bot_drop_pct": round(worst_bot_drop_pct, 2),
        "shielded_syms": shielded_syms,
        "applied_bots": applied_bots,
    }
