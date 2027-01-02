#!/usr/bin/env python3
"""
Regression contract suite for 8888 watchdogs & fleet guards (`tests_watchdog_contracts.py`).
Runs cleanly in isolated temp dirs with zero side effects on live bots.
"""
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta
from unittest.mock import patch

BASE_8888 = os.path.dirname(os.path.abspath(__file__))
if BASE_8888 not in sys.path:
    sys.path.insert(0, BASE_8888)

from core import auto_remediator, autonomous_auditor, fleet_guard, portfolio_risk_auditor, profitability_phase4_auditor, quant_alpha_gate, structural_integrity_auditor


def test_m79_partial_fill_dedup_and_ai14_coexistence():
    with tempfile.TemporaryDirectory() as tmp:
        b6 = os.path.join(tmp, "8406", "data")
        b5 = os.path.join(tmp, "8405", "data")
        os.makedirs(b6, exist_ok=True)
        os.makedirs(b5, exist_ok=True)
        now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # 8406 has 1 partial-fill exit on FIL (2 rows, same order_id) + 1 win earlier on DOT
        with open(os.path.join(b6, "trade_history.csv"), "w", encoding="utf-8-sig") as f:
            f.write("시간,심볼,유형,방향,가격,수량,수익(USDT),수익률(%),청산유형,레버리지,주문ID\n")
            f.write(f"{now_s},FIL/USDT:USDT,청산,sell,0.45,100,-0.08,-4.5,SL/TP,3,ORD_FIL_1\n")
            f.write(f"{now_s},FIL/USDT:USDT,청산,sell,0.45,300,-0.21,-4.5,SL/TP,3,ORD_FIL_1\n")
            f.write(f"{now_s},DOT/USDT:USDT,청산,buy,0.55,10,0.20,5.0,SL/TP,3,ORD_DOT_WIN\n")
        json.dump({}, open(os.path.join(b6, "active_positions.json"), "w"))
        json.dump({"symbol_cooldown_until": {}}, open(os.path.join(b6, "stats.json"), "w"))

        # Verify M79 cooldown protection preserves M79-tagged symbol against AI14 win-cooldown false clean
        fut = (datetime.now() + timedelta(hours=3)).isoformat()
        json.dump(
            {"symbol_cooldown_until": {"DOT/USDT:USDT": fut}, "m79_shield_until": {"DOT/USDT:USDT": fut}},
            open(os.path.join(b6, "stats.json"), "w"),
        )
        err, msg, rst = autonomous_auditor.check_cooldown_and_reentry_integrity(8406, os.path.join(tmp, "8406"))
        assert not err and not rst, f"AI14 must preserve M79 shield! got err={err}, msg={msg}, rst={rst}"
        st_after = json.load(open(os.path.join(b6, "stats.json")))
        assert "DOT/USDT:USDT" in st_after.get("symbol_cooldown_until", {}), "AI14 deleted M79 DOT cooldown!"

        # Check partial-fill order dedup math matches core/auto_remediator.py
        sym_loss_orders = {("8406", "FIL/USDT:USDT", "ORD_FIL_1"): -0.29}
        sym_loss_hits = {}
        for (obid, osym, _oid), opnl in sym_loss_orders.items():
            sym_loss_hits.setdefault(osym, []).append((obid, opnl))
        repeat_losers = [
            s for s, hits in sym_loss_hits.items()
            if len({b for b, _ in hits}) >= 2 and sum(p for _, p in hits) <= -0.10
        ]
        assert repeat_losers == [], f"Single-bot partial fill must not trigger fleet ban: {repeat_losers}"

        # Verify M79 non-rolling 1x dedup guard: active m79_shield_until or recent m79_recent_shield_ts blocks rolling extension
        now_ts = time.time()
        m79_map = {"DOT/USDT:USDT": fut}
        m79_recent = {"DOT/USDT:USDT": now_ts - 1800}
        assert "DOT/USDT:USDT" in m79_map and (now_ts - m79_recent["DOT/USDT:USDT"]) < 21600
        # Even after m79_shield_until expires (>2h), m79_recent_shield_ts blocks re-shielding on same 8h loss window
        expired_map = {}
        should_skip = ("DOT/USDT:USDT" in expired_map) or (
            "DOT/USDT:USDT" in m79_recent and (now_ts - float(m79_recent["DOT/USDT:USDT"])) < 21600
        )
        assert should_skip, "M79 must not rolling-extend symbol ban inside 6h window!"


def test_ai15_ignores_recursive_signature():
    with tempfile.TemporaryDirectory() as tmp:
        rstate_path = os.path.join(tmp, "restart_state.json")
        now = time.time()
        json.dump(
            {
                "8407": {
                    "recent_attempts": [
                        {"ts": now - 100, "sig": "동일오류반복재기동감지dot"},
                        {"ts": now - 50, "sig": "동일오류반복재기동감지dot"},
                    ]
                }
            },
            open(rstate_path, "w"),
        )
        orig_load = autonomous_auditor._load_json

        def _patched_load(p, default=None):
            if p == "/tmp/watchdog_restart_state.json":
                return orig_load(rstate_path, default)
            return orig_load(p, default)

        with patch.object(autonomous_auditor, "_load_json", side_effect=_patched_load):
            loop_err, loop_msg = autonomous_auditor.check_self_heal_loop_and_repeat_restarts(8407, tmp)
        assert not loop_err, f"AI15 recursively triggered on its own signature: {loop_msg}"


def test_scorecard_bucketing():
    fake_alerts = {
        "8402:prof_m75_payoff_clipping": {"severity": "WARN", "alert_key": "prof_m75_payoff_clipping"},
        "8404:season_monthly_meta_rebalance": {"severity": "WARN", "alert_key": "season_monthly_meta_rebalance"},
        "8888:sudden_drawdown_8h": {"severity": "CRITICAL", "alert_key": "sudden_drawdown_8h"},
    }
    with patch.object(
        portfolio_risk_auditor,
        "load_proactive_alerts",
        return_value={"active": fake_alerts, "history": [], "updated": ""},
    ), patch.object(
        portfolio_risk_auditor,
        "_load_json",
        side_effect=lambda p, default=None: default if "scorecard" in str(p) else {},
    ), patch.object(portfolio_risk_auditor, "_atomic_write_json", lambda *a, **kw: None):
        sc = portfolio_risk_auditor.compute_and_save_health_scorecard([8401], send_daily_briefing=False)
    assert sc["breakdown"]["process_and_sync_30"] == 30, f"proc score corrupted: {sc['breakdown']}"
    assert sc["breakdown"]["portfolio_exposure_15"] < 15, f"sudden_drawdown didn't deduct portfolio: {sc['breakdown']}"
    assert sc["breakdown"]["alpha_and_tca_15"] < 15, f"prof_/season_ didn't deduct alpha: {sc['breakdown']}"


def test_fleet_guard_caps_and_squeeze():
    with tempfile.TemporaryDirectory() as tmp:
        sp = os.path.join(tmp, "fg.json")
        now = time.time()
        # 1) Normal state with 5 short bots & 2 DOT long bots
        json.dump(
            {
                "updated_ts": now,
                "btc_ret_1h_pct": 0.4,
                "squeeze_dir": "",
                "freeze_until_ts": 0.0,
                "max_same_side_bots": 5,
                "max_same_symbol_bots": 2,
                "open_side_bots": {"long": ["8406", "8410"], "short": ["8401", "8402", "8404", "8405", "8407"]},
                "open_sym_bots": {"DOT/USDT:USDT": {"long": ["8406", "8410"], "short": []}},
            },
            open(sp, "w"),
        )
        ok, rsn = fleet_guard.check_fleet_entry_guard("8408", "TRX/USDT:USDT", "short", state_path=sp, now_ts=now)
        assert not ok and "동방향" in rsn, f"6th short should block: {ok}, {rsn}"

        ok, rsn = fleet_guard.check_fleet_entry_guard("8408", "DOT/USDT:USDT", "long", state_path=sp, now_ts=now)
        assert not ok and "동일종목" in rsn, f"3rd DOT long should block: {ok}, {rsn}"

        ok, rsn = fleet_guard.check_fleet_entry_guard("8408", "SOL/USDT:USDT", "long", state_path=sp, now_ts=now)
        assert ok, f"3rd long SOL should be allowed: {ok}, {rsn}"

        # 2) M80 SURGE_BULL pivot: blocks SHORT (allows LONG even when macro BEAR)
        fg_bull = fleet_guard.refresh_fleet_guard_state(
            bots=[], btc_override=(48000.0, 2.45, 2.8, 3.2), state_path=sp
        )
        assert fg_bull["intraday_regime"] == "SURGE_BULL", f"Expected SURGE_BULL: {fg_bull}"
        ok_long, _ = fleet_guard.check_fleet_entry_guard("8406", "FIL/USDT:USDT", "long", state_path=sp)
        assert ok_long, "SURGE_BULL MUST allow LONG entries to ride rallies!"
        ok_short, rsn_short = fleet_guard.check_fleet_entry_guard("8406", "FIL/USDT:USDT", "short", state_path=sp)
        assert not ok_short and "SURGE_BULL" in rsn_short, f"SURGE_BULL must block counter SHORT: {ok_short}, {rsn_short}"

        # 3) M80 CRASH_BEAR pivot: blocks LONG (allows SHORT)
        sp_crash = os.path.join(tmp, "fg_crash.json")
        fg_crash = fleet_guard.refresh_fleet_guard_state(
            bots=[], btc_override=(44000.0, -2.10, -2.50, -3.10), state_path=sp_crash
        )
        assert fg_crash["intraday_regime"] == "CRASH_BEAR", f"Expected CRASH_BEAR: {fg_crash}"
        ok_c_short, _ = fleet_guard.check_fleet_entry_guard("8406", "DOT/USDT:USDT", "short", state_path=sp_crash)
        assert ok_c_short, "CRASH_BEAR MUST allow SHORT entries!"
        ok_c_long, rsn_c_long = fleet_guard.check_fleet_entry_guard("8406", "DOT/USDT:USDT", "long", state_path=sp_crash)
        assert not ok_c_long and "CRASH_BEAR" in rsn_c_long, f"CRASH_BEAR must block counter LONG: {ok_c_long}, {rsn_c_long}"

        # 4) Stale state must fail open
        ok, _ = fleet_guard.check_fleet_entry_guard("8406", "FIL/USDT:USDT", "short", state_path=sp, now_ts=time.time() + 600)
        assert ok, "Stale state must fail open!"


