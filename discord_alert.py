#!/usr/bin/env python3
"""
8888 → 디스코드 전체 일평균수익률 요약 알림.

8888이 보유한 집계(collect())를 매 1분 webhook으로 1건 발송.
형식(과거 형식 재현):
    📊 전체 일평균수익률 (1.0일)
    +0.70%/일  🔴0.03%↑
    ────────────────
    O 8408  +1.63%  🔴0.10%↑
    O 8405  +1.39%  🔵0.05%↓
    ...
    최근 30분 전체 일평균 추이(%)
     +0.70|              -------
          |        ------
     -0.20|--------
  - 봇은 일평균수익률 내림차순.
  - O=보유중(거래소 증거금), X=무포지션.
  - 변화 아이콘: 직전 발송 대비. 🔴상승↑ / 🔵하락↓ / ⚪변화없음 (수익=빨강 컨벤션).
  - 요약 줄 형식: [총자산] 누적손익 일평균% [1m]{1분대비}%↕ [1]{60분대비}%↕ [24]{24시간대비}%↕ [48]{48시간대비}%↕ [72]{72시간대비}%↕
      예) [36.60] +6.59 +4.77% [1m]0.01%↓ [1]0.31%↑ [24]1.57%↑ [48]5.27%↑ [72]—
    60분·24시간 값은 (시각,값) 시계열에서 해당 시점을 찾아 계산한다.
    자료가 아직 없으면 0.0%가 아니라 '—'로 적는다 — 변화없음과 구분해야 한다.
  - 추이: 1분 단위 전체 일평균 최근 30포인트 ASCII 라인차트.

webhook URL은 discord_webhook.txt(.gitignore)에서 읽는다(평문 시크릿 보호).
직전값·추이 버퍼는 discord_state.json에 저장(앱 재시작 후에도 연속성 유지).
"""
import json
import os
import re
import sys
import time
import urllib.request

_DIR = os.path.dirname(os.path.abspath(__file__))
if _DIR not in sys.path:
    sys.path.insert(0, _DIR)
try:
    from watchdog_common import sanitize_sandbox_proxy_env
    sanitize_sandbox_proxy_env()
except Exception:
    sanitize_sandbox_proxy_env = lambda: 0
WEBHOOK_FILE = os.path.join(_DIR, "discord_webhook.txt")
CHANGES_WEBHOOK_FILE = os.path.join(_DIR, "discord_webhook_changes.txt")
PROACTIVE_WEBHOOK_FILE = os.path.join(_DIR, "discord_webhook_proactive.txt")
VIRTUAL_RESET_FILE = os.path.join(_DIR, "data", "virtual_reset_baseline.json")
VIRTUAL_RESET_HEADER = "만약 지금 모든 봇 초기화 한다면..."
_TIMESTAMP_WEBHOOK_IDS = ("1575657005253918871", "1575657009980637246")
_TIMESTAMP_PREFIX_RE = re.compile(r"^\s*(?:```[^\n]*\n)?\s*\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\b")
STATE_FILE = os.path.join(_DIR, "discord_state.json")

CHART_WIDTH = 40        # 차트 가로폭(점 40개)
HISTORY_MAX = 200       # 최근 200분 (5분 간격 x 40포인트)
CHART_HEIGHT = 6
USERNAME = "봇 관제"
EPS = 0.005             # 이 값 미만 변화는 '변화없음(⚪)'으로 간주

# 60분 전·24시간 전 대비 변동치를 내려면 그만큼의 과거값이 있어야 한다.
# history는 200분치뿐이고 눈금도 없어서 24시간 조회가 불가능하다.
# 그래서 (시각, 값) 쌍을 따로 26시간 보관한다(1분 주기 → 약 1560개).
# 틱이 밀리거나 앱이 잠깐 죽어도 시각으로 찾으므로 어긋나지 않는다.
SERIES_KEEP_SEC = 100 * 3600
LOOKBACK = ((3600, 600), (21600, 1800), (43200, 1800), (86400, 3600), (172800, 3600), (259200, 3600))   # 1h, 6h, 12h, 24h, 48h, 72h


def _load_webhook():
    try:
        with open(WEBHOOK_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            s = json.load(f)
        return (s.get("prev_total"), s.get("prev_bots", {}), s.get("history", []),
                s.get("prev_sub_total"), s.get("series", []), s.get("asset_history", []),
                s.get("asset_series", []), s.get("bot_series", {}))
    except (OSError, ValueError):
        return None, {}, [], None, [], [], [], {}


def _save_state(path, prev_total, prev_bots, history, prev_sub_total=None, series=None, asset_history=None, asset_series=None, bot_series=None):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"prev_total": prev_total, "prev_bots": prev_bots,
                   "history": history[-HISTORY_MAX:], "prev_sub_total": prev_sub_total,
                   "series": series or [], "asset_history": (asset_history or [])[-HISTORY_MAX:],
                   "asset_series": asset_series or [], "bot_series": bot_series or {}}, f, ensure_ascii=False)
    os.replace(tmp, path)


def _value_at(series, now, ago_sec, tol_sec):
    """now보다 ago_sec 전 시점의 값. 가장 가까운 표본을 쓰되 허용 오차를 벗어나면 None.

    None을 0으로 대신하면 '변화 없음'으로 보여 데이터가 없는 것과 구분이 안 된다.
    없으면 없다고 표시해야 한다.
    """
    target = now - ago_sec
    best, best_d = None, None
    for ts, v in series:
        if v is None:
            continue
        d = abs(ts - target)
        if best_d is None or d < best_d:
            best, best_d = v, d
    return best if (best_d is not None and best_d <= tol_sec) else None


def _ago_str(cur, series, now, ago_sec, tol_sec):
    """'{변동치}%{화살표}' — 과거 시점 대비. 자료가 없으면 '—'."""
    prev = _value_at(series, now, ago_sec, tol_sec)
    if prev is None or cur is None:
        return "—"
    d = cur - prev
    arrow = "-" if abs(d) < EPS else ("↑" if d > 0 else "↓")
    return f"{abs(d):.2f}%{arrow}"


def _ago_str_asset(cur, series, now, ago_sec, tol_sec):
    """'${변동치}{화살표}' — 총자산 금액 과거 시점 대비. 자료가 없으면 '—'."""
    prev = _value_at(series, now, ago_sec, tol_sec)
    if prev is None or cur is None:
        return "—"
    d = cur - prev
    arrow = "-" if abs(d) < EPS else ("↑" if d > 0 else "↓")
    return f"${abs(d):.2f}{arrow}"


def _trend(cur, prev):
    """(아이콘, 화살표, 변화량) — 직전값 대비. 수익=빨강 컨벤션: 상승=↑, 하락=↓."""
    if prev is None or cur is None or abs(cur - prev) < EPS:
        return "", "-", 0.0
    d = abs(cur - prev)
    return ("", "↑", d) if cur > prev else ("", "↓", d)


