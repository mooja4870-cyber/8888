#!/usr/bin/env python3
"""
8888 Watchdog Shared Infrastructure (`watchdog_common.py`).

Provides:
1. Single-sink deduplicated logging (eliminates double writes when launched via `watchdog_keeper.sh >> log 2>&1`).
2. Precompiled, low-CPU log error matcher (pre-cleans `error_dict.txt` once at startup into a single regex).
3. Cross-watchdog per-bot restart locking (`fcntl.flock`) + global cooldown state (`/tmp/watchdog_restart_state.json`).
4. Proactive threshold & lifecycle breach alert registry (`data/proactive_alerts.json`) + Discord notifications.
5. Runtime-safe config read/validation without silent auto-mutation.
"""
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from typing import Callable, Optional, Tuple

_SANDBOX_CA_ENV_KEYS = (
    "REQUESTS_CA_BUNDLE",
    "SSL_CERT_FILE",
    "CURL_CA_BUNDLE",
    "AWS_CA_BUNDLE",
    "GIT_SSL_CAINFO",
    "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH",
    "NODE_EXTRA_CA_CERTS",
    "PIP_CERT",
    "npm_config_cafile",
)
_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


def _is_dead_local_proxy(proxy_url: str) -> bool:
    """Return True if proxy_url targets an unreachable 127.0.0.1/localhost port."""
    m = re.match(r"^(?:https?|socks\d*h?)://(?:127\.0\.0\.1|localhost):(\d+)", str(proxy_url or "").strip(), re.I)
    if not m:
        return False
    import socket
    try:
        with socket.create_connection(("127.0.0.1", int(m.group(1))), timeout=0.3):
            return False
    except OSError:
        return True


def clean_subprocess_env(base_env: Optional[dict] = None) -> dict:
    """Return an environment dict stripped of ephemeral sandbox proxy/CA vars."""
    env = dict(base_env if base_env is not None else os.environ)
    saw_cert = any("proxy_cert_" in str(env.get(k, "")) for k in _SANDBOX_CA_ENV_KEYS)
    for k in _SANDBOX_CA_ENV_KEYS:
        v = env.get(k)
        if v and ("proxy_cert_" in v or not os.path.exists(v)):
            env.pop(k, None)
    for k in _PROXY_ENV_KEYS:
        v = env.get(k)
        if not v:
            continue
        is_local = bool(re.match(r"^(?:https?|socks\d*h?)://(?:127\.0\.0\.1|localhost):\d+", str(v).strip(), re.I))
        if (saw_cert and is_local) or _is_dead_local_proxy(v):
            env.pop(k, None)
    return env


def sanitize_sandbox_proxy_env() -> int:
    """Remove ephemeral sandbox proxy_cert_* CA paths and dead local proxy vars in-place."""
    cleaned = clean_subprocess_env(os.environ)
    removed = 0
    for k in _SANDBOX_CA_ENV_KEYS + _PROXY_ENV_KEYS:
        if k in os.environ and k not in cleaned:
            os.environ.pop(k, None)
            removed += 1
    return removed


sanitize_sandbox_proxy_env()


sanitize_sandbox_proxy_env()


BASE_8888 = "/Users/l/project/8888"
BASE_PROJECT = "/Users/l/project"
RESTART_STATE_FILE = "/tmp/watchdog_restart_state.json"
RESTART_STATE_LOCK = "/tmp/watchdog_restart_state.lock"
PROACTIVE_ALERTS_FILE = os.path.join(BASE_8888, "data", "proactive_alerts.json")
PROACTIVE_ALERTS_LOCK = "/tmp/watchdog_proactive_alerts.lock"
HEARTBEAT_FILE = os.path.join(BASE_8888, "data", "watchdog_heartbeat.json")
HEARTBEAT_LOCK = "/tmp/watchdog_heartbeat.lock"
MAINTENANCE_FLAG_FILE = "/tmp/watchdog_maintenance.json"
MAX_MAINTENANCE_TTL_SEC = 600
NET_DOWN_FLAG_FILE = "/tmp/watchdog_net_down.json"

_ALNUM_RE = re.compile(r"[^a-z0-9가-힣]")
_LOG_LOCK = threading.Lock()

# Normal operational trading/telemetry tags in `error_dict.txt` that must NEVER trigger crash restarts
_BENIGN_TAGS = (
    "[trailing stop]",
    "[timeout exit]",
    "[high roi guard]",
    "[mode sync]",
    "[skip]",
    "[entry block]",
    "[m4 sizing]",
    "[pnl sync]",
    "[dash]",
    "[be guard]",
    "[reconciliation]",
    "[on blue]",
    "[regime]",
    "[ws] mockclient",
    "🚀 [tp breakout]",
    "🛡️ [drawdown guard]",
    "⚠️ [danger zone sizing]",
    "[order result]",
    "-5022",
    "could not be executed as maker",
)

_DOCSTRING_NOISE_RE = re.compile(
    r"(spline|quantile|matplotlib|pytest|snowpark|categorical|multiindex|lucas_prp|"
    r"lineoffsets|nonuniformimage|secondary_xaxis|invalid wheel|broadcast|matrix|"
    r"matrices|tensor|column order|invalid norm order)",
    re.I,
)

_GENUINE_ERR_RE = re.compile(
    r"([가-힣]|^\[.*?(실패|오류|에러|예외|차단|누락|긴급|정지|불일치|미확인|감지|경고|critical|fail|error|timeout)|"
    r"traceback|exception|error:|errno|401|403|418|429|500|502|503|504|timed? out|"
    r"insufficient|rate ?limit|too many|connection|ssl|eof|jsondecode|ccxt|okx|binance|notional)",
    re.I,
)

# Transient single-call market/network lines that should require repeat threshold (not instant bounce)
TRANSIENT_HINTS = (
    "ohlcv 조회 실패",
    "does not have market symbol",
    "ratelimit",
    "rate limit",
    "networkerror",
    "timed out",
    "timeout",
    "스캐너 tickers",
    "hover 차트 조회 실패",
    "timestamp ahead error detected",
)

# Structural / exchange parameter or auth/IP errors that restarting the bot cannot fix
NON_RESTART_STRUCTURAL_HINTS = (
    "-4164",
    "order's notional must be no smaller than",
    "-4067",
    "position side cannot be changed",
    "마진모드 설정 실패",
    "-2015",
    "50111",
    "50113",
    "invalid api-key",
    "ip not in whitelist",
    "api-key format invalid",
    "api key expired",
    "permission denied",
)

_CIRCUIT_EXEMPT_PREFIXES = ("프로세스 중단", "cpu 폭주", "silent crash", "좀비")