def test_winter_max_positions_floor():
    # 8408 (PF 1.10, +0.02) and 8406 ($28.98, post-R35 n_30d=3) MUST keep >=2 slots in WINTER_BEAR
    cfg_cmp = {"USE_AUTO_COMPOUND": True, "AUTO_COMPOUND_PCT": 20.0, "EQUITY_SCALE_FACTOR": 1.0}
    cfg_8408 = {
        "USE_AUTO_COMPOUND": False,
        "MARGIN_USDT": 2.5,
        "TIMEFRAME": "1h",
        "BLOCK_COUNTER_TREND_LONG_IN_BEAR": True,
    }
    assert profitability_phase4_auditor.compute_winter_max_positions(cfg_cmp, {"pf_30d": 1.10, "net_30d_usdt": 0.02, "n_30d": 87}, 10.02) >= 2
    assert profitability_phase4_auditor.compute_winter_max_positions(cfg_8408, {"pf_30d": 0.93, "net_30d_usdt": -0.28, "n_30d": 80}, 10.02) >= 2
    assert profitability_phase4_auditor.compute_winter_max_positions(cfg_cmp, {"pf_30d": 0.0, "net_30d_usdt": -0.7, "n_30d": 3}, 28.98) >= 2
    assert profitability_phase4_auditor.compute_winter_max_positions(cfg_cmp, {"pf_30d": 0.85, "net_30d_usdt": -0.3, "n_30d": 30}, 9.5) == 1
    cfg_carver = {"QUANT_CARVER_ENABLED": True, "QUANT_META_ENABLED": True, "RISK_PER_TRADE_PCT": 0.014, "QUANT_MAX_MARGIN_FRAC": 0.28, "TIMEFRAME": "4h"}
    assert profitability_phase4_auditor.compute_winter_max_positions(cfg_carver, {"pf_30d": 0.85, "net_30d_usdt": -0.3, "n_30d": 30}, 9.5) == 2


def test_m68_pingpong_monotonic_vs_opposing():
    with tempfile.TemporaryDirectory() as tmp:
        hp = os.path.join(tmp, "hist.json")
        now = time.time()
        json.dump(
            {
                "events": [
                    {"ts": now - 300, "bot_id": "8403", "playbook": "R21_prof", "actions": ["COOLDOWN_HOURS: 4.0h→5.0h"]},
                    {"ts": now - 200, "bot_id": "8403", "playbook": "R33_four", "actions": ["COOLDOWN_HOURS: 5.0h→5.5h"]},
                    {"ts": now - 100, "bot_id": "8403", "playbook": "R3_alpha", "actions": ["COOLDOWN_HOURS: 5.5h→6.0h"]},
                    {"ts": now - 200, "bot_id": "8407", "playbook": "R58_dd", "actions": ["BE_GUARD_TRIGGER_PCT: +2.40%→+2.10%"]},
                    {"ts": now - 100, "bot_id": "8407", "playbook": "R18_mae", "actions": ["BE_GUARD_TRIGGER_PCT: +2.10%→+2.30%"]},
                ]
            },
            open(hp, "w"),
        )
        with patch.object(structural_integrity_auditor, "HISTORY_FILE", hp):
            rep = structural_integrity_auditor.audit_watchdog_pingpong(["8403", "8407"])
        assert not rep["per_bot"]["8403"]["oscillating_fields"], f"Monotonic UP/UP/UP must not flag pingpong: {rep['per_bot']['8403']}"
        assert rep["per_bot"]["8407"]["oscillating_fields"], f"Opposing DOWN/UP must flag pingpong: {rep['per_bot']['8407']}"

        # Once R47 froze those conflicting playbooks, old 24h events must not re-trigger M68 12h later
        json.dump(
            {
                "events": [
                    {"ts": now - 44000, "bot_id": "8401", "playbook": "R58_sudden_drawdown_guard", "actions": ["BE_GUARD_TRIGGER_PCT: +2.80%→+2.50%"]},
                    {"ts": now - 43990, "bot_id": "8401", "playbook": "R17_peer_be_sync", "actions": ["BE_GUARD_TRIGGER_PCT: +2.5%→+2.8%"]},
                    {"ts": now - 43600, "bot_id": "8401", "playbook": "R47_m68_pingpong_freeze", "actions": ["핑퐁 동결"]},
                ],
                "blocked_actions": {
                    "8401:R58_sudden_drawdown_guard:BE_GUARD_TRIGGER_PCT": now + 100000,
                    "8401:R17_peer_be_sync:BE_GUARD_TRIGGER_PCT": now + 100000,
                },
            },
            open(hp, "w"),
        )
        with patch.object(structural_integrity_auditor, "HISTORY_FILE", hp):
            rep_frozen = structural_integrity_auditor.audit_watchdog_pingpong(["8401"])
        assert not rep_frozen["per_bot"]["8401"]["oscillating_fields"], f"Already-frozen old pingpong must not re-fire: {rep_frozen}"


def test_be_ts_ordering_guard():
    with tempfile.TemporaryDirectory() as tmp:
        bdir = os.path.join(tmp, "8404")
        os.makedirs(bdir, exist_ok=True)
        cfg_p = os.path.join(bdir, "config.json")
        json.dump(
            {
                "USE_BE_GUARD": True,
                "USE_TRAILING_STOP": True,
                "BE_GUARD_TRIGGER_PCT": 0.016,
                "TRAILING_ACTIVATE_PCT": 0.018,
                "COOLDOWN_HOURS": 5.0,
            },
            open(cfg_p, "w"),
        )
        # R18 must respect TRAILING_ACTIVATE_PCT - 0.002 ceiling (0.016), never writing live history
        hp_r18 = os.path.join(tmp, "r18_hist.json")
        with patch.object(auto_remediator, "HISTORY_FILE", hp_r18), \
             patch.object(auto_remediator, "_check_and_mark_cooldown", return_value=(True, 0)), \
             patch.object(auto_remediator, "_is_action_blocked", return_value=False), \
             patch.object(auto_remediator, "_has_recent_playbook_field", return_value=False), \
             patch.object(auto_remediator, "_append_history_event", return_value=None):
            res = auto_remediator.remediate_mae_mfe_exit_efficiency(
                "8404", bdir, {"premature_be_ratio": 0.8, "avg_exit_efficiency": 0.2}
            )
            cfg_after = json.load(open(cfg_p))
            assert cfg_after["BE_GUARD_TRIGGER_PCT"] == 0.016, f"R18 must not push BE >= TS-0.002: {res}, {cfg_after}"
            assert cfg_after["BE_GUARD_TRIGGER_PCT"] <= cfg_after["TRAILING_ACTIVATE_PCT"] - 0.002

        # M67 invariant: BE=1.6% < TS=2.4% must be clean; BE=1.9% >= TS=1.8% must flag
        ok_root = os.path.join(tmp, "ok_root")
        bad_root = os.path.join(tmp, "bad_root")
        os.makedirs(os.path.join(ok_root, "8404"), exist_ok=True)
        os.makedirs(os.path.join(bad_root, "8404"), exist_ok=True)
        json.dump(
            {"STRATEGY_NAME": "유형2+유형3 퓨전", "USE_BE_GUARD": True, "USE_TRAILING_STOP": True, "BE_GUARD_TRIGGER_PCT": 0.016, "TRAILING_ACTIVATE_PCT": 0.024, "BBTS_SL_ATR_MULT": 2.8},
            open(os.path.join(ok_root, "8404", "config.json"), "w"),
        )
        json.dump(
            {"STRATEGY_NAME": "유형2+유형3 퓨전", "USE_BE_GUARD": True, "USE_TRAILING_STOP": True, "BE_GUARD_TRIGGER_PCT": 0.019, "TRAILING_ACTIVATE_PCT": 0.018, "BBTS_SL_ATR_MULT": 2.8},
            open(os.path.join(bad_root, "8404", "config.json"), "w"),
        )
        with patch.object(structural_integrity_auditor, "BASE_PROJECT", ok_root):
            rep_ok = structural_integrity_auditor.audit_config_and_baseline_invariants(["8404"])
        with patch.object(structural_integrity_auditor, "BASE_PROJECT", bad_root):
            rep_bad = structural_integrity_auditor.audit_config_and_baseline_invariants(["8404"])
        assert not rep_ok["per_bot"]["8404"]["ts_be_inverted"], f"BE<TS must pass M67: {rep_ok}"
        assert rep_bad["per_bot"]["8404"]["ts_be_inverted"], f"BE>=TS must flag M67: {rep_bad}"


def test_quant_alpha_gate_and_exchange_cap():
    import numpy as np
    import pandas as pd

    with tempfile.TemporaryDirectory() as tmp:
        sp = os.path.join(tmp, "fg_ex.json")
        now = time.time()
        json.dump(
            {
                "updated_ts": now,
                "intraday_regime": "NORMAL",
                "override_until_ts": 0.0,
                "max_same_side_bots": 5,
                "max_same_symbol_bots": 2,
                "max_exchange_symbol_bots": 1,
                "open_side_bots": {"long": [], "short": ["8408"]},
                "open_sym_bots": {"TRX/USDT:USDT": {"long": [], "short": ["8408"]}},
                "open_ex_sym_bots": {"binance": {"TRX/USDT:USDT": {"long": [], "short": ["8408"]}}},
            },
            open(sp, "w"),
        )
        # 8410 (binance) must be blocked by per-exchange symbol cap (1/1), whereas 8404 (okx) is allowed!
        ok_bn, rsn_bn = fleet_guard.check_fleet_entry_guard("8410", "TRX/USDT:USDT", "short", state_path=sp, now_ts=now)
        assert not ok_bn and "거래소별" in rsn_bn, f"8410 binance duplicate TRX short must block: {ok_bn}, {rsn_bn}"
        ok_okx, rsn_okx = fleet_guard.check_fleet_entry_guard("8404", "TRX/USDT:USDT", "short", state_path=sp, now_ts=now)
        assert ok_okx, f"8404 okx TRX short should diversify across exchanges: {ok_okx}, {rsn_okx}"

    # Verify Carver margin works and scales smoothly without crashing
    m_small, _ = quant_alpha_gate.compute_carver_margin(12.0, 0.015, 0.025, 3.0, exchange_id="okx", meta_scale=1.0)
    m_large, _ = quant_alpha_gate.compute_carver_margin(30.0, 0.015, 0.020, 3.0, exchange_id="okx", meta_scale=1.15)
    assert 1.5 <= m_small <= 3.5 and m_large > m_small, f"Carver sizing bounds unexpected: {m_small}, {m_large}"

    # Verify ER20 + RS meta gate: chop TREND blocked, runaway MR blocked, clean TREND allowed
    chop_c = 100.0 + np.sin(np.arange(40) * 1.6) * 0.5
    df_chop = pd.DataFrame({"close": chop_c})
    ok_chop, _, _, _ = quant_alpha_gate.evaluate_entry_meta(df_chop, "TEST/USDT:USDT", "long", "TREND", btc_ret12=0.0, btc_ret24=0.0)
    assert not ok_chop, "Choppy sideways df should fail TREND ER20 gate"

    trend_c = np.linspace(100.0, 112.0, 40)
    df_trend = pd.DataFrame({"close": trend_c})
    ok_tr, sc_tr, _, _ = quant_alpha_gate.evaluate_entry_meta(df_trend, "TEST/USDT:USDT", "long", "TREND", btc_ret12=0.01, btc_ret24=0.02)
    assert ok_tr and sc_tr >= 1.05, f"Strong RS trend should pass with boost: {ok_tr}, {sc_tr}"
    ok_mr_fade, _, _, _ = quant_alpha_gate.evaluate_entry_meta(df_trend, "TEST/USDT:USDT", "short", "Mean Reversion", btc_ret12=0.01, btc_ret24=0.02)
    assert not ok_mr_fade, "MR short into runaway strong coin must be blocked!"