def ascii_chart(vals, width=CHART_WIDTH, height=CHART_HEIGHT):
    """1분 단위 값 리스트 → ASCII 라인차트."""
    vals = [v for v in vals if v is not None and isinstance(v, (int, float))]
    vals = vals[-width:]
    if not vals:
        return ""
    lo, hi = min(vals), max(vals)
    rng = (hi - lo) if abs(hi - lo) > 1e-9 else 1.0
    rows = [[" "] * len(vals) for _ in range(height)]
    for col, v in enumerate(vals):
        try:
            r = round((hi - v) / rng * (height - 1))   # hi→0행(상단), lo→마지막행(하단)
            r = max(0, min(height - 1, r))
            rows[r][col] = "•"
        except (ValueError, TypeError, ZeroDivisionError):
            pass
    out = ["".join(row) for row in rows]
    return "\n".join(out)


def get_bot_200min_history(b_obj):
    import app, time
    bid = b_obj.get("name", "")
    folder = b_obj.get("folder") or bid
    seed = b_obj.get("seed") or 10.0
    perf_str = b_obj.get("perf_start", "")
    
    path = f"/Users/l/project/{folder}/data/trade_history.csv"
    if not os.path.exists(path):
        return [(b_obj.get("daily_ret", 0.0) or 0.0)] * CHART_WIDTH

    exits = app._load_exits(path)
    perf_ts = None
    if perf_str:
        try:
            import send_discord_hourly_graph
            perf_ts = send_discord_hourly_graph.epoch(perf_str)
            exits = [e for e in exits if e[0] >= perf_str.replace("T", " ")[:19]]
        except Exception:
            pass

    now = time.time()
    history = []
    for i in range(CHART_WIDTH):
        T = now - 300 * (CHART_WIDTH - 1 - i)
        t_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(T))
        cum = sum(pnl for ts, pnl, oid in exits if ts <= t_str)
        cum_ret = (cum / seed) * 100.0 if seed else 0.0
        days = max(1.0, (T - perf_ts) / 86400.0) if perf_ts else 1.0
        d_ret = round(cum_ret / days, 2)
        history.append(d_ret)
        
    return history


def _bot_daily_ret_24h_ago(b_obj, now_ts):
    """24시간 전(now_ts - 86400) 시점의 봇 일평균 수익률(%)을 산출 (bot_series 미축적 구간 폴백용)."""
    try:
        import app
        bid = b_obj.get("name", "")
        folder = b_obj.get("folder") or bid
        seed = float(b_obj.get("seed") or 10.0)
        perf_str = str(b_obj.get("perf_start") or "").replace("T", " ")[:19]
        if not perf_str or seed <= 0:
            return None
        t0 = time.mktime(time.strptime(perf_str, "%Y-%m-%d %H:%M:%S"))
        t_24h = now_ts - 86400
        if t_24h <= t0:
            return 0.0
        t_24h_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t_24h))
        path = f"/Users/l/project/{folder}/data/trade_history.csv"
        if not os.path.exists(path):
            return 0.0
        exits = [e for e in app._load_exits(path) if e[0] >= perf_str]
        cum_24h = sum(pnl for ex_ts, pnl, oid in exits if ex_ts <= t_24h_str)
        days_24h = max(1.0, (t_24h - t0) / 86400.0)
        return round((cum_24h / seed * 100.0) / days_24h, 2)
    except Exception:
        return None


def _bot_reset_epoch(b_obj):
    perf_str = str((b_obj or {}).get("perf_start") or "").replace("T", " ")[:19]
    if not perf_str:
        return 0.0
    try:
        return float(time.mktime(time.strptime(perf_str, "%Y-%m-%d %H:%M:%S")))
    except Exception:
        return 0.0


def _min_reset_epoch(bots):
    """Return latest perf_start epoch across target bots so pre-reset series samples are excluded."""
    epochs = [_bot_reset_epoch(b) for b in (bots or [])]
    epochs = [e for e in epochs if e > 0]
    return max(epochs) if epochs else 0.0


def build_message(data, prev_total, prev_bots, history, title_prefix="전체", sub_assets=None, sub_total=None, prev_sub_total=None, include_bot_charts=False, series=None, asset_history=None, asset_series=None, bot_series=None, header_prefix=""):
    s = data["summary"]
    total = s.get("daily_ret")
    days = s.get("days")
    head_days = f"{days}일" if days is not None else "—"
    cum_delta = s.get("cum_delta")
    if cum_delta is not None and abs(cum_delta) < 0.005:
        cum_delta = 0.0
    if total is not None and abs(total) < 0.005:
        total = 0.0
    tot_str = f"{total:+.2f}" if total is not None else "—"
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())   # 매 알림 첫 라인 = 시스템 시각
    assets = s.get("assets")
    asset_str = f"{assets:.2f} " if assets is not None else ""   # 전체 일평균 줄 앞에 총자산 금액 (대괄호 제거)
    delta_str = f"{cum_delta:+.2f} " if cum_delta is not None else ""
    ret_str = f"{tot_str}%" if total is not None else "—"
    
    bots = sorted(data["bots"], key=lambda b: b.get("name", ""))
    
    # 직전 틱(5분) 대비에 더해 60분 전 대비 변동치를 붙인다. (보스 특별 지시: 총자산 기준 달러 변동치로 표시)
    now_ts = time.time()
    h5m = _ago_str_asset(assets, asset_series or [], now_ts, 300, 120)
    h1 = _ago_str_asset(assets, asset_series or [], now_ts, *LOOKBACK[0])

    lines = [ts]
    if header_prefix:
        lines.append(str(header_prefix))
    lines.append("======================================")
    if "일평균수익률" in title_prefix or "유형" in title_prefix or "순위" in title_prefix:
        head_title = title_prefix
    else:
        head_title = f"{title_prefix} 일평균수익률"
    lines.extend([
             f"📊 {head_title} ({head_days}) : {asset_str}{delta_str}{ret_str} [5m]{h5m} [1]{h1}",
             "─" * 38])
    bots = sorted(data["bots"], key=lambda b: b.get("name", ""))
    for b in bots:
        dr = b.get("daily_ret")
        dr = float(dr) if dr is not None else 0.0
        if abs(dr) < 0.005:
            dr = 0.0
        # [보스 지침] 직전 알림(1분 전) 대비가 아닌 '24시간 전 알림 대비 일평균 수익률 변동폭(%)' 산출
        b_ser = (bot_series or {}).get(b["name"], []) if isinstance(bot_series, dict) else []
        prev_24h = _value_at(b_ser, now_ts, *LOOKBACK[3])
        if prev_24h is None:
            prev_24h = _bot_daily_ret_24h_ago(b, now_ts)
        pic, parrow, pdelta = _trend(dr, prev_24h)
        eb = b.get("entries_by_period") or {}
        
        # 100항목 체크리스트: 변수가 None이거나 잘못된 타입일 때 포맷팅(02d) 예외 차단
        def _safe_int(v):
            try:
                return max(0, int(v))
            except (ValueError, TypeError):
                return 0

        ent1 = _safe_int(eb.get("1h"))
        ent4 = _safe_int(eb.get("4h"))
        ent12 = _safe_int(eb.get("12h"))
        ent24 = _safe_int(eb.get("24h"))
        orders = _safe_int(b.get("since_orders"))
        sw = _safe_int(b.get("since_w"))
        sl = _safe_int(b.get("since_l"))
        
        # 형식: {롱포지션수}/{숏포지션수} {봇이름}  {일평균}%  {추이}  ({1h진입}, {4h진입}, {승/패})
        pos_long = b.get("ex_poslong")
        pos_short = b.get("ex_posshort")
        if pos_long is None or pos_short is None:
            if b.get("positions"):
                pos_str = f"{len(b['positions'])}/0"
            elif b.get("holding"):
                pos_str = "1/0"
            else:
                pos_str = "?/?"
        else:
            pos_str = f"{pos_long}/{pos_short}"
        
        b_name_short = b['name']
        b_days = b.get('days', 1.0)
        

        raw_seq = (b.get("seq", "") or "")[:30]
        seq_grouped = " ".join([raw_seq[i:i+5] for i in range(0, len(raw_seq), 5)])
        seq_str = f" {seq_grouped}" if seq_grouped else ""
        sun20 = _safe_int(b.get("sun20"))
        yeok20 = _safe_int(b.get("yeok20"))
        
        sun20_w = _safe_int(b.get("sun20_w"))
        sun20_l = _safe_int(b.get("sun20_l"))
        yeok20_w = _safe_int(b.get("yeok20_w"))
        yeok20_l = _safe_int(b.get("yeok20_l"))
        w24 = _safe_int(b.get("w24"))
        l24 = _safe_int(b.get("l24"))
        w20 = _safe_int(b.get("w20", sun20_w + yeok20_w))
        l20 = _safe_int(b.get("l20", sun20_l + yeok20_l))
        
        is_bf = bool(b.get("config", {}).get("USE_BLUEFROG", False)) if isinstance(b.get("config"), dict) else False
        mode_prefix = "역 " if is_bf else "순 "
        b_asset = b.get("ex_balance") if b.get("ex_balance") is not None else (b.get("balance") if b.get("balance") is not None else b.get("seed", 0.0))
        try:
            b_asset = float(b_asset)
        except (ValueError, TypeError):
            b_asset = 0.0
        asset_val_str = f"${b_asset:.2f}"
        
        lines.append(f"{mode_prefix}{pos_str} {b_name_short}  {b_days:.1f}  {asset_val_str}  {dr:+.2f}%  {pic}{pdelta:.2f}%{parrow}")
            
        lines.append(f"  ({ent1:02d}/{ent4:02d}|{ent12:02d}/{ent24:02d} {sw:02d}W/{sl:02d}L : {w24}/{l24} & {w20}/{l20})")
        if seq_str:
            lines.append(f"  {seq_str}")
            
        if b_name_short == "8406":
            lines.append("──────────────────────────────────────")

        
        # 차트 출력 기능 비활성화 (보스 요청)
    


    return "```\n" + "\n".join(lines) + "\n```"