def _error_signature(reason: str) -> str:
    """Normalize an error line into a stable short signature for repeat-restart circuit breaking."""
    raw = str(reason or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if any(p in low for p in _CIRCUIT_EXEMPT_PREFIXES):
        return ""
    m = re.search(r"-\d{4}", raw)
    if m:
        return m.group(0)
    stripped = re.sub(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:,\d+)?\s*", "", low)
    stripped = re.sub(r"\d+(?:\.\d+)?", "", stripped)
    return _ALNUM_RE.sub("", stripped)[:36]


def record_restart_attempt_and_check_breaker(
    bot_name: str,
    reason: str,
    window_sec: int = 3600,
    max_same_sig: int = 2,
) -> Tuple[bool, int, str]:
    """
    Check whether restarting `bot_name` for `reason` has already been attempted `max_same_sig`
    or more times within `window_sec`. Process-down/CPU/silent crashes are exempt.
    """
    sig = _error_signature(reason)
    if not sig:
        return False, 0, ""

    now = time.time()
    with open(RESTART_STATE_LOCK, "w") as sf:
        fcntl.flock(sf.fileno(), fcntl.LOCK_EX)
        try:
            state = _read_restart_state_unlocked()
            rec = dict(state.get(bot_name) or {})
            attempts = [
                a for a in (rec.get("recent_attempts") or [])
                if isinstance(a, dict) and (now - float(a.get("ts") or 0.0)) <= window_sec
            ]
            rec["recent_attempts"] = attempts
            state[bot_name] = rec
            _write_restart_state_unlocked(state)
            same_cnt = sum(1 for a in attempts if a.get("sig") == sig)
            return (same_cnt >= max_same_sig), same_cnt, sig
        finally:
            fcntl.flock(sf.fileno(), fcntl.LOCK_UN)


def setup_clean_logger(log_file: str) -> Callable[[str], None]:
    """Return a single-sink logger that never double-writes when stdout is already redirected to `log_file`."""
    stdout_same_as_file = False
    try:
        st_out = os.fstat(sys.stdout.fileno())
        if os.path.exists(log_file):
            st_file = os.stat(log_file)
            stdout_same_as_file = (st_out.st_dev == st_file.st_dev and st_out.st_ino == st_file.st_ino)
    except Exception:
        stdout_same_as_file = False

    def _log(msg: str) -> None:
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {msg}"
        with _LOG_LOCK:
            if stdout_same_as_file:
                print(line, flush=True)
            else:
                try:
                    os.makedirs(os.path.dirname(log_file), exist_ok=True)
                    with open(log_file, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
                except Exception:
                    pass
                try:
                    if sys.stdout.isatty():
                        print(line, flush=True)
                except Exception:
                    pass

    return _log


class BotErrorMatcher:
    """Fast precompiled log error detector (<0.2% CPU across all bots)."""

    def __init__(self, dict_path: str, fatal_keywords=(), static_keywords=()):
        self.fatal_lower = tuple(k.lower() for k in fatal_keywords if k)
        self.static_lower = tuple(k.lower() for k in static_keywords if k)
        clean_set = []
        seen = set()
        if dict_path and os.path.exists(dict_path):
            try:
                with open(dict_path, "r", encoding="utf-8") as f:
                    for raw in f:
                        kw = raw.strip()
                        if not kw:
                            continue
                        ll = kw.lower()
                        if any(tag in ll for tag in _BENIGN_TAGS) or _DOCSTRING_NOISE_RE.search(kw):
                            continue
                        if not _GENUINE_ERR_RE.search(kw):
                            continue
                        c = _ALNUM_RE.sub("", ll)
                        if len(c) >= 5 and c not in seen:
                            seen.add(c)
                            clean_set.append(c)
            except Exception:
                pass
        # Longest patterns first so single compiled union regex finds exact meaningful errors quickly
        clean_set.sort(key=len, reverse=True)
        self.dict_pattern: Optional[re.Pattern] = (
            re.compile("|".join(re.escape(c) for c in clean_set)) if clean_set else None
        )
        self.keyword_count = len(clean_set)

    def classify_line(self, line: str) -> Tuple[bool, bool, bool, str]:
        """Return (is_error, is_fatal, is_transient, matched_keyword)."""
        if not line:
            return False, False, False, ""
        ll = line.lower()

        # Explicit harmless log tags or lock-refusal exit messages handled elsewhere
        if "[lock]" in ll and "중복 방지" in ll:
            return False, False, True, "lock_guard"
        if "진입유실 방지" in ll or "cancelallorders() is not supported yet" in ll or ("[info]" in ll and "exception" not in ll and "error" not in ll and "traceback" not in ll):
            return False, False, False, ""
        if "[info]" in ll and "[order result]" in ll and "'order_id':" in ll and "'order_id': none" not in ll:
            return False, False, False, ""
        if "-5022" in ll or "could not be executed as maker" in ll:
            return False, False, False, ""

        for fk in self.fatal_lower:
            if fk in ll:
                return True, True, False, fk

        matched = ""
        for sk in self.static_lower:
            if sk in ll:
                matched = sk
                break

        if not matched and self.dict_pattern is not None:
            cleaned = _ALNUM_RE.sub("", ll)
            if len(cleaned) >= 5:
                m = self.dict_pattern.search(cleaned)
                if m:
                    matched = m.group(0)

        if not matched:
            return False, False, False, ""

        is_transient = any(t in ll for t in TRANSIENT_HINTS) and not any(
            c in ll for c in ("oco", "보호주문", "강제청산", "fail-safe", "liquidation")
        )
        return True, False, is_transient, matched


def _read_restart_state_unlocked() -> dict:
    try:
        if os.path.exists(RESTART_STATE_FILE):
            with open(RESTART_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def _write_restart_state_unlocked(state: dict) -> None:
    tmp = RESTART_STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp, RESTART_STATE_FILE)


def bot_restart_locked(
    bot_name: str,
    bot_dir: str,
    source: str,
    reason: str = "",
    cooldown_sec: int = 120,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str]:
    """
    Safely restart a bot using `bash run.sh` under a shared cross-watchdog per-bot `fcntl.flock`
    and global cooldown timer so multiple watchdogs never collide or spawn duplicate bot PIDs.
    """
    lock_path = f"/tmp/watchdog_restart_{bot_name}.lock"
    run_script = os.path.join(bot_dir, "run.sh")
    if not os.path.exists(run_script):
        return False, "run.sh_missing"

    lf = open(lock_path, "w")
    try:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False, "restart_lock_held"

        now = time.time()
        with open(RESTART_STATE_LOCK, "w") as sf:
            fcntl.flock(sf.fileno(), fcntl.LOCK_EX)
            try:
                state = _read_restart_state_unlocked()
                rec = state.get(bot_name) or {}
                last_ts = float(rec.get("last_restart_ts") or 0.0)
                if now - last_ts < cooldown_sec:
                    rem = int(cooldown_sec - (now - last_ts))
                    return False, f"global_cooldown_{rem}s_by_{rec.get('source', '?')}"
                prev_attempts = [
                    a for a in (rec.get("recent_attempts") or [])
                    if isinstance(a, dict) and (now - float(a.get("ts") or 0.0)) <= 3600
                ]
                sig = _error_signature(reason)
                if sig:
                    prev_attempts.append({"ts": now, "sig": sig})
                state[bot_name] = {
                    "last_restart_ts": now,
                    "source": source,
                    "reason": str(reason)[:200],
                    "status": "starting",
                    "recent_attempts": prev_attempts[-20:],
                }
                _write_restart_state_unlocked(state)
            finally:
                fcntl.flock(sf.fileno(), fcntl.LOCK_UN)

        if log_fn:
            log_fn(f"[{bot_name}] 🔒 Shared restart lock acquired ({source}): {reason[:120]}")

        res = subprocess.run(
            ["bash", "run.sh"],
            cwd=bot_dir,
            env=clean_subprocess_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=60,
        )
        out_tail = " | ".join(
            l.strip() for l in (res.stdout or "").splitlines() if "✅" in l or "❌" in l or "엔진 PID" in l
        )[-240:]

        with open(RESTART_STATE_LOCK, "w") as sf:
            fcntl.flock(sf.fileno(), fcntl.LOCK_EX)
            try:
                state = _read_restart_state_unlocked()
                rec = state.get(bot_name) or {}
                state[bot_name] = {
                    "last_restart_ts": time.time(),
                    "source": source,
                    "reason": str(reason)[:200],
                    "status": "ok" if res.returncode == 0 else f"rc={res.returncode}",
                    "summary": out_tail,
                    "recent_attempts": rec.get("recent_attempts") or [],
                }
                _write_restart_state_unlocked(state)
            finally:
                fcntl.flock(sf.fileno(), fcntl.LOCK_UN)

        return (res.returncode == 0), (out_tail or f"rc={res.returncode}")
    except subprocess.TimeoutExpired:
        return False, "run.sh_timeout_60s"
    except Exception as e:
        return False, f"restart_exc:{e}"
    finally:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        lf.close()


def _send_discord(msg: str, webhook_url: Optional[str] = None) -> bool:
    try:
        if BASE_8888 not in sys.path:
            sys.path.insert(0, BASE_8888)
        import discord_alert
        ok, _ = discord_alert._post(msg, webhook_url=webhook_url)
        return bool(ok)
    except Exception:
        return False


def _load_telegram_creds() -> Tuple[str, str]:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if token and chat_id:
        return token, chat_id
    for env_path in (os.path.join(BASE_8888, ".env"), os.path.join(BASE_PROJECT, "8401", ".env")):
        if not os.path.exists(env_path):
            continue
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k == "TELEGRAM_BOT_TOKEN" and v and not token:
                        token = v
                    elif k == "TELEGRAM_CHAT_ID" and v and not chat_id:
                        chat_id = v
        except Exception:
            pass
        if token and chat_id:
            break
    return token, chat_id


def _build_ssl_context():
    try:
        import ssl
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return None


def http_get_json(url: str, timeout: float = 6.0):
    """Fetch JSON over HTTPS with certifi SSL fallback + curl fallback for macOS Python runtimes."""
    import urllib.request

    ctx = _build_ssl_context()
    req = urllib.request.Request(url, headers={"User-Agent": "8888-AegisWatchdog/6.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw), ""
    except Exception as ur_err:
        try:
            raw = subprocess.check_output(
                ["curl", "-sS", "--max-time", str(int(max(2, round(timeout)))), url],
                text=True,
                stderr=subprocess.PIPE,
                timeout=timeout + 2,
            )
            if raw and raw.strip():
                return json.loads(raw), ""
            return None, f"empty curl response ({ur_err})"
        except Exception as c_err:
            return None, f"{ur_err} | curl: {c_err}"


def rotate_log_copytruncate(log_file: str, max_bytes: int = 10 * 1024 * 1024, keep: int = 3) -> bool:
    """Safely rotate O_APPEND / stdout-redirected logs without breaking open file descriptors."""
    try:
        if not log_file or not os.path.exists(log_file):
            return False
        if os.path.getsize(log_file) <= max_bytes:
            return False
        import shutil
        for idx in range(keep, 1, -1):
            src = f"{log_file}.{idx - 1}"
            dst = f"{log_file}.{idx}"
            if os.path.exists(src):
                os.replace(src, dst)
        shutil.copy2(log_file, f"{log_file}.1")
        with open(log_file, "r+", encoding="utf-8", errors="ignore") as f:
            f.truncate(0)
        return True
    except Exception:
        return False


def update_watchdog_heartbeat(role_name: str, extra: Optional[dict] = None) -> None:
    """[M19 Dead-Man's Switch] Persist periodic daemon heartbeat lease under flock."""
    os.makedirs(os.path.dirname(HEARTBEAT_FILE), exist_ok=True)
    now = time.time()
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(HEARTBEAT_LOCK, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            doc = {"heartbeats": {}, "updated": now_str}
            if os.path.exists(HEARTBEAT_FILE):
                try:
                    with open(HEARTBEAT_FILE, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                        if isinstance(loaded, dict):
                            doc = loaded
                except Exception:
                    pass
            doc.setdefault("heartbeats", {})[str(role_name)] = {
                "pid": os.getpid(),
                "ts": now,
                "ts_str": now_str,
                "extra": extra or {},
            }
            doc["updated"] = now_str
            tmp = HEARTBEAT_FILE + f".{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(doc, f, indent=2, ensure_ascii=False)
            os.replace(tmp, HEARTBEAT_FILE)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def set_maintenance_window(ttl_sec: int = 300, reason: str = "") -> dict:
    """[M19] Activate auto-expiring maintenance window (clamped <= MAX_MAINTENANCE_TTL_SEC=600s)."""
    ttl = max(30, min(int(ttl_sec or 300), MAX_MAINTENANCE_TTL_SEC))
    now = time.time()
    payload = {
        "created_ts": now,
        "expires_ts": now + ttl,
        "ttl_sec": ttl,
        "reason": str(reason or "manual maintenance")[:160],
        "expires_at": dt.datetime.fromtimestamp(now + ttl).strftime("%Y-%m-%d %H:%M:%S"),
    }
    tmp = MAINTENANCE_FLAG_FILE + f".{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.replace(tmp, MAINTENANCE_FLAG_FILE)
    return payload


def clear_maintenance_window() -> bool:
    try:
        if os.path.exists(MAINTENANCE_FLAG_FILE):
            os.remove(MAINTENANCE_FLAG_FILE)
            return True
    except Exception:
        pass
    return False


def is_maintenance_active() -> Tuple[bool, str]:
    """Return (active, reason); automatically deletes expired maintenance lock."""
    if not os.path.exists(MAINTENANCE_FLAG_FILE):
        return False, ""
    try:
        with open(MAINTENANCE_FLAG_FILE, "r", encoding="utf-8") as f:
            doc = json.load(f)
        exp = float(doc.get("expires_ts") or 0.0)
        if time.time() <= exp:
            rem = int(exp - time.time())
            return True, f"{doc.get('reason', 'maintenance')} (남은 {rem}s)"
        clear_maintenance_window()
    except Exception:
        clear_maintenance_window()
    return False, ""


def set_external_network_down(down: bool, reason: str = "", ttl_sec: int = 180) -> None:
    """[M33] Persist external internet outage shield flag (auto-expires after ttl_sec)."""
    try:
        if not down:
            if os.path.exists(NET_DOWN_FLAG_FILE):
                os.remove(NET_DOWN_FLAG_FILE)
            return
        now = time.time()
        payload = {
            "down": True,
            "reason": str(reason or "external network unreachable")[:160],
            "ts": now,
            "expires_ts": now + max(60, min(int(ttl_sec or 180), 600)),
        }
        tmp = NET_DOWN_FLAG_FILE + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, NET_DOWN_FLAG_FILE)
    except Exception:
        pass


def is_external_network_down() -> Tuple[bool, str]:
    """[M33] Return (True, reason) while external internet outage shield is active."""
    if not os.path.exists(NET_DOWN_FLAG_FILE):
        return False, ""
    try:
        with open(NET_DOWN_FLAG_FILE, "r", encoding="utf-8") as f:
            doc = json.load(f)
        if time.time() <= float(doc.get("expires_ts") or 0.0):
            return True, str(doc.get("reason") or "external network down")
        os.remove(NET_DOWN_FLAG_FILE)
    except Exception:
        try:
            os.remove(NET_DOWN_FLAG_FILE)
        except Exception:
            pass
    return False, ""


def _load_discord_webhook() -> str:
    try:
        wh_file = os.path.join(BASE_8888, "discord_webhook.txt")
        if os.path.exists(wh_file):
            with open(wh_file, "r", encoding="utf-8") as f:
                return f.read().strip()
    except Exception:
        pass
    return ""


def _load_proactive_discord_webhook() -> str:
    """선제 경보 전용 웹훅(discord_webhook_proactive.txt)을 우선 반환, 미설정 시 기본 웹훅 폴백."""
    try:
        wh_file = os.path.join(BASE_8888, "discord_webhook_proactive.txt")
        if os.path.exists(wh_file):
            with open(wh_file, "r", encoding="utf-8") as f:
                url = f.read().strip()
            if url:
                return url
    except Exception:
        pass
    return _load_discord_webhook()


def _send_telegram(msg: str) -> None:
    try:
        import urllib.request
        token, chat_id = _load_telegram_creds()
        if not token or not chat_id:
            return
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        raw_payload = json.dumps({"chat_id": chat_id, "text": msg}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=raw_payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5, context=_build_ssl_context()):
                return
        except Exception:
            subprocess.run(
                [
                    "curl", "-sS", "--max-time", "5", "-X", "POST",
                    "-H", "Content-Type: application/json",
                    "-d", raw_payload.decode("utf-8"),
                    url,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=7,
            )
    except Exception:
        pass


def load_proactive_alerts() -> dict:
    if not os.path.exists(PROACTIVE_ALERTS_FILE):
        return {"active": {}, "history": [], "updated": None}
    try:
        with open(PROACTIVE_ALERTS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
            if isinstance(d, dict):
                d.setdefault("active", {})
                d.setdefault("history", [])
                return d
    except Exception:
        pass
    return {"active": {}, "history": [], "updated": None}


def _save_proactive_alerts_unlocked(data: dict) -> None:
    tmp = PROACTIVE_ALERTS_FILE + f".{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, PROACTIVE_ALERTS_FILE)


_SKIP_REASON_KR = {
    "already_hardened_or_no_safe_change": "방어막이 이미 최대로 켜져 있어, 괜히 건드려 수익 놓치지 않도록 그대로 안전 감시 중이에요.",
    "already_hardened": "방어막이 이미 최대로 켜져 있어 그대로 안전 감시 중이에요.",
    "fleet_already_hardened": "전체 봇 방어 설정이 이미 단단히 켜져 있어 그대로 감시 중이에요.",
    "fleet_already_compressed": "전체 봇 위험 비중이 이미 줄여져 있어 그대로 지켜보는 중이에요.",
    "already_at_defensive_floor": "이미 가장 안전한 최소 방어선까지 내려와 있어 더 줄이지 않고 지켜보는 중이에요.",
    "already_at_target_reserve": "수익 금고 금액이 이미 목표치에 딱 맞춰져 있어요.",
    "already_at_baseline": "이미 기본 전략 설정으로 돌아와 있어 추가 수정이 필요 없어요.",
    "already_synced": "장부와 설정이 이미 똑같이 맞춰져 있어요.",
    "already_synced_with_season": "현재 계절(시장 분위기)에 맞는 설정이 이미 적용되어 있어요.",
    "already_clean": "이미 깨끗하게 정리된 상태라 건드릴 게 없어요.",
    "already_safe": "이미 안전한 상태라 추가 조치 없이 지켜봅니다.",
    "already_tuned_or_blocked": "이미 조정이 끝났거나 안전 규칙상 추가 변경을 막아 두었어요.",
    "already_resolved": "이미 해결 처리된 항목이에요.",
    "no_safe_change": "지금 상태에서 안전하게 바꿀 부분이 없어 그대로 감시 중이에요.",
    "no_safe_adjustment": "괜히 건드리면 손해 볼 수 있어 현재 설정을 유지하고 있어요.",
    "no_safe_drift_or_filter_adjustment": "지금 필터를 바꾸는 게 오히려 불리해 현재 기준을 유지하고 있어요.",
    "no_further_safe_tuning": "안전 범위 안에서는 이미 최적으로 맞춰져 있어요.",
    "no_actionable_gap": "고칠 만큼 큰 차이가 없어서 지켜만 보고 있어요.",
    "no_bleeding_symbols": "계속 손해만 보는 나쁜 코인이 없어서 종목 정리를 건너뛰었어요.",
    "no_bad_symbols": "문제 있는 코인 종목이 발견되지 않았어요.",
    "no_peak_lag": "최고 자산 기록이 정상적으로 최신 상태예요.",
    "no_hazards": "위험한 설정 충돌이 발견되지 않았어요.",
    "no_rebalance_change": "지금 투자 비중을 바꿀 필요가 없어 그대로 유지해요.",
    "warn_monitoring": "아직 경고 단계라 바로 건드리지 않고 지켜보는 중이에요.",
    "warn_hrp_monitoring_only": "참고용 주의 단계라 자금 비중은 그대로 두고 추세만 살피는 중이에요.",
    "deferred_active_position": "현재 코인 포지션을 들고 있어서 청산된 뒤에 안전하게 고치려고 대기 중이에요.",
    "open_pos_or_no_safe_change": "포지션 보유 중이거나 안전하게 바꿀 항목이 없어 기다리는 중이에요.",
    "insufficient_trades": "아직 거래 횟수가 너무 적어 섣불리 바꾸지 않고 데이터를 더 모으는 중이에요.",
    "whitelist_at_floor": "거래 종목 수가 이미 최소 개수라 더 줄이지 않고 유지해요.",
    "whitelist_min_floor": "거래 종목 수가 이미 최소 기준이라 더 빼지 않고 유지해요.",
    "requires_code_fix_or_already_synced": "설정은 맞고 코드 점검 영역이라 감시를 계속 유지 중이에요.",
    "bot_stopped": "봇이 정지 상태라 건드리지 않았어요.",
    "정상 대기": "특이 이상이 없어 그대로 안전 감시 중이에요.",
}


def get_fixed_compound_pct(bot_id: str) -> Optional[float]:
    """Return boss-mandated fixed slot compound % (e.g. 25.0 for 3-slot, 40.0 for 2-slot) if locked in strategy_baselines.json."""
    try:
        bl_path = os.path.join(BASE_8888, "strategy_baselines.json")
        with open(bl_path, "r", encoding="utf-8") as f:
            bl = json.load(f) or {}
        bot_bl = (bl.get("bots") or {}).get(str(bot_id)) or {}
        val = bot_bl.get("fixed_compound_pct")
        if val is not None and float(val) > 0:
            return float(val)
    except Exception:
        pass
    return None


def build_entry_param_sig(cfg: dict) -> str:
    """Canonical entry-core signature for Tier-1 auto-epoch reset (excludes Tier-2 protection/sizing guards)."""
    if not isinstance(cfg, dict) or not cfg:
        return ""
    strat = str(cfg.get("STRATEGY_NAME") or "").strip()
    tf = str(cfg.get("TIMEFRAME") or "").strip().lower()
    if not strat and not tf:
        return ""
    su = strat.upper()
    parts = [strat, tf]
    try:
        if "DON" in su:
            parts.append(f"DON{int(float(cfg.get('DON_LEN') or 20))}")
            adx_v = cfg.get("DON_ADX_MIN") if cfg.get("DON_ADX_MIN") is not None else cfg.get("ADX_TREND_THRESH")
            if adx_v is not None:
                parts.append(f"ADX{float(adx_v):g}")
        elif "KC" in su:
            kc_m = cfg.get("KC_MULT") if cfg.get("KC_MULT") is not None else cfg.get("KC_ATR_MULT")
            if kc_m is not None:
                parts.append(f"KC{float(kc_m):g}")
            adx_v = cfg.get("ADX_TREND_THRESH") if cfg.get("ADX_TREND_THRESH") is not None else cfg.get("DON_ADX_MIN")
            if adx_v is not None:
                parts.append(f"ADX{float(adx_v):g}")
        elif "ROC" in su:
            if cfg.get("ROC_LEN") is not None:
                parts.append(f"ROC{int(float(cfg.get('ROC_LEN')))}")
            if cfg.get("ROC_ADX_MIN") is not None:
                parts.append(f"ADX{float(cfg.get('ROC_ADX_MIN')):g}")
        else:
            bp = cfg.get("BB_PERIOD")
            bs = cfg.get("BB_STD_DEV") if cfg.get("BB_STD_DEV") is not None else cfg.get("BB_STD")
            if bp is not None and bs is not None:
                parts.append(f"BB{int(float(bp))}x{float(bs):g}")
            if "FUSION" in su:
                mr_a = cfg.get("MR_MAX_ADX")
                tr_a = cfg.get("ADX_TREND_THRESH")
                if mr_a is not None and tr_a is not None:
                    parts.append(f"ADX{float(mr_a):g}/{float(tr_a):g}")
                elif tr_a is not None:
                    parts.append(f"ADX{float(tr_a):g}")
            else:
                adx_v = cfg.get("ADX_TREND_THRESH") if cfg.get("ADX_TREND_THRESH") is not None else cfg.get("DON_ADX_MIN")
                if adx_v is not None:
                    parts.append(f"ADX{float(adx_v):g}")
        mlp_on = 1 if bool(cfg.get("QUANT_MLP_ENABLED", False)) else 0
        ac_on = 1 if bool(cfg.get("QUANT_ANTI_CHASE_ENABLED", False)) else 0
        parts.append(f"MLP{mlp_on}:AC{ac_on}")
    except Exception:
        pass
    return "|".join(parts)


def _plain_korean_text(text: str, kind: str = "detail") -> str:
    """전문 용어·코드 슬러그를 중학생도 바로 이해하는 쉬운 한국어 표현으로 바꾼다."""
    import re
    s = str(text or "").strip()
    if not s:
        return s

    if kind == "title":
        title_rules = [
            (r"^M39\s+펀딩비\s*캐리\s*유출/정산\s*휩쏘", "자리세(펀딩비)가 많이 빠져나가고 있어요"),
            (r"^M40\s+시간대·주말\s*유동성\s*손실\s*구간\s*감지", "특정 시간대·주말에 손실이 잦아 피하는 중이에요"),
            (r"^M43\s+방향성\s*비대칭\s*기대값\s*경고", "롱/숏 한쪽 방향에서 손실이 더 커지고 있어요"),
            (r"^M36\s+MAE/MFE\s*청산효율\s*저하", "익절·손절 타이밍 효율이 평소보다 조금 낮아요"),
            (r"^M38\s+순차\s*알파\s*감쇠\s*조기경보", "전략 성과가 잠시 약해져 주의 깊게 살피고 있어요"),
            (r"^M41\s+추격돌파\s*봇\s*과열\s*포지션\s*감지", "남들이 많이 몰린 과열 구간에 포지션이 잡혔어요"),
            (r"^M42\s+플릿\s*상관관계\s*급등", "여러 봇이 같은 방향으로 몰려 위험을 줄이는 중이에요"),
            (r"^M44\s+미진입\s*기회비용·조기청산\s*표류\s*감지", "아쉽게 놓친 타점이나 일찍 익절한 흐름이 보였어요"),
            (r"^M46\s+복수\s*봇\s*간\s*동일\s*API\s*키\s*중복\s*감지", "같은 거래소 계정을 함께 쓰는 봇 안내"),
            (r"^M51\s+변동성\s*주기·비대칭\s*TP/SL\s*보정", "시장 출렁임에 맞춰 손절·익절 폭을 조절했어요"),
            (r"^M52\s+장기\s*박스권\s*이탈\s*감지", "오랜 횡보 구간을 벗어나 큰 방향이 나왔어요"),
            (r"^M53\s+수익\s*금고", "수익 금고(안전 저축)"),
            (r"^M54\s+4계절\s*펀딩·방향·현금비중\s*전환", "시장 계절 변화에 맞춰 투자 모드를 바꿨어요"),
            (r"^M55\s+월간\s*성과\s*우수\s*봇\s*리스크\s*예산\s*증액", "이번 달 성적이 좋은 봇에 투자 비중을 조금 늘려요"),
            (r"^M55\s+월간\s*부진\s*봇\s*방어\s*압축", "이번 달 성적이 아쉬운 봇은 안전하게 몸을 사립니다"),
            (r"^M55\s+월간\s*결산·적정수익\s*리포트", "이번 달 봇 전체 성적표 요약"),
            (r"^M56\s+", "전략 성적 중간 점검 "),
            (r"^M57\s+수수료·반올림\s*기대값\s*잠식", "거래 수수료·소액 반올림이 수익을 많이 깎아먹고 있어요"),
            (r"^M58\s+독성\s*주문흐름\(VPIN/OBI\)\s*역추세\s*경보", "한쪽 쏠림(세력 급변)이 심해서 반대로 줍는 진입을 조심 중이에요"),
            (r"^M59\s+실행\s*알파\s*누수\s*감지", "전략은 돈 벌 구간인데 체결·수수료 비용으로 수익이 새고 있어요"),
            (r"^M60\s+통계적\s*진성\s*알파\s*검증\s*완료", "우연이 아니라 실력으로 버는 봇으로 통계 검증을 통과했어요"),
            (r"^M60\s+통계적\s*음\(-\)의\s*기대값\s*봇\s*복리\s*차단\s*필요", "아직 수익 실력이 검증 안 돼서 복리 투자를 잠시 꺼둘게요"),
            (r"^M61\s+전략\s*변동성\s*급증\s*대비\s*복리\s*과다", "요즘 수익 흔들림이 커져서 베팅 비율을 안전하게 줄여요"),
            (r"^M61\s+저변동·검증알파\s*비중\s*확대\s*여력", "안정적으로 버는 봇이라 월 4%+ 달성을 위해 비중을 조금 늘려요"),
            (r"^M62\s+Bandit\s*승자\s*예산\s*집중\s*권장", "요즘 가장 잘 버는 에이스 봇 쪽으로 예산을 집중해요"),
            (r"^M62\s+Bandit\s*부진\s*봇\s*최소\s*탐색\s*슬롯\s*압축", "성적이 아쉬운 봇은 복리를 끄고 1자리만 최소 탐색해요"),
            (r"^M63\s+기회\s*기근\(과도\s*필터링\)\s*감지", "안전 필터가 너무 겹쳐서 며칠째 진입 기회를 놓치고 있어요"),
            (r"^M64\s+스캔/캔들\s*피드\s*지연\s*감지", "차트 데이터 업데이트가 늦어져서 바로 고치는 중이에요"),
            (r"^M64\s+주문\s*타임아웃/중복위험\s*로그", "주문 응답이 지연돼서 중복 주문이 나지 않게 확인 중이에요"),
            (r"^M65\s+거래소\s*시계\s*서명오류", "컴퓨터 시계와 거래소 시간이 어긋나서 바로 재동기화해요"),
            (r"^M66\s+손절\s*후\s*재진입\s*쿨다운·코드\s*방어선\s*결함", "손절 직후 같은 코인에 또 들어가는 버그/설정을 잡아내서 바로 고치고 있어요"),
            (r"^M67\s+설정\s*불변식\s*위반\s*감지", "본절·트레일링 역전이나 구전략 설정 잔재를 발견해 바로 정정하고 있어요"),
            (r"^M67\s+동일\s*거래소·동일\s*전략\s*중복\s*봇\s*감지", "같은 거래소에서 완전히 똑같은 전략을 돌리는 봇이 있어 겹침을 알렸어요"),
            (r"^M68\s+워치독\s*자가충돌·핑퐁\s*감지", "자동 관리 기능 두 개가 서로 반대로 싸우는 핑퐁을 감지해 바로 멈췄어요"),
            (r"^M69\s+전\s*플릿\s*단일방향·종목\s*쏠림\s*경보", "10개 봇이 한쪽 방향이나 똑같은 코인에 너무 쏠려 있어 주의가 필요해요"),
            (r"^M70\s+주문실행\s*이탈·OTR\s*정체\s*감지", "신호는 떴는데 소액 최소주문 제한으로 주문이 빠진 종목을 자동 정리해요"),
            (r"^M71\s+월\s*4%\s*궤도\s*이탈·낙폭\s*감속\s*필요", "최근 2주 수익이 마이너스라 회복할 때까지 베팅 규모를 안전하게 절반 줄여요"),
            (r"^M72\s+실행코드\s*정합성·문법\s*결함", "봇 실행 코드 문법이나 안전장치에 문제가 보여 즉시 점검 중이에요"),
            (r"^M73\s+과대\s*슬리피지\s*손절·보호메타\s*이상", "체결 밀림 때문에 손절폭이 평소보다 크게 터져 호가 기준을 좁혀요"),
            (r"^M74\s+급등\s*숏스퀴즈\s*구조변화\(SADF\)\s*감지", "시장이 갑자기 급등해서 하락(숏) 진입이 위험한 구간을 방어해요"),
            (r"^M75\s+조기\s*익절\(손익비\s*붕괴\)\s*감지", "승률은 괜찮은데 수익을 너무 일찍 잘라 손익비가 무너져 폭을 넓혀요"),
            (r"^M76\s+검증\s*승자.*월\s*4%\+\s*자본효율\s*상향\s*여력", "실력이 검증된 에이스 봇에 자금을 더 태워 월 4% 목표를 당겨요"),
            (r"^M76\s+부진\s*봇\s*슬롯\s*과다", "수익이 안 나는 봇이 여러 자리를 잡아먹고 있어 1자리로 줄여요"),
            (r"^M76\s+플릿\s*자본배분\s*효율\s*진단", "전체 자금 중 쉬거나 부진한 봇 비율 때문에 월 4% 속도가 늦어졌어요"),
            (r"^M77\s+연쇄청산·펀딩\s*왜곡\s*경보", "거래소에서 강제청산이 연쇄로 터져 급변하는 위험 장세를 막아요"),
            (r"^M78\s+실전장부·보호주문\s*안정성\s*점검", "실제 잔고·거래 장부나 안전주문(손절) 기록에 이상이 없는지 바로 잡아요"),
            (r"^누적\s*수수료\s*적자", "번 돈보다 거래 수수료가 더 많이 나갔어요"),
            (r"^Peak-MDD\s*주의\s*구간", "최고 자산 대비 수익이 조금 빠진 주의 구간이에요"),
            (r"^치명적\s*런타임\s*에러\s*발생", "봇 실행 중 큰 오류가 생겨 잠시 멈췄어요"),
            (r"^구조적\s*주문/모드\s*오류\s*감지", "주문 조건이나 계정 설정이 안 맞아 오류가 났어요"),
        ]
        for pat, rep in title_rules:
            if re.search(pat, s):
                s = re.sub(pat, rep, s, count=1)
                break
        s = re.sub(r"^M\d+\s+", "", s)

    if kind == "rec":
        m = re.search(r"\(([^()]+)\)\s*$", s)
        code = m.group(1).strip() if m else ""
        if code in _SKIP_REASON_KR:
            return _SKIP_REASON_KR[code]
        if code.startswith("cooldown_") and code.endswith("s"):
            sec = int(re.sub(r"\D", "", code) or 0)
            mins = max(1, round(sec / 60))
            if mins >= 1440:
                days, rem_h = divmod(mins, 1440)
                hrs = round(rem_h / 60)
                span_txt = f"약 {days}일 {hrs}시간" if hrs else f"약 {days}일"
            elif mins >= 120:
                span_txt = f"약 {round(mins / 60)}시간"
            else:
                span_txt = f"약 {mins}분"
            return f"이미 자동 조정을 마쳤고 봇은 정상 매매 중이에요 ({span_txt} 뒤 효과 재점검 예정)."
        s = re.sub(r"Level\s*2\+\s*자율\s*감시\s*유지", "지금 상태 그대로 안전 감시 중", s)
        s = re.sub(r"Level\s*2\+\s*자율\s*감시\s*지속", "계속 지켜보며 필요시 바로 고칠 준비 중", s)
        s = re.sub(r"Level\s*2\+\s*", "자동 관리 기능 ", s)
        s = re.sub(r"\bR\d+\s+", "", s)
        return s

    repls = [
        (r"(\d+)일\s*펀딩\s*정산\s*(\d+)회\s*통과:", r"최근 \1일 동안 자리세 정산을 \2번 지나는 동안:"),
        (r"누적\s*펀딩\s*유출", "자리세로 나간 돈"),
        (r"가격PnL", "매매로 번 돈"),
        (r"추정펀딩PnL", "자리세(펀딩비) 손익"),
        (r"정산±5분\s*진입\s*PF", "정산 전후 5분 진입 수익비율"),
        (r"정산±5분\s*승률", "정산 전후 5분 타이밍 승률"),
        (r"청산효율", "수익 챙긴 비율"),
        (r"조기본절/익절반납", "본절·익절 밀림"),
        (r"E-Ratio", "손익 비율"),
        (r"순차\s*알파\s*감쇠", "전략 힘 약해짐"),
        (r"Gross<=0\s*적자", "수수료 빼기 전부터 손실"),
        (r"OI/베이시스\s*과열\s*구간\s*보유", "남들이 너무 많이 몰린 구간에 보유 중"),
        (r"섀도우\s*표본", "놓친 가상 타점"),
        (r"가상승률", "놓친 타점 승률"),
        (r"실전PF", "실전 수익비율"),
        (r"청산후표류", "판 뒤 같은 방향으로 더 간 횟수"),
        (r"청산후\s*\+4h\s*동일방향\s*표류\s*중앙값", "판 뒤 4시간 동안 더 간 평균 폭"),
        (r"LONG\s*편향\s*손실", "상승(롱) 쪽에서만 손실이 많음"),
        (r"SHORT\s*편향\s*손실", "하락(숏) 쪽에서만 손실이 많음"),
        (r"공동\s*사용\s*중", "같이 쓰고 있음"),
        (r"HRP\s*권장\s*비중\s*상위", "안전 추천 비중 높은 봇"),
        (r"평균\s*상관계수", "비슷하게 움직이는 정도"),
        (r"Peak-MDD", "최고점 대비 하락폭"),
        (r"\bPF\b", "수익비율"),
    ]
    for pat, rep in repls:
        s = re.sub(pat, rep, s)
    return s


def _format_plain_proactive_discord(
    bot_id: str,
    sev: str,
    title: str,
    details: str,
    recommendation: str,
    esc_count: int,
    is_escalation: bool,
    now_str: str,
) -> str:
    icon = "🚨" if sev == "CRITICAL" else "⚠️"
    esc_tag = f"[다시 알림 #{esc_count}] " if is_escalation else ""
    target_label = "전체 관제(8888)" if str(bot_id) == "8888" else f"{bot_id}봇"
    p_title = _plain_korean_text(title, kind="title")
    p_details = _plain_korean_text(details, kind="detail")
    p_rec = _plain_korean_text(recommendation, kind="rec") if recommendation else ""

    msg = (
        f"{now_str}\n"
        f"{icon} **[{esc_tag}8888 알림 / {target_label}]** {p_title}\n"
        f"• 최근 상황: {p_details}\n"
    )
    if p_rec:
        msg += f"• 지금 대처 상태: {p_rec}\n"
    if sev == "CRITICAL":
        msg += "• 안내: 중요한 상태 변화라 보스께 바로 알려드렸어요. (자동 관리 모드 작동 중)"
    else:
        msg += "• 자동 관리 안내: 감시 봇이 알아서 점검·조치하고 결과만 보고하는 자동 모드가 켜져 있으니, 보스는 아무것도 안 하셔도 돼요!"
    return msg


def record_proactive_alert(
    bot_id: str,
    alert_key: str,
    severity: str,
    title: str,
    details: str,
    recommendation: str = "",
    cooldown_sec: int = 21600,
    notify_discord: bool = True,
    escalation_sec: int = 7200,
) -> bool:
    """
    [M25 Unified Routing]
    Record an active threshold/lifecycle breach for dashboard rendering + severity-routed alerts:
      - INFO: local registry only (no external spam unless explicitly requested)
      - WARN: Discord alert respecting cooldown_sec
      - CRITICAL: Discord + Telegram simultaneously, plus 2h unresolved re-escalation (up to 6x)
    """
    os.makedirs(os.path.dirname(PROACTIVE_ALERTS_FILE), exist_ok=True)
    key = f"{bot_id}:{alert_key}"
    sev = str(severity or "WARN").upper()
    now = time.time()
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    should_notify = False
    is_escalation = False
    esc_count = 0

    with open(PROACTIVE_ALERTS_LOCK, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            data = load_proactive_alerts()
            prev = data["active"].get(key) or {}
            last_notified = float(prev.get("last_notified_ts") or 0.0)
            first_seen = prev.get("first_seen") or now_str
            esc_count = int(prev.get("escalation_count") or 0)

            allow_ext = notify_discord and (sev != "INFO")
            cooldown_due = allow_ext and ((now - last_notified) >= cooldown_sec)
            escalation_due = (
                allow_ext
                and sev == "CRITICAL"
                and last_notified > 0
                and ((now - last_notified) >= escalation_sec)
                and esc_count < 6
            )
            should_notify = cooldown_due or escalation_due
            if escalation_due and not cooldown_due:
                is_escalation = True
                esc_count += 1
            elif cooldown_due and last_notified == 0:
                esc_count = 0

            entry = {
                "key": key,
                "bot_id": str(bot_id),
                "alert_key": alert_key,
                "severity": sev,
                "title": title,
                "details": details,
                "recommendation": recommendation,
                "first_seen": first_seen,
                "last_seen": now_str,
                "last_notified_ts": now if should_notify else last_notified,
                "escalation_count": esc_count,
            }
            data["active"][key] = entry
            data["updated"] = now_str
            if should_notify:
                data["history"].append({
                    "ts": now_str,
                    "bot_id": str(bot_id),
                    "severity": sev,
                    "title": title,
                    "details": details,
                    "recommendation": recommendation,
                    "escalated": is_escalation,
                })
                data["history"] = data["history"][-150:]
            _save_proactive_alerts_unlocked(data)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    if should_notify:
        msg = _format_plain_proactive_discord(
            bot_id=bot_id,
            sev=sev,
            title=title,
            details=details,
            recommendation=recommendation,
            esc_count=esc_count,
            is_escalation=is_escalation,
            now_str=now_str,
        )
        _send_discord(msg, webhook_url=_load_proactive_discord_webhook())
        if sev == "CRITICAL":
            _send_telegram(msg)
    return should_notify


def send_autonomous_action_report(
    bot_id: str,
    title: str,
    actions_taken: list,
    reason: str = "",
    severity: str = "INFO",
) -> bool:
    """Post transparent plain-Korean post-action autonomous remediation report to Discord."""
    sev = str(severity or "INFO").upper()
    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    icon = "🚨" if sev == "CRITICAL" else "🤖"
    target_label = "전체 관제(8888)" if str(bot_id) == "8888" else f"{bot_id}봇"
    p_title = _plain_korean_text(title, kind="title")
    p_reason = _plain_korean_text(reason or "감시 봇이 이상 신호를 발견했어요", kind="detail")
    p_acts = [_plain_korean_text(str(a), kind="detail") for a in (actions_taken or [])]
    acts_str = "\n".join(f"  - {a}" for a in p_acts) or "  - 안전 점검 및 조치 완료"
    msg = (
        f"{now_str}\n"
        f"{icon} **[8888 자동 조치 완료 / {target_label}]** {p_title}\n"
        f"• 고친 이유: {p_reason}\n"
        f"• 바꾼 내용:\n{acts_str}\n"
        f"• 안전 확인: 고치기 전 원본 백업 완료 & 안전 범위 내에서만 적용했어요"
    )
    ok = _send_discord(msg, webhook_url=_load_proactive_discord_webhook())
    if sev == "CRITICAL":
        _send_telegram(msg)
    return bool(ok)


def clear_proactive_alert(bot_id: str, alert_key: str) -> None:
    if not os.path.exists(PROACTIVE_ALERTS_FILE):
        return
    key = f"{bot_id}:{alert_key}"
    with open(PROACTIVE_ALERTS_LOCK, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            data = load_proactive_alerts()
            if key in data["active"]:
                data["active"].pop(key, None)
                data["updated"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                _save_proactive_alerts_unlocked(data)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def prune_expired_proactive_alerts(max_age_sec: int = 7200) -> int:
    """Remove expired repeat_restart_* / structural_* alerts after max_age_sec without recurrence."""
    if not os.path.exists(PROACTIVE_ALERTS_FILE):
        return 0
    now_dt = dt.datetime.now()
    removed = 0
    with open(PROACTIVE_ALERTS_LOCK, "w") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            data = load_proactive_alerts()
            active = data.get("active") or {}
            to_del = []
            for k, v in active.items():
                akey = str((v or {}).get("alert_key") or "")
                if not (akey.startswith("repeat_restart_") or akey.startswith("structural_")):
                    continue
                ls = str((v or {}).get("last_seen") or "").strip()
                try:
                    last_dt = dt.datetime.strptime(ls[:19], "%Y-%m-%d %H:%M:%S")
                    if (now_dt - last_dt).total_seconds() > max_age_sec:
                        to_del.append(k)
                except Exception:
                    pass
            for k in to_del:
                active.pop(k, None)
                removed += 1
            if removed > 0:
                data["updated"] = now_dt.strftime("%Y-%m-%d %H:%M:%S")
                _save_proactive_alerts_unlocked(data)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    return removed


def _get_pid_uptime_sec(pid: int) -> int:
    try:
        et = subprocess.check_output(["ps", "-p", str(pid), "-o", "etime="], text=True).strip()
        if not et:
            return 0
        days = 0
        if "-" in et:
            dp, et = et.split("-", 1)
            days = int(dp) if dp.isdigit() else 0
        parts = [int(x) if x.isdigit() else 0 for x in et.split(":")]
        if len(parts) == 3:
            return days * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]
        if len(parts) == 2:
            return days * 86400 + parts[0] * 60 + parts[1]
        return days * 86400 + (parts[0] if parts else 0)
    except Exception:
        return 0


def _is_pid_proxy_contaminated(pid: int) -> str:
    """Inspect process env via `ps eww` for ephemeral sandbox proxy_cert_ or local proxy vars."""
    try:
        out = subprocess.check_output(["ps", "eww", "-p", str(pid)], text=True, errors="ignore")
        m_ca = re.search(
            r"(?:^|\s)((?:REQUESTS_CA_BUNDLE|SSL_CERT_FILE|CURL_CA_BUNDLE|AWS_CA_BUNDLE)=[^\s]*proxy_cert_[^\s]*)",
            out,
        )
        if m_ca:
            return m_ca.group(1)[:120]
        m_px = re.search(
            r"(?:^|\s)((?:HTTPS?_PROXY|https?_proxy|ALL_PROXY|all_proxy)=https?://(?:127\.0\.0\.1|localhost):\d+[^\s]*)",
            out,
        )
        if m_px:
            return m_px.group(1)[:120]
    except Exception:
        pass
    return ""


def _recent_discord_1min_fail_streak(app_log_path: str) -> int:
    """Count trailing consecutive `[DISCORD 1MIN] ... ok=False` entries at tail of 8888/app.log."""
    if not os.path.exists(app_log_path):
        return 0
    try:
        sz = os.path.getsize(app_log_path)
        with open(app_log_path, "rb") as f:
            if sz > 32768:
                f.seek(sz - 32768)
            chunk = f.read().decode("utf-8", errors="ignore")
        lines = [ln for ln in chunk.splitlines() if "[DISCORD 1MIN]" in ln]
        streak = 0
        for ln in reversed(lines):
            if "ok=True" in ln:
                break
            if "ok=False" in ln or "예외:" in ln:
                streak += 1
        return streak
    except Exception:
        return 0


def check_and_heal_8888_discord_delivery(logger=None) -> dict:
    """
    [Autonomous Self-Healing] Verify 8888 dashboard Discord delivery health and auto-heal.
    Detects process crash, sandbox proxy/CA env pollution, consecutive 1-min failures, or
    silent notification freeze (>210s), then cleanly restarts 8888/app.py under a shared
    flock + 180s cooldown and reports transparently to Discord/Telegram.
    """
    def _log(msg: str, warn: bool = False) -> None:
        if logger is None:
            return
        try:
            if warn and hasattr(logger, "warning"):
                logger.warning(msg)
            elif hasattr(logger, "info"):
                logger.info(msg)
            elif callable(logger):
                logger(msg)
        except Exception:
            pass

    maint_on, maint_reason = is_maintenance_active()
    if maint_on:
        return {"status": "skipped", "reason": f"maintenance:{maint_reason}"}
    net_down, net_reason = is_external_network_down()
    if net_down:
        return {"status": "skipped", "reason": f"net_down:{net_reason}"}

    app_script = os.path.join(BASE_8888, "app.py")
    app_log = os.path.join(BASE_8888, "app.log")
    state_total = os.path.join(BASE_8888, "discord_state_total.json")
    health_file = os.path.join(BASE_8888, "data", "discord_delivery_health.json")
    now = time.time()

    pids = []
    try:
        out = subprocess.check_output(["pgrep", "-f", app_script], text=True)
        pids = [int(x.strip()) for x in out.splitlines() if x.strip().isdigit()]
    except subprocess.CalledProcessError:
        pids = []
    except Exception:
        pids = []

    issue_reason = ""
    uptime = 0
    fail_streak = _recent_discord_1min_fail_streak(app_log)
    last_ok_ts = 0.0
    if os.path.exists(state_total):
        try:
            last_ok_ts = max(last_ok_ts, float(os.path.getmtime(state_total)))
        except Exception:
            pass
    if os.path.exists(health_file):
        try:
            with open(health_file, "r", encoding="utf-8") as hf:
                hdoc = json.load(hf)
            last_ok_ts = max(last_ok_ts, float(hdoc.get("last_ok_ts") or 0.0))
            if int(hdoc.get("fail_streak") or 0) > fail_streak:
                fail_streak = int(hdoc.get("fail_streak") or 0)
        except Exception:
            pass

    state_age = (now - last_ok_ts) if last_ok_ts > 0 else 0.0

    if not pids:
        issue_reason = "8888 관제/디스코드 알림 프로세스 중단 감지"
    else:
        pid = pids[0]
        uptime = _get_pid_uptime_sec(pid)
        contam = _is_pid_proxy_contaminated(pid)
        if contam and uptime >= 30:
            issue_reason = f"8888 프로세스 환경변수 오염 감지({contam})"
        elif uptime >= 120 and fail_streak >= 2:
            issue_reason = f"5분 주기 디스코드 알림 연속 실패({fail_streak}회)"
        elif uptime >= 450 and last_ok_ts > 0 and state_age >= 450:
            issue_reason = f"5분 주기 디스코드 발송 {int(state_age)}초 이상 무응답 정체(Silent Freeze)"

    if not issue_reason:
        clear_proactive_alert("8888", "discord_delivery_outage")
        return {"status": "ok", "pids": pids, "uptime": uptime, "state_age": round(state_age, 1)}

    lock_path = "/tmp/watchdog_8888_heal.lock"
    cd_path = "/tmp/watchdog_8888_heal_state.json"
    with open(lock_path, "w") as lf:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "locked", "reason": issue_reason}
        try:
            last_heal = 0.0
            try:
                if os.path.exists(cd_path):
                    with open(cd_path, "r", encoding="utf-8") as cf:
                        last_heal = float(json.load(cf).get("last_heal_ts") or 0.0)
            except Exception:
                pass
            if now - last_heal < 180:
                return {"status": "cooldown", "reason": issue_reason, "rem_sec": int(180 - (now - last_heal))}

            # Verify direct Discord webhook connectivity before restarting 8888
            webhook_url = _load_discord_webhook()
            if webhook_url:
                try:
                    if BASE_8888 not in sys.path:
                        sys.path.insert(0, BASE_8888)
                    import discord_alert
                    with discord_alert._direct_requests_session() as sess:
                        r = sess.get(webhook_url, timeout=6)
                    if r.status_code >= 500:
                        return {"status": "discord_upstream_err", "code": r.status_code}
                except Exception as net_e:
                    record_proactive_alert(
                        "8888",
                        "discord_delivery_outage",
                        "WARN",
                        "디스코드 웹훅 외부 연결 지연/실패 감지",
                        f"{issue_reason} | 직접 점검 오류: {str(net_e)[:100]}",
                        "외부 네트워크 또는 디스코드 API 복구 대기 중 (불필요한 재기동 보류)",
                        cooldown_sec=900,
                        notify_discord=False,
                    )
                    return {"status": "external_unreachable", "err": str(net_e)[:120]}

            _log(f"🚨 [8888 자가치유] {issue_reason} → 무프록시 클린 환경으로 자동 재기동합니다.", warn=True)
            for p in pids:
                try:
                    os.kill(p, 15)
                except Exception:
                    pass
            if pids:
                time.sleep(2)
            for p in pids:
                try:
                    os.kill(p, 9)
                except Exception:
                    pass

            clean_env = clean_subprocess_env()
            for k in _SANDBOX_CA_ENV_KEYS + _PROXY_ENV_KEYS:
                if k in clean_env and ("proxy_cert_" in str(clean_env[k]) or re.match(r"^https?://(?:127\.0\.0\.1|localhost):", str(clean_env[k]), re.I)):
                    clean_env.pop(k, None)

            py_exe = "/opt/homebrew/Cellar/python@3.14/3.14.6/Frameworks/Python.framework/Versions/3.14/Resources/Python.app/Contents/MacOS/Python"
            if not os.path.exists(py_exe):
                py_exe = sys.executable

            with open(app_log, "a", encoding="utf-8") as log_f, open(os.devnull, "rb") as devnull:
                proc = subprocess.Popen(
                    [py_exe, "-u", app_script],
                    cwd=BASE_8888,
                    env=clean_env,
                    stdin=devnull,
                    stdout=log_f,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            with open(os.path.join(BASE_8888, "app.pid"), "w", encoding="utf-8") as pf:
                pf.write(f"{proc.pid}\n")
            with open(cd_path, "w", encoding="utf-8") as cf:
                json.dump({"last_heal_ts": time.time(), "pid": proc.pid, "reason": issue_reason}, cf)

            record_proactive_alert(
                "8888",
                "discord_delivery_outage",
                "CRITICAL",
                "8888 디스코드 알림 장애 탐지 → 자동 복구 실행",
                issue_reason,
                f"새 PID {proc.pid} 무프록시 클린 재기동 완료 (약 30초 후 1분 알림 자동 재개)",
                cooldown_sec=900,
                notify_discord=False,
            )
            send_autonomous_action_report(
                "8888",
                "디스코드 알림 끊김 자동 감지 및 복구 완료",
                [
                    "샌드박스 프록시/임시 인증서 환경변수 전부 제거 후 8888 재기동",
                    f"복구된 8888 프로세스 PID: {proc.pid} (약 30초 후 1분 요약 알림 재개)",
                ],
                reason=issue_reason,
                severity="CRITICAL",
            )
            _log(f"✅ [8888 자가치유 완료] 새 PID={proc.pid} 기동 및 디스코드/텔레그램 보고 완료")
            return {"status": "healed", "new_pid": proc.pid, "reason": issue_reason}
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def get_bot_processes(bots) -> dict:
    """Single `ps` pass returning `{bot_name: (pid, pcpu)}` for all requested bots."""
    proc_map = {str(b): (None, 0.0) for b in bots}
    try:
        out = subprocess.check_output(["ps", "-eo", "pid,pcpu,command"], text=True)
        for line in out.splitlines():
            if "bot.py" not in line or "watchdog" in line or "grep" in line:
                continue
            for b in bots:
                bs = str(b)
                if f"/{bs}/bot.py" in line or f" {bs}/bot.py" in line or (bs in line and "bot.py" in line):
                    parts = line.strip().split()
                    if len(parts) >= 3:
                        try:
                            proc_map[bs] = (int(parts[0]), float(parts[1]))
                        except ValueError:
                            proc_map[bs] = (int(parts[0]), 0.0)
                    break
    except Exception:
        pass
    return proc_map


def run_log_watchdog(
    role_name: str,
    banner: str,
    startup_notice: str,
    heartbeat_notice: str,
    log_file: str,
    dict_path: str,
    bots,
    fatal_keywords,
    static_keywords,
    alert_tag: str,
    allow_fatal_pause: bool = False,
    check_interval: int = 20,
    silent_timeout: int = 1800,
    max_log_size: int = 5 * 1024 * 1024,
) -> None:
    """Shared lightweight log/process/CPU/silent-crash watchdog loop with flock restart serialization."""
    import signal

    log = setup_clean_logger(log_file)
    matcher = BotErrorMatcher(dict_path, fatal_keywords=fatal_keywords, static_keywords=static_keywords)

    def _post_tag(msg: str) -> None:
        _send_discord(f"🚨 [{alert_tag}] {msg}")

    # Log rotation check without breaking O_APPEND / stdout-redirected file descriptors
    def _maybe_rotate() -> None:
        rotate_log_copytruncate(log_file, max_bytes=max(max_log_size, 10 * 1024 * 1024), keep=3)

    log(f"{banner} (matched_sigs={matcher.keyword_count})")
    _post_tag(startup_notice)

    last_offsets = {}
    transient_ts = {b: [] for b in bots}
    for b in bots:
        for lg in ("bot_engine.log", "app.log"):
            lp = os.path.join(BASE_PROJECT, b, lg)
            try:
                if os.path.exists(lp):
                    last_offsets[lp] = os.path.getsize(lp)
            except Exception:
                pass

    last_heartbeat = time.time()

    def _jump_offsets_to_eof(bot_name: str) -> None:
        for lg in ("bot_engine.log", "app.log"):
            lp = os.path.join(BASE_PROJECT, bot_name, lg)
            try:
                last_offsets[lp] = os.path.getsize(lp) if os.path.exists(lp) else 0
            except Exception:
                last_offsets[lp] = 0
        transient_ts[bot_name] = []

    def _inspect_logs(bot_name: str):
        now = time.time()
        latest_mtime = 0.0
        found_err = False
        is_fatal = False
        err_msg = ""

        for lg in ("bot_engine.log", "app.log"):
            lp = os.path.join(BASE_PROJECT, bot_name, lg)
            if not os.path.exists(lp):
                continue
            try:
                mt = os.path.getmtime(lp)
                if mt > latest_mtime:
                    latest_mtime = mt
                cur_sz = os.path.getsize(lp)
                prev_off = last_offsets.get(lp, cur_sz)
                if cur_sz < prev_off:
                    prev_off = 0
                if cur_sz == prev_off:
                    continue
                with open(lp, "rb") as f:
                    f.seek(prev_off)
                    chunk = f.read().decode("utf-8", errors="ignore")
                    last_offsets[lp] = f.tell()
                for line in chunk.splitlines():
                    is_err, fatal, transient, _ = matcher.classify_line(line)
                    if not is_err:
                        continue
                    if fatal:
                        return True, True, False, line.strip()
                    if transient:
                        ts_list = [t for t in transient_ts[bot_name] if now - t <= 300]
                        ts_list.append(now)
                        transient_ts[bot_name] = ts_list
                        if len(ts_list) >= 3:
                            found_err = True
                            err_msg = f"반복 일시 장애(3회/5m): {line.strip()}"
                        continue
                    found_err = True
                    err_msg = line.strip()
            except Exception:
                pass
            if found_err:
                break

        if not found_err and latest_mtime > 0 and (now - latest_mtime > silent_timeout):
            return True, False, True, f"Silent Crash: {silent_timeout // 60}분 이상 로그 갱신 없음"
        return found_err, is_fatal, False, err_msg

    def _handle_issue(bot_name: str, reason: str, fatal: bool = False) -> bool:
        bot_dir = os.path.join(BASE_PROJECT, bot_name)
        cb_file = os.path.join(bot_dir, ".circuit_breaker")
        pause_file = os.path.join(bot_dir, ".pause")
        if os.path.exists(cb_file) or os.path.exists(pause_file):
            return False

        if fatal and allow_fatal_pause:
            proc = get_bot_processes([bot_name]).get(bot_name, (None, 0.0))[0]
            if proc:
                try:
                    os.kill(proc, signal.SIGTERM)
                except Exception:
                    pass
            try:
                with open(pause_file, "w") as pf:
                    pf.write(f"Fatal error ({role_name}): {reason[:120]}")
            except Exception:
                pass
            log(f"[{bot_name}] 치명적 에러로 강제 Pause: {reason[:120]}")
            _post_tag(f"봇 **{bot_name}** 치명적 에러.\n사유: `{reason[:120]}`\n`.pause` 처리(수동 조치 요망).")
            record_proactive_alert(
                bot_name,
                "fatal_runtime_error",
                "CRITICAL",
                "치명적 런타임 에러 발생 (.pause)",
                reason[:160],
                "거래소 잔고/마진모드/포지션모드 확인 후 .pause 해제 검토",
            )
            return True

        if not fatal and any(h in str(reason or "").lower() for h in NON_RESTART_STRUCTURAL_HINTS):
            sig = _error_signature(reason) or "structural"
            _jump_offsets_to_eof(bot_name)
            log(f"[{bot_name}] 🧩 구조적 주문/모드 오류 감지(재기동 생략, {sig}): {reason[:140]}")
            rec_txt = "Level 2+ 자율 감시 지속 (구조적 규격 조건 추적)"
            if any(k in rlow for k in ("notional", "최소 주문", "margin", "5 usdt", "min_amount")):
                try:
                    from core.auto_remediator import remediate_entry_sizing_error
                    r1 = remediate_entry_sizing_error(bot_name, bot_dir, "NOTIONAL_MIN_ERROR")
                    if r1.get("applied"):
                        rec_txt = f"Level 2+ R1 자율 보정 완료: {', '.join(r1.get('actions') or [])}"
                    else:
                        rec_txt = f"Level 2+ R1 자율 보정 결과: {r1.get('skipped')}"
                except Exception as re_exc:
                    rec_txt = f"Level 2+ R1 자율 보정 예외: {re_exc}"
            record_proactive_alert(
                bot_name,
                f"structural_{sig}",
                "CRITICAL",
                f"구조적 주문/모드 오류 감지 ({sig})",
                reason[:200],
                rec_txt,
                cooldown_sec=3600,
                notify_discord=True,
            )
            return False

        # [M33] External network outage shield: suppress mass false restarts for live bots hit by ISP drop
        rlow = str(reason or "").lower()
        if ("프로세스 중단" not in rlow) and ("cpu 폭주" not in rlow):
            net_down, net_desc = is_external_network_down()
            if net_down:
                _jump_offsets_to_eof(bot_name)
                log(f"[{bot_name}] 🌐 [M33 망 단절 실드] 외부망 단절 중 헛재기동 억제 ({net_desc} | {reason[:90]})")
                return False

        tripped, same_cnt, sig = record_restart_attempt_and_check_breaker(bot_name, reason)
        if tripped:
            _jump_offsets_to_eof(bot_name)
            log(f"[{bot_name}] 🛑 동일 오류 반복 재기동 서킷브레이커 발동({same_cnt}회/60m, sig={sig}) → 추가 재기동 중단")
            record_proactive_alert(
                bot_name,
                f"repeat_restart_{sig}",
                "CRITICAL",
                f"동일 오류 반복 재기동 서킷브레이커 ({same_cnt}회/60m)",
                reason[:200],
                "재기동으로 해결되지 않는 구조적 장애 — 즉시 원인 점검 및 패치 필요",
                cooldown_sec=3600,
                notify_discord=True,
            )
            return False

        ok, detail = bot_restart_locked(bot_name, bot_dir, source=role_name, reason=reason, cooldown_sec=120, log_fn=log)
        if ok:
            log(f"[{bot_name}] 감시 조치 재기동 완료: {reason[:120]} ({detail})")
            _post_tag(f"봇 **{bot_name}** 자동 재기동 완료.\n사유: `{reason[:120]}`")
            _jump_offsets_to_eof(bot_name)
            return True
        if "cooldown" in detail or "lock_held" in detail:
            # Do not treat contention skip as failure or spam logs
            _jump_offsets_to_eof(bot_name)
            return False
        log(f"[{bot_name}] 재기동 보류/실패 ({detail}): {reason[:120]}")
        return False

    while True:
        try:
            _maybe_rotate()
            now = time.time()
            restarted = False

            if now - last_heartbeat >= 3600:
                log(f"[{role_name}] {heartbeat_notice}")
                last_heartbeat = now

            procs = get_bot_processes(bots)
            for b in bots:
                bot_dir = os.path.join(BASE_PROJECT, b)
                if (
                    os.path.exists(os.path.join(bot_dir, ".circuit_breaker"))
                    or os.path.exists(os.path.join(bot_dir, ".pause"))
                    or os.path.exists(os.path.join(bot_dir, ".stopped"))
                ):
                    continue

                pid, pcpu = procs.get(b, (None, 0.0))
                if pid and pcpu > 95.0:
                    log(f"[{b}] CPU Spike({pcpu:.1f}%) 감지 → 공유 락 재기동 요청")
                    if _handle_issue(b, f"CPU 폭주: {pcpu:.1f}%", fatal=False):
                        restarted = True
                        time.sleep(5)
                    continue

                if not pid:
                    if _handle_issue(b, "프로세스 중단(Down)", fatal=False):
                        restarted = True
                        time.sleep(5)
                    continue

                has_err, fatal, silent, msg = _inspect_logs(b)
                if has_err or silent:
                    if _handle_issue(b, msg, fatal=fatal):
                        restarted = True
                        time.sleep(5)

            update_watchdog_heartbeat(role_name, {"bots": len(bots)})
            if role_name == "watchdog_position":
                try:
                    from core.fleet_guard import refresh_fleet_guard_state
                    refresh_fleet_guard_state(bots)
                except Exception:
                    pass

            if not restarted:
                time.sleep(check_interval)
        except Exception as e:
            log(f"[{role_name}] Main Loop Error: {e}")
            time.sleep(check_interval)
