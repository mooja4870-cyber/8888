#!/usr/bin/env python3
"""
8888 Fleet Directional & BTC 1h Squeeze Early Guard (`core/fleet_guard.py`).

Maintains `/Users/l/project/8888/data/fleet_guard_state.json` every ~20-60s so
all bots (8401~8410) enforce:
  1) BTC 1h/2h sudden squeeze/crash 60-min entry freeze (anti-counter & anti-chase)
  2) Fleet directional crowding limit (max 5 distinct bots on the same side)
  3) Cross-bot same-symbol concentration limit (max 2 bots in the same symbol+side)
"""
import json
import os
import tempfile
import time
import urllib.request
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

BASE_8888 = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE_PROJECT = os.path.dirname(BASE_8888)
DEFAULT_BOTS = ["8401", "8402", "8403", "8404", "8405", "8406", "8407", "8408", "8409", "8410"]
STATE_PATH = os.path.join(BASE_8888, "data", "fleet_guard_state.json")

MAX_SAME_SIDE_BOTS = 5
MAX_SAME_SYMBOL_BOTS = 2
BTC_1H_FREEZE_PCT = 2.0
BTC_2H_FREEZE_PCT = 2.8
FREEZE_DURATION_SEC = 3600
STATE_STALE_SEC = 300