def _needs_timestamp_prefix(url):
    if not url:
        return False
    if any(f"/webhooks/{wid}/" in url for wid in _TIMESTAMP_WEBHOOK_IDS):
        return True
    try:
        if os.path.exists(PROACTIVE_WEBHOOK_FILE):
            with open(PROACTIVE_WEBHOOK_FILE, encoding="utf-8") as f:
                pro_url = f.read().strip()
            if pro_url and url == pro_url:
                return True
    except OSError:
        pass
    return False


def _direct_requests_session():
    """Return a requests.Session immune to inherited sandbox proxy/CA env vars."""
    import requests as _req
    sess = _req.Session()
    sess.trust_env = False
    return sess


def _post(content, webhook_url=None):
    sanitize_sandbox_proxy_env()
    url = (webhook_url or "").strip() or _load_webhook()
    if not url:
        return False, "webhook URL 없음(discord_webhook.txt)"

    if isinstance(content, str) and _needs_timestamp_prefix(url) and not _TIMESTAMP_PREFIX_RE.match(content):
        content = f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())}\n{content}"
    
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "8888-monitor/1.0 (+discord-webhook)"
    }
    payload_data = {"content": content, "username": USERNAME}

    # 1순위: requests 라이브러리 사용 (네트워크/IP 변경 시에도 소켓 stale 방지 및 프록시 환경변수 격리)
    err_req = ""
    try:
        with _direct_requests_session() as sess:
            res = sess.post(url, json=payload_data, headers=headers, timeout=10)
        if res.status_code in (200, 204):
            return True, f"status={res.status_code}"
        else:
            return False, f"status={res.status_code} ({res.text[:100]})"
    except Exception as e_req:
        err_req = str(e_req)[:100]

    # 2순위 폴백: urllib.request (환경변수 프록시 우회)
    try:
        payload = json.dumps(payload_data).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers=headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=10) as r:
            return (r.status in (200, 204)), f"status={r.status}"
    except Exception as e_url:
        return False, f"req_err={err_req} | url_err={str(e_url)[:100]}"


def recalc_data(data, exclude_names):
    import copy
    d = copy.deepcopy(data)
    bots = [b for b in d["bots"] if b["name"] not in exclude_names]
    d["bots"] = bots
    
    assets = 0.0
    seed = 0.0
    for b in bots:
        bal = b["ex_balance"] if (b.get("ex_ok") and b.get("ex_balance") is not None) else ((b.get("seed") or 0) + (b.get("total") or 0))
        bseed = b.get("seed") if b.get("seed") else bal
        assets += bal
        seed += bseed
        
    days = d["summary"].get("days", 1.0)
    cum_ret = round((assets - seed) / seed * 100, 2) if seed else None
    d["summary"]["assets"] = round(assets, 2)
    d["summary"]["cum_ret"] = cum_ret
    d["summary"]["cum_delta"] = round(assets - seed, 2)
    d["summary"]["daily_ret"] = round(cum_ret / days, 2) if cum_ret is not None else None
    return d


def _process_single(data, path, title_prefix, include_bot_charts=False, header_prefix=""):
    prev_total, prev_bots, history, prev_sub_total, series, asset_history, asset_series, bot_series = _load_state(path)
    total = data["summary"].get("daily_ret")
    history.append(total)
    history = history[-HISTORY_MAX:]
    
    assets = data["summary"].get("assets", 0.0)
    asset_history.append(assets)
    asset_history = asset_history[-HISTORY_MAX:]

    # 60분/24시간 대비용 시계열. 발송 성공 여부와 무관하게 시각을 남긴다.
    now_ts = time.time()
    reset_cutoff_ts = _min_reset_epoch(data.get("bots", []))
    series = [x for x in series if isinstance(x, (list, tuple)) and len(x) == 2
              and now_ts - x[0] <= SERIES_KEEP_SEC and x[0] >= reset_cutoff_ts]
    series.append([now_ts, total])
    
    asset_series = [x for x in asset_series if isinstance(x, (list, tuple)) and len(x) == 2
                    and now_ts - x[0] <= SERIES_KEEP_SEC and x[0] >= reset_cutoff_ts]
    asset_series.append([now_ts, assets])

    if not isinstance(bot_series, dict):
        bot_series = {}
    for b in data.get("bots", []):
        b_name = b.get("name")
        if not b_name:
            continue
        b_reset_ts = _bot_reset_epoch(b)
        b_dr = float(b.get("daily_ret")) if b.get("daily_ret") is not None else 0.0
        b_ser = [x for x in bot_series.get(b_name, []) if isinstance(x, (list, tuple)) and len(x) == 2
                 and now_ts - x[0] <= SERIES_KEEP_SEC and x[0] >= b_reset_ts]
        b_ser.append([now_ts, b_dr])
        bot_series[b_name] = b_ser

    msg = build_message(data, prev_total, prev_bots, history, title_prefix,
                        include_bot_charts=include_bot_charts, series=series, asset_history=asset_history,
                        asset_series=asset_series, bot_series=bot_series, header_prefix=header_prefix)
    ok, info = _post(msg)
    if ok:
        new_prev_bots = {b["name"]: (b.get("daily_ret") if b.get("daily_ret") is not None else 0.0)
                         for b in data["bots"]}
        _save_state(path, total, new_prev_bots, history, series=series, asset_history=asset_history,
                    asset_series=asset_series, bot_series=bot_series)
    return ok, info