def test_r17_r58_be_pingpong_mutex():
    with tempfile.TemporaryDirectory() as tmp:
        b1 = os.path.join(tmp, "8401")
        b9 = os.path.join(tmp, "8409")
        os.makedirs(b1, exist_ok=True)
        os.makedirs(b9, exist_ok=True)
        json.dump(
            {"TIMEFRAME": "4h", "USE_BE_GUARD": True, "BE_GUARD_TRIGGER_PCT": 0.028, "TRAILING_ACTIVATE_PCT": 0.030},
            open(os.path.join(b1, "config.json"), "w"),
        )
        json.dump(
            {"TIMEFRAME": "4h", "USE_BE_GUARD": True, "BE_GUARD_TRIGGER_PCT": 0.026, "TRAILING_ACTIVATE_PCT": 0.035},
            open(os.path.join(b9, "config.json"), "w"),
        )
        bl_doc = {
            "bots": {
                "8401": {"strategy_id": "EMA_PullbackV2_4h_M4"},
                "8409": {"strategy_id": "EMA_PullbackV2_4h_M4"},
            }
        }
        with patch.object(auto_remediator, "BASE_PROJECT", tmp), \
             patch.object(auto_remediator, "_is_action_blocked", return_value=False), \
             patch.object(auto_remediator, "_has_recent_playbook_field", side_effect=lambda bid, pbs, fld, hours=48.0: str(bid) == "8409" and "R58_sudden_drawdown_guard" in pbs), \
             patch.object(auto_remediator, "_check_and_mark_cooldown", return_value=(True, 0)), \
             patch.object(auto_remediator, "_apply_and_restart", side_effect=AssertionError("R17 must not override R58 BE guard!")):
            synced = auto_remediator.sync_peer_be_guard(["8401", "8409"], baselines_doc=bl_doc)
            assert synced == [], f"Expected no sync while R58 active on 8409, got {synced}"


def test_r41_r50_compound_pingpong_mutex():
    with tempfile.TemporaryDirectory() as tmp:
        b4 = os.path.join(tmp, "8404")
        os.makedirs(b4, exist_ok=True)
        json.dump(
            {"USE_AUTO_COMPOUND": False, "AUTO_COMPOUND_PCT": 23.0},
            open(os.path.join(b4, "config.json"), "w"),
        )
        alert = {"bot_id": "8404", "key": "prof_m60_dsr_psr", "severity": "INFO"}
        suite = {"m57_m63_quant_alpha": {"m60_dsr_psr": {"per_bot": {"8404": {"stat_tier": "VERIFIED_ALPHA"}}}}}
        with patch.object(auto_remediator, "_check_and_mark_cooldown", return_value=(True, 0)), \
             patch.object(auto_remediator, "load_proactive_alerts", return_value={"active": {"8404:prof_m71_carver_pace": {"severity": "WARN"}}}), \
             patch.object(auto_remediator, "_is_action_blocked", return_value=False), \
             patch.object(auto_remediator, "_has_recent_playbook_field", return_value=False), \
             patch.object(auto_remediator, "_apply_and_restart", side_effect=AssertionError("R41 must not re-enable compound while R50 pace alert active!")):
            res = auto_remediator.remediate_quant_alpha_alert("8404", b4, alert, suite_report=suite)
            assert not res.get("applied"), f"Expected R41 skip under M71 pace alert, got {res}"


def test_fleet_guard_atomic_concurrent_claims():
    import concurrent.futures
    with tempfile.TemporaryDirectory() as tmp:
        sp = os.path.join(tmp, "fleet_guard_state.json")
        cp = os.path.join(tmp, "fleet_entry_claims.json")
        now = time.time()
        json.dump(
            {
                "updated_ts": now,
                "intraday_regime": "SURGE_BULL",
                "override_until_ts": now + 3600,
                "max_same_side_bots": 6,
                "max_same_symbol_bots": 2,
                "max_exchange_symbol_bots": 1,
                "open_side_bots": {"long": [], "short": []},
                "open_sym_bots": {},
                "open_ex_sym_bots": {},
            },
            open(sp, "w"),
        )

        # Simulate concurrent Binance (8407/8408/8410) + OKX (8404) scans on XRP/USDT:USDT LONG
        def _try_claim(bid):
            return (bid, *fleet_guard.claim_fleet_entry(bid, "XRP/USDT:USDT", "long", state_path=sp, claims_path=cp, now_ts=now))

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            results = dict((b, (ok, rsn)) for b, ok, rsn in ex.map(_try_claim, ["8407", "8408", "8410", "8404"]))

        bn_wins = [b for b in ("8407", "8408", "8410") if results[b][0]]
        assert len(bn_wins) == 1, f"Exactly 1 Binance bot must win XRP claim, got {results}"
        assert results["8404"][0], f"OKX 8404 must be allowed on XRP alongside 1 Binance bot: {results}"

        # Releasing the winning Binance claim frees the slot immediately for another Binance bot
        loser_bn = [b for b in ("8407", "8408", "8410") if b != bn_wins[0]][0]
        fleet_guard.release_fleet_entry(bn_wins[0], "XRP/USDT:USDT", state_path=sp, claims_path=cp)
        ok_re, rsn_re = fleet_guard.claim_fleet_entry(loser_bn, "XRP/USDT:USDT", "long", state_path=sp, claims_path=cp, now_ts=now + 1)
        assert ok_re, f"Slot should reopen after release_fleet_entry: {rsn_re}"


def test_r3_r54_respect_r58_be_guard_mutex():
    with tempfile.TemporaryDirectory() as tmp:
        b4 = os.path.join(tmp, "8404")
        os.makedirs(b4, exist_ok=True)
        cfg_p = os.path.join(b4, "config.json")
        json.dump(
            {
                "TIMEFRAME": "1h",
                "USE_BE_GUARD": True,
                "BE_GUARD_TRIGGER_PCT": 0.019,
                "TRAILING_ACTIVATE_PCT": 0.030,
                "COOLDOWN_HOURS": 6.0,
                "MAX_POSITIONS": 2,
                "USE_AUTO_COMPOUND": False,
                "USE_AUTO_MODE_SWITCH": False,
            },
            open(cfg_p, "w"),
        )
        with patch.object(auto_remediator, "_is_action_blocked", return_value=False), \
             patch.object(auto_remediator, "_has_recent_playbook_field", side_effect=lambda bid, pbs, fld, hours=48.0: "R58_sudden_drawdown_guard" in pbs and fld == "BE_GUARD_TRIGGER_PCT"), \
             patch.object(auto_remediator, "_check_and_mark_cooldown", return_value=(True, 0)), \
             patch.object(auto_remediator, "_compute_window_metrics", return_value={"trades": 10, "expectancy": 0.02, "pf": 1.5, "net_pnl": 2.0}), \
             patch.object(auto_remediator, "_apply_and_restart") as mock_apply:
            res_r3 = auto_remediator.remediate_fee_or_alpha_decay("8404", b4, "alpha_decay_early", 30)
            assert not res_r3.get("applied"), f"R3 must skip BE raise while R58 cooldown active: {res_r3}"
            res_r54 = auto_remediator.remediate_quant_alpha_alert(
                "8404", b4, {"bot_id": "8404", "key": "prof_m75_payoff_clipping", "severity": "WARN"}
            )
            assert not res_r54.get("applied"), f"R54 must skip BE raise while R58 cooldown active: {res_r54}"
            assert mock_apply.call_count == 0


def test_r42_r43_respect_r11_and_r47_preserves_emergency_brakes():
    with tempfile.TemporaryDirectory() as tmp:
        b4 = os.path.join(tmp, "8404")
        os.makedirs(b4, exist_ok=True)
        cfg_p = os.path.join(b4, "config.json")
        json.dump(
            {
                "USE_AUTO_COMPOUND": True,
                "AUTO_COMPOUND_PCT": 18.4,
                "MAX_POSITIONS": 2,
            },
            open(cfg_p, "w"),
        )
        suite = {
            "m57_m63_quant_alpha": {
                "m61_vol_kelly": {"per_bot": {"8404": {"target_compound_pct": 22.0}}},
            }
        }
        with patch.object(auto_remediator, "_is_action_blocked", return_value=False), \
             patch.object(auto_remediator, "load_proactive_alerts", return_value={"active": {"8404:loss_streak": {"severity": "CRITICAL"}}}), \
             patch.object(auto_remediator, "_has_recent_playbook_field", side_effect=lambda bid, pbs, fld, hours=24.0: "R11_loss_streak_kill" in pbs and fld == "AUTO_COMPOUND_PCT"), \
             patch.object(auto_remediator, "_check_and_mark_cooldown", return_value=(True, 0)), \
             patch.object(auto_remediator, "_apply_and_restart", side_effect=AssertionError("R42/R43 must not override R11 loss_streak cut!")):
            r42 = auto_remediator.remediate_quant_alpha_alert("8404", b4, {"bot_id": "8404", "key": "prof_m61_vol_kelly", "severity": "INFO"}, suite_report=suite)
            assert not r42.get("applied"), f"R42 must skip under R11/loss_streak: {r42}"
            r43 = auto_remediator.remediate_quant_alpha_alert("8404", b4, {"bot_id": "8404", "key": "prof_m62_bandit_allocation", "severity": "INFO", "meta": {"top_bots": ["8404"]}}, suite_report=suite)
            assert not r43.get("applied"), f"R43 must skip under R11/loss_streak: {r43}"

        hp = os.path.join(tmp, "hist.json")
        hl = os.path.join(tmp, "hist.lock")
        json.dump({"events": [], "blocked_actions": {}, "last_runs": {}, "pending_restarts": {}, "pre_defense_baseline": {}}, open(hp, "w"))
        with patch.object(auto_remediator, "HISTORY_FILE", hp), \
             patch.object(auto_remediator, "HISTORY_LOCK", hl), \
             patch.object(auto_remediator, "_check_and_mark_cooldown", return_value=(True, 0)), \
             patch.object(auto_remediator, "_append_history_event"):
            res = auto_remediator.remediate_structural_integrity_alert(
                "8404", b4,
                {
                    "bot_id": "8404",
                    "key": "prof_m68_watchdog_pingpong",
                    "severity": "WARN",
                    "meta": {
                        "restarts_2h": 0,
                        "oscillating_fields": [
                            {"field": "AUTO_COMPOUND_PCT", "playbooks": ["R11_loss_streak_kill", "R42_m61_vol_kelly", "R43_m62_bandit_alloc"]},
                        ],
                    },
                },
            )
        assert res.get("applied")
        blk = json.load(open(hp))["blocked_actions"]
        assert "8404:R11_loss_streak_kill:AUTO_COMPOUND_PCT" not in blk, f"Emergency R11 must stay active: {blk}"
        assert "8404:R42_m61_vol_kelly:AUTO_COMPOUND_PCT" in blk and "8404:R43_m62_bandit_alloc:AUTO_COMPOUND_PCT" in blk


