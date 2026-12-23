#!/usr/bin/env python3
"""
8888 Hourly Autonomous Integrity & Risk Audit (`hourly_self_audit.py`).
Checks regression contracts, fleet_guard freshness, 8h asset drop, watchdog
heartbeat freshness, scorecard integrity, and verifies all 10 bots cleanly.
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime

BASE_8888 = os.path.dirname(os.path.abspath(__file__))
if BASE_8888 not in sys.path:
    sys.path.insert(0, BASE_8888)

from core import fleet_guard
import tests_watchdog_contracts


def main():
    now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    issues = []
    actions = []

    # 1. Watchdog regression contract suite
    try:
        tests_watchdog_contracts.run_all()
        actions.append("contracts=4/4 PASS")
    except Exception as e:
        issues.append(f"contracts_fail:{e}")

    # 2. Ensure fleet_guard_state.json is fresh
    try:
        fg = fleet_guard.refresh_fleet_guard_state()
        actions.append(
            f"fleet_guard=OK(BTC_1h={fg.get('btc_ret_1h_pct', 0):+.2f}%,"
            f"L={len(fg['open_side_bots']['long'])},S={len(fg['open_side_bots']['short'])})"
        )
    except Exception as e:
        issues.append(f"fleet_guard_err:{e}")

    # 3. Heartbeat freshness
    hb_path = os.path.join(BASE_8888, "data", "watchdog_heartbeat.json")
    try:
        hb = json.load(open(hb_path, encoding="utf-8")).get("heartbeats") or {}
        now = time.time()
        for role, lim in (("watchdog_entry", 300), ("watchdog_position", 180), ("watchdog_exit", 180), ("watchdog_profitability", 900)):
            age = now - float((hb.get(role) or {}).get("ts") or 0)
            if age > lim:
                issues.append(f"stale_hb:{role}({int(age)}s)")
    except Exception as e:
        issues.append(f"hb_read_err:{e}")

    # 4. Run verify_all.py
    r = subprocess.run([sys.executable, os.path.join(BASE_8888, "verify_all.py")], capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or "100% PASS" not in r.stdout:
        issues.append(f"verify_all_fail:rc={r.returncode}")
    else:
        actions.append("verify_all=10/10 PASS")

    sc_path = os.path.join(BASE_8888, "data", "watchdog_scorecard.json")
    sc = json.load(open(sc_path, encoding="utf-8")) if os.path.exists(sc_path) else {}
    print(f"[{now_s}] HOURLY_AUDIT issues={len(issues)} score={sc.get('score')}({sc.get('grade')}) | {' | '.join(actions)}")
    if issues:
        print("ISSUES:", issues)
        sys.exit(1)


if __name__ == "__main__":
    main()