def _process_subset(data, target_names, state_suffix, title_prefix, include_bot_charts=False, state_prefix="", header_prefix=""):
    import copy
    import app
    d_sub = copy.deepcopy(data)
    d_sub["bots"] = [b for b in d_sub.get("bots", []) if str(b.get("name")) in target_names]
    if not d_sub["bots"]:
        return False, "No target bots found"
        
    if include_bot_charts:
        # 매 5분 정각 알림: 봇별 개별 메시지로 분할 발송 (디스코드 2000자 제한 완벽 회피 & 봇별 파동 차트 단독 렌더링)
        results = []
        for b_item in d_sub["bots"]:
            d_single = copy.deepcopy(d_sub)
            d_single["bots"] = [b_item]
            b_asset = b_item.get("ex_balance") if (b_item.get("ex_ok") and b_item.get("ex_balance") is not None) else ((b_item.get("seed") or 0) + (b_item.get("total") or 0))
            b_seed = b_item.get("seed") if b_item.get("seed") else b_asset
            d_single["summary"]["assets"] = b_asset
            d_single["summary"]["cum_delta"] = round(b_asset - b_seed, 2)
            d_single["summary"]["daily_ret"] = b_item.get("daily_ret") or 0.0
            d_single["summary"]["days"] = b_item.get("days", 1.0)
            
            b_name = b_item.get("name")
            state_file = STATE_FILE.replace(".json", f"_{state_prefix}{b_name}.json")
            ok, info = _process_single(d_single, state_file, f" [{b_name} 봇]", include_bot_charts=True, header_prefix=header_prefix)
            results.append(ok)
            time.sleep(0.5)   # 웹훅 레이트리밋 방지
        return any(results), f"5Min Per-Bot Split Sent ({len(results)} bots)"
    else:
        # 매 1분 실시간 알림: 기존 깔끔 그룹 메시지
        assets = 0.0
        seed = 0.0
        for b in d_sub["bots"]:
            bal = b.get("ex_balance") if (b.get("ex_ok") and b.get("ex_balance") is not None) else ((b.get("seed") or 0) + (b.get("total") or 0))
            bseed = b.get("seed") if b.get("seed") else bal
            assets += bal
            seed += bseed
            
        days = max([app.bot_days(b["perf_start"]) for b in d_sub["bots"]] or [1.0])
        cum_ret = round((assets - seed) / seed * 100, 2) if seed else None
        
        valid_bots = [b for b in d_sub["bots"] if b.get("daily_ret") is not None and b.get("seed")]
        if valid_bots:
            tot_s = sum(b["seed"] for b in valid_bots)
            avg_daily = round(sum(b["daily_ret"] * b["seed"] for b in valid_bots) / tot_s, 2) if tot_s else 0.0
        else:
            avg_daily = round(cum_ret / days, 2) if cum_ret is not None else None
            
        d_sub["summary"]["assets"] = round(assets, 2)
        d_sub["summary"]["cum_ret"] = cum_ret
        d_sub["summary"]["cum_delta"] = round(assets - seed, 2)
        d_sub["summary"]["daily_ret"] = avg_daily
        d_sub["summary"]["days"] = round(days, 1)
        
        eff_suffix = f"_{state_prefix}{state_suffix.lstrip('_')}" if state_prefix else state_suffix
        state_file = STATE_FILE.replace(".json", eff_suffix)
        return _process_single(d_sub, state_file, title_prefix, include_bot_charts=False, header_prefix=header_prefix)



def _get_tuned_metrics(b_item, tuning_time_str="2026-09-30 16:20:00"):
    import copy, csv, os, datetime
    new_b = copy.deepcopy(b_item)
    bot_name = new_b.get("name")
    if not bot_name:
        return new_b
    tuning_time = datetime.datetime.strptime(tuning_time_str, "%Y-%m-%d %H:%M:%S")
    
    csv_path = f"/Users/l/project/{bot_name}/data/trade_history.csv"
    wins, losses = 0, 0
    sun20_w, sun20_l, yeok20_w, yeok20_l = 0, 0, 0, 0
    pnl = 0.0
    seq = ""
    last_w, last_l = 0, 0
    
    if os.path.exists(csv_path):
        try:
            with open(csv_path, 'r', encoding='utf-8') as f:
                reader = csv.reader(f)
                for row in reader:
                    if len(row) < 7: continue
                    if row[2] == '청산':
                        t_str = row[0]
                        t_dt = datetime.datetime.strptime(t_str, "%Y-%m-%d %H:%M:%S")
                        if t_dt >= tuning_time:
                            p = float(row[6])
                            pnl += p
                            is_sun = True
                            if len(row) >= 14 and row[13] == '역방향':
                                is_sun = False
                                
                            if p > 0:
                                wins += 1
                                seq = "O" + seq
                                last_w = 0
                                last_l += 1
                                if is_sun: sun20_w += 1
                                else: yeok20_w += 1
                            else:
                                losses += 1
                                seq = "x" + seq
                                last_l = 0
                                last_w += 1
                                if is_sun: sun20_l += 1
                                else: yeok20_l += 1
        except Exception:
            pass
            
    current_bal = float(new_b.get("ex_balance") or ((new_b.get("seed") or 0) + (new_b.get("total") or 0)))
    new_seed = current_bal - pnl
    if new_seed <= 0:
        new_seed = current_bal
        
    new_b["seed"] = new_seed
    new_b["total"] = pnl
    new_b["ex_balance"] = current_bal
    new_b["wins"] = wins
    new_b["losses"] = losses
    new_b["seq"] = seq
    new_b["since_w"] = wins
    new_b["since_l"] = losses
    
    # Force 0 for the output fields
    new_b["sun20_w"] = sun20_w
    new_b["sun20_l"] = sun20_l
    new_b["yeok20_w"] = yeok20_w
    new_b["yeok20_l"] = yeok20_l
    new_b["sun20"] = sun20_w + sun20_l
    new_b["yeok20"] = yeok20_w + yeok20_l
    
    now = datetime.datetime.now()
    diff = (now - tuning_time).total_seconds() / 86400
    new_b["days"] = diff if diff > 1.0 else 1.0
    
    cum_ret = (pnl / new_seed * 100) if new_seed > 0 else 0
    new_b["daily_ret"] = round(cum_ret / new_b["days"], 4)
    new_b["entries_by_period"] = {"1h": 0, "4h": 0, "12h": 0, "24h": 0}
    return new_b