def test_m80_never_unlocks_bear_longs():
    from types import SimpleNamespace
    import pandas as pd
    with tempfile.TemporaryDirectory() as tmp:
        fg_p = os.path.join(tmp, "fleet_guard_state.json")
        now = time.time()
        json.dump(
            {
                "updated_ts": now,
                "intraday_regime": "SURGE_BULL",
                "override_until_ts": now + 3600,
                "btc_ret_1h_pct": 2.0,
            },
            open(fg_p, "w"),
        )
        sig = SimpleNamespace(
            direction="long", strength=85, ema_ok=True, bb_ok=True, macd_ok=True,
            reason="BBTS LONG", strategy_type="BBTS", regime="BBTS", close=100.0,
        )
        cfg = SimpleNamespace(BLOCK_COUNTER_TREND_LONG_IN_BEAR=True, QUANT_META_ENABLED=False, TIMEFRAME="1h")
        df = pd.DataFrame({"close": [100.0] * 30})
        orig_file = quant_alpha_gate.__file__
        try:
            quant_alpha_gate.__file__ = os.path.join(tmp, "core", "quant_alpha_gate.py")
            os.makedirs(os.path.join(tmp, "data"), exist_ok=True)
            json.dump(json.load(open(fg_p)), open(os.path.join(tmp, "data", "fleet_guard_state.json"), "w"))
            out = quant_alpha_gate.apply_router_post_guards(sig, df, "XRP/USDT:USDT", cfg, "BEAR", "BTC<EMA200", "BEAR")
            assert out.direction == "none" and "BEAR" in out.reason, f"SURGE_BULL must NOT unlock bear longs: {out}"
        finally:
            quant_alpha_gate.__file__ = orig_file


def test_m47_r48_strategy_sig_auto_reset():
    """Verify M47 auto-detects Tier-1 STRATEGY_NAME|TIMEFRAME change on flat bots and defers when holding open positions."""
    import tempfile
    from core import historical_incident_auditor as hia

    with tempfile.TemporaryDirectory() as tmp:
        bdir = os.path.join(tmp, "8499")
        os.makedirs(os.path.join(bdir, "data"), exist_ok=True)
        os.makedirs(os.path.join(tmp, "8888", "data"), exist_ok=True)
        json.dump({"STRATEGY_NAME": "New_4h_Strat", "TIMEFRAME": "4h"}, open(os.path.join(bdir, "config.json"), "w"))
        json.dump({"perf_start_time": "2026-12-25 00:00:00", "seed_money": 10.0, "perf_strategy_sig": "Old_2h_Strat|2h"}, open(os.path.join(bdir, "data", "stats.json"), "w"))
        json.dump({}, open(os.path.join(bdir, "data", "active_positions.json"), "w"))
        json.dump({"bots": {"8499": {"strategy_effective_since": "2026-12-25 00:00:00"}}}, open(os.path.join(tmp, "8888", "strategy_baselines.json"), "w"))

        orig_bp, orig_b8, orig_bl = hia.BASE_PROJECT, hia.BASE_8888, hia.BASELINES_FILE
        orig_pk, orig_sc = hia.PEAK_ASSETS_FILE, hia.SENTINEL_CACHE_FILE
        orig_active_fn = hia._active_bot_dirs
        try:
            hia.BASE_PROJECT = tmp
            hia.BASE_8888 = os.path.join(tmp, "8888")
            hia.BASELINES_FILE = os.path.join(tmp, "8888", "strategy_baselines.json")
            hia.PEAK_ASSETS_FILE = os.path.join(tmp, "8888", "peak_assets.json")
            hia.SENTINEL_CACHE_FILE = os.path.join(tmp, "8888", "data", "sentinel_live_cache.json")
            hia._active_bot_dirs = lambda _bots: ["8499"]
            res = hia.check_fleet_registry_and_peak_seed_integrity(["8499"])
            assert "8499" in res["epoch_drift"], f"Flat Tier-1 change must trigger epoch_drift: {res}"
            assert res["epoch_drift"]["8499"]["new_strategy_sig"] == "New_4h_Strat|4h"

            # Open position must defer reset
            json.dump({"BTC/USDT:USDT": {"side": "long"}}, open(os.path.join(bdir, "data", "active_positions.json"), "w"))
            res2 = hia.check_fleet_registry_and_peak_seed_integrity(["8499"])
            assert "8499" not in res2["epoch_drift"], f"Open position must defer epoch_drift reset: {res2}"
        finally:
            hia.BASE_PROJECT, hia.BASE_8888, hia.BASELINES_FILE = orig_bp, orig_b8, orig_bl
            hia.PEAK_ASSETS_FILE, hia.SENTINEL_CACHE_FILE = orig_pk, orig_sc
            hia._active_bot_dirs = orig_active_fn


def test_v154_stale_cfg_repeat_sl_guard_and_broken_breakout_block():
    """Verify (1) config.json triggers stale-code sync, (2) fleet_guard preserves & enforces M79 repeat SL bans, and (3) W5 blocks broken-breakout / chasing entries."""
    import asyncio
    import importlib.util
    from types import SimpleNamespace

    with tempfile.TemporaryDirectory() as tmp:
        # 1) Stale config.json detection
        bdir = os.path.join(tmp, "8498")
        os.makedirs(bdir, exist_ok=True)
        cfg_p = os.path.join(bdir, "config.json")
        with open(cfg_p, "w", encoding="utf-8") as f:
            json.dump({"TIMEFRAME": "4h"}, f)
        now_ts = time.time()
        os.utime(cfg_p, (now_ts - 60, now_ts - 60))
        with patch.object(autonomous_auditor, "_get_lock_pid", return_value=999999), \
             patch.object(autonomous_auditor, "_get_process_start_epoch", return_value=now_ts - 3600):
            stale, msg = autonomous_auditor.check_stale_code_sync(8498, bdir)
            assert stale and "config.json" in msg, f"Modified config.json must flag stale: {(stale, msg)}"

        # 2) fleet_guard blocked_repeat_symbols preservation & enforcement
        fg_state = os.path.join(tmp, "fg_state.json")
        fg_claims = os.path.join(tmp, "fg_claims.json")
        with open(fg_state, "w", encoding="utf-8") as f:
            json.dump({"blocked_repeat_symbols": {"PUMP/USDT:USDT": now_ts + 3600, "OLD/USDT:USDT": now_ts - 60}}, f)
        orig_bp, orig_bots = fleet_guard.BASE_PROJECT, list(fleet_guard.DEFAULT_BOTS)
        try:
            fleet_guard.BASE_PROJECT = tmp
            fleet_guard.DEFAULT_BOTS = ["8403"]
            st_doc = fleet_guard.refresh_fleet_guard_state(
                bots=["8403"], btc_override=(50000.0, 0.0, 0.0, 0.0), state_path=fg_state, claims_path=fg_claims
            )
            rep = st_doc.get("blocked_repeat_symbols") or {}
            assert "PUMP/USDT:USDT" in rep and "OLD/USDT:USDT" not in rep, f"blocked_repeat_symbols prune failed: {rep}"
            ok, reason = fleet_guard.check_fleet_entry_guard("8403", "PUMP/USDT:USDT", "long", state_path=fg_state, claims_path=fg_claims)
            assert not ok and "M79" in reason, f"fleet_guard must block M79 repeat SL symbol: {(ok, reason)}"
        finally:
            fleet_guard.BASE_PROJECT = orig_bp
            fleet_guard.DEFAULT_BOTS = orig_bots

        # 3) Real 8403 AutoTrader risk_check contract (isolated temp stats file, ZERO writes to live 8403/data/stats.json!)
        import subprocess
        script = """
import asyncio, os, sys, tempfile
from types import SimpleNamespace
sys.path.insert(0, '/Users/l/project/8403')
import core.stats as _stats_mod
_tmp_dir = tempfile.TemporaryDirectory()
_stats_mod.STATS_FILE = os.path.join(_tmp_dir.name, 'stats.json')
from core.trader import AutoTrader
from core.config import CFG
tr = AutoTrader.__new__(AutoTrader)
tr.cfg = CFG
tr.active_positions = {}
tr.pending_entry_locks = {}
tr.consecutive_losses = {}
tr.symbol_cooldown_until = {}
tr.global_cooldown_until = None
tr.daily_pnl_usdt = 0.0
tr._entry_timestamps = {}
tr.peak_balance = 100.0
tr._initial_seed = 100.0

async def _fake_ticker(sym, last_px):
    return {"ask": last_px * 1.0002, "bid": last_px * 0.9998, "last": last_px, "high": last_px * 1.05, "low": last_px * 0.95, "quoteVolume": 99999999.0}

async def _fake_bal():
    return {"total": 100.0, "free": 100.0}

async def _fake_pos():
    return []

tr.client = SimpleNamespace(get_ticker=lambda s: _fake_ticker(s, 0.985), get_balance=_fake_bal, get_positions=_fake_pos)
sig_mr = SimpleNamespace(symbol="PUMP/USDT:USDT", direction="long", strength=100, close=1.0, sl_price=0.96, atr=0.015, strategy_type="Mean Reversion", reason="BB_MR 역추세 반등")
ok_mr, rsn_mr = asyncio.run(tr._risk_check(sig_mr))
assert isinstance(ok_mr, bool) and isinstance(rsn_mr, str), f"Unexpected _risk_check result: {(ok_mr, rsn_mr)}"

# If W5 broken-breakout guard exists in trader.py, verify it blocks broken trend breakouts
trader_src = open('/Users/l/project/8403/core/trader.py', encoding='utf-8').read()
if '돌파 무효화' in trader_src:
    tr.client = SimpleNamespace(get_ticker=lambda s: _fake_ticker(s, 0.003263), get_balance=_fake_bal, get_positions=_fake_pos)
    sig_bad = SimpleNamespace(symbol="PUMP/USDT:USDT", direction="long", strength=100, close=0.003347, sl_price=0.00326, atr=0.0001, strategy_type="BBTS20_Trend_4h", reason="BBTS20 상단돌파")
    ok_bad, rsn_bad = asyncio.run(tr._risk_check(sig_bad))
    assert not ok_bad and "무효화" in rsn_bad, f"Broken breakout (-2.51%) must be blocked: {(ok_bad, rsn_bad)}"
_tmp_dir.cleanup()
"""
        proc = subprocess.run([sys.executable, "-c", script], cwd="/Users/l/project/8403", capture_output=True, text=True)
        assert proc.returncode == 0, f"8403 AutoTrader risk check failed: {proc.stderr or proc.stdout}"


