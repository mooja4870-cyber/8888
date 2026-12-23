#!/usr/bin/env python3
"""
8888 Fleet Directional & M80 Intraday Regime Pivot Guard (`core/fleet_guard.py`).

Maintains `/Users/l/project/8888/data/fleet_guard_state.json` every ~20-60s so
all bots (8401~8410) enforce:
  1) M80 Intraday Regime Pivot (`SURGE_BULL` | `CRASH_BEAR` | `NORMAL`):
     - During sudden rallies (`1h >= +1.5%`, `2h >= +2.2%`, or `4h >= +2.5%`),
       overrides lagged `WINTER_BEAR` / `4h EMA200` LONG blocks to deploy LONGs
       and blocks counter-trend SHORTs.
     - During sudden drops (`1h <= -1.5%`, `2h <= -2.2%`, or `4h <= -2.5%`),
       overrides lagged BULL SHORT blocks to deploy SHORTs and blocks counter LONGs.
  2) Fleet directional crowding limit (max 5 bots normally, 6 during M80 pivot)
  3) Cross-bot same-symbol concentration limit (max 2 bots in same symbol+side)
"""
import csv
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
MAX_SAME_SIDE_PIVOT_BOTS = 6
MAX_SAME_SYMBOL_BOTS = 2
MAX_EXCHANGE_SYMBOL_BOTS = 1
_BOT_EXCHANGE_FALLBACK = {
    "8401": "okx", "8402": "okx", "8403": "okx", "8404": "okx", "8405": "okx", "8406": "okx",
    "8407": "binance", "8408": "binance", "8409": "binance", "8410": "binance",
}


def _bot_exchange(bot_id: str) -> str:
    bid = str(bot_id)
    try:
        cfg_p = os.path.join(BASE_PROJECT, bid, "config.json")
        if os.path.exists(cfg_p):
            with open(cfg_p, "r", encoding="utf-8") as f:
                ex = str(json.load(f).get("EXCHANGE_ID") or "").strip().lower()
            if ex:
                return ex
    except Exception:
        pass
    return _BOT_EXCHANGE_FALLBACK.get(bid, "okx")

PIVOT_1H_PCT = 1.5
PIVOT_2H_PCT = 2.2
PIVOT_4H_PCT = 2.5
PIVOT_HOLD_SEC = 7200  # 2h hysteresis so bots ride confirmed intraday swing cleanly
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


def _fetch_btc_1h_2h_4h() -> Optional[Tuple[float, float, float, float]]:
    url = "https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=1h&limit=6"
    req = urllib.request.Request(url, headers={"User-Agent": "8888-fleet-guard/2.0"})
    with urllib.request.urlopen(req, timeout=4.0) as resp:
        rows = json.loads(resp.read().decode("utf-8"))
    if not isinstance(rows, list) or len(rows) < 5:
        return None
    closes = [float(k[4]) for k in rows]
    px = closes[-1]
    r1h = ((px - closes[-2]) / closes[-2]) * 100.0 if closes[-2] > 0 else 0.0
    r2h = ((px - closes[-3]) / closes[-3]) * 100.0 if closes[-3] > 0 else 0.0
    r4h = ((px - closes[-5]) / closes[-5]) * 100.0 if closes[-5] > 0 else 0.0
    return (round(px, 2), round(r1h, 2), round(r2h, 2), round(r4h, 2))