import re
import requests
import datetime

def _clean_change_text(t):
    t = t.strip()
    t = re.sub(r"\(보스\s*\d+단계\s*승인[^\)]*\)", "", t)
    t = re.sub(r"^\[보스 특별 지침(?:\s*반영)?:\s*", "", t)
    t = re.sub(r"^\[봇 이식 및 7대 영역 전수 동기화\]\s*", "8405 BB MR 이식: ", t)
    t = re.sub(r"^\[타임프레임 최적화(?:\s*동기화)?\]\s*", "", t)
    t = re.sub(r"^\[Transplant\]\s*", "이식: ", t)
    t = re.sub(r"^\[QVT_Pullback_Sniper\]\s*", "QVT 눌림목 스나이퍼: ", t)
    t = re.sub(r"^\[전략 \d+ 탑재\]\s*", "", t)
    t = re.sub(r"^\[84\d\d(?:\s*[^\]]*)?\]\s*", "", t)
    m = re.match(r"^\[([^\]]+)\]\s*(.+)$", t)
    if m:
        tag, rest = m.group(1), m.group(2)
        if any(k in tag for k in ["기동", "동기화", "탑재", "반영", "개편", "수정", "최적화", "전략"]):
            t = rest
        else:
            t = f"{tag}: {rest}"
    t = re.sub(r"^`?84\d\d`?\s*(?:봇)?\s*[:\-]\s*", "", t)
    t = re.sub(r"^(?:,?\s*84\d\d(?:\s*봇)?)+\s*[:\-]\s*", "", t)
    t = re.sub(r"^\s*[,/:;\-\)]+\s*", "", t).strip()
    t = t.rstrip("]").strip()
    t = t.strip("[]* -")
    if len(t) > 42:
        t = t[:42] + "..."
    return t


def _get_recent_bot_changes(days=7):
    """
    최근 7일간의 주요 매매전략 및 설정 변경 관련사항을 봇별로 최대 5개씩 표기.
    만약 특정 봇이 7일 이내의 내용이 없으면 최근 것을 최대 5개 표기 (보스 특별 지침).
    - 다중 봇 메타라인/안내문 필터링 강화
    - 개별 봇 로컬 ver.md 우선 수집
    """
    bots = ['8401', '8402', '8403', '8404', '8405', '8406', '8407', '8408', '8409', '8410']
    all_bot_changes = {str(b): [] for b in bots}

    STRAT_KEYWORDS = [
        '전략', '매매', '손익비', '손절', '익절', '본절', 'ATR', 'TP', 'SL',
        '타임프레임', 'TIMEFRAME', '15m', '1h', '4h', '1d', '이식', 'Transplant',
        '볼린저', 'BB', 'MR', '평균회귀', 'BBTS', '추세', '눌림목', 'QVT',
        '퓨전', '스퀴즈', '허스트', 'Hurst', '복리', '사이징', '마진', '증거금',
        '레버리지', '청개구리', '역매매', '추세추종', '진입', '청산', '쿨다운',
        '휩쏘 방어', '수익 수호', 'Donchian', '돌파'
    ]

    SKIP_KEYWORDS = [
        '디스코드', 'discord', '알림', '표기', '폴백', '집계 대상', '그룹', '할당', 'AGENTS.md', '사전 승인', 'Quintuple',
        'Double Approval', 'verify_all', '풀프루프', '차트 툴팁', '좀비', 'HTTP 200',
        '텔레그램', '스코프 충돌', '백업 폴백', '시퀀스', '세션 캐시', '세션 충돌',
        '잔재 백업', 'trade_history', 'read_bot_config', '파싱', '실매매 청산이 0건',
        '버그 수정', 'NameError', '재기동 및 전체', '자가 재기동', '알림 문구',
        '최근 7일간 변경 없는', '타이틀 변경', '발송 순서', 'TradingConfig',
        'core/config.py', 'core/strategy.py & app.py', '유형1 (노랑)',
        '유형2 (빨강)', '유형3 (파랑)', '유형1:', '유형2:', '유형3:',
        '보스 특별 지침 반영', '최근 7일', '웹훅', '임베드', '요약', '존재하는 봇', '없는 봇',
        'DASHBOARD_META', 'DASHBOARD', '관제 메타'
    ]

    # 1. 각 봇의 전용 로컬 ver.md 우선 수집
    for b in bots:
        b_ver_path = f"/Users/l/project/{b}/ver.md"
        if os.path.exists(b_ver_path):
            try:
                with open(b_ver_path, 'r', encoding='utf-8') as bf:
                    b_blocks = re.split(r'\n## v', bf.read())
                for blk in b_blocks[1:]:
                    b_lines = blk.strip().split('\n')
                    b_date = None
                    b_changes = []
                    b_in = False
                    for bl in b_lines:
                        bl = bl.strip()
                        if bl.startswith('Date:'):
                            b_date = bl.split(':', 1)[1].strip()
                        elif bl.startswith('### 변경 내용'):
                            b_in = True
                        elif b_in and bl.startswith('###'):
                            b_in = False
                        elif b_in and bl:
                            t = bl.lstrip('*').lstrip('-').strip()
                            if t: b_changes.append(t)
                    if not b_date: continue
                    try:
                        b_dt = datetime.datetime.strptime(b_date, '%Y-%m-%d')
                    except Exception:
                        continue
                    for bl in b_changes:
                        test_bl = re.sub(r'\(보스\s*\d+단계\s*승인[^\)]*\)', '', bl)
                        if any(sk in test_bl for sk in SKIP_KEYWORDS): continue
                        if not any(sk in test_bl for sk in STRAT_KEYWORDS): continue
                        bot_mentions = re.findall(r'84\d\d', test_bl)
                        if len(set(bot_mentions)) > 1: continue
                        clean_t = _clean_change_text(test_bl)
                        if not clean_t: continue
                        entry = f"({b_dt.strftime('%m/%d')}) {clean_t}"
                        if not any(clean_t in e for _, e in all_bot_changes[b]):
                            all_bot_changes[b].append((b_dt, entry))
            except Exception:
                pass

    # 2. 8888 중앙 관제 ver.md 보조 수집 (단일 봇만 명시된 전략 변경 한정)
    ver_8888 = os.path.join(_DIR, 'ver.md')
    if os.path.exists(ver_8888):
        try:
            with open(ver_8888, 'r', encoding='utf-8') as f:
                blocks = re.split(r'\n## v', f.read())
            for block in blocks[1:]:
                lines = block.strip().split('\n')
                date_str = None
                change_lines = []
                in_changes = False
                for line in lines:
                    line = line.strip()
                    if line.startswith('Date:'):
                        date_str = line.split(':', 1)[1].strip()
                    elif line.startswith('### 변경 내용'):
                        in_changes = True
                    elif in_changes and line.startswith('###'):
                        in_changes = False
                    elif in_changes and line:
                        t = line.lstrip('*').lstrip('-').strip()
                        if t: change_lines.append(t)
                if not date_str: continue
                try:
                    dt = datetime.datetime.strptime(date_str, '%Y-%m-%d')
                except Exception:
                    continue

                for line in change_lines:
                    test_l = re.sub(r'\(보스\s*\d+단계\s*승인[^\)]*\)', '', line)
                    if any(sk in test_l for sk in SKIP_KEYWORDS): continue
                    if not any(sk in test_l for sk in STRAT_KEYWORDS): continue
                    bot_mentions = re.findall(r'84\d\d', test_l)
                    if len(set(bot_mentions)) != 1: continue # 정확히 1개 봇만 언급된 경우만 수집 (다중 봇 메타라인 원천 배제)
                    b = bot_mentions[0]
                    # 이식의 공여자(Donor) 봇인 경우(예: '후 8405 두뇌 이식') 해당 봇의 변경이 아니므로 제외
                    if f"후 {b}" in test_l or f"{b} 두뇌" in test_l: continue
                    if b in all_bot_changes and len(all_bot_changes[b]) < 5:
                        clean_t = _clean_change_text(test_l)
                        if clean_t:
                            entry = f"({dt.strftime('%m/%d')}) {clean_t}"
                            if not any(clean_t in e for _, e in all_bot_changes[b]):
                                all_bot_changes[b].append((dt, entry))
        except Exception:
            pass

    now = datetime.datetime.now()
    cutoff = now - datetime.timedelta(days=days)

    BOT_DEFAULTS = {
        '8401': 'EMA 추세 눌림목 V2 (4h) 전략 정상 가동 중',
        '8402': 'ROC16 모멘텀 돌파 (4h) 전략 정상 가동 중',
        '8403': 'BB MR 볼린저 평균회귀 (15m) 전략 정상 가동 중',
        '8404': 'TTM 스퀴즈 + 허스트 퓨전 (1h) 전략 가동 중',
        '8405': 'Donchian20 돌파 (4h) 전략 가동 중',
        '8406': '적응형 올인원 앙상블 (1h·4h MTF) 전략 가동 중',
        '8407': 'Donchian20 돌파 (1h) 전략 가동 중',
        '8408': 'BBTS 변동성 돌파 (1h) 전략 가동 중',
        '8409': 'EMA 추세 눌림목 V2 (4h) 전략 정상 가동 중',
        '8410': 'ROC16 모멘텀 돌파 (4h) 전략 정상 가동 중',
    }

    bot_changes = {}
    for b in bots:
        all_bot_changes[b].sort(key=lambda x: x[0], reverse=True)
        within_7d = [entry for dt, entry in all_bot_changes[b] if dt >= cutoff]
        if within_7d:
            bot_changes[b] = within_7d[:5]
        else:
            fallback = [entry for _, entry in all_bot_changes[b][:5]]
            if not fallback:
                fallback = [f"(최근 변경 없음) {BOT_DEFAULTS.get(b, '전략 정상 가동 중')}"]
            bot_changes[b] = fallback

    return bot_changes