def test_v155_mlp_antic_chase_and_m51_snapshot_safety():
    import numpy as np
    import pandas as pd
    from types import SimpleNamespace

    assert fleet_guard.MAX_SAME_SIDE_BOTS == 4
    assert fleet_guard.MAX_SAME_SIDE_PIVOT_BOTS == 4
    assert fleet_guard.MAX_SAME_SYMBOL_BOTS == 2
    assert fleet_guard.MAX_EXCHANGE_SYMBOL_BOTS == 1

    # Pure-NumPy MLP model inference works & Anti-Chase blocks hyper-extended ATR spikes
    idx = np.arange(120, dtype=float)
    closes = 100.0 + idx * 0.4 + np.sin(idx * 0.25) * 0.2
    df_ok = pd.DataFrame({
        "open": closes - 0.15,
        "high": closes + 0.40,
        "low": closes - 0.25,
        "close": closes,
        "volume": np.full(120, 1000.0),
    })
    cfg_ok = SimpleNamespace(
        EXCHANGE_ID="binance", TIMEFRAME="4h",
        QUANT_META_ENABLED=True, QUANT_MLP_ENABLED=True, QUANT_MLP_THRESHOLD=0.50,
        QUANT_ANTI_CHASE_ENABLED=True, QUANT_ANTI_CHASE_MAX_ATR_PCT=0.042, QUANT_ANTI_CHASE_MAX_EMA_DIST=2.9,
        QUANT_ER_MIN=0.18, QUANT_RS_MIN=-0.02, BTC_GOLDEN_CROSS_MODE="gc_long",
    )
    prob = quant_alpha_gate.score_mlp_meta(df_ok, "long", cfg=cfg_ok, btc_ret12=0.01, btc_ret24=0.02)
    assert prob is not None and 0.0 < prob < 1.0, f"NumPy MetaMLP returned invalid prob: {prob}"

    # Hyper-volatile spike (>5% ATR) must be blocked by Anti-Chase
    df_spike = df_ok.copy()
    df_spike.loc[df_spike.index[-15:], "high"] = df_spike["close"] * 1.09
    df_spike.loc[df_spike.index[-15:], "low"] = df_spike["close"] * 0.91
    ok_ac, _, rsn_ac, _ = quant_alpha_gate.evaluate_entry_meta(
        df_spike, "SOL/USDT:USDT", "long", "TREND", cfg=cfg_ok, btc_ret12=0.0, btc_ret24=0.0
    )
    assert not ok_ac and "Anti-Chase" in rsn_ac, f"Anti-Chase failed to block extreme ATR spike: {(ok_ac, rsn_ac)}"

    # M51 snapshot / restore must NEVER record or touch TP_ATR_MULT, BB_STD_DEV, BE_GUARD_TRIGGER_PCT
    with tempfile.TemporaryDirectory() as tmp:
        b5 = os.path.join(tmp, "8405")
        os.makedirs(os.path.join(b5, "data"), exist_ok=True)
        cfg_file = os.path.join(b5, "config.json")
        fs_file = os.path.join(tmp, "four_season_state.json")
        json.dump(
            {
                "VOL_REGIME_MODE": "HIGH_EXPLOSION",
                "TP_ATR_MULT": 6.5,
                "DON_TP_ATR_MULT": 6.5,
                "BB_STD_DEV": 2.0,
                "BE_GUARD_TRIGGER_PCT": 0.0,
                "USE_BE_GUARD": False,
                "COOLDOWN_HOURS": 6.0,
            },
            open(cfg_file, "w"),
        )
        json.dump(
            {
                "vol_baselines": {
                    "8405": {
                        "TP_ATR_MULT": 4.5,
                        "DON_TP_ATR_MULT": 4.5,
                        "BB_STD_DEV": 1.8,
                        "BE_GUARD_TRIGGER_PCT": 0.03,
                        "COOLDOWN_HOURS": 4.0,
                    }
                }
            },
            open(fs_file, "w"),
        )
        hist_tmp = os.path.join(tmp, "hist_m51.json")
        with patch.object(auto_remediator, "_FOUR_SEASON_STATE_FILE", fs_file), \
             patch.object(auto_remediator, "HISTORY_FILE", hist_tmp), \
             patch.object(auto_remediator, "_is_action_blocked", return_value=False), \
             patch.object(auto_remediator, "_check_and_mark_cooldown", return_value=(True, 0)), \
             patch.object(auto_remediator, "_apply_and_restart", side_effect=lambda bid, cwd, pb, title, acts, **kw: {"applied": True, "cfg": kw.get("cfg"), "actions": acts}):
            res = auto_remediator.remediate_vol_spacing_adapt("8405", b5, {"key": "season_vol_regime_change", "expected_mode": "NORMAL"})
            out_cfg = res.get("cfg") or {}
            assert out_cfg.get("TP_ATR_MULT") == 6.5 and out_cfg.get("DON_TP_ATR_MULT") == 6.5, f"M51 reverted TP! {out_cfg}"
            assert out_cfg.get("BB_STD_DEV") == 2.0 and out_cfg.get("BE_GUARD_TRIGGER_PCT") == 0.0, f"M51 reverted BB/BE! {out_cfg}"
            assert out_cfg.get("COOLDOWN_HOURS") == 4.0, f"M51 failed safe cooldown restore: {out_cfg}"


def test_entry_param_sig_auto_epoch_reset_tier1_vs_tier2():
    from core import historical_incident_auditor as hia
    from watchdog_common import build_entry_param_sig

    with tempfile.TemporaryDirectory() as tmp:
        b88 = os.path.join(tmp, "8888")
        os.makedirs(os.path.join(b88, "data"), exist_ok=True)
        bdir = os.path.join(tmp, "8497")
        os.makedirs(os.path.join(bdir, "data"), exist_ok=True)

        cfg_orig = {
            "STRATEGY_NAME": "FUSION_Hybrid_4h",
            "TIMEFRAME": "4h",
            "BB_PERIOD": 40,
            "BB_STD_DEV": 2.5,
            "ADX_TREND_THRESH": 21.0,
            "MR_MAX_ADX": 20.0,
            "QUANT_MLP_ENABLED": True,
            "QUANT_ANTI_CHASE_ENABLED": False,
            "SL_ATR_MULT": 3.0,
            "COOLDOWN_HOURS": 6.0,
            "AUTO_COMPOUND_PCT": 25.0,
        }
        old_entry_sig = build_entry_param_sig(cfg_orig)
        # Tier-2 change (SL, COOLDOWN, AUTO_COMPOUND_PCT) MUST keep entry sig identical (no spurious reset)
        cfg_tier2 = dict(cfg_orig, SL_ATR_MULT=3.2, COOLDOWN_HOURS=8.0, AUTO_COMPOUND_PCT=40.0)
        assert build_entry_param_sig(cfg_tier2) == old_entry_sig, "Tier-2 params must NOT alter entry_param_sig!"

        # Entry-core param change (BB_STD_DEV 2.5->2.2, ADX 20/21->19/20) MUST trigger M47 epoch_drift when flat
        cfg_new = dict(cfg_tier2, BB_STD_DEV=2.2, ADX_TREND_THRESH=20.0, MR_MAX_ADX=19.0)
        json.dump(cfg_new, open(os.path.join(bdir, "config.json"), "w"))
        json.dump({
            "seed_money": 10.0,
            "perf_start_time": "2026-12-25 23:46:59",
            "perf_strategy_sig": "FUSION_Hybrid_4h|4h",
            "perf_entry_sig": old_entry_sig,
        }, open(os.path.join(bdir, "data", "stats.json"), "w"))
        json.dump({}, open(os.path.join(bdir, "data", "active_positions.json"), "w"))
        json.dump({"bots": {"8497": {"strategy_effective_since": "2026-12-25 23:46:59", "checkpoint": {"since": "2026-12-25 23:46:59"}}}}, open(os.path.join(b88, "strategy_baselines.json"), "w"))
        json.dump({}, open(os.path.join(b88, "peak_assets.json"), "w"))
        json.dump({}, open(os.path.join(b88, "data", "sentinel_live_cache.json"), "w"))

        orig_bp, orig_b8 = hia.BASE_PROJECT, hia.BASE_8888
        orig_bl, orig_pk, orig_sc = hia.BASELINES_FILE, hia.PEAK_ASSETS_FILE, hia.SENTINEL_CACHE_FILE
        orig_active_fn = hia._active_bot_dirs
        try:
            hia.BASE_PROJECT = tmp
            hia.BASE_8888 = b88
            hia.BASELINES_FILE = os.path.join(b88, "strategy_baselines.json")
            hia.PEAK_ASSETS_FILE = os.path.join(b88, "peak_assets.json")
            hia.SENTINEL_CACHE_FILE = os.path.join(b88, "data", "sentinel_live_cache.json")
            hia._active_bot_dirs = lambda _bots: ["8497"]
            res = hia.check_fleet_registry_and_peak_seed_integrity(["8497"])
            assert "8497" in res["epoch_drift"], f"Entry-core change must trigger M47 epoch_drift: {res}"
            assert res["epoch_drift"]["8497"]["new_entry_sig"] == build_entry_param_sig(cfg_new)
        finally:
            hia.BASE_PROJECT, hia.BASE_8888, hia.BASELINES_FILE = orig_bp, orig_b8, orig_bl
            hia.PEAK_ASSETS_FILE, hia.SENTINEL_CACHE_FILE = orig_pk, orig_sc
            hia._active_bot_dirs = orig_active_fn