def _last_entry_sides_from_csv(bdir: str) -> Dict[str, str]:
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
    btc_override: Optional[Tuple[float, ...]] = None,
    state_path: str = STATE_PATH,
) -> Dict[str, Any]:
    """Scan open bot positions & BTC 1h/2h/4h move, updating M80 pivot & caps atomically."""
    now = time.time()
    prev = _load_json(state_path)
    sent_bots = (_load_json(os.path.join(BASE_8888, "data", "sentinel_live_cache.json")).get("bots") or {})
    bot_list = [str(b) for b in (DEFAULT_BOTS if bots is None else bots)]

    side_sets: Dict[str, set] = {"long": set(), "short": set()}
    sym_sets: Dict[str, Dict[str, set]] = {}
    ex_sym_sets: Dict[str, Dict[str, Dict[str, set]]] = {}

    for bid in bot_list:
        bdir = os.path.join(BASE_PROJECT, bid)
        if os.path.exists(os.path.join(bdir, ".stopped")):
            continue
        pos_sides: Dict[str, str] = {}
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

        ex_id = _bot_exchange(bid)
        for sym, d_norm in pos_sides.items():
            side_sets[d_norm].add(bid)
            sym_sets.setdefault(str(sym), {"long": set(), "short": set()})[d_norm].add(bid)
            ex_sym_sets.setdefault(ex_id, {}).setdefault(str(sym), {"long": set(), "short": set()})[d_norm].add(bid)

    last_btc_ts = float(prev.get("btc_ts") or 0.0)
    btc_px = prev.get("btc_price")
    r1h = float(prev.get("btc_ret_1h_pct") or 0.0)
    r2h = float(prev.get("btc_ret_2h_pct") or 0.0)
    r4h = float(prev.get("btc_ret_4h_pct") or 0.0)
    btc_ts = last_btc_ts

    if btc_override is not None:
        if len(btc_override) >= 4:
            btc_px, r1h, r2h, r4h = btc_override[:4]
        elif len(btc_override) == 3:
            btc_px, r1h, r2h = btc_override
            r4h = r2h
        btc_ts = now
    elif (now - last_btc_ts) >= btc_fetch_interval:
        try:
            res = _fetch_btc_1h_2h_4h()
            if res is not None:
                btc_px, r1h, r2h, r4h = res
                btc_ts = now
        except Exception:
            pass

    prev_regime = str(prev.get("intraday_regime") or "NORMAL")
    override_until = float(prev.get("override_until_ts") or 0.0)
    intraday_regime = prev_regime

    up_hit = (r1h >= PIVOT_1H_PCT) or (r2h >= PIVOT_2H_PCT) or (r4h >= PIVOT_4H_PCT)
    down_hit = (r1h <= -PIVOT_1H_PCT) or (r2h <= -PIVOT_2H_PCT) or (r4h <= -PIVOT_4H_PCT)

    if up_hit and not down_hit:
        intraday_regime = "SURGE_BULL"
        override_until = max(override_until, now + PIVOT_HOLD_SEC) if prev_regime == "SURGE_BULL" else (now + PIVOT_HOLD_SEC)
    elif down_hit and not up_hit:
        intraday_regime = "CRASH_BEAR"
        override_until = max(override_until, now + PIVOT_HOLD_SEC) if prev_regime == "CRASH_BEAR" else (now + PIVOT_HOLD_SEC)
    elif now >= override_until or (prev_regime == "SURGE_BULL" and r1h <= -0.8) or (prev_regime == "CRASH_BEAR" and r1h >= 0.8):
        if -1.0 < r1h < 1.0 and -1.8 < r4h < 1.8:
            intraday_regime = "NORMAL"
            override_until = 0.0

    squeeze_dir = "UP" if intraday_regime == "SURGE_BULL" else ("DOWN" if intraday_regime == "CRASH_BEAR" else "")
    max_side = MAX_SAME_SIDE_PIVOT_BOTS if intraday_regime in ("SURGE_BULL", "CRASH_BEAR") else MAX_SAME_SIDE_BOTS

    doc = {
        "updated_ts": round(now, 2),
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "btc_ts": round(btc_ts, 2),
        "btc_price": btc_px,
        "btc_ret_1h_pct": round(r1h, 2),
        "btc_ret_2h_pct": round(r2h, 2),
        "btc_ret_4h_pct": round(r4h, 2),
        "intraday_regime": intraday_regime,
        "override_until_ts": round(override_until, 2),
        "override_until": datetime.fromtimestamp(override_until).strftime("%Y-%m-%d %H:%M:%S") if override_until > 0 else "",
        "squeeze_dir": squeeze_dir,
        "freeze_until_ts": round(override_until, 2),
        "freeze_until": datetime.fromtimestamp(override_until).strftime("%Y-%m-%d %H:%M:%S") if override_until > 0 else "",
        "max_same_side_bots": max_side,
        "max_same_symbol_bots": MAX_SAME_SYMBOL_BOTS,
        "max_exchange_symbol_bots": MAX_EXCHANGE_SYMBOL_BOTS,
        "open_side_bots": {
            "long": sorted(side_sets["long"]),
            "short": sorted(side_sets["short"]),
        },
        "open_sym_bots": {
            s: {"long": sorted(v["long"]), "short": sorted(v["short"])}
            for s, v in sorted(sym_sets.items())
        },
        "open_ex_sym_bots": {
            ex: {
                s: {"long": sorted(v["long"]), "short": sorted(v["short"])}
                for s, v in sorted(smap.items())
            }
            for ex, smap in sorted(ex_sym_sets.items())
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
    """Return (allowed, block_reason). During SURGE_BULL blocks SHORT (allows LONG); during CRASH_BEAR blocks LONG (allows SHORT)."""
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

    regime = str(st.get("intraday_regime") or "NORMAL")
    ov_until = float(st.get("override_until_ts") or st.get("freeze_until_ts") or 0.0)
    if ov_until > now:
        r1h = float(st.get("btc_ret_1h_pct") or 0.0)
        r4h = float(st.get("btc_ret_4h_pct") or 0.0)
        if regime == "SURGE_BULL" and d_norm == "short":
            return False, f"BTC 급등 피벗(SURGE_BULL 1h {r1h:+.2f}% / 4h {r4h:+.2f}%) 역추세 SHORT 차단"
        if regime == "CRASH_BEAR" and d_norm == "long":
            return False, f"BTC 급락 피벗(CRASH_BEAR 1h {r1h:+.2f}% / 4h {r4h:+.2f}%) 역추세 LONG 차단"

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

    ex_id = _bot_exchange(bid)
    ex_sym_map = ((st.get("open_ex_sym_bots") or {}).get(ex_id) or {}).get(symbol) or {}
    same_ex_sym = [str(x) for x in (ex_sym_map.get(d_norm) or []) if str(x) != bid]
    max_ex_sym = int(st.get("max_exchange_symbol_bots") or MAX_EXCHANGE_SYMBOL_BOTS)
    if len(same_ex_sym) >= max_ex_sym:
        return False, f"거래소별 동일종목 중복 진입 차단 ({ex_id.upper()} {symbol} {d_norm.upper()} {len(same_ex_sym)}/{max_ex_sym}봇)"

    return True, ""