def _classify_groups(bots):
    """
    초기화 시점(perf_start) 기준 경과 일수에 따른 4개 그룹 동적 분류:
    - 그룹1 : 초기화 이후 7일 이내 경과 봇 (days <= 7.0)
    - 그룹2 : 초기화 이후 14일 이내 경과 봇 (7.0 < days <= 14.0)
    - 그룹3 : 초기화 이후 21일 이내 경과 봇 (14.0 < days <= 21.0)
    - 그룹4 : 초기화 이후 21일 초과 경과 봇 (days > 21.0)
    """
    import time
    g1, g2, g3, g4 = set(), set(), set(), set()
    now_ts = time.time()
    for b in bots:
        name = str(b.get("name") or b.get("id"))
        perf_start = b.get("perf_start")
        days = 0.0
        if perf_start:
            try:
                t0 = time.mktime(time.strptime(str(perf_start)[:19], "%Y-%m-%d %H:%M:%S"))
                days = max(0.0, (now_ts - t0) / 86400.0)
            except Exception:
                days = 0.0
        
        if days <= 7.0:
            g1.add(name)
        elif days <= 14.0:
            g2.add(name)
        elif days <= 21.0:
            g3.add(name)
        else:
            g4.add(name)
    return g1, g2, g3, g4


def _bot_live_balance(b):
    if b.get("ex_ok") and b.get("ex_balance") is not None:
        return float(b["ex_balance"])
    return float((b.get("seed") or 0.0) + (b.get("total") or 0.0))


def load_or_init_virtual_reset_baseline(bots, baseline_path=VIRTUAL_RESET_FILE):
    """Load persistent virtual-reset T0 baseline without modifying any real bot files."""
    doc = None
    if os.path.exists(baseline_path):
        try:
            with open(baseline_path, "r", encoding="utf-8") as f:
                doc = json.load(f)
        except Exception:
            doc = None

    changed = False
    if not isinstance(doc, dict) or not doc.get("reset_at") or not isinstance(doc.get("seeds"), dict):
        now_ts = time.time()
        doc = {
            "reset_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now_ts)),
            "reset_ts": now_ts,
            "virtual_seed_per_bot": 10.0,
            "seeds": {},
        }
        changed = True
    if float(doc.get("virtual_seed_per_bot") or 0.0) != 10.0:
        doc["virtual_seed_per_bot"] = 10.0
        changed = True

    seeds = doc.setdefault("seeds", {})
    for b in (bots or []):
        bid = str(b.get("name") or "")
        if not bid:
            continue
        if bid not in seeds or float(seeds.get(bid) or 0.0) <= 0.0:
            seeds[bid] = max(0.0, float(_bot_live_balance(b)))
            changed = True

    if changed:
        os.makedirs(os.path.dirname(baseline_path), exist_ok=True)
        tmp = baseline_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
        os.replace(tmp, baseline_path)
    return doc


