#!/usr/bin/env python3
"""
8888 Hourly Autonomous Integrity & Risk Self-Healer (`hourly_self_audit.py`).

Runs hourly both via:
  1) 24/7 `watchdog_profitability.py` (`cycle % 12 == 0`, every 60 min)
  2) Antigravity standing hourly daemon cron (`0 * * * *`)
Detects & auto-heals regression breaks, stale watchdogs, stale bot code on flat bots,
pending_restarts backlog, scorecard drift, 2h equity drops, and M80 intraday pivots.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

BASE_8888 = os.path.dirname(os.path.abspath(__file__))
BASE_PROJECT = os.path.dirname(BASE_8888)
if BASE_8888 not in sys.path:
    sys.path.insert(0, BASE_8888)

from core import auto_remediator, autonomous_auditor, fleet_guard, portfolio_risk_auditor
import tests_watchdog_contracts

ACTIVE_BOTS = ["8401", "8402", "8403", "8404", "8405", "8406", "8407", "8408", "8409", "8410"]
PY314 = "/opt/homebrew/Cellar/python@3.14/3.14.6/Frameworks/Python.framework/Versions/3.14/Resources/Python.app/Contents/MacOS/Python"
LOG_PATH = os.path.join(BASE_8888, "hourly_self_audit.log")


def _append_log(line: str) -> None:
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line.rstrip() + "\n")
    except Exception:
        pass


def _notify_discord(msg: str) -> None:
    try:
        from watchdog_common import _send_discord
        _send_discord(msg)
    except Exception:
        pass


def run_hourly_cycle(auto_heal: bool = True, notify_on_action: bool = True) -> dict:
    now_dt = datetime.now()
    now_s = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    issues = []
    healed = []
    notes = []

    # 1. Watchdog regression contract suite
    try:
        tests_watchdog_contracts.run_all()
        _cnt = sum(1 for k, v in vars(tests_watchdog_contracts).items() if k.startswith("test_") and callable(v))
        notes.append(f"contracts={_cnt}/{_cnt} PASS")
    except Exception as e:
        issues.append(f"contracts_fail:{e}")

    # 2. Refresh M80 intraday pivot + fleet_guard_state.json
    prev_fg = {}
    if os.path.exists(fleet_guard.STATE_PATH):
        try:
            prev_fg = json.load(open(fleet_guard.STATE_PATH, encoding="utf-8"))
        except Exception:
            prev_fg = {}
    prev_reg = str(prev_fg.get("intraday_regime") or "NORMAL")
    fg = {}
    try:
        fg = fleet_guard.refresh_fleet_guard_state()
        cur_reg = str(fg.get("intraday_regime") or "NORMAL")
        notes.append(
            f"M80={cur_reg}(BTC_1h={fg.get('btc_ret_1h_pct', 0):+.2f}%,4h={fg.get('btc_ret_4h_pct', 0):+.2f}%,"
            f"L={len(fg['open_side_bots']['long'])},S={len(fg['open_side_bots']['short'])})"
        )
        if auto_heal and cur_reg != prev_reg and cur_reg in ("SURGE_BULL", "CRASH_BEAR"):
            r1h = float(fg.get("btc_ret_1h_pct") or 0.0)
            t_acts = auto_remediator._protect_live_counter_positions_on_squeeze(ACTIVE_BOTS, r1h if abs(r1h) >= 2.0 else (2.0 if cur_reg == "SURGE_BULL" else -2.0))
            healed.append(f"M80 피벗({prev_reg}→{cur_reg})" + (f" + {','.join(t_acts)}" if t_acts else ""))
    except Exception as e:
        issues.append(f"fleet_guard_err:{e}")

    # 3. Check & auto-heal 4 watchdog daemon heartbeats
    hb_path = os.path.join(BASE_8888, "data", "watchdog_heartbeat.json")
    py_bin = PY314 if os.path.exists(PY314) else sys.executable
    try:
        hb = json.load(open(hb_path, encoding="utf-8")).get("heartbeats") or {}
        now = time.time()
        for role, lim in (("watchdog_entry", 300), ("watchdog_position", 180), ("watchdog_exit", 180), ("watchdog_profitability", 900)):
            age = now - float((hb.get(role) or {}).get("ts") or 0)
            if age > lim:
                if auto_heal:
                    script_p = os.path.join(BASE_8888, f"{role}.py")
                    log_p = os.path.join(BASE_8888, f"{role}.log")
                    if os.path.exists(script_p):
                        subprocess.run(["pkill", "-f", f"{role}\\.py"], check=False)
                        time.sleep(1)
                        with open(log_p, "a", encoding="utf-8") as lf:
                            subprocess.Popen([py_bin, script_p], cwd=BASE_8888, stdin=subprocess.DEVNULL, stdout=lf, stderr=lf, start_new_session=True)
                        healed.append(f"데몬 자동재기동({role}, stale={int(age)}s)")
                else:
                    issues.append(f"stale_hb:{role}({int(age)}s)")
    except Exception as e:
        issues.append(f"hb_read_err:{e}")

    # 4. Flush any pending delayed bot restarts if positions are now flat
    if auto_heal:
        try:
            flushed = auto_remediator.flush_pending_restarts(ACTIVE_BOTS)
            for item in flushed:
                healed.append(f"지연재기동 반영({item['bot_id']}:{item['playbook']})")
        except Exception as e:
            issues.append(f"flush_pending_err:{e}")

    # 5. Check dead bots (instant revive) & flat bots for stale code sync
    if auto_heal:
        for bid in ACTIVE_BOTS:
            cwd = os.path.join(BASE_PROJECT, bid)
            if os.path.exists(os.path.join(cwd, ".stopped")):
                continue
            try:
                bot_up = subprocess.run(["pgrep", "-f", os.path.join(cwd, "bot.py")], capture_output=True).returncode == 0
                if not bot_up:
                    ok, det = auto_remediator.bot_restart_locked(
                        bid, cwd, source="hourly_self_audit", reason="1h 자가점검 중단봇 즉시복구", cooldown_sec=0
                    )
                    if ok:
                        healed.append(f"중단봇 즉시복구({bid})")
                    continue
                stale, s_rsn = autonomous_auditor.check_stale_code_sync(int(bid), cwd)
                if stale and not auto_remediator._should_hold_restart_for_positions(cwd):
                    ok, det = auto_remediator.bot_restart_locked(
                        bid, cwd, source="hourly_self_audit", reason=f"1h 자가점검 스탈코드 반영({s_rsn[:40]})", cooldown_sec=300
                    )
                    if ok:
                        healed.append(f"스탈코드 안전재기동({bid})")
            except Exception:
                pass

    # 6. Check recent 2h asset drop (-1.25%+) and ensure M79 attribution ran
    try:
        ah = json.load(open(os.path.join(BASE_8888, "asset_history.json"), encoding="utf-8"))
        cut_2h = (now_dt - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")
        pts_2h = [float(x.get("v") or 0.0) for x in ah if isinstance(x, dict) and str(x.get("ts") or "") >= cut_2h and float(x.get("v") or 0.0) > 0]
        if len(pts_2h) >= 2:
            pk_2h = max(pts_2h)
            cur_2h = pts_2h[-1]
            dp_2h = ((cur_2h - pk_2h) / pk_2h) * 100.0 if pk_2h > 0 else 0.0
            notes.append(f"2h_dd={dp_2h:+.2f}%")
            if auto_heal and dp_2h <= -1.25:
                m79_2h = auto_remediator.audit_and_remediate_sudden_drawdown(ACTIVE_BOTS, window_hours=2.0)
                if m79_2h.get("applied_bots"):
                    healed.append(f"2h 급락({dp_2h:+.2f}%) 방어조치({len(m79_2h['applied_bots'])}건)")
    except Exception as e:
        issues.append(f"2h_dd_err:{e}")

    # 7. Scorecard domain check & auto-recompute if process_and_sync_30 < 24
    sc_path = os.path.join(BASE_8888, "data", "watchdog_scorecard.json")
    sc = json.load(open(sc_path, encoding="utf-8")) if os.path.exists(sc_path) else {}
    proc_s = (sc.get("breakdown") or {}).get("process_and_sync_30", 30)
    if auto_heal and proc_s < 24:
        try:
            rep = portfolio_risk_auditor.run_portfolio_risk_audit([int(b) for b in ACTIVE_BOTS], send_daily_briefing=False)
            sc = rep.get("scorecard") or sc
            healed.append(f"스코어카드 재산출(proc={sc.get('breakdown', {}).get('process_and_sync_30')}/30)")
        except Exception as e:
            issues.append(f"scorecard_recompute_err:{e}")

    # 8. Collect live trading activity separately from operational integrity score
    act_str = "pos=?/10"
    try:
        act = portfolio_risk_auditor.collect_fleet_activity([int(b) for b in ACTIVE_BOTS], now_dt=now_dt)
        pos_cnt = int(act.get("open_bots") or 0)
        tot_ord = int(act.get("since_orders") or 0)
        tot_pnl = float(act.get("net_pnl_usdt") or 0.0)
        max_idle = float(act.get("max_idle_h") or 0.0)
        act_str = f"pos={pos_cnt}/10 trades={tot_ord} pnl={tot_pnl:+.2f}U idle={max_idle:.1f}h"
        if pos_cnt == 0 and tot_ord == 0 and max_idle >= 12.0:
            act_str += " [무체결_저활동]"
    except Exception:
        pass
    notes.append(act_str)

    # 8b. Live 8888 /api/status ROI & exchange_pnl 10-bot parity audit (catches frozen 0.00% ROI / stale cache)
    _rp_issues, _rp_healed, _rp_note = audit_live_dashboard_roi_parity(auto_heal=auto_heal)
    issues.extend(_rp_issues)
    healed.extend(_rp_healed)
    if _rp_note:
        notes.append(_rp_note)

    # 9. Final verify_all.py 10/10 check
    r = subprocess.run([sys.executable, os.path.join(BASE_8888, "verify_all.py")], capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or "100% PASS" not in r.stdout:
        issues.append(f"verify_all_fail:rc={r.returncode}")
    else:
        notes.append("verify_all=10/10 PASS")

    summary_line = (
        f"[{now_s}] HOURLY_AUDIT issues={len(issues)} healed={len(healed)} "
        f"integrity={sc.get('score')}({sc.get('grade')}) | {' | '.join(notes)}"
        + (f" | HEALED: {'; '.join(healed)}" if healed else "")
        + (f" | ISSUES: {'; '.join(issues)}" if issues else "")
    )
    print(summary_line)
    _append_log(summary_line)
    if notify_on_action and (healed or issues):
        _notify_discord(
            f"🛡️ **[1시간 정기 자가점검·자율치유 보고 — {now_s}]**\n"
            f"• 시스템 무결성: integrity={sc.get('score')}/100 ({sc.get('grade')}) · 실거래: {act_str}\n"
            f"• 상세 점검: {' | '.join(notes)}\n"
            + (f"• 자동 조치({len(healed)}건): {'; '.join(healed)}\n" if healed else "")
            + (f"• 잔여 경고({len(issues)}건): {'; '.join(issues)}" if issues else "")
        )
    return {"issues": issues, "healed": healed, "notes": notes, "score": sc.get("score"), "activity": act_str}


def audit_live_dashboard_roi_parity(auto_heal: bool = True, http_timeout: float = 8.0, status_payload: dict = None):
    """Verify all 10 bots in 8888 /api/status and exchange_pnl_cache.json show true live ROI without frozen 0% drift."""
    import urllib.request
    import exchange_pnl

    issues = []
    healed = []
    stale_pnl_bots = []
    mismatch_bots = []
    now = time.time()

    # A. Check exchange_pnl coverage & cache freshness across all 10 bots
    cache_path = os.path.join(BASE_8888, "data", "exchange_pnl_cache.json")
    cache_doc = {}
    if os.path.exists(cache_path):
        try:
            cache_doc = json.load(open(cache_path, encoding="utf-8"))
        except Exception:
            cache_doc = {}

    for bid in ACTIVE_BOTS:
        if bid not in exchange_pnl.VENUE:
            issues.append(f"exchange_pnl_missing_venue:{bid}")
            continue
        rec_wrap = cache_doc.get(bid) if isinstance(cache_doc, dict) else None
        rec = (rec_wrap or {}).get("data") if isinstance(rec_wrap, dict) else None
        ts_val = float((rec_wrap or {}).get("ts") or 0.0) if isinstance(rec_wrap, dict) else 0.0
        ps_cur = ""
        try:
            st_p = os.path.join(BASE_PROJECT, bid, "data", "stats.json")
            if os.path.exists(st_p):
                ps_cur = str(json.load(open(st_p, encoding="utf-8")).get("perf_start_time") or "")[:19]
        except Exception:
            pass
        ps_rec = str((rec or {}).get("ps") or "")[:19]
        if (not rec) or (now - ts_val > 1800.0) or (ps_cur and ps_rec and ps_cur != ps_rec):
            stale_pnl_bots.append(bid)

    if stale_pnl_bots:
        if auto_heal and status_payload is None:
            refreshed = []
            for bid in stale_pnl_bots:
                try:
                    if exchange_pnl.get(bid, max_age=0) is not None:
                        refreshed.append(bid)
                except Exception:
                    pass
            if refreshed:
                healed.append(f"exchange_pnl 캐시 갱신({','.join(refreshed)})")
            rem = [b for b in stale_pnl_bots if b not in refreshed]
            if rem:
                issues.append(f"exchange_pnl_stale:{','.join(rem)}")
        else:
            issues.append(f"exchange_pnl_stale:{','.join(stale_pnl_bots)}")

    # B. Check live 8888 /api/status ROI parity against real ex_balance - seed
    if status_payload is None:
        try:
            with urllib.request.urlopen("http://127.0.0.1:8888/api/status", timeout=http_timeout) as resp:
                status_payload = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            if auto_heal:
                try:
                    py_bin = PY314 if os.path.exists(PY314) else sys.executable
                    app_p = os.path.join(BASE_8888, "app.py")
                    log_p = os.path.join(BASE_8888, "app.log")
                    subprocess.run(["pkill", "-f", "/Users/l/project/8888/app\\.py"], check=False)
                    time.sleep(1)
                    with open(log_p, "a", encoding="utf-8") as lf:
                        subprocess.Popen([py_bin, app_p], cwd=BASE_8888, stdin=subprocess.DEVNULL, stdout=lf, stderr=lf, start_new_session=True)
                    healed.append("8888 관제서버 자동재기동")
                except Exception as rexc:
                    issues.append(f"8888_api_down:{e}|{rexc}")
            else:
                issues.append(f"8888_api_down:{e}")
            return issues, healed, "roi_parity=ERR"

    bots = status_payload.get("bots") or []
    summary = status_payload.get("summary") or {}
    checked = 0
    for b in bots:
        bid = str(b.get("name") or "")
        if bid not in ACTIVE_BOTS:
            continue
        if not b.get("ex_ok") or b.get("ex_stale") or b.get("ex_balance") is None:
            continue
        bal = float(b.get("ex_balance") or 0.0)
        seed = float(b.get("seed") or 0.0)
        if bal <= 0 or seed <= 0:
            continue
        checked += 1
        days_eff = max(float(b.get("days") or 1.0), 1.0)
        exp_delta = round(bal - seed, 4)
        exp_cum = round(exp_delta / seed * 100.0, 2)
        exp_daily = round(exp_cum / days_eff, 2)
        got_delta = b.get("cum_delta")
        got_cum = b.get("cum_ret")
        got_daily = b.get("daily_ret")
        frozen_zero = abs(bal - seed) >= 0.03 and (got_cum == 0 or got_daily == 0)
        drift = (
            got_delta is None or got_cum is None or got_daily is None
            or abs(float(got_delta) - exp_delta) > 0.05
            or abs(float(got_cum) - exp_cum) > 0.50
            or abs(float(got_daily) - exp_daily) > 0.50
        )
        if frozen_zero or drift:
            mismatch_bots.append(f"{bid}(bal={bal:.2f},seed={seed:.2f},got={got_cum}%/{got_daily}% vs exp={exp_cum}%/{exp_daily}%)")

    # C. Check summary weighted daily_ret consistency
    valid_b = [b for b in bots if b.get("daily_ret") is not None and float(b.get("seed") or 0) > 0]
    if valid_b and summary.get("daily_ret") is not None:
        tot_s = sum(float(b["seed"]) for b in valid_b)
        exp_sum_daily = round(sum(float(b["daily_ret"]) * float(b["seed"]) for b in valid_b) / tot_s, 2) if tot_s > 0 else 0.0
        if abs(float(summary["daily_ret"]) - exp_sum_daily) > 0.15:
            mismatch_bots.append(f"SUMMARY(got={summary['daily_ret']}% vs exp={exp_sum_daily}%)")

    if mismatch_bots:
        issues.append(f"roi_parity_mismatch:{'; '.join(mismatch_bots[:4])}")
        if auto_heal and status_payload is not None:
            try:
                auto_remediator.record_proactive_alert(
                    "8888",
                    "roi_parity_mismatch",
                    "CRITICAL",
                    "대시보드 누적·일평균 수익률 정합성 불일치 감지",
                    "; ".join(mismatch_bots[:5]),
                    "exchange_pnl 및 app.py EX_CACHE 동기화 점검 필요",
                    cooldown_sec=900,
                    notify_discord=True,
                )
            except Exception:
                pass
    else:
        try:
            auto_remediator.clear_proactive_alert("8888", "roi_parity_mismatch")
        except Exception:
            pass

    note = f"roi_parity={checked}/{len(ACTIVE_BOTS)} OK" if not mismatch_bots else f"roi_parity=FAIL({len(mismatch_bots)})"
    return issues, healed, note


def main():
    parser = argparse.ArgumentParser(description="8888 Hourly Self-Audit & Auto-Heal")
    parser.add_argument("--no-heal", action="store_true", help="Check only without modifying live state")
    parser.add_argument("--notify", action="store_true", help="Force Discord notification even if nothing healed")
    args = parser.parse_args()
    res = run_hourly_cycle(auto_heal=not args.no_heal, notify_on_action=True)
    if args.notify and not res["healed"] and not res["issues"]:
        _notify_discord(f"✅ **[1시간 정기 자가점검]** {' | '.join(res['notes'])} | integrity={res['score']}/100")
    if res["issues"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