def _atomic_write(path: str, doc: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".fg_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _load_json(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _fetch_btc_1h_2h() -> Optional[Tuple[float, float, float]]:
    url = "https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=1h&limit=6"
    req = urllib.request.Request(url, headers={"User-Agent": "8888-fleet-guard/1.0"})
    with urllib.request.urlopen(req, timeout=4.0) as resp:
        rows = json.loads(resp.read().decode("utf-8"))
    if not isinstance(rows, list) or len(rows) < 3:
        return None
    closes = [float(k[4]) for k in rows]
    px = closes[-1]
    r1h = ((px - closes[-2]) / closes[-2]) * 100.0 if closes[-2] > 0 else 0.0
    r2h = ((px - closes[-3]) / closes[-3]) * 100.0 if closes[-3] > 0 else 0.0
    return (round(px, 2), round(r1h, 2), round(r2h, 2))


def _last_entry_sides_from_csv(bdir: str) -> Dict[str, str]:
    """Read most recent entry side per symbol from trade_history.csv as fallback when active_positions lacks side."""
    import csv
    out: Dict[str, str] = {}
    csv_p = os.path.join(bdir, "data", "trade_history.csv")
    if not os.path.exists(csv_p):
        return out
    try:
        with open(csv_p, "r", encoding="utf-8-sig", errors="ignore") as f:
            for r in csv.DictReader(f):
                typ = str(r.get("유형") or r.get("type") or "")
                sym = str(r.get("심볼") or r.get("symbol") or "").strip()
                if "진입" in typ and sym:
                    sd = str(r.get("방향") or r.get("side") or "").lower()
                    if sd in ("buy", "long"):
                        out[sym] = "long"
                    elif sd in ("sell", "short"):
                        out[sym] = "short"
    except Exception:
        pass
    return out


def refresh_fleet_guard_state(
    bots: Optional[List[Any]] = None,
    btc_fetch_interval: float = 60.0,
    btc_override: Optional[Tuple[float, float, float]] = None,
    state_path: str = STATE_PATH,
) -> Dict[str, Any]:
    """Scan open bot positions & BTC 1h/2h move, updating fleet_guard_state.json atomically."""
    now = time.time()
    prev = _load_json(state_path)
    sent_bots = (_load_json(os.path.join(BASE_8888, "data", "sentinel_live_cache.json")).get("bots") or {})
    bot_list = [str(b) for b in (bots or DEFAULT_BOTS)]

    side_sets: Dict[str, set] = {"long": set(), "short": set()}
    sym_sets: Dict[str, Dict[str, set]] = {}

    for bid in bot_list:
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue
        pos_sides: Dict[str, str] = {}
        # 1) Prefer real-time exchange positions from sentinel_live_cache.json
        s_rec = sent_bots.get(bid) if isinstance(sent_bots, dict) else None
        if isinstance(s_rec, dict) and (now - float(s_rec.get("ts") or 0.0)) <= 600:
            for p in (s_rec.get("positions") or []):
                if not isinstance(p, dict):
                    continue
                sym = str(p.get("symbol") or "").strip()
                sd = str(p.get("side") or p.get("direction") or "").lower()
                d_norm = "long" if sd in ("buy", "long") else ("short" if sd in ("sell", "short") else "")
                if sym and d_norm:
                    pos_sides[sym] = d_norm
        # 2) Also check active_positions.json (using embedded side or CSV last entry fallback)
        ap = _load_json(os.path.join(bdir, "data", "active_positions.json"))
        if ap:
            csv_sides = None
            for sym, meta in ap.items():
                if sym in pos_sides or not isinstance(meta, dict):
                    continue
                sd = str(meta.get("side") or meta.get("direction") or "").lower()
                d_norm = "long" if sd in ("buy", "long") else ("short" if sd in ("sell", "short") else "")
                if not d_norm:
                    if csv_sides is None:
                        csv_sides = _last_entry_sides_from_csv(bdir)
                    d_norm = csv_sides.get(sym, "")
                if d_norm:
                    pos_sides[sym] = d_norm

        for sym, d_norm in pos_sides.items():
            side_sets[d_norm].add(bid)
            sym_sets.setdefault(str(sym), {"long": set(), "short": set()})[d_norm].add(bid)

    last_btc_ts = float(prev.get("btc_ts") or 0.0)
    btc_px = prev.get("btc_price")
    r1h = float(prev.get("btc_ret_1h_pct") or 0.0)
    r2h = float(prev.get("btc_ret_2h_pct") or 0.0)
    btc_ts = last_btc_ts

    if btc_override is not None:
        btc_px, r1h, r2h = btc_override
        btc_ts = now
    elif (now - last_btc_ts) >= btc_fetch_interval:
        try:
            res = _fetch_btc_1h_2h()
            if res is not None:
                btc_px, r1h, r2h = res
                btc_ts = now
        except Exception:
            pass

    squeeze_dir = str(prev.get("squeeze_dir") or "")
    freeze_until = float(prev.get("freeze_until_ts") or 0.0)

    if r1h >= BTC_1H_FREEZE_PCT or r2h >= BTC_2H_FREEZE_PCT:
        squeeze_dir = "UP"
        freeze_until = max(freeze_until, now + FREEZE_DURATION_SEC)
    elif r1h <= -BTC_1H_FREEZE_PCT or r2h <= -BTC_2H_FREEZE_PCT:
        squeeze_dir = "DOWN"
        freeze_until = max(freeze_until, now + FREEZE_DURATION_SEC)
    elif now >= freeze_until:
        squeeze_dir = ""
        freeze_until = 0.0

    doc = {
        "updated_ts": round(now, 2),
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "btc_ts": round(btc_ts, 2),
        "btc_price": btc_px,
        "btc_ret_1h_pct": round(r1h, 2),
        "btc_ret_2h_pct": round(r2h, 2),
        "squeeze_dir": squeeze_dir,
        "freeze_until_ts": round(freeze_until, 2),
        "freeze_until": datetime.fromtimestamp(freeze_until).strftime("%Y-%m-%d %H:%M:%S") if freeze_until > 0 else "",
        "max_same_side_bots": MAX_SAME_SIDE_BOTS,
        "max_same_symbol_bots": MAX_SAME_SYMBOL_BOTS,
        "open_side_bots": {
            "long": sorted(side_sets["long"]),
            "short": sorted(side_sets["short"]),
        },
        "open_sym_bots": {
            s: {"long": sorted(v["long"]), "short": sorted(v["short"])}
            for s, v in sorted(sym_sets.items())
        },
    }
    _atomic_write(state_path, doc)
    return doc


def check_fleet_entry_guard(
    bot_id: str,
    symbol: str,
    direction: str,
    state_path: str = STATE_PATH,
    now_ts: Optional[float] = None,
) -> Tuple[bool, str]:
    """Return (allowed, block_reason). Fails open if state is missing or stale."""
    now = float(now_ts if now_ts is not None else time.time())
    st = _load_json(state_path)
    if not st:
        return True, ""
    upd = float(st.get("updated_ts") or 0.0)
    if (now - upd) > STATE_STALE_SEC:
        return True, ""

    d_low = str(direction or "").lower()
    d_norm = "long" if d_low in ("buy", "long") else ("short" if d_low in ("sell", "short") else "")
    if not d_norm:
        return True, ""
    bid = str(bot_id)

    freeze_until = float(st.get("freeze_until_ts") or 0.0)
    sq_dir = str(st.get("squeeze_dir") or "")
    if freeze_until > now and sq_dir in ("UP", "DOWN"):
        r1h = float(st.get("btc_ret_1h_pct") or 0.0)
        return False, f"BTC 1h 급변동 스퀴즈/추격 차단 ({sq_dir}, BTC 1h {r1h:+.2f}%)"

    side_map = st.get("open_side_bots") or {}
    same_side = [str(x) for x in (side_map.get(d_norm) or []) if str(x) != bid]
    max_side = int(st.get("max_same_side_bots") or MAX_SAME_SIDE_BOTS)
    if len(same_side) >= max_side:
        return False, f"플릿 동방향 쏠림 상한 도달 ({d_norm.upper()} {len(same_side)}/{max_side}봇)"

    sym_map = (st.get("open_sym_bots") or {}).get(symbol) or {}
    same_sym = [str(x) for x in (sym_map.get(d_norm) or []) if str(x) != bid]
    max_sym = int(st.get("max_same_symbol_bots") or MAX_SAME_SYMBOL_BOTS)
    if len(same_sym) >= max_sym:
        return False, f"동시 동일종목 집중 상한 도달 ({symbol} {d_norm.upper()} {len(same_sym)}/{max_sym}봇)"

    return True, ""