def build_virtual_reset_data(data, baseline_path=VIRTUAL_RESET_FILE):
    """Return a deep-copied data payload recalculated as if all bots reset at virtual T0 with $10 seed each."""
    import copy
    import app

    d_sim = copy.deepcopy(data)
    bots = d_sim.get("bots") or []
    baseline = load_or_init_virtual_reset_baseline(bots, baseline_path=baseline_path)
    t0_str = str(baseline["reset_at"])
    sim_days = app.bot_days(t0_str)
    sim_seed_unit = float(baseline.get("virtual_seed_per_bot") or 10.0)

    tot_assets = 0.0
    tot_seed = 0.0
    for b in bots:
        bid = str(b.get("name") or "")
        live_bal = _bot_live_balance(b)
        t0_real = float(baseline["seeds"].get(bid) or live_bal)
        ratio = (live_bal / t0_real) if t0_real > 0 else 1.0
        sim_seed = sim_seed_unit
        sim_bal = round(sim_seed * ratio, 4)
        pnl = round(sim_bal - sim_seed, 4)
        b["perf_start"] = t0_str
        b["seed"] = sim_seed
        b["ex_balance"] = sim_bal
        b["balance"] = sim_bal
        b["total"] = pnl
        b["days"] = round(sim_days, 1)
        cum_ret = round((pnl / sim_seed) * 100.0, 2) if sim_seed > 0 else 0.0
        b["daily_ret"] = round(cum_ret / sim_days, 2) if sim_days > 0 else 0.0

        folder = b.get("folder") or bid
        csv_path = os.path.join(app.BASE, folder, "data", "trade_history.csv")
        if os.path.exists(csv_path):
            try:
                hm = app.hist_metrics(csv_path, t0_str, pos_count=len(b.get("positions") or []))
                for hk in (
                    "since_w", "since_l", "since_orders", "seq",
                    "sun20", "yeok20", "sun20_w", "sun20_l", "yeok20_w", "yeok20_l",
                    "w24", "l24", "w20", "l20", "last20_events", "entries_by_period",
                ):
                    if hk in hm:
                        b[hk] = hm[hk]
                b["wins"] = hm.get("since_w", 0)
                b["losses"] = hm.get("since_l", 0)
            except Exception:
                pass
        tot_assets += sim_bal
        tot_seed += sim_seed

    sim_cum_ret = round((tot_assets - tot_seed) / tot_seed * 100.0, 2) if tot_seed > 0 else 0.0
    valid_bots = [b for b in bots if b.get("daily_ret") is not None and b.get("seed")]
    if valid_bots:
        tot_s = sum(b["seed"] for b in valid_bots)
        sim_daily = round(sum(b["daily_ret"] * b["seed"] for b in valid_bots) / tot_s, 2) if tot_s else 0.0
    else:
        sim_daily = round(sim_cum_ret / sim_days, 2) if sim_days > 0 else 0.0

    summary = d_sim.setdefault("summary", {})
    summary["assets"] = round(tot_assets, 2)
    summary["cum_ret"] = sim_cum_ret
    summary["cum_delta"] = round(tot_assets - tot_seed, 2)
    summary["daily_ret"] = sim_daily
    summary["days"] = round(sim_days, 1)
    return d_sim


def _process_total_summary(data, state_filename="discord_state_total.json", header_prefix=""):
    """
    [보스 특별 지침: 전체 10개 봇 Total 통합 요약 알림]
    포맷:
    YYYY-MM-DD HH:MM:SS
    ======================================
    📊 Total - 10개 봇 (xx.x일) : xx.xx +x.xx +xx.xx%
      (00/00|00/03 38W/55L 4/2,10/10 : 8/10 62 406)
    ======================================
    """
    state_file = os.path.join(_DIR, state_filename)
    prev_total, prev_bots, history, prev_sub_total, series, asset_history, asset_series, bot_series = _load_state(state_file)

    active_names = ["8401", "8402", "8403", "8404", "8405", "8406", "8407", "8408", "8409", "8410"]
    bots = [b for b in data.get("bots", []) if str(b.get("name")) in active_names]

    assets = 0.0
    seed = 0.0
    profit_bots = 0
    loss_bots = 0
    for b in bots:
        bal = b.get("ex_balance") if (b.get("ex_ok") and b.get("ex_balance") is not None) else ((b.get("seed") or 0) + (b.get("total") or 0))
        bseed = b.get("seed") if b.get("seed") else bal
        assets += bal
        seed += bseed
        diff_u = bal - bseed
        if diff_u > 0.005:
            profit_bots += 1
        elif diff_u < -0.005:
            loss_bots += 1

    import app
    days_list = [app.bot_days(b["perf_start"]) for b in bots if b.get("perf_start")]
    days = max(days_list) if days_list else data.get("summary", {}).get("days", 1.0)
    head_days = f"{days:.1f}일" if days is not None else "—"

    cum_delta = round(assets - seed, 2)
    if abs(cum_delta) < 0.005:
        cum_delta = 0.0
    valid_bots = [b for b in bots if b.get("daily_ret") is not None and b.get("seed")]
    if valid_bots:
        tot_s = sum(b["seed"] for b in valid_bots)
        avg_daily = round(sum(b["daily_ret"] * b["seed"] for b in valid_bots) / tot_s, 2) if tot_s else 0.0
    else:
        cum_ret = round((assets - seed) / seed * 100, 2) if seed else 0.0
        avg_daily = round(cum_ret / days, 2) if days else 0.0
    if abs(avg_daily) < 0.005:
        avg_daily = 0.0

    assets = round(assets, 2)
    now_ts = time.time()
    reset_cutoff_ts = _min_reset_epoch(bots)

    # 시계열 갱신 (초기화 이전 표본 자동 배제)
    series = [x for x in (series or []) if isinstance(x, (list, tuple)) and len(x) == 2
              and now_ts - x[0] <= SERIES_KEEP_SEC and x[0] >= reset_cutoff_ts]
    series.append([now_ts, avg_daily])

    asset_series = [x for x in (asset_series or []) if isinstance(x, (list, tuple)) and len(x) == 2
                    and now_ts - x[0] <= SERIES_KEEP_SEC and x[0] >= reset_cutoff_ts]
    asset_series.append([now_ts, assets])

    asset_str = f"{assets:.2f} "
    delta_str = f"{cum_delta:+.2f} "
    ret_str = f"{avg_daily:+.2f}%"
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())

    def _safe_int(val):
        try:
            return int(val or 0)
        except (ValueError, TypeError):
            return 0

    ent1 = sum(_safe_int((b.get("entries_by_period") or {}).get("1h")) for b in bots)
    ent4 = sum(_safe_int((b.get("entries_by_period") or {}).get("4h")) for b in bots)
    ent12 = sum(_safe_int((b.get("entries_by_period") or {}).get("12h")) for b in bots)
    ent24 = sum(_safe_int((b.get("entries_by_period") or {}).get("24h")) for b in bots)
    sw = sum(_safe_int(b.get("since_w")) for b in bots)
    sl = sum(_safe_int(b.get("since_l")) for b in bots)
    w24 = sum(_safe_int(b.get("w24")) for b in bots)
    l24 = sum(_safe_int(b.get("l24")) for b in bots)

    all_events = []
    for b in bots:
        for ev in (b.get("last20_events") or []):
            if isinstance(ev, (list, tuple)) and len(ev) >= 2:
                try:
                    all_events.append((float(ev[0] or 0.0), 1 if int(ev[1]) == 1 else 0))
                except (ValueError, TypeError):
                    pass
    if all_events:
        all_events.sort(key=lambda x: x[0])
        recent20 = all_events[-20:]
        w20 = sum(1 for _, win in recent20 if win == 1)
        l20 = sum(1 for _, win in recent20 if win == 0)
    else:
        w20 = sum(_safe_int(b.get("w20")) for b in bots)
        l20 = sum(_safe_int(b.get("l20")) for b in bots)

    holding_bots = [
        b for b in bots
        if (_safe_int(b.get("ex_poslong")) + _safe_int(b.get("ex_posshort"))) > 0
        or bool(b.get("positions"))
        or bool(b.get("holding"))
    ]
    pos_bots = len(holding_bots)
    pos_pb = 0
    pos_lb = 0
    for b in holding_bots:
        _up = b.get("ex_upnl")
        if _up is None and isinstance(b.get("live_positions"), list):
            _up = sum(float(p.get("upnl") or 0.0) for p in b["live_positions"] if isinstance(p, dict))
        try:
            _up_f = float(_up or 0.0)
        except (ValueError, TypeError):
            _up_f = 0.0
        if _up_f > 0:
            pos_pb += 1
        elif _up_f < 0:
            pos_lb += 1
    pos_wl_str = f"{pos_pb}-{pos_lb}" if max(pos_pb, pos_lb) >= 10 else f"{pos_pb}{pos_lb}"

    flat_bots = max(0, len(bots) - profit_bots - loss_bots)
    if max(profit_bots, flat_bots, loss_bots) >= 10:
        wfl_str = f"{profit_bots}-{flat_bots}-{loss_bots}"
    else:
        wfl_str = f"{profit_bots}{flat_bots}{loss_bots}"

    lines = [ts]
    if header_prefix:
        lines.append(str(header_prefix))
    lines.extend([
        "=" * 38,
        f"📊 Total - {len(bots)}개 봇 ({head_days}) : {asset_str}{delta_str}{ret_str}",
        f"  ({ent1:02d}/{ent4:02d}|{ent12:02d}/{ent24:02d} {sw:02d}W/{sl:02d}L {w24}/{l24},{w20}/{l20} : {pos_bots}/{len(bots)} {pos_wl_str} {wfl_str})",
        "=" * 38
    ])
    msg = "\n".join(lines)

    ok, info = _post(msg)
    if ok:
        _save_state(state_file, avg_daily, {}, history, series=series, asset_history=asset_history, asset_series=asset_series)
    return ok, info