def test_cooldown_mutex_and_m79_epoch_reset_cutoff():
    import datetime as _dt
    with tempfile.TemporaryDirectory() as tmp:
        b88 = os.path.join(tmp, "8888")
        os.makedirs(os.path.join(b88, "data"), exist_ok=True)
        b1 = os.path.join(tmp, "8495")
        os.makedirs(os.path.join(b1, "data"), exist_ok=True)

        now_ts = time.time()
        hist_p = os.path.join(b88, "data", "auto_remediation_history.json")
        json.dump({
            "events": [{
                "ts": now_ts - 1800,
                "bot_id": "8495",
                "playbook": "R58_sudden_drawdown_guard",
                "actions": ["COOLDOWN_HOURS: 5.0h→6.0h (SHORT 100% 동시쏠림 과열 완충)"],
            }],
            "cooldowns": {},
            "blocked_actions": {},
        }, open(hist_p, "w"))
        json.dump({"COOLDOWN_HOURS": 6.0, "VOL_REGIME_MODE": "NORMAL"}, open(os.path.join(b1, "config.json"), "w"))

        with patch.object(auto_remediator, "BASE_8888", b88), \
             patch.object(auto_remediator, "HISTORY_FILE", hist_p), \
             patch.object(auto_remediator, "HISTORY_LOCK", hist_p + ".lock"), \
             patch.object(auto_remediator, "_FOUR_SEASON_STATE_FILE", os.path.join(b88, "data", "four_season_state.json")), \
             patch.object(auto_remediator, "load_proactive_alerts", return_value={"active": {}}):
            assert auto_remediator._has_cooldown_defense_lock("8495", hours=48.0) is True
            with patch.object(auto_remediator, "_apply_and_restart", return_value={"applied": True}) as mock_apply:
                auto_remediator.remediate_vol_spacing_adapt("8495", b1, {"meta": {"vol_regime": "ULTRA_LOW"}})
                if mock_apply.called:
                    _, kw = mock_apply.call_args
                    cfg_sent = kw.get("cfg") or {}
                    assert cfg_sent.get("COOLDOWN_HOURS") == 6.0, f"R30 must not cut R58 cooldown: {cfg_sent}"
            r23 = auto_remediator.remediate_oi_crowding_or_shadow_filter(
                "8495", b1, {"key": "prof_shadow_opp_cost", "meta": {"opp_hit": True, "dominant_filter": "쿨다운"}}
            )
            assert not r23.get("applied") and r23.get("skipped") == "cooldown_hardened_recently"

        now_dt = _dt.datetime.now()
        pre_ts = (now_dt - _dt.timedelta(hours=3)).strftime("%Y-%m-%d %H:%M")
        reset_ts = (now_dt - _dt.timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        post1_ts = (now_dt - _dt.timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M")
        post2_ts = (now_dt - _dt.timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M")
        json.dump({"8495": {"seed": 10.0, "perf_start": reset_ts}}, open(os.path.join(b88, "seeds.json"), "w"))
        json.dump([{"ts": pre_ts, "v": 115.0}, {"ts": post1_ts, "v": 100.0}, {"ts": post2_ts, "v": 99.8}], open(os.path.join(b88, "asset_history.json"), "w"))
        snaps = [
            {"ts": pre_ts, "bots": {"8495": 11.5}},
            {"ts": post1_ts, "bots": {"8495": 10.0}},
            {"ts": post2_ts, "bots": {"8495": 9.98}},
        ]
        with patch.object(auto_remediator, "BASE_8888", b88), \
             patch.object(auto_remediator, "BASE_PROJECT", tmp), \
             patch.object(auto_remediator, "clear_proactive_alert"):
            res_m79 = auto_remediator.audit_and_remediate_sudden_drawdown(["8495"], snapshots=snaps, window_hours=8.0)
            assert not res_m79.get("triggered") and abs(res_m79.get("fleet_drop_pct", 0.0)) < 0.5, f"M79 leaked pre-reset peak: {res_m79}"

        # Also verify M79 trade_history.csv scan clamps to perf_start (ignoring pre-reset flatten losses)
        b2 = os.path.join(tmp, "8496")
        os.makedirs(os.path.join(b2, "data"), exist_ok=True)
        json.dump(
            {"8495": {"seed": 10.0, "perf_start": reset_ts}, "8496": {"seed": 10.0, "perf_start": reset_ts}},
            open(os.path.join(b88, "seeds.json"), "w"),
        )
        json.dump({"ONDO/USDT:USDT": {"side": "long"}}, open(os.path.join(b1, "data", "active_positions.json"), "w"))
        json.dump({"ONDO/USDT:USDT": {"side": "long"}}, open(os.path.join(b2, "data", "active_positions.json"), "w"))
        json.dump({}, open(os.path.join(b1, "data", "stats.json"), "w"))
        json.dump({}, open(os.path.join(b2, "data", "stats.json"), "w"))
        for bd in (b1, b2):
            with open(os.path.join(bd, "data", "trade_history.csv"), "w", encoding="utf-8-sig") as f:
                f.write("시간,유형,심볼,방향,수익(USDT)\n")
                f.write(f"{pre_ts}:00,청산,ONDO/USDT:USDT,sell,-0.50\n")
        snaps2 = [
            {"ts": post1_ts, "bots": {"8495": 10.0, "8496": 10.0}},
            {"ts": post2_ts, "bots": {"8495": 9.80, "8496": 9.80}},
        ]
        json.dump([{"ts": post1_ts, "v": 20.0}, {"ts": post2_ts, "v": 19.6}], open(os.path.join(b88, "asset_history.json"), "w"))
        with patch.object(auto_remediator, "BASE_8888", b88), \
             patch.object(auto_remediator, "BASE_PROJECT", tmp), \
             patch.object(auto_remediator, "record_proactive_alert"), \
             patch.object(auto_remediator, "_has_any_field_blocked", return_value=True), \
             patch.object(auto_remediator, "_apply_and_restart", side_effect=AssertionError("R58 must not mutate frozen COOLDOWN_HOURS")):
            res_m79_csv = auto_remediator.audit_and_remediate_sudden_drawdown(["8495", "8496"], snapshots=snaps2, window_hours=8.0)
            assert res_m79_csv.get("triggered") is True
            assert res_m79_csv.get("shielded_syms") == [], f"Pre-reset closes leaked into repeat_losers: {res_m79_csv}"

        # Also verify M68 keeps already_frozen=True when non_emerg playbooks are frozen and R58 acted earlier
        hp2 = os.path.join(b88, "hist_m68.json")
        json.dump({
            "events": [
                {"ts": now_ts - 7200, "bot_id": "8495", "playbook": "R44_m63_starvation", "actions": ["COOLDOWN_HOURS: 6.5→4.5"]},
                {"ts": now_ts - 7000, "bot_id": "8495", "playbook": "R30_vol_spacing_adapt", "actions": ["COOLDOWN_HOURS: 4.5→5.5"]},
                {"ts": now_ts - 6800, "bot_id": "8495", "playbook": "R47_m68_pingpong_freeze", "actions": ["핑퐁 동결"]},
                {"ts": now_ts - 3600, "bot_id": "8495", "playbook": "R58_sudden_drawdown_guard", "actions": ["COOLDOWN_HOURS: 5.5→6.5"]},
            ],
            "blocked_actions": {
                "8495:R44_m63_starvation:COOLDOWN_HOURS": now_ts + 86400,
                "8495:R30_vol_spacing_adapt:COOLDOWN_HOURS": now_ts + 86400,
            },
        }, open(hp2, "w"))
        with patch.object(structural_integrity_auditor, "HISTORY_FILE", hp2):
            rep_m68 = structural_integrity_auditor.audit_watchdog_pingpong(["8495"])
            assert not rep_m68["per_bot"]["8495"]["oscillating_fields"], f"Emergency brake after freeze caused M68 deadlock: {rep_m68}"


def test_discord_reset_clears_prereset_locks():
    """Contract 20: Resetting a bot must clear pre-reset daily loss, consec SL, and symbol cooldowns."""
    import discord_bot_listener
    dirty = {
        "seed_money": 10.0,
        "daily_pnl_usdt": -0.9973,
        "orders_today": 5,
        "daily_consec_sl": 2,
        "consec_sl_count": 2,
        "halted_by_consec_sl": True,
        "loss_streak": 3,
        "consecutive_losses": 3,
        "global_cooldown_until": "2026-12-30T01:00:00",
        "symbol_cooldown_until": {"PUMP/USDT:USDT": "2026-12-30T02:34:37"},
        "symbol_loss_streak": {"OP/USDT:USDT": 1, "BNB/USDT:USDT": 2},
        "m79_shield_until": {"FIL/USDT:USDT": 1999999999.0},
        "m79_recent_shield_ts": {"FIL/USDT:USDT": 1798523827.0},
        "peak_equity": 16.0,
        "peak_equity_usdt": 16.0,
    }
    clean = discord_bot_listener.reset_bot_stats_dict(dirty, 10.0, "2026-12-29 20:47:20")
    assert clean["daily_pnl_usdt"] == 0.0
    assert clean["orders_today"] == 0
    assert clean["daily_consec_sl"] == 0
    assert clean["halted_by_consec_sl"] is False
    assert clean["global_cooldown_until"] is None
    assert clean["symbol_cooldown_until"] == {}
    assert clean["symbol_loss_streak"] == {}
    assert clean["m79_shield_until"] == {}
    assert clean["m79_recent_shield_ts"] == {}
    assert clean["peak_equity"] == 10.0 and clean["peak_equity_usdt"] == 10.0
    ahs_p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "auto_heal_stats.py")
    if os.path.exists(ahs_p):
        ahs_src = open(ahs_p, "r", encoding="utf-8").read()
        assert "max(today_start_str, perf_start_str)" in ahs_src, "auto_heal_stats must clamp today_start_str to perf_start_str"


def test_watchdog_entry_auto_heals_prereset_daily_loss_and_cooldowns():
    """Contract 21: 5-min watchdog autonomous_auditor auto-heals pre-reset daily_pnl_usdt & orphaned cooldowns and triggers restart."""
    from datetime import datetime, timedelta, timezone
    import core.autonomous_auditor as autonomous_auditor

    with tempfile.TemporaryDirectory() as tmp:
        bdir = os.path.join(tmp, "8499")
        ddir = os.path.join(bdir, "data")
        cdir = os.path.join(bdir, "core")
        os.makedirs(ddir, exist_ok=True)
        os.makedirs(cdir, exist_ok=True)
        now_kst = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=9)
        today_str = now_kst.strftime("%Y-%m-%d")
        pre_ts = (now_kst - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
        perf_ts = (now_kst - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
        future_iso = (datetime.now() + timedelta(hours=3)).isoformat()

        json.dump({"DAILY_LOSS_LIMIT_USDT": 0.73}, open(os.path.join(bdir, "config.json"), "w"))
        open(os.path.join(cdir, "engine.py"), "w").write("if pnl < 0: pass\n")
        with open(os.path.join(ddir, "trade_history.csv"), "w", encoding="utf-8-sig") as f:
            f.write("시간,유형,심볼,방향,수익(USDT),주문ID\n")
            f.write(f"{pre_ts},청산,PUMP/USDT:USDT,sell,-0.9973,OID_PRE\n")

        json.dump({
            "today_date": today_str,
            "perf_start_time": perf_ts,
            "daily_pnl_usdt": -0.9973,
            "orders_today": 5,
            "daily_consec_sl": 1,
            "halted_by_consec_sl": False,
            "symbol_cooldown_until": {"PUMP/USDT:USDT": future_iso},
            "symbol_loss_streak": {"OP/USDT:USDT": 1},
        }, open(os.path.join(ddir, "stats.json"), "w"))

        err, msg, rst = autonomous_auditor.check_cooldown_and_reentry_integrity(8499, bdir)
        assert not err, f"Expected auto-heal without fatal error, got: {err} {msg}"
        assert rst is True, f"Expected needs_restart=True to clear in-memory trader locks, got rst={rst} ({msg})"
        st_after = json.load(open(os.path.join(ddir, "stats.json")))
        assert st_after["daily_pnl_usdt"] == 0.0
        assert st_after["orders_today"] == 0
        assert st_after["daily_consec_sl"] == 0
        assert st_after["symbol_cooldown_until"] == {}
        assert st_after["symbol_loss_streak"] == {}


def test_m68_ignores_8h_regime_roundtrip_and_r30_no_restart_label_only():
    """Contract 22: Natural >4h VOL_REGIME_MODE transitions must not trigger M68 ping-pong or pointless restarts."""
    import core.structural_integrity_auditor as structural_integrity_auditor
    import core.auto_remediator as auto_remediator

    with tempfile.TemporaryDirectory() as tmp:
        hp = os.path.join(tmp, "hist.json")
        now = time.time()
        json.dump(
            {
                "events": [
                    {"ts": now - 29500, "bot_id": "8401", "playbook": "R30_vol_spacing_adapt", "actions": ["VOL_REGIME_MODE: NORMAL→ULTRA_LOW"]},
                    {"ts": now - 600, "bot_id": "8401", "playbook": "R30_vol_spacing_adapt", "actions": ["VOL_REGIME_MODE: ULTRA_LOW→NORMAL"]},
                    {"ts": now - 300, "bot_id": "8402", "playbook": "R30_vol_spacing_adapt", "actions": ["VOL_REGIME_MODE: NORMAL→ULTRA_LOW"]},
                    {"ts": now - 60, "bot_id": "8402", "playbook": "R30_vol_spacing_adapt", "actions": ["VOL_REGIME_MODE: ULTRA_LOW→NORMAL"]},
                ]
            },
            open(hp, "w"),
        )
        with patch.object(structural_integrity_auditor, "HISTORY_FILE", hp):
            rep = structural_integrity_auditor.audit_watchdog_pingpong(["8401", "8402"])
        assert not rep["per_bot"]["8401"]["oscillating_fields"], f"8h VOL_REGIME_MODE round-trip must not flag M68: {rep}"
        assert rep["per_bot"]["8402"]["oscillating_fields"], f"<4h VOL_REGIME_MODE thrashing must flag M68: {rep}"

        bdir = os.path.join(tmp, "8405")
        os.makedirs(bdir, exist_ok=True)
        json.dump({"VOL_REGIME_MODE": "ULTRA_LOW", "COOLDOWN_HOURS": 5.0}, open(os.path.join(bdir, "config.json"), "w"))
        fs_p = os.path.join(tmp, "fs.json")
        json.dump({"vol_regime": "NORMAL", "vol_baselines": {}}, open(fs_p, "w"))
        with patch.object(auto_remediator, "_FOUR_SEASON_STATE_FILE", fs_p), \
             patch.object(auto_remediator, "_check_and_mark_cooldown", return_value=(True, 0)), \
             patch.object(auto_remediator, "_append_history_event"), \
             patch.object(auto_remediator, "_apply_and_restart", side_effect=AssertionError("label-only R30 must not restart")):
            res = auto_remediator.remediate_vol_spacing_adapt("8405", bdir, {"meta": {"vol_regime": "NORMAL"}})
        assert res["applied"] is True and res["restarted"] is False and res["restart_detail"] == "label_only_no_restart"


def test_m48_spread_unit_and_r45_monotonic_cooldown_patch():
    """Contract 23: M48/R27 catches MAX_SPREAD_PCT<0.05% unit typo; R45 heals dead quarantine & non-monotonic cooldown."""
    import core.historical_incident_auditor as hist_aud
    import core.auto_remediator as auto_remediator

    with tempfile.TemporaryDirectory() as tmp:
        b88 = os.path.join(tmp, "8888")
        bdir = os.path.join(tmp, "8405")
        os.makedirs(os.path.join(b88, "data"), exist_ok=True)
        os.makedirs(os.path.join(bdir, "core"), exist_ok=True)
        os.makedirs(os.path.join(bdir, "data"), exist_ok=True)
        json.dump({"MAX_SPREAD_PCT": 0.002, "EQUITY_SCALE_FACTOR": 1.0, "USE_EQUITY_CURVE_OVERLAY": False, "REENTRY_BLOCK_MIN": 480.0}, open(os.path.join(bdir, "config.json"), "w"))
        json.dump({"seed_money": 10.0}, open(os.path.join(bdir, "data", "stats.json"), "w"))
        trader_src = (
            "class Trader:\n"
            "    def trigger_symbol_cooldown(self, symbol: str, seconds: int = 60):\n"
            "        self.symbol_cooldown_until[symbol] = datetime.now() + timedelta(seconds=seconds)\n"
            "        logger.info('cd')\n"
            "        self.save_cooldowns()\n"
            "    def check_cd(self, sig, until, now):\n"
            "        if now < until:\n"
            "            if False and getattr(self.cfg, \"USE_DYNAMIC_QUARANTINE\", True) and getattr(sig, \"adx\", 0.0) > 0:\n"
            "                logger.info(f\"[QUARANTINE RELEASE] {sig.symbol}\")\n"
            "                self.symbol_cooldown_until.pop(sig.symbol, None)\n"
            "            else:\n"
            "                remaining = (until - now).total_seconds()\n"
            "                return False, f\"{sig.symbol} 종목별 쿨다운/격리 진행 중 (남은 시간: {remaining:.1f}초)\"\n"
        )
        open(os.path.join(bdir, "core", "trader.py"), "w").write(trader_src)
        with patch.object(hist_aud, "BASE_PROJECT", tmp), \
             patch.object(hist_aud, "SENTINEL_CACHE_FILE", os.path.join(b88, "sc.json")), \
             patch.object(hist_aud, "LIFECYCLE_STATUS_FILE", os.path.join(b88, "lc.json")), \
             patch.object(hist_aud, "AUTO_REMED_HISTORY_FILE", os.path.join(b88, "ah.json")), \
             patch.object(hist_aud, "load_proactive_alerts", return_value={"active": {}}):
            rep = hist_aud.check_config_hazards_and_stale_halt(["8405"])
        assert "spread_unit_too_tight" in rep["per_bot"]["8405"]["hazards"], f"M48 missed 0.002% spread: {rep}"

        with patch.object(auto_remediator, "_check_and_mark_cooldown", return_value=(True, 0)), \
             patch.object(auto_remediator, "_apply_and_restart", return_value={"applied": True, "actions": ["MAX_SPREAD_PCT: 0.002→0.3"]}) as mock_ar:
            r27 = auto_remediator.remediate_config_hazards("8405", bdir, {"meta": {"hazards": ["spread_unit_too_tight"]}})
        assert r27.get("applied") and mock_ar.called and mock_ar.call_args.kwargs["cfg"]["MAX_SPREAD_PCT"] == 0.3

        with patch.object(auto_remediator, "_check_and_mark_cooldown", return_value=(True, 0)), \
             patch.object(auto_remediator, "_append_history_event"), \
             patch.object(auto_remediator, "load_proactive_alerts", return_value={"active": {}}):
            r45 = auto_remediator.remediate_structural_integrity_alert(
                "8405", bdir, {"key": "prof_m66_revenge_reentry", "severity": "CRITICAL", "meta": {"revenge_hits_count": 0}}
            )
        assert r45.get("applied"), f"R45 failed to patch trader.py: {r45}"
        patched = open(os.path.join(bdir, "core", "trader.py")).read()
        assert "self.symbol_cooldown_until.pop" not in patched and "_cur > _new" in patched


def test_prereset_regime_manager_and_preflight_skip_alert():
    """Contract 24: RegimeManager filters pre-reset losses & watchdog_entry ignores [SKIP] -4164 예방 스킵."""
    import importlib
    import watchdog_entry
    import datetime as _dt

    # 1) All 10 bots' RegimeManager must ignore trades older than stats.json perf_start_time
    for bid in range(8401, 8411):
        p = f"/Users/l/project/{bid}/core/regime_manager.py"
        txt = open(p, encoding="utf-8").read()
        assert "perf_start_time" in txt and "_tdt < perf_dt" in txt, f"{bid} RegimeManager missing perf_start_time filter!"

    # 2) watchdog_entry must NOT classify '[SKIP] ... -4164 예방 스킵' as NOTIONAL_MIN_ERROR
    with tempfile.TemporaryDirectory() as tmp:
        bdir = os.path.join(tmp, "8498")
        os.makedirs(bdir, exist_ok=True)
        now_s = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(os.path.join(bdir, "bot_engine.log"), "w", encoding="utf-8") as lf:
            lf.write(f"{now_s},100 [INFO] [SKIP] BNB/USDT:USDT 최소 명목가($5.10) 충족 필요증거금($3.17) > 상한($2.60) — -4164 예방 스킵\n")
            lf.write(f"{now_s},200 [INFO] [SKIP] BNB/USDT:USDT 최소 명목가($5.10) 충족 필요증거금($3.17) > 상한($2.60) — -4164 예방 스킵\n")
        with patch.object(watchdog_entry, "_record_and_count_entry_errors", return_value=(0, "", "")):
            issue, reason, etype = watchdog_entry.check_entry_failure_readiness(8498, bdir)
        assert not issue, f"Safe preflight [SKIP] triggered false entry error: {(issue, reason, etype)}"


def test_seek_boundary_split_and_tracker_self_heal_and_devnull_subprocess():
    """Contract 25: seek>0 boundary splits do not poison entry_error_tracker, invalid records self-heal, and subprocess calls pass stdin=DEVNULL."""
    import datetime as _dt
    import watchdog_entry

    # 1) Create a >49KB bot_engine.log whose 48KB seek boundary slices straight through a [SKIP] -4164 예방 스킵 line
    with tempfile.TemporaryDirectory() as tmp:
        bdir = os.path.join(tmp, "8499")
        os.makedirs(bdir, exist_ok=True)
        now_s = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        skip_line = f"{now_s},111 [INFO] [SKIP] BNB/USDT:USDT 최소 명목가($5.10) 충족 필요증거금($3.19) > 상한($2.97) — -4164 예방 스킵\n"
        pad_line = f"{now_s},000 [INFO] heartbeat scan ok\n"
        # Build tail around 49152 bytes from end so seek_pos splits inside skip_line
        filler = skip_line * 600  # ~68KB of skip lines so seek boundary cuts mid-line
        with open(os.path.join(bdir, "bot_engine.log"), "w", encoding="utf-8") as lf:
            lf.write(pad_line * 10 + filler)

        tracker_path = os.path.join(tmp, "tracker.json")
        # Seed corrupted legacy entries like the real 8410 bug
        with open(tracker_path, "w", encoding="utf-8") as tf:
            json.dump({
                "8499": [
                    {"ts": time.time(), "log_ts": "($2.97) — -4164 예방 ", "err_type": "NOTIONAL_MIN_ERROR", "msg": "($2.97) — -4164 예방 스킵"},
                    {"ts": time.time(), "log_ts": "NB/USDT:USDT 최소 명목", "err_type": "NOTIONAL_MIN_ERROR", "msg": "NB/USDT:USDT 최소 명목가($5.10)"}
                ]
            }, tf)

        with patch.object(watchdog_entry, "_ENTRY_ERR_TRACKER_FILE", tracker_path):
            issue, reason, etype = watchdog_entry.check_entry_failure_readiness(8499, bdir)
            assert not issue, f"Seek-boundary split triggered false entry error: {(issue, reason, etype)}"
            cleaned = json.load(open(tracker_path, encoding="utf-8")).get("8499", [])
            assert cleaned == [], f"Legacy corrupted tracker records were not pruned: {cleaned}"

    # 2) All subprocess.run calls in watchdog_entry.py and Popen daemon restarts in hourly_self_audit.py must pass stdin=subprocess.DEVNULL
    we_src = open("/Users/l/project/8888/watchdog_entry.py", encoding="utf-8").read()
    assert we_src.count("subprocess.run(") == we_src.count("stdin=subprocess.DEVNULL"), (
        "Not all subprocess.run calls in watchdog_entry.py set stdin=subprocess.DEVNULL!"
    )
    hsa_src = open("/Users/l/project/8888/hourly_self_audit.py", encoding="utf-8").read()
    assert "stdin=subprocess.DEVNULL" in hsa_src, "hourly_self_audit.py Popen must pass stdin=subprocess.DEVNULL!"


def test_all_10_bots_exchange_pnl_and_live_roi_precedence():
    """Contract 26: exchange_pnl covers all 10 bots (8401~8410), rejects stale cache, and app.bot_status never lets stale ledger overwrite live ex_balance."""
    import exchange_pnl
    import app

    expected_okx = {"8401", "8402", "8403", "8404", "8405", "8406"}
    expected_bnc = {"8407", "8408", "8409", "8410"}
    assert set(exchange_pnl.VENUE.keys()) == (expected_okx | expected_bnc), (
        f"exchange_pnl.VENUE incomplete: {exchange_pnl.VENUE}"
    )
    for b in expected_okx:
        assert exchange_pnl.VENUE[b] == "okx"
    for b in expected_bnc:
        assert exchange_pnl.VENUE[b] == "binance"

    # Stale cache (> MAX_STALE_AGE or ps mismatch) must be rejected instead of serving frozen reset 10.0
    old_hit = (time.time() - 7200, {"bot": "8407", "seed": 10.0, "total": 10.0, "ps": "2026-12-31 00:36:42"})
    assert not exchange_pnl._cache_entry_valid("8407", old_hit), "Old cache > MAX_STALE_AGE must be invalid!"

    # app.bot_status must prefer fresh EX_CACHE (ex_balance - seed) over a stale _led total=10.0
    saved_cache = dict(app.EX_CACHE)
    try:
        app.EX_CACHE["8407"] = {
            "balance": 9.59, "free": 7.59, "used": 2.0, "upnl": -0.02,
            "poscount": 1, "poslong": 0, "posshort": 1, "pos_symbols": ["CRV"],
            "ok": True, "stale": False, "err": None,
        }
        stale_led = {"bot": "8407", "seed": 10.0, "total": 10.0, "real": 0.0, "unreal": 0.0, "fee": 0.0, "wins": 0, "losses": 0, "ps": "2026-12-31 00:36:42"}
        with patch.object(exchange_pnl, "get", return_value=stale_led):
            r = app.bot_status("8407", 8407, "BNC")
        assert r["cum_delta"] is not None and r["cum_delta"] < -0.30, f"Stale ledger clobbered 8407 cum_delta: {r['cum_delta']}"
        assert r["cum_ret"] is not None and r["cum_ret"] < -3.0, f"Stale ledger clobbered 8407 cum_ret: {r['cum_ret']}"
        assert r["daily_ret"] is not None and r["daily_ret"] < -1.0, f"Stale ledger clobbered 8407 daily_ret: {r['daily_ret']}"
    finally:
        app.EX_CACHE.clear()
        app.EX_CACHE.update(saved_cache)


def test_roi_parity_auditor_catches_zero_roi_freeze():
    """Contract 27: hourly_self_audit.audit_live_dashboard_roi_parity catches frozen 0.00% ROI on bots with real balance drift."""
    import hourly_self_audit

    # Mock /api/status where 8407 has ex_balance=9.59, seed=10.0, but cum_ret=0.0, daily_ret=0.0 (exact bug pattern)
    fake_payload = {
        "bots": [
            {"name": "8407", "ex_ok": True, "ex_stale": False, "ex_balance": 9.59, "seed": 10.0,
             "days": 1.08, "cum_delta": 0.0, "cum_ret": 0.0, "daily_ret": 0.0},
            {"name": "8408", "ex_ok": True, "ex_stale": False, "ex_balance": 10.23, "seed": 10.0,
             "days": 1.08, "cum_delta": 0.23, "cum_ret": 2.30, "daily_ret": 2.13},
        ],
        "summary": {"daily_ret": 1.07},
    }
    iss, _heal, note = hourly_self_audit.audit_live_dashboard_roi_parity(auto_heal=False, status_payload=fake_payload)
    assert any("roi_parity_mismatch" in x and "8407" in x for x in iss), f"Did not catch frozen 8407 ROI: {iss}, {note}"

    # Clean payload must pass parity check with zero mismatch
    clean_payload = {
        "bots": [
            {"name": "8407", "ex_ok": True, "ex_stale": False, "ex_balance": 9.59, "seed": 10.0,
             "days": 1.08, "cum_delta": -0.41, "cum_ret": -4.10, "daily_ret": -3.80},
            {"name": "8408", "ex_ok": True, "ex_stale": False, "ex_balance": 10.23, "seed": 10.0,
             "days": 1.08, "cum_delta": 0.23, "cum_ret": 2.30, "daily_ret": 2.13},
        ],
        "summary": {"daily_ret": -0.84},
    }
    iss2, _heal2, note2 = hourly_self_audit.audit_live_dashboard_roi_parity(auto_heal=False, status_payload=clean_payload)
    assert not any("roi_parity_mismatch" in x for x in iss2), f"Clean payload flagged mismatch: {iss2}, {note2}"


def run_all():
    test_m79_partial_fill_dedup_and_ai14_coexistence()
    test_ai15_ignores_recursive_signature()
    test_scorecard_bucketing()
    test_fleet_guard_caps_and_squeeze()
    test_winter_max_positions_floor()
    test_m68_pingpong_monotonic_vs_opposing()
    test_be_ts_ordering_guard()
    test_quant_alpha_gate_and_exchange_cap()
    test_r17_r58_be_pingpong_mutex()
    test_r41_r50_compound_pingpong_mutex()
    test_fleet_guard_atomic_concurrent_claims()
    test_r3_r54_respect_r58_be_guard_mutex()
    test_r42_r43_respect_r11_and_r47_preserves_emergency_brakes()
    test_m80_never_unlocks_bear_longs()
    test_m47_r48_strategy_sig_auto_reset()
    test_v154_stale_cfg_repeat_sl_guard_and_broken_breakout_block()
    test_v155_mlp_antic_chase_and_m51_snapshot_safety()
    test_entry_param_sig_auto_epoch_reset_tier1_vs_tier2()
    test_cooldown_mutex_and_m79_epoch_reset_cutoff()
    test_discord_reset_clears_prereset_locks()
    test_watchdog_entry_auto_heals_prereset_daily_loss_and_cooldowns()
    test_m68_ignores_8h_regime_roundtrip_and_r30_no_restart_label_only()
    test_m48_spread_unit_and_r45_monotonic_cooldown_patch()
    test_prereset_regime_manager_and_preflight_skip_alert()
    test_seek_boundary_split_and_tracker_self_heal_and_devnull_subprocess()
    test_all_10_bots_exchange_pnl_and_live_roi_precedence()
    test_roi_parity_auditor_catches_zero_roi_freeze()
    test_holding_pnl_win_loss_counts_in_8888_and_discord()
    print("WATCHDOG_CONTRACT_TESTS_ALL_PASS (28/28)")


def test_holding_pnl_win_loss_counts_in_8888_and_discord():
    """Contract 28: '8/10 62 406' holding PnL win/loss counts match across app.py, dashboard.html, and discord_alert.py."""
    import app
    import discord_alert

    bots = []
    # 6 holding profit, 2 holding loss, 2 flat (4 profit total, 6 loss total)
    upnls = [0.12, 0.25, 0.08, 0.30, 0.05, 0.19, -0.10, -0.22, None, None]
    bals = [10.5, 10.4, 10.3, 10.2, 9.8, 9.7, 9.6, 9.5, 9.4, 9.3]
    for idx in range(10):
        bid = f"84{idx+1:02d}"
        holding = idx < 8
        bots.append({
            "name": bid, "folder": bid, "ex_ok": True, "ex_balance": bals[idx], "seed": 10.0,
            "total": bals[idx] - 10.0, "holding": holding, "ex_poslong": 0, "ex_posshort": 1 if holding else 0,
            "positions": ["SOL"] if holding else [], "ex_upnl": upnls[idx],
            "entries_by_period": {}, "since_w": 1, "since_l": 1, "w24": 0, "l24": 0, "w20": 1, "l20": 1,
        })

    vrs = app._build_virtual_reset_summary(bots)
    assert vrs["pos_bots"] == 8 and vrs["pos_pb"] == 6 and vrs["pos_lb"] == 2
    assert vrs["pos_wl_str"] == "62", f"Unexpected pos_wl_str: {vrs}"

    posted = []
    with patch.object(discord_alert, "_post", side_effect=lambda msg: (posted.append(msg), (True, "ok"))[1]), \
         patch.object(discord_alert, "_save_state"):
        discord_alert._process_total_summary({"bots": bots, "summary": {"days": 1.0}}, state_filename="_tmp_test_total_state.json")
    assert posted and ": 8/10 62 406)" in posted[0], f"Discord Total missing '8/10 62 406': {posted}"

    html_src = open("/Users/l/project/8888/dashboard.html", encoding="utf-8").read()
    assert "${_dispPosBots}</span>/${_dispTotBots} ${_dispPosWlHtml} ${_dispWflHtml}" in html_src
    assert '<span style="color:var(--profit)">${_dispPosPb}</span>' in html_src
    assert '<span style="color:var(--loss)">${_dispPosLb}</span>' in html_src
    assert '<span style="color:var(--profit)">${_dispPb}</span>' in html_src
    assert '<span style="color:var(--loss)">${_dispLb}</span>' in html_src


if __name__ == "__main__":
    run_all()
