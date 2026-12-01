#!/usr/bin/env python3
"""
8888 — Internal Wallet Sweep Helper (`core/wallet_sweeper.py`)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Safely moves harvested Futures USDT profits out to Funding (OKX) or Spot/Funding
(Binance) using CCXT internal transfers (no external withdrawal permission needed).
Gracefully falls back to `PROFIT_RESERVE_USDT` ledger lock on permission error.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""
import json
import os
from typing import Any, Dict, Optional, Tuple

import ccxt

from watchdog_common import BASE_PROJECT


def _load_json(path: str, default: Any = None) -> Any:
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return default if default is not None else {}


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _parse_okx_creds(bdir: str) -> Optional[Tuple[str, str, str]]:
    path = os.path.join(bdir, "api.md")
    slot_of = {
        "apikey": "key", "okxapikey": "key",
        "secretkey": "sec", "okxsecretkey": "sec",
        "passphrase": "pw", "okxpassphrase": "pw",
    }
    found: Dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                rk, _, rv = s.partition("=")
                slot = slot_of.get(rk.strip().lower().replace(" ", "").replace("_", ""))
                if slot and slot not in found:
                    val = rv.strip().strip('"').strip("'").strip()
                    if val:
                        found[slot] = val
    except OSError:
        return None
    if all(k in found for k in ("key", "sec", "pw")):
        return (found["key"], found["sec"], found["pw"])
    return None


def _parse_bnc_creds(bdir: str) -> Optional[Tuple[str, str]]:
    path = os.path.join(bdir, "api.md")
    slot_of = {
        "api": "key", "apikey": "key", "binanceapikey": "key",
        "secret": "sec", "secretkey": "sec", "binancesecretkey": "sec",
    }
    found: Dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                rk, _, rv = s.partition("=")
                slot = slot_of.get(rk.strip().lower().replace(" ", "").replace("_", ""))
                if slot and slot not in found:
                    val = rv.strip().strip('"').strip("'").strip()
                    if val:
                        found[slot] = val
    except OSError:
        return None
    if "key" in found and "sec" in found:
        return (found["key"], found["sec"])
    return None


def _is_permission_error(err_msg: str) -> bool:
    low = err_msg.lower()
    markers = (
        "-2015", "-2014", "50111", "58200", "permission", "unauthorized",
        "universal transfer", "not allowed", "no permission", "api-key",
    )
    return any(m in low for m in markers)


def attempt_internal_wallet_sweep(
    bot_id: str,
    exch: str,
    amount_usdt: float,
    min_seed_floor: float,
) -> Dict[str, Any]:
    """
    Transfer `amount_usdt` from Trading/Futures wallet to Funding/Spot wallet.
    Only runs when no position is open and post-transfer balance >= `min_seed_floor`.
    """
    bid = str(bot_id)
    bdir = os.path.join(BASE_PROJECT, bid)
    if os.path.exists(os.path.join(bdir, ".stopped")):
        return {"swept": False, "reason": "bot_stopped"}

    act = _load_json(os.path.join(bdir, "data", "active_positions.json"), {}) or {}
    if isinstance(act, dict) and len(act) > 0:
        return {"swept": False, "reason": "open_position_active"}

    min_step = 1.00 if exch == "binance" else 0.50
    if amount_usdt < min_step:
        return {"swept": False, "reason": f"below_min_step_{min_step:.2f}"}

    try:
        if exch == "okx":
            creds = _parse_okx_creds(bdir)
            if not creds:
                return {"swept": False, "reason": "missing_okx_creds"}
            ex = ccxt.okx({
                "apiKey": creds[0],
                "secret": creds[1],
                "password": creds[2],
                "enableRateLimit": True,
                "timeout": 8000,
            })
            bal = ex.fetch_balance()
            usdt = bal.get("USDT") or {}
            total_b = _safe_float(usdt.get("total"), 0.0)
            free_b = _safe_float(usdt.get("free"), total_b)
            safe_amt = round(min(amount_usdt, total_b - min_seed_floor, free_b - min_seed_floor * 0.5), 2)
            if safe_amt < min_step:
                return {"swept": False, "reason": f"live_safe_amt_{safe_amt:.2f}_lt_{min_step:.2f}"}
            res = ex.transfer("USDT", safe_amt, "trading", "funding")
            return {
                "swept": True,
                "amount": safe_amt,
                "dest": "okx_funding",
                "transfer_id": str((res or {}).get("id") or "ok"),
                "post_est_bal": round(total_b - safe_amt, 2),
            }

        else:
            creds_b = _parse_bnc_creds(bdir)
            if not creds_b:
                return {"swept": False, "reason": "missing_bnc_creds"}
            ex = ccxt.binance({
                "apiKey": creds_b[0],
                "secret": creds_b[1],
                "options": {"defaultType": "future", "adjustForTimeDifference": True},
                "enableRateLimit": True,
                "timeout": 8000,
            })
            # Check API permissions cleanly before calling transfer endpoint
            try:
                perms = ex.sapi_get_account_apirestrictions() or {}
                if not bool(perms.get("enableInternalTransfer", False)):
                    return {
                        "swept": False,
                        "perm_denied": True,
                        "error": "Binance API 키 'Permits Universal Transfer' 권한 비활성",
                    }
            except Exception:
                pass

            bal = ex.fetch_balance()
            usdt = bal.get("USDT") or {}
            total_b = _safe_float(usdt.get("total"), 0.0)
            free_b = _safe_float(usdt.get("free"), total_b)
            safe_amt = round(min(amount_usdt, total_b - min_seed_floor, free_b - min_seed_floor * 0.5), 2)
            if safe_amt < min_step:
                return {"swept": False, "reason": f"live_safe_amt_{safe_amt:.2f}_lt_{min_step:.2f}"}

            last_err = ""
            for dest in ("spot", "funding"):
                try:
                    res = ex.transfer("USDT", safe_amt, "future", dest)
                    return {
                        "swept": True,
                        "amount": safe_amt,
                        "dest": f"binance_{dest}",
                        "transfer_id": str((res or {}).get("id") or "ok"),
                        "post_est_bal": round(total_b - safe_amt, 2),
                    }
                except Exception as exc:
                    last_err = str(exc)
                    if not _is_permission_error(last_err):
                        continue
            return {
                "swept": False,
                "perm_denied": _is_permission_error(last_err),
                "error": last_err[:180] or "transfer_failed",
            }
    except Exception as exc:
        msg = str(exc)
        return {
            "swept": False,
            "perm_denied": _is_permission_error(msg),
            "error": msg[:180],
        }