def tick(data, tick_count=0, include_bot_charts=False, sim_reset=False):
    """집계 1건을 받아 디스코드 알림 발송 및 상태 갱신. sim_reset=True면 비파괴 가상 초기화 기준(:02/:07..:57) 발송."""
    header_prefix = VIRTUAL_RESET_HEADER if sim_reset else ""
    state_prefix = "sim_" if sim_reset else ""
    total_state_file = "discord_state_sim_total.json" if sim_reset else "discord_state_total.json"

    if sim_reset:
        data = build_virtual_reset_data(data)

    info_changes = "Skipped(Sim)" if sim_reset else "None"
    try:
        import time
        changes = None if sim_reset else _get_recent_bot_changes(days=7)
        if changes:
            embeds = []
            desc = ""
            for b in sorted(changes.keys()):
                lines = "\n".join([f"- {c}" if not c.startswith('- ') else c for c in changes[b][:5]])
                desc += f"**[{b}]**\n{lines}\n\n"
            if desc:
                embeds.append({
                    "title": "🛠️ 봇별 매매전략 및 설정 변경 요약 (최근 7일)",
                    "description": desc.strip(),
                    "color": 15158332
                })
                changes_mtime = 0.0
                if os.path.exists(CHANGES_WEBHOOK_FILE) and open(CHANGES_WEBHOOK_FILE, "r").read().strip():
                    webhook_url = open(CHANGES_WEBHOOK_FILE, "r").read().strip()
                    changes_mtime = os.path.getmtime(CHANGES_WEBHOOK_FILE)
                else:
                    webhook_url = open(WEBHOOK_FILE, "r").read().strip()
                skip_changes_404 = False
                _c404_path = "/tmp/discord_changes_404_cache.json"
                if changes_mtime > 0 and os.path.exists(_c404_path):
                    try:
                        _c404 = json.load(open(_c404_path, "r", encoding="utf-8"))
                        if abs(float(_c404.get("mtime", 0)) - changes_mtime) < 1e-3 and time.time() < float(_c404.get("until", 0)):
                            skip_changes_404 = True
                    except Exception:
                        pass
                if skip_changes_404:
                    info_changes = "Skipped(404)"
                else:
                    with _direct_requests_session() as sess:
                        res = sess.post(webhook_url, json={"embeds": embeds}, timeout=10)
                    if res.status_code in (200, 204):
                        info_changes = "OK"
                    else:
                        info_changes = f"Fail(status={res.status_code})"
                        if res.status_code == 404 and changes_mtime > 0:
                            try:
                                json.dump({"mtime": changes_mtime, "until": time.time() + 86400}, open(_c404_path, "w", encoding="utf-8"))
                            except Exception:
                                pass
                    time.sleep(1)
    except Exception as e:
        print(f"변경 요약 전송 실패: {e}")
        info_changes = f"Fail({e})"

    import time

    # 전략 유형별 봇 그룹 분류 (유형3 -> 유형2 -> 유형1 역순 발송)
    # 유형3: 8404, 8408 (Various Fusion 다양한 퓨전 전략)
    # 유형2: 8403, 8405, 8407 (BB MR 평균회귀 / Donchian 돌파 전략)
    # 유형1: 8401, 8402, 8409, 8410 (4h 추세눌림 V2 · ROC16 모멘텀 돌파 전략)
    types = [
        (3, "유형3 Various Fusion · 적응형 앙상블", ["8404", "8406", "8408"]),
        (2, "유형2 BB MR 평균회귀", ["8403", "8405", "8407"]),
        (1, "유형1 4h 추세눌림·ROC모멘텀", ["8401", "8402", "8409", "8410"]),
    ]
    type_results = []
    for t_num, t_title, t_bots in types:
        ok_t, info_t = _process_subset(
            data, t_bots, f"_type{t_num}.json", t_title,
            include_bot_charts=include_bot_charts, state_prefix=state_prefix, header_prefix=header_prefix,
        )
        type_results.append((f"T{t_num}", ok_t, info_t))
        time.sleep(1)

    # [보스 지시 2026-12-14] 월 +4% 달성 가능성 순위별 집계 (3순위 -> 2순위 -> 1순위)
    ranks = [
        (3, "3순위 장기보완·검증필요", ["8401", "8405", "8406", "8409", "8410"]),
        (2, "2순위 조건부 유망", ["8402", "8403", "8408"]),
        (1, "1순위 월4%+ 최유력 에이스", ["8404", "8407"]),
    ]
    rank_results = []
    for r_num, r_title, r_bots in ranks:
        ok_r, info_r = _process_subset(
            data, r_bots, f"_rank{r_num}.json", r_title,
            include_bot_charts=False, state_prefix=state_prefix, header_prefix=header_prefix,
        )
        rank_results.append((f"R{r_num}", ok_r, info_r))
        time.sleep(1)

    # [보스 지시 2026-12-21] 전체 10개 봇 Total 통합 요약 알림은 매 회차 맨 마지막에 발송
    ok_tot, info_tot = _process_total_summary(data, state_filename=total_state_file, header_prefix=header_prefix)
    time.sleep(1)

    all_results = type_results + rank_results + [("Total", ok_tot, info_tot)]
    any_ok = any(ok for _, ok, _ in all_results)
    info_all = " / ".join([f"{name}:{inf}" for name, _, inf in all_results]) if all_results else "None"
    return any_ok, f"Changes:{info_changes} / {info_all}"


if __name__ == "__main__":
    # 단독 테스트: app.collect()로 현재 집계를 가져와 발송
    import app
    ok, info = tick(app.collect())
    print(f"[DISCORD] 발송 {'성공' if ok else '실패'}: {info}")
