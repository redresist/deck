#!/usr/bin/env python3
"""Deck — unified fleet status/control dashboard (replaces ai-status + RedRevival Control).

ONE codebase, deployed on BOTH hosts. ROLE config selects native collectors:
  role=redsv      → redsv collectors native (pm2, docker, llama :1238, hindsight :8888,
                    quotas, sys/disk, ST/translate probes, comfy docker) + redrevival
                    over tailscale HTTP peer fetch (SSH fallback)
  role=redrevival → Windows collectors native (apps, services, wsl pm2, comfy :8188,
                    llm :8640, redmini, obsidian-sync) + redsv over peer fetch

HA: /api/state always aggregates BOTH hosts (peer marked stale when down).
Frontend auto-fails-over to the other origin if this instance dies.

Stdlib only. Single file. Keys read from ~/.hermes/.env (same proven layer as
ai-status); Vaultwarden (redpi vault) is the rotation source of truth.
"""
from __future__ import annotations
import json
import os
import re
import ssl
import subprocess
import socketserver
import threading
import time
import urllib.request
import urllib.error
import http.server
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))

# ── config ────────────────────────────────────────────────────────────────
def _load_cfg():
    with open(os.path.join(HERE, "config.json")) as f:
        return json.load(f)

CFG = _load_cfg()
ROLE = os.environ.get("DECK_ROLE") or CFG.get("role") or "redsv"
PORT = int(os.environ.get("DECK_PORT") or CFG.get("port") or (8768 if ROLE == "redsv" else 8778))
TOKEN = os.environ.get("DECK_TOKEN") or CFG.get("token") or "deck-fleet-2026"
PEER_URL = (os.environ.get("DECK_PEER_URL") or CFG.get("peer_url") or "").rstrip("/")
ENV_PATH = "/home/nothings/.hermes/.env"
# Tavily paygo billing rate (USD per credit) — used to show paid usage in dollars.
# Tavily publishes $8 / 1000 credits; override in config.json: "tavily_paygo_rate_usd"
TAVILY_PAYGO_RATE = float(CFG.get("tavily_paygo_rate_usd", 0.008))

SV_TS = "redsv.tailb6b666.ts.net"          # redsv tailscale name
RV_TS = "redrevival.tailb6b666.ts.net"     # redrevival tailscale name

# ssh redsv → redrevival (WSL sshd, key verified 2026-11-29)
SSH_RV = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
          "-o", "ConnectTimeout=6", "-i", os.path.expanduser("~/.ssh/id_ed25519"),
          "nothings@" + RV_TS]
# ssh redrevival → redsv (Windows OpenSSH → key dashboard_redsv, proven in tmp-status)
if os.name == "nt":
    SSH_SV = ["C:\\Windows\\System32\\OpenSSH\\ssh.exe",
              "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
              "-i", "C:\\Users\\nothings\\.ssh\\dashboard_redsv",
              "nothings@redsv"]
PS = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"  # interop path (WSL on redrevival)
PS_WIN = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"  # native on rev
WSL_EXE_WIN = r"C:\Windows\System32\wsl.exe"
WSL_EXE_INTEROP = "/mnt/c/Windows/System32/wsl.exe"
ON_RV = (ROLE == "redrevival")  # running on redrevival WSL → use interop directly, no SSH

def ps_cmd(script, timeout=20):
    """Run PowerShell: native on Windows python, interop on redrevival WSL, SSH from redsv."""
    if os.name == "nt":
        return run([PS_WIN, "-NoProfile", "-NonInteractive", "-Command", script], timeout)
    if ON_RV:
        return run([PS, "-NoProfile", "-NonInteractive", "-Command", script], timeout)
    return ssh_rv(PS + " -NoProfile -NonInteractive -Command \"%s\""
                  % script.replace('"', '\\"'), timeout)

def wsl_pm2_cmd(args, timeout=45):
    """Run a command inside redrevival's Ubuntu: directly when we ARE that WSL,
    via wsl.exe when on Windows python, via SSH when on redsv."""
    if ON_RV and os.name != "nt":
        return run(["bash", "-lc", args], timeout)
    if os.name == "nt":
        return run([WSL_EXE_WIN, "-d", "Ubuntu", "-u", "nothings", "bash", "-lc", args], timeout)
    return ssh_rv("export PATH=/home/nothings/.local/bin:$PATH; " + args, timeout)

def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)

# ── generic http helpers ──────────────────────────────────────────────────
def fetch(url, timeout=2.0):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "deck/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", errors="replace")
    except Exception:
        return None

def fetch_json(url, timeout=2.0):
    t = fetch(url, timeout)
    if t is None:
        return None
    try:
        return json.loads(t)
    except Exception:
        return None

def run(cmd, timeout=25, extra_env=None):
    """Run command; Windows-aware decode. Returns (stdout, stderr)."""
    try:
        kw = {"capture_output": True, "timeout": timeout}
        if os.name == "nt":
            kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW (user rule)
        if extra_env:
            kw["env"] = {**os.environ, **extra_env}
        p = subprocess.run(cmd, **kw)
        dec = lambda b: b.decode("utf-8", errors="replace") if b else ""
        return dec(p.stdout), dec(p.stderr)
    except Exception as e:
        return "", str(e)

def ssh_rv(script, timeout=25):
    """Run a command inside redrevival's WSL (interop-capable)."""
    out, err = run(SSH_RV + [script], timeout=timeout)
    return out, err

# ═══════════════════════════════ shared state ════════════════════════════
class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.quotas = {}      # provider -> dict (zai/tavily/openai/xai/openrouter)
        self.sv = {}          # redsv native collector snapshot
        self.rv = {}          # redrevival snapshot (native on rev role / ssh-fallback on sv)
        self.peer_fetched_at = 0.0
        self.peer_up = None
        self.comfy_log = {"lines": [], "detail": "not started"}
        self.errors = deque(maxlen=40)

S = State()

def qerr(provider, msg):
    with S.lock:
        S.errors.append((time.time(), "%s: %s" % (provider, str(msg)[:150])))
        S.quotas.setdefault(provider, {})["up"] = False

# ═══════════════════════ quota key layer ═════════════════════════════════
def _env_key(prefix, suffix="API_KEY"):
    """Read {prefix}_{suffix} from the fleet env file. Exact suffix match only —
    API_KEY / ADMIN_KEY / MANAGEMENT_KEY are different keys with different perms."""
    try:
        with open(ENV_PATH) as f:
            for line in f:
                if line.startswith(prefix + "_" + suffix + "="):
                    return line.split("=", 1)[1].strip()
    except FileNotFoundError:
        pass
    return None

def _get_json_raw(url, headers, timeout=15):
    """GET with exact headers (no implicit Authorization)."""
    try:
        req = urllib.request.Request(url, headers={**headers, "User-Agent": "curl/8.5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"_error": "%d: %s" % (e.code, e.read().decode(errors="replace")[:200])}
    except Exception as e:
        return {"_error": str(e)[:200]}

def _get_json_auth(url, key, timeout=15, hdr_extra=None):
    try:
        headers = {"Authorization": "Bearer " + key, "User-Agent": "curl/8.5.0"}
        if hdr_extra:
            headers.update(hdr_extra)
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        retry_after = e.headers.get("Retry-After") if e.headers else None
        out = {"_error": "%d: %s" % (e.code, e.read().decode(errors="replace")[:200])}
        if e.code == 429:
            out["_retry_after"] = float(retry_after) if retry_after else 600.0
        return out
    except Exception as e:
        return {"_error": str(e)[:200]}

# ═══════════════════════ quota pollers (ported from ai-status) ═══════════
ZAI_QUOTA_URL = "https://api.z.ai/api/monitor/usage/quota/limit"
TAVILY_USAGE_URL = "https://api.tavily.com/usage"
OPENAI_COSTS_URL = "https://api.openai.com/v1/organization/costs"
XAI_API_KEY_URL = "https://api.x.ai/v1/api-key"
XAI_BALANCE_URL_PREFIX = "https://management-api.x.ai/v1/billing/teams/"
OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"
OPENROUTER_CREDITS_URL = "https://openrouter.ai/api/v1/credits"

def poll_zai(ev):
    while True:
        try:
            key = _env_key("ZAI")
            if not key:
                with S.lock:
                    S.quotas["zai"] = {"up": False, "status": "no_key"}
                ev.wait(60); continue
            kid, secret = key.split(".", 1)
            try:
                import jwt as _jwt
            except ImportError:
                subprocess.check_call(["/usr/bin/python3", "-m", "pip", "install", "--user", "pyjwt"],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                import jwt as _jwt
            ts = int(time.time())
            token = _jwt.encode({"api_key": kid, "exp": ts + 60, "timestamp": ts},
                                secret, algorithm="HS256",
                                headers={"alg": "HS256", "sign_type": "SIGN"})
            resp = _get_json_auth(ZAI_QUOTA_URL, token, timeout=12)
            # z.ai wants the raw JWT in Authorization (no Bearer) — retry shape
            if resp.get("_error"):
                req = urllib.request.Request(ZAI_QUOTA_URL,
                    headers={"Authorization": token, "User-Agent": "curl/8.5.0"})
                try:
                    with urllib.request.urlopen(req, timeout=12) as r:
                        resp = json.loads(r.read())
                except Exception as e2:
                    resp = {"_error": str(e2)[:200]}
            err = resp.get("_error")
            if err:
                body = err
                if "1113" in body:
                    with S.lock:
                        S.quotas["zai"] = {"up": True, "status": "exhausted",
                                           "detail": "Plan exhausted — top up at z.ai",
                                           "ts": time.time()}
                else:
                    qerr("zai", body)
            else:
                d = resp.get("data", {})
                h5 = wk = None
                h5r = wkr = mo_r = 0
                for lim in d.get("limits", []):
                    pct = lim.get("percentage")
                    reset = (lim.get("nextResetTime") or 0) / 1000.0
                    if lim.get("type") == "TIME_LIMIT":
                        mo_r = reset
                    elif lim.get("type") == "TOKENS_LIMIT":
                        if lim.get("unit") == 3:
                            h5, h5r = pct, reset
                        elif lim.get("unit") == 6:
                            wk, wkr = pct, reset
                with S.lock:
                    S.quotas["zai"] = {"up": True, "status": "active",
                                       "level": d.get("level", "?"),
                                       "h5_pct": h5, "h5_reset": h5r,
                                       "weekly_pct": wk, "weekly_reset": wkr,
                                       "monthly_reset": mo_r, "ts": time.time()}
        except Exception as e:
            qerr("zai", e)
        ev.wait(60)

MINIMAX_QUOTA_URL = "https://api.minimax.io/v1/api/openplatform/coding_plan/remains"

def poll_minimax(ev):
    """MiniMax Token Plan (M Plan, e.g. Explore): 5h rolling + weekly windows.
    Percentages are authoritative: current_*_remaining_percent = LEFT %.
    Usage counts are ambiguous (docs: can be remaining) — use percents only."""
    while True:
        try:
            key = _env_key("MINIMAX")
            if not key:
                with S.lock:
                    S.quotas["minimax"] = {"up": False, "status": "no_key"}
                ev.wait(60); continue
            resp = _get_json_auth(MINIMAX_QUOTA_URL, key, timeout=12)
            if resp.get("_error"):
                qerr("minimax", resp["_error"])
            else:
                br = resp.get("base_resp") or {}
                code = br.get("status_code", 0)
                if code != 0:
                    with S.lock:
                        S.quotas["minimax"] = {"up": False, "status": "api_%s" % code,
                                               "detail": str(br.get("status_msg", ""))[:120]}
                else:
                    entries = resp.get("model_remains") or []
                    # text/general pool drives the UI; video entries carry per-model counts
                    pick = None
                    for m in entries:
                        nm = str(m.get("model_name", "")).lower()
                        if nm not in ("video", "image-01"):
                            pick = m; break
                    if pick is None and entries:
                        pick = entries[0]
                    if pick is None:
                        with S.lock:
                            S.quotas["minimax"] = {"up": False, "status": "empty"}
                    else:
                        now = time.time()
                        rem_ms = pick.get("remains_time") or 0
                        wk_ms = pick.get("weekly_remains_time") or 0
                        h5_reset = (pick.get("end_time") or 0) / 1000.0
                        if not h5_reset and rem_ms:
                            h5_reset = now + rem_ms / 1000.0
                        wk_reset = (pick.get("weekly_end_time") or 0) / 1000.0
                        if not wk_reset and wk_ms:
                            wk_reset = now + wk_ms / 1000.0
                        with S.lock:
                            S.quotas["minimax"] = {
                                "up": True, "plan": CFG.get("minimax_plan", "Explore"),
                                "h5_left": pick.get("current_interval_remaining_percent"),
                                "h5_reset": h5_reset,
                                "weekly_left": pick.get("current_weekly_remaining_percent"),
                                "weekly_reset": wk_reset,
                                "h5_unlimited": pick.get("current_interval_status") == 3,
                                "weekly_unlimited": pick.get("current_weekly_status") == 3,
                                "ts": time.time()}
        except Exception as e:
            qerr("minimax", e)
        ev.wait(60)

def poll_tavily(ev):
    backoff = [0.0]
    while True:
        if backoff[0] > time.time():
            ev.wait(30); continue
        try:
            key = _env_key("TAVILY")
            if not key:
                with S.lock:
                    S.quotas["tavily"] = {"up": False, "status": "no_key"}
                ev.wait(60); continue
            data = _get_json_auth(TAVILY_USAGE_URL, key)
            if data.get("_error"):
                if data.get("_retry_after"):
                    backoff[0] = time.time() + max(1800.0, data["_retry_after"])
                    qerr("tavily", "429 backoff %ds" % int(max(600.0, data["_retry_after"])))
                else:
                    with S.lock:
                        S.quotas.setdefault("tavily", {})["detail"] = data["_error"][:100]
                        if not S.quotas["tavily"].get("ts"):
                            S.quotas["tavily"]["up"] = False
            else:
                def _i(v):
                    try: return int(v)
                    except (TypeError, ValueError): return 0
                kd = data.get("key", {}) or {}
                ad = data.get("account", {}) or {}
                with S.lock:
                    paygo = _i(ad.get("paygo_usage"))
                    S.quotas["tavily"] = {
                        "up": True,
                        "key_usage": _i(kd.get("usage")), "key_limit": _i(kd.get("limit")),
                        "search": _i(kd.get("search_usage")), "crawl": _i(kd.get("crawl_usage")),
                        "extract": _i(kd.get("extract_usage")), "map": _i(kd.get("map_usage")),
                        "plan": ad.get("current_plan", "") or "",
                        "plan_usage": _i(ad.get("plan_usage")), "plan_limit": _i(ad.get("plan_limit")),
                        "paygo_usage": paygo, "paygo_limit": _i(ad.get("paygo_limit")),
                        "paygo_usd": round(paygo * TAVILY_PAYGO_RATE, 2),
                        "ts": time.time()}
        except Exception as e:
            qerr("tavily", e)
        ev.wait(60.0 if not S.quotas.get("tavily", {}).get("ts") else 600.0)

def poll_openai(ev):
    while True:
        try:
            key = _env_key("OPENAI", "ADMIN_KEY")
            if not key:
                with S.lock:
                    S.quotas["openai"] = {"up": False, "status": "no_admin_key"}
                ev.wait(120); continue
            now = int(time.time())
            q = "start_time=%d&end_time=%d&bucket_width=1d&limit=31" % (now - 30 * 86400, now)
            costs = _get_json_auth(OPENAI_COSTS_URL + "?" + q, key)
            if costs.get("_error"):
                with S.lock:
                    S.quotas["openai"] = {"up": False, "error": costs["_error"][:120],
                                          "perms_error": "401" in costs["_error"]}
                    S.errors.append((time.time(), "openai: " + costs["_error"][:120]))
            else:
                by_model, total_cost, total_tokens, total_requests = {}, 0.0, 0, 0
                for bucket in (costs.get("data") or []):
                    for r in (bucket.get("results") or []):
                        model = r.get("model") or r.get("line_item") or "unknown"
                        amt = r.get("amount", {})
                        v = float(amt.get("value", 0) or 0) if isinstance(amt, dict) else 0.0
                        it = r.get("input_tokens") or r.get("num_input_tokens") or 0
                        ot = r.get("output_tokens") or r.get("num_output_tokens") or 0
                        nr = r.get("num_model_requests") or r.get("num_requests") or 0
                        e0 = by_model.setdefault(model, {"input_tokens": 0, "output_tokens": 0, "requests": 0})
                        e0["input_tokens"] += it; e0["output_tokens"] += ot; e0["requests"] += nr
                        total_tokens += it + ot; total_requests += nr; total_cost += v
                with S.lock:
                    S.quotas["openai"] = {"up": True, "total_cost_usd": round(total_cost, 2),
                                          "total_tokens": total_tokens,
                                          "total_requests": total_requests,
                                          "by_model": by_model, "ts": time.time()}
        except Exception as e:
            qerr("openai", e)
        ev.wait(60)

def poll_xai(ev):
    """Grok credits: API product + Auth product from team prepaid allocation."""
    while True:
        try:
            mgmt = _env_key("XAI", "MANAGEMENT_KEY")
            if not mgmt:
                with S.lock:
                    S.quotas["xai"] = {"up": False, "status": "no_management_key"}
                ev.wait(120); continue
            ak = _get_json_auth(XAI_API_KEY_URL, mgmt)
            if ak.get("_error"):
                qerr("xai", ak["_error"]); ev.wait(60); continue
            team = ak.get("team_id", "")
            bal = _get_json_auth(XAI_BALANCE_URL_PREFIX + team + "/prepaid/balance", mgmt)
            inv = _get_json_auth(XAI_BALANCE_URL_PREFIX + team + "/postpaid/invoice/preview", mgmt)
            if bal.get("_error") and inv.get("_error"):
                qerr("xai", bal.get("_error") or inv.get("_error"))
                with S.lock:
                    S.quotas["xai"] = {"up": False, "error": (bal.get("_error") or inv.get("_error"))[:120]}
                ev.wait(60); continue
            ci = inv.get("coreInvoice") or {}
            try:
                api_prepaid = abs(float((ci.get("prepaidCredits") or {}).get("val", "0") or 0))
                api_used = abs(float((ci.get("prepaidCreditsUsed") or {}).get("val", "0") or 0))
            except (TypeError, ValueError):
                api_prepaid = api_used = 0.0
            try:
                team_prepaid = abs(float((bal.get("total") or {}).get("val", "0") or 0))
            except (TypeError, ValueError):
                team_prepaid = 0.0
            api_bal = max(0.0, api_prepaid - api_used) / 100.0
            auth_bal = max(0.0, team_prepaid - api_prepaid) / 100.0
            with S.lock:
                S.quotas["xai"] = {"up": True, "team_id": team,
                                   "api_balance_usd": round(api_bal, 2),
                                   "auth_balance_usd": round(auth_bal, 2),
                                   "ts": time.time()}
        except Exception as e:
            qerr("xai", e)
        ev.wait(60)

def poll_elevenlabs(ev):
    """ElevenLabs credit balance (creator tier). Character credits = quota pool."""
    while True:
        try:
            key = _env_key("ELEVENLABS")
            if not key:
                with S.lock:
                    S.quotas["elevenlabs"] = {"up": False, "status": "no_key"}
                ev.wait(300); continue
            # ElevenLabs rejects requests that carry an Authorization header — xi-api-key only
            d = _get_json_raw("https://api.elevenlabs.io/v1/user/subscription",
                              {"xi-api-key": key})
            if d.get("_error"):
                qerr("elevenlabs", d["_error"])
                with S.lock:
                    S.quotas["elevenlabs"] = {"up": False, "status": str(d["_error"])[:60]}
                ev.wait(300); continue
            det = d  # subscription fields are top-level (detail{} only on errors)
            with S.lock:
                S.quotas["elevenlabs"] = {
                    "up": True,
                    "tier": det.get("tier", ""),
                    "used": det.get("character_count", 0),
                    "limit": det.get("character_limit", 0),
                    "next_reset": det.get("next_character_count_reset_unix", None),
                }
        except Exception as e:
            with S.lock:
                S.quotas["elevenlabs"] = {"up": False, "status": str(e)[:60]}
            ev.wait(300)
        ev.wait(300)

def poll_openrouter(ev):
    while True:
        try:
            key = _env_key("OPENROUTER")
            if not key:
                with S.lock:
                    S.quotas["openrouter"] = {"up": False, "status": "no_key"}
                ev.wait(120); continue
            k = _get_json_auth(OPENROUTER_KEY_URL, key)
            c = _get_json_auth(OPENROUTER_CREDITS_URL, key)
            if k.get("_error") or c.get("_error"):
                qerr("openrouter", k.get("_error") or c.get("_error"))
            else:
                kd, cd = k.get("data", {}), c.get("data", {})
                with S.lock:
                    S.quotas["openrouter"] = {
                        "up": True, "label": kd.get("label", ""),
                        "usage_total": float(kd.get("usage", 0) or 0),
                        "usage_daily": float(kd.get("usage_daily", 0) or 0),
                        "usage_weekly": float(kd.get("usage_weekly", 0) or 0),
                        "usage_monthly": float(kd.get("usage_monthly", 0) or 0),
                        "limit": kd.get("limit"), "limit_remaining": kd.get("limit_remaining"),
                        "total_credits": cd.get("total_credits"),
                        "total_usage": cd.get("total_usage"),
                        "is_free_tier": bool(kd.get("is_free_tier", False)),
                        "ts": time.time()}
        except Exception as e:
            qerr("openrouter", e)
        ev.wait(60)

# ═══════════════════════ redsv native collectors ═════════════════════════
def parse_prom(text, *names):
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+([0-9eE+\-\.]+)\s*$", line)
        if m and m.group(1) in names:
            try:
                out[m.group(1)] = float(m.group(3))
            except ValueError:
                pass
    return out

def sv_pm2():
    out, err = run(["bash", "-lc", "export PATH=$HOME/.local/bin:$PATH; pm2 jlist"], timeout=30)
    try:
        data = json.loads(out.strip().splitlines()[-1])
        apps = [{"id": p["name"], "name": p["name"], "on": p["pm2_env"]["status"] == "online",
                 "status": p["pm2_env"]["status"], "restarts": p["pm2_env"]["restart_time"]}
                for p in data if not p["name"].startswith("PM2")]
        apps.sort(key=lambda p: (not p["on"], p["name"]))
        return apps
    except Exception:
        return [{"error": (err or out or "pm2 failed").strip()[:200]}]

def sv_docker():
    out, err = run(["bash", "-lc", 'docker ps -a --format "{{.Names}}|{{.Status}}|{{.Ports}}"'], timeout=25)
    cs = []
    for line in (out or "").strip().splitlines():
        parts = line.split("|", 2)
        if len(parts) == 3:
            ports = parts[2].replace("0.0.0.0:", "").replace("[::]:", "").replace("/tcp", "")
            cs.append({"id": parts[0], "name": parts[0], "on": "Up" in parts[1],
                       "status": parts[1], "ports": ports})
    if not cs and err:
        return [{"error": err.strip()[:200]}]
    cs.sort(key=lambda c: (not c["on"], c["name"]))
    return cs

def sv_llama():
    H = "http://127.0.0.1:1238"
    d = {}
    health = fetch_json(H + "/health", 2.0)
    d["up"] = bool(health and health.get("status") == "ok")
    props = fetch_json(H + "/props", 2.0) or {}
    if props:
        alias = props.get("model_alias", "")
        if alias:
            d["model"] = alias.split("/")[-1]
        ctx = int(props.get("default_generation_settings", {}).get("n_ctx", 0))
        if ctx:
            d["ctx"] = ctx
        if props.get("n_parallel"):
            d["slots"] = int(props["n_parallel"])
    slots = fetch_json(H + "/slots", 2.0) or []
    n_slots = len(slots)
    d["slots"] = n_slots
    busy = [s for s in slots if s.get("is_processing")]
    d["slots_busy"] = len(busy)
    d["active"] = bool(busy)
    m = fetch(H + "/metrics", 1.5)
    if m:
        # instant tok/s from counter delta between polls (gauge is unreliable); lifetime avg as fallback
        import re as _re
        tp = _re.search(r'llamacpp:tokens_predicted_total (\d+)', m)
        ts = _re.search(r'llamacpp:tokens_predicted_seconds_total ([\d.]+)', m)
        lt = _re.search(r'llamacpp:predicted_tokens_seconds ([\d.]+)', m)
        now = time.time()
        prev = getattr(sv_llama, "_prev", None)
        if tp and ts:
            t_now, s_now = int(tp.group(1)), float(ts.group(1))
            if prev and now - prev[0] >= 1 and t_now > prev[1]:
                d["tps"] = round((t_now - prev[1]) / max(0.1, s_now - prev[2]), 1)
            elif t_now > 0 and s_now > 0:
                d["tps"] = round(t_now / s_now, 1)  # lifetime avg
            sv_llama._prev = (now, t_now, s_now)
        elif lt:
            d["tps"] = round(float(lt.group(1)), 1)
    try:
        out = run(["nvidia-smi", "--query-gpu=memory.used,memory.total",
                   "--format=csv,noheader,nounits"], timeout=5)[0]
        if "Failed to initialize" in (out or "") or "NVML" in (out or ""):
            raise RuntimeError("nvml driver mismatch")
        used, total = out.strip().splitlines()[0].split(",")
        d["vram_used_gb"] = round(float(used) / 1024, 1)
        d["vram_total_gb"] = round(float(total) / 1024, 1)
    except Exception as e:
        d["vram_error"] = str(e)[:60] or "nvml"
    return d

_HMAP = {
    "hindsight_retain_documents_total": "messages_created_total",
    "hindsight_llm_calls_total": "dialectic_calls_total",
    "hindsight_llm_tokens_output_tokens_total": "dreamer_tokens_processed_total",
    "hindsight_operation_operations_total": "deriver_queue_items_processed_total",
}
_HC = {v: 0.0 for v in _HMAP.values()}
_HC["process_start_time_seconds"] = 0.0
_HC["process_resident_memory_bytes"] = 0.0
_HL = threading.Lock()

def sv_hindsight():
    text = fetch("http://127.0.0.1:8888/metrics", 2.0)
    d = {"up": bool(text)}
    if not text:
        return d
    with _HL:
        vals = {}
        for ln in text.splitlines():
            m = re.match(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+([0-9eE+\-\.]+)\s*$", ln.strip())
            if not m:
                continue
            n = _HMAP.get(m.group(1), m.group(1))
            if n in _HC:
                try:
                    vals[n] = float(m.group(3))
                except ValueError:
                    pass
        activity, detail = "idle", "no recent activity"
        for k, v in vals.items():
            if k == "process_start_time_seconds":
                d["uptime_s"] = int(time.time() - v) if v else 0
            elif k == "process_resident_memory_bytes":
                d["rss_mb"] = int(v / 1048576)
            else:
                delta = v - _HC[k]
                if delta > 0:
                    if k == "dialectic_calls_total":
                        activity, detail = "thinking", "%d chat calls recently" % int(delta)
                    elif k == "dreamer_tokens_processed_total":
                        activity, detail = "dreaming", "%d dream tokens recently" % int(delta)
                    elif k == "deriver_queue_items_processed_total":
                        activity, detail = "working", "%d deriver tasks recently" % int(delta)
                    elif k == "messages_created_total":
                        activity, detail = "saving", "%d messages stored recently" % int(delta)
                _HC[k] = v
        d["activity"] = activity
        d["detail"] = detail
    return d

def sv_sys():
    d = {}
    try:
        with open("/proc/stat") as f:
            cols = [int(x) for x in f.readline().split()[1:]]
            d["cpu_pct"] = round(max(0.0, (1 - cols[3] / max(1, sum(cols))) * 100), 1)
    except Exception:
        pass
    try:
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                if ":" in line:
                    k, v = line.split(":", 1)
                    mem[k.strip()] = int(v.split()[0])
        tot = mem.get("MemTotal", 0) / 1048576
        av = mem.get("MemAvailable", 0) / 1048576
        d["ram_used_gb"] = round(tot - av, 1)
        d["ram_total_gb"] = round(tot, 1)
    except Exception:
        pass
    try:
        for z in range(5):
            with open("/sys/class/thermal/thermal_zone%d/type" % z) as f:
                if "x86" in f.read():
                    with open("/sys/class/thermal/thermal_zone%d/temp" % z) as f2:
                        d["cpu_temp"] = int(f2.read().strip()) / 1000.0
                    break
    except Exception:
        pass
    # GPU temp for redsv (llama GPU)
    gt, _ = run(["nvidia-smi", "--query-gpu=temperature.gpu",
                 "--format=csv,noheader,nounits"], timeout=8)
    try:
        d["gpu_temp"] = float(gt.strip().splitlines()[0])
    except Exception:
        pass
    disks = {}
    for mp in ("/", "/mnt/i", "/mnt/nas4tb"):
        # skip unmounted paths: df on a bare dir silently reports the parent fs
        rc, _ = run(["findmnt", "-n", mp], timeout=4)
        if mp != "/" and not rc.strip():
            continue
        out, _ = run(["df", "-BG", "--output=size,used,pcent", mp], timeout=5)
        try:
            line = out.strip().splitlines()[1].split()
            disks[mp] = {"total_gb": int(line[0].rstrip("G")), "used_gb": int(line[1].rstrip("G")),
                         "pct": int(line[2].rstrip("%"))}
        except Exception:
            pass
    d["disks"] = disks
    return d

def sv_probe(port, path="/", name=""):
    ok = fetch("http://127.0.0.1:%d%s" % (port, path), 3.0)
    return {"up": ok is not None, "port": port}

def sv_comfy():
    """redsv ComfyUI (docker comfyui-redsv, TLS :8188)."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    q = None
    try:
        with urllib.request.urlopen("https://127.0.0.1:8188/queue", timeout=5, context=ctx) as r:
            q = json.loads(r.read())
    except Exception:
        pass
    if q is not None:
        running = len(q.get("queue_running", []))
        return {"on": True, "state": "WORKING" if running else "RUNNING",
                "running": running, "pending": len(q.get("queue_pending", []))}
    # distinguish stopped container from API busy
    out, _ = run(["bash", "-lc", "docker ps --format '{{.Names}}'"], timeout=15)
    if "comfyui-redsv" in out:
        return {"on": True, "state": "RUNNING", "running": 0, "pending": 0, "note": "queue probe failed"}
    return {"on": False, "state": "STOPPED", "running": 0, "pending": 0}

def sv_reach():
    """Latency probes for REACHABILITY card (redsv-side). ms or None=timeout."""
    out = []
    def probe(name, tag, url, timeout=3.0):
        t0 = time.time()
        ok = fetch(url, timeout) is not None
        out.append({"name": name, "host": tag, "ok": ok,
                    "ms": int((time.time() - t0) * 1000) if ok else None})
    probe("llama :1238", "sv", "http://127.0.0.1:1238/health")
    probe("hindsight :8888", "sv", "http://127.0.0.1:8888/metrics")
    probe("SillyTavern /silly", "rv", "https://redrevival.tailb6b666.ts.net/silly", 5.0)
    probe("translate :1239", "sv", "http://127.0.0.1:1239/health")
    probe("deck self", "sv", "http://127.0.0.1:%d/api/local" % PORT)
    rc, _ = run(["bash", "-lc", "docker ps -q 2>/dev/null | head -1"], timeout=8)
    out.append({"name": "docker daemon", "host": "sv", "ok": bool(rc.strip()), "ms": None})
    probe("vaultwarden /vault", "pi", "https://redpi.tailb6b666.ts.net/vault/", 5.0)
    probe("redpi proxy :8766", "pi", "http://redpi.tailb6b666.ts.net:8766/", 5.0)
    return out

SSH_PI = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
          "-o", "ConnectTimeout=6", "-i", os.path.expanduser("~/.ssh/id_ed25519"),
          "nothings@100.97.146.8"]
_PI_CACHE = {"data": None, "at": 0.0}
_PI_LOCK = threading.Lock()

def pi_stats(max_age=60.0):
    """redpi: uptime/load/ram/disk + pm2 list (vault host). Cached 60s."""
    with _PI_LOCK:
        if _PI_CACHE["data"] and time.time() - _PI_CACHE["at"] < max_age:
            return _PI_CACHE["data"]
    out, err = run(SSH_PI + [
        "echo U=$(( $(cut -d' ' -f1 /proc/uptime | cut -d. -f1) / 3600 ))h; "
        "cut -d' ' -f1-3 /proc/loadavg; "
        "free -m | awk 'NR==2{printf \"RAMMB %s %s\\n\", $3, $2}'; "
        "df -h / | tail -1 | awk '{printf \"DISKPCT %s\\n\", $5}'; "
        "export PATH=$PATH:/usr/local/bin:/usr/bin; pm2 jlist 2>/dev/null | "
        "python3 -c 'import json,sys; d=json.load(sys.stdin); "
        "print(\"PM2 \" + \",\".join(p[\"name\"]+\":\"+p[\"pm2_env\"][\"status\"] for p in d))' 2>/dev/null || true"
    ], timeout=20)
    d = {"up": False, "uptime": None, "load": None, "ram": None, "disk_pct": None, "pm2": []}
    for line in (out or "").splitlines():
        line = line.strip()
        if line.startswith("U="):
            d["up"] = True; d["uptime"] = line[2:]
        elif line.startswith("RAMMB"):
            _, used, tot = line.split()
            d["ram"] = {"used_gb": round(int(used) / 1024, 1), "total_gb": round(int(tot) / 1024, 1),
                        "pct": int(int(used) / max(1, int(tot)) * 100)}
        elif line.startswith("DISKPCT"):
            try: d["disk_pct"] = int(line.split()[1].rstrip("%"))
            except Exception: pass
        elif line.startswith("PM2 "):
            for item in line[4:].split(","):
                if ":" in item:
                    n, s = item.rsplit(":", 1)
                    d["pm2"].append({"id": n, "name": n, "on": s == "online", "status": s, "restarts": None})
        elif line and d["load"] is None and " " in line:
            d["load"] = line.split()[0]
    d["vault_ok"] = fetch("https://redpi.tailb6b666.ts.net/vault/", 5.0) is not None
    if d["up"]:
        with _PI_LOCK:
            _PI_CACHE["data"] = d; _PI_CACHE["at"] = time.time()
    return d

def typhoon_state():
    """Typhoon-translate :1240 (Thai translation llama on redsv GPU).
    GPU memory via /proc/<pid> (process runs with -ngl 0 → partial offload, VRAM shown via nvidia-smi pid map)."""
    d = {"name": "Typhoon Translate", "port": 1240, "host": "sv"}
    out, err = run(["bash", "-lc",
                    "export PATH=$HOME/.local/bin:$PATH; "
                    "pm2 jlist 2>/dev/null | python3 -c "
                    "\"import json,sys; d=json.load(sys.stdin); "
                    "print(next((p['pm2_env']['status'] for p in d if p['name']=='typhoon-translate'),'stopped'))\""], timeout=20)
    st = (out or "").strip().splitlines()
    d["pm2_status"] = st[-1] if st else "unknown"
    d["on"] = d["pm2_status"] == "online"
    # api health
    d["api_ok"] = fetch_json("http://127.0.0.1:1240/health", 2.0) is not None
    # vram usage: find pid by cmdline, read from nvidia-smi
    pid_out, _ = run(["bash", "-lc", "pgrep -f 'typhoon-translate' | head -1"], timeout=8)
    pid = pid_out.strip()
    d["pid"] = int(pid) if pid.isdigit() else None
    if pid.isdigit():
        smi, _ = run(["nvidia-smi", "--query-compute-apps=pid,used_memory",
                      "--format=csv,noheader,nounits"], timeout=8)
        for line in smi.splitlines():
            parts = [x.strip() for x in line.split(",")]
            if len(parts) == 2 and parts[0] == pid:
                try: d["vram_mb"] = int(parts[1])
                except ValueError: pass
                break
    # tokens/s from metrics when serving
    m = fetch("http://127.0.0.1:1240/metrics", 1.5)
    if m:
        mv = parse_prom(m, "llamacpp:predicted_tokens_seconds", "llamacpp:requests_processing")
        d["tps"] = round(mv.get("llamacpp:predicted_tokens_seconds", 0.0), 1)
        d["busy"] = mv.get("llamacpp:requests_processing", 0) > 0
    return d

def rv_typhoon_state():
    """Typhoon on redrevival :8641 (D:\\ai\\llama\\llama-server.exe, full GPU offload).
    Started on demand from deck — zero VRAM when off. Model: typhoon-translate 4B Q6_K."""
    d = {"name": "Typhoon RV", "port": 8641, "host": "rv"}
    d["api_ok"] = fetch_json("http://127.0.0.1:8641/health", 2.0) is not None
    d["on"] = d["api_ok"]
    d["proc"] = (ps_cmd("(Get-Process llama-server -ErrorAction SilentlyContinue).Count", 12)[0] or "").strip()
    d["model"] = "typhoon-translate 1.5 4B Q6_K (local)"
    # tokens/s + load time from metrics/log when serving
    m = fetch("http://127.0.0.1:8641/metrics", 1.5)
    if m:
        mv = parse_prom(m, "llamacpp:predicted_tokens_seconds", "llamacpp:requests_processing")
        d["tps"] = round(mv.get("llamacpp:predicted_tokens_seconds", 0.0), 1)
        d["busy"] = mv.get("llamacpp:requests_processing", 0) > 0
    return d

_SHIM_WIN = r"E:\SillyTavern\local-translate-shim.cjs"
_SHIM_WSL = "/mnt/e/SillyTavern/local-translate-shim.cjs"

def _shim_read():
    """Read shim source. Returns (src, origin) origin: 'local'|'rv-ssh'|None."""
    if os.name == "nt" or ON_RV:
        try:
            with open(_SHIM_WSL) as fh:
                return fh.read(), "local"
        except Exception:
            return None, None
    out, _ = ssh_rv("cat %s 2>/dev/null" % _SHIM_WSL, 15)
    return (out, "rv-ssh") if out and "const LLM" in out else (None, None)

def _shim_write(src):
    if os.name == "nt" or ON_RV:
        with open(_SHIM_WSL, "w") as fh:
            fh.write(src)
        return True
    with open("/tmp/shim-new.cjs", "w") as fh:
        fh.write(src)
    out, err = run(["scp", "-q", "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
                    "/tmp/shim-new.cjs", "nothings@%s:%s" % (RV_TS, _SHIM_WSL)], timeout=25)
    chk, _ = _shim_read()
    return bool(chk and "deck-managed" in chk)

def _shim_running():
    """ST translate shim alive? HTTP probe :5060 (any HTTP answer = running)."""
    if os.name == "nt" or ON_RV:
        url = "http://127.0.0.1:5060/"
    else:
        url = "http://%s:5060/" % RV_TS
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            return True
    except urllib.error.HTTPError:
        return True  # 404 etc = listener alive (shim only implements POST /translate)
    except Exception:
        return False

def typhoon_endpoint_state():
    """Where ST translate shim (:5060 on rv) currently forwards + shim process state."""
    src, _origin = _shim_read()
    if not src:
        return {"sel": "unknown", "shim_ok": False, "shim_running": False}
    if re.search(r"port:\s*8641", src):
        sel = "rv"
    elif re.search(r"port:\s*1240", src):
        sel = "sv"
    else:
        sel = "unknown"
    return {"sel": sel, "shim_ok": True, "shim_running": _shim_running()}

def _shim_set_endpoint(port):
    """Rewrite the ST translate shim endpoint line; restart shim if it was running."""
    line_new = ("const LLM = { host: '%s', port: %d, path: '/v1/chat/completions' }; "
                "// typhoon endpoint (deck-managed)" % (("127.0.0.1" if port == 8641 else "100.78.228.28"), port))
    src, _origin = _shim_read()
    if not src:
        return {"ok": False, "msg": "shim file unreadable"}
    src2, n = re.subn(r"const LLM = \{[^}]*\};[^\n]*", line_new + "\n", src, count=1)
    if n == 0:
        return {"ok": False, "msg": "LLM line not found"}
    if not _shim_write(src2):
        return {"ok": False, "msg": "shim write failed"}
    st = typhoon_endpoint_state()
    if st.get("shim_running"):
        _ps("(Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | "
            "Where-Object {$_.CommandLine -like '*translate-shim*'} | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force })", 15)
        time.sleep(1)
        _ps("Start-Process wscript.exe -ArgumentList 'E:\\SillyTavern\\launch-translate-shim.vbs' -WindowStyle Hidden", 15)
        time.sleep(2)
        st2 = typhoon_endpoint_state()
        return {"ok": True, "msg": "shim endpoint -> :%d, restarted (%s)" % (port, "running" if st2.get("shim_running") else "check")}
    return {"ok": True, "msg": "shim endpoint -> :%d (shim not running — start via VBS when needed)" % port}

def asr_edge_state():
    """OpenThai2.1 ASR Edge :1246 (Thai speech-to-text, CPU ONNX)."""
    d = {"name": "ASR Edge", "port": 1246, "host": "sv"}
    h = fetch_json("http://127.0.0.1:1246/health", 2.0)
    d["on"] = h is not None
    d["model"] = (h or {}).get("model", "openthai2.1-asr-edge")
    d["threads"] = (h or {}).get("threads")
    return d

def rv_disks():
    """redrevival drives: E: (ai-drive, comfy+models) + G: (expansion). User-ordered."""
    d = {}
    r = ps_json("Get-PSDrive E,G | Select-Object Name, @{n='u';e={[int]($_.Used/1GB)}}, @{n='f';e={[int]($_.Free/1GB)}}", 20)
    if isinstance(r, dict):
        r = [r]
    for x in r or []:
        name = (x.get("Name") or "").upper()
        u, f = int(x.get("u") or 0), int(x.get("f") or 0)
        tot = u + f
        if tot <= 0:
            continue
        lbl = "E: ai-drive" if name == "E" else f"{name}: expansion"
        d[name] = {"used_gb": u, "total_gb": tot,
                   "pct": int(u / max(1, tot) * 100), "label": lbl}
    return d

def rv_reach():
    """Latency probes (redrevival-side)."""
    out = []
    def probe(name, tag, url, timeout=4.0):
        t0 = time.time()
        ok = fetch(url, timeout) is not None
        out.append({"name": name, "host": tag, "ok": ok,
                    "ms": int((time.time() - t0) * 1000) if ok else None})
    q = rv_comfy_api("/queue", 5)
    out.append({"name": "ComfyUI :8188", "host": "rv", "ok": q is not None,
                "ms": int((time.time() - t0) * 1000) if False else None})
    probe("LLM :8640", "rv", "http://127.0.0.1:8640/health", 3.0)
    probe("vl api :8765", "rv", "http://127.0.0.1:8765/v1/models", 4.0)
    try:
        t0 = time.time()
        _redmini_req("https://redmini.tailb6b666.ts.net/redmini-exit/api/state")
        out.append({"name": "redmini exit", "host": "rv", "ok": True,
                    "ms": int((time.time() - t0) * 1000)})
    except Exception:
        out.append({"name": "redmini exit", "host": "rv", "ok": False, "ms": None})
    return out

def collect_sv():
    return {
        "pm2": sv_pm2(),
        "docker": sv_docker(),
        "llama": sv_llama(),
        "hindsight": sv_hindsight(),
        "sys": sv_sys(),
        "sillytavern": {"up": fetch("https://redrevival.tailb6b666.ts.net/silly", 5.0) is not None, "port": 8001},
        "translate": sv_probe(1239, "/health"),
        "comfy": sv_comfy(),
        "quotas": dict(S.quotas),
        "reach": sv_reach(),
        "redpi": pi_stats(),
        "typhoon": typhoon_state(),
        "asr": asr_edge_state(),
        "boost": sv_boost_state(),
        "typhoon_rv": {"sel": None, "shim_ok": False, "shim_running": False, "on": False, "api_ok": False},
        "endpoint": {"sel": None, "shim_ok": False, "shim_running": False},
        "modes": mode_state(),
        "webapps": webapps_state(),
        "ts": ts_peers(),
        "ts_time": time.time(),
    }

# ═══════════════════════ redrevival native collectors ════════════════════
def ps_json(script, timeout=25):
    out, _ = ps_cmd(script + " | ConvertTo-Json -Compress -Depth 3", timeout)
    try:
        return json.loads(out)
    except Exception:
        return None

SERVICES_RV = {
    "splashtop": ("SplashtopRemoteService", "Splashtop Remote"),
    "chromoting": ("chromoting", "Chrome Remote Desktop"),
    "apollo": ("ApolloService", "Apollo (Sunshine)"),
}
APPS_RV = {
    "ableton": ("Ableton Live 12 Suite", "Ableton Live 12 Suite"),
    "framepacer": ("framepacer", "FramePacer"),
    "chrome": ("chrome", "Chrome"),
    "vertoxr": ("vertoxr", "VertoXR"),
}
APPS_EXE = {
    "ableton": r"C:\ProgramData\Ableton\Live 12 Suite\Program\Ableton Live 12 Suite.exe",
    "framepacer": r"C:\Program Files (x86)\Steam\steamapps\common\framepacer\framepacer.exe",
    "chrome": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    "vertoxr": r"C:\Program Files\verto_xr\vertoxr.exe",
}

def rv_processes():
    tracked = ",".join("'%s'" % v[0] for v in APPS_RV.values())
    data = ps_json("Get-Process | Where-Object { ($_.WorkingSet64 -gt 60MB -and "
                   "$_.Name -notin @('System','Idle','Registry','Memory Compression','Secure System')) "
                   "-or $_.Name -in @(%s) } | "
                   "Select-Object ProcessName, Id, WorkingSet64" % tracked)
    procs = {}
    if isinstance(data, dict):
        data = [data]
    for p in data or []:
        name = p.get("ProcessName", "")
        e = procs.setdefault(name, {"count": 0, "mb": 0})
        e["count"] += 1
        e["mb"] += int(p.get("WorkingSet64", 0) / 1048576)
    return procs

def rv_state_collect():
    """Native redrevival collectors (proven tmp-status code)."""
    d = {"ts": time.time()}
    procs = rv_processes()
    # ram
    r = ps_json("Get-CimInstance Win32_OperatingSystem | Select-Object "
                "TotalVisibleMemorySize, FreePhysicalMemory")
    if r:
        d["ram"] = {"total_gb": round(int(r["TotalVisibleMemorySize"]) / 1048576, 1),
                    "free_gb": round(int(r["FreePhysicalMemory"]) / 1048576, 1)}
    d["disks"] = rv_disks()
    # temps: GPU via nvidia-smi.exe interop; CPU thermal zone often unavailable on Windows
    gt, gerr = run(["/mnt/c/Windows/System32/nvidia-smi.exe",
                    "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"], timeout=15)
    log("rv gpu temp raw=%r err=%r" % (gt[:40], gerr[:80]))
    try:
        d["gpu_temp"] = float(gt.strip().splitlines()[0])
    except Exception:
        d["gpu_temp"] = None
    # apps
    apps = []
    for key, (pname, disp) in APPS_RV.items():
        info = procs.get(pname)
        apps.append({"id": key, "name": disp, "on": bool(info), "mb": info["mb"] if info else 0})
    d["apps"] = apps
    # services
    svc = ps_json("Get-Service -Name %s | Select-Object Name, Status" %
                  ",".join(v[0] for v in SERVICES_RV.values()))
    STATUS = {1: "Stopped", 2: "StartPending", 3: "StopPending", 4: "Running",
              5: "ContinuePending", 6: "PausePending", 7: "Paused"}
    smap = {}
    if isinstance(svc, dict):
        svc = [svc]
    for s in svc or []:
        st = s.get("Status")
        smap[s["Name"]] = STATUS.get(st, st) if isinstance(st, int) else st
    d["services"] = [{"id": k, "name": SERVICES_RV[k][1], "on": smap.get(SERVICES_RV[k][0]) == "Running",
                      "status": smap.get(SERVICES_RV[k][0], "Unknown")} for k in SERVICES_RV]
    # pm2 (wsl)
    out, err = wsl_pm2_cmd("export PATH=/home/nothings/.local/bin:$PATH; pm2 jlist", 30)
    try:
        data = json.loads(out.strip().splitlines()[-1])
        pm2 = [{"id": p["name"], "name": p["name"], "on": p["pm2_env"]["status"] == "online",
                "status": p["pm2_env"]["status"], "restarts": p["pm2_env"]["restart_time"]}
               for p in data if not p["name"].startswith("PM2")]
        pm2.sort(key=lambda p: (not p["on"], p["name"]))
        d["pm2"] = pm2
    except Exception:
        d["pm2"] = [{"error": (err or out or "pm2 failed").strip()[:200]}]
    # comfy
    d["comfy"] = rv_comfy_state()
    # llm
    d["llm"] = rv_llm_state()
    # typhoon on rv (:8641 on-demand) + endpoint selection
    d["typhoon_rv"] = rv_typhoon_state()
    d["endpoint"] = typhoon_endpoint_state()
    # redmini
    d["redmini"] = rv_redmini_state()
    # obsidian sync heartbeat
    d["obsidian_sync"] = rv_obsidian_state()
    # vision (redsv llama) probe
    v = fetch_json("http://%s:1238/health" % SV_TS, 5.0)
    d["vision"] = {"on": bool(v and v.get("status") == "ok")}
    # vl api :8765
    vl = fetch_json("http://127.0.0.1:8765/v1/models", 5.0)
    d["vl_api"] = {"on": bool(vl and vl.get("data")), "models": len((vl or {}).get("data", []) or [])}
    d["reach"] = rv_reach()
    d["webapps"] = webapps_state()
    return d

_tls_ctx = ssl.create_default_context()

# ═══ web apps per host: name → (url, probe_url). Focus = web UI access. ═══
WEBAPPS_SV = [
    {"name": "deck", "url": "https://redsv.tailb6b666.ts.net/deck"},
    {"name": "ai-status (old)", "url": "https://redsv.tailb6b666.ts.net/ai-status/"},
    {"name": "downloads", "url": "https://redsv.tailb6b666.ts.net/download/"},
    {"name": "UDL (downloader)", "url": "https://redsv.tailb6b666.ts.net/udl/"},
    {"name": "hermes dashboard", "url": "http://redsv.tailb6b666.ts.net:9119/"},
    {"name": "ai-sound (Thai voice bank)", "url": "http://redrevival.tailb6b666.ts.net:8770/ai-sound/"},
]
WEBAPPS_RV = [
    {"name": "deck", "url": "https://redrevival.tailb6b666.ts.net/deck"},
    {"name": "ComfyUI", "url": "https://100.77.237.11:8188/"},
    {"name": "SillyTavern", "url": "https://redrevival.tailb6b666.ts.net/silly"},
    {"name": "ai-slut", "url": "https://redrevival.tailb6b666.ts.net/ai-slut"},
    {"name": "ai-sound (Thai voice bank)", "url": "http://redrevival.tailb6b666.ts.net:8770/ai-sound/"},
    {"name": "redgoon chat", "url": "http://redrevival.tailb6b666.ts.net:8772/",
     "probe": "http://127.0.0.1:8772/", "via": "wsl"},
    {"name": "control (old)", "url": "https://redrevival.tailb6b666.ts.net/status"},
]
WEBAPPS_PI = [
    {"name": "patient log", "url": "http://redpi.tailb6b666.ts.net:3013/"},
    {"name": "hermes dashboard", "url": "http://redpi.tailb6b666.ts.net:9119/",
     "probe": "http://100.97.146.8:9119/"},
    {"name": "read chinese", "url": "http://redpi.tailb6b666.ts.net:3014/"},
    {"name": "vaultwarden", "url": "https://redpi.tailb6b666.ts.net/vault/"},
]
WEBAPPS_MINI = [
    {"name": "hermes dashboard", "url": "https://redmini.tailb6b666.ts.net:9119/"},
]

# ═══ tailscale peers: fixed 4 members always shown + any other online device ═══
TS_MEMBERS = {"redsv", "redrevival", "redpi", "redmini"}

def ts_peers():
    """Tailscale peer list. Core 4 members always (online or not); others only when online."""
    out, err = run(["tailscale", "status", "--json"], timeout=10)
    try:
        d = json.loads(out)
    except Exception:
        return {"error": "tailscale status failed"}
    def norm(hn):
        hn = (hn or "").strip()
        low = hn.lower()
        fixed = {"redsv": "redsv", "redrevival": "redrevival", "redpi": "redpi",
                 "redmini": "redmini", "desktop-6dotva8": "redmini",
                 "redsv-windows": "redsv-win(old)"}.get(low, hn)
        return fixed
    members, others = [], []
    seen = set()
    peers = list((d.get("Peer") or {}).values()) + [d.get("Self") or {}]
    # prefer Online record per name (stale duplicate "REDsv" peer exists in this tailnet)
    peers.sort(key=lambda p: 0 if p.get("Online") else 1)
    for p in peers:
        # machine name = DNSName (user rule); HostName is OS hostname garbage (e.g. "localhost" on iPhone)
        dns = (p.get("DNSName") or "").strip().rstrip(".")
        hn = norm(dns.split(".tailb6b666.ts.net")[0] if dns else p.get("HostName"))
        ip = (p.get("TailscaleIPs") or [""])[0]
        if not ip or not hn or hn in seen:
            continue
        seen.add(hn)
        online = bool(p.get("Online"))
        entry = {"name": hn, "ip": ip, "on": online}
        last = p.get("LastSeen") or ""
        if last and not last.startswith("0001"):
            entry["last"] = last[:16].replace("T", " ")
        if hn in TS_MEMBERS:
            members.append(entry)
        elif online:
            others.append(entry)
    members.sort(key=lambda m: ["redsv", "redrevival", "redpi", "redmini"].index(m["name"]))
    others.sort(key=lambda m: m["name"])
    return {"members": members, "others": others}

def webapps_state():
    """Probe each webapp (host-side). rv probes via Windows powershell (WSL hairpin dead-ends).
    Web-UI availability ≠ workload status: for ComfyUI the UI always opens while API may be
    busy — busy is still UP (green) as long as the interface answers."""
    def probe_list(apps):
        for a in apps:
            a["on"] = fetch(a.get("probe") or a["url"], 4.0) is not None
        return apps
    out = {}
    if ROLE == "redsv":
        out["sv"] = probe_list(WEBAPPS_SV)
        out["pi"] = [{**a, "on": fetch(a.get("probe") or a["url"], 4.0) is not None} for a in WEBAPPS_PI]
        out["mini"] = probe_list(WEBAPPS_MINI)  # redmini is headless — probe from redsv
    else:
        ps = ("/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
        for a in WEBAPPS_RV:
            if a.get("via") == "wsl":
                a["on"] = fetch(a["probe"], 4.0) is not None   # WSL-bound: loopback works
                continue
            # comfy is TLS with self-signed cert → curl.exe -k (Windows built-in) is the reliable probe
            r, _ = run(["/mnt/c/Windows/System32/curl.exe", "-sk", "-m", "10", "-o", "/dev/null",
                        "-w", "%{http_code}", a["url"]], timeout=14)
            code = (r or "").strip()
            a["on"] = bool(code and code[0] in "2345")  # any HTTP answer = web UI up; 000/timeout = down
        out["rv"] = WEBAPPS_RV
    return out

def _insecure_ctx():
    c = ssl.create_default_context()
    c.check_hostname = False
    c.verify_mode = ssl.CERT_NONE
    return c

def rv_comfy_api(path, timeout=8):
    try:
        with urllib.request.urlopen("https://127.0.0.1:8188" + path, timeout=timeout,
                                    context=_insecure_ctx()) as r:
            return json.loads(r.read())
    except Exception:
        return None

def rv_comfy_pids():
    out, _ = ps_cmd("Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
                    "Where-Object { $_.CommandLine -match 'main\\.py' } | "
                    "Select-Object -ExpandProperty ProcessId", 20)
    return [int(x) for x in out.split() if x.strip().isdigit()]

def rv_comfy_state():
    q = rv_comfy_api("/queue")
    st = rv_comfy_api("/system_stats")
    vfree = vtotal = None
    if st:
        try:
            dev = st["devices"][0]
            vfree = round(dev["vram_free"] / 1e9, 1)
            vtotal = round(dev["vram_total"] / 1e9, 1)
        except Exception:
            pass
    if q is not None:
        running = len(q.get("queue_running", []))
        return {"state": "WORKING" if running else "RUNNING", "running": running,
                "pending": len(q.get("queue_pending", [])),
                "vram_free": vfree, "vram_total": vtotal, "on": True}
    if rv_comfy_pids():
        return {"state": "RUNNING", "running": 0, "pending": 0, "note": "API busy",
                "vram_free": vfree, "vram_total": vtotal, "on": True}
    return {"state": "STOPPED", "running": 0, "pending": 0, "on": False}

LLM_MODELS_RV = {
    "cydonia": ("Cydonia-24B-v4.3-IQ3_M.gguf", "Cydonia 24B v4.3 (RP)", 24576),
    "qwen38": ("Huihui-Qwen3.8-27B-abliterated-UD-IQ3_S.gguf", "Qwen3.8 27B abliterated (agent)", 16384),
}

# Alternative modes (ported from redrevival Control M1/M2/M3 + local LLM swaps).
# Each mode = named preset with the exact toggle sequence; executed via deck's
# existing toggle kinds so both hosts can trigger them.
MODES = {
    "m1": {
        "label": "M1 · OpenRouter Cydonia",
        "desc": "Chat via OpenRouter (cloud), images on redrevival ComfyUI. Default. No local VRAM for chat.",
        "steps": [],
    },
    "m2": {
        "label": "M2 · Local Cydonia + redsv SDXL",
        "desc": "Cydonia 24B loads on redrevival :8640 (local chat), images move to redsv ComfyUI.",
        "steps": [{"kind": "rvllm", "id": "cydonia", "action": "on"}],
    },
    "m3": {
        "label": "M3 · Rocinante on redsv",
        "desc": "Rocinante 16B replaces Qwythos on redsv :1238 (chat on redsv GPU), images stay on redrevival.",
        "steps": [{"kind": "swap-rocinante", "id": "llama", "action": "on"}],
    },
}

def mode_state():
    """Best-effort detection of the active mode."""
    l = sv_llama()
    rl = rv_llm_state()
    if rl.get("running"):
        return {"active": "m2", "detail": "Cydonia on redrevival :8640"}
    if l.get("up") and l.get("model") and "ocinante" in l.get("model", ""):
        return {"active": "m3", "detail": "Rocinante on redsv :1238"}
    return {"active": "m1", "detail": "OpenRouter chat · Qwythos on redsv"}

def rv_llm_state():
    out, _ = ps_cmd("(Get-Process -Name 'llama-server' -ErrorAction SilentlyContinue).Count", 20)
    pids = int(out.strip()) if out.strip().isdigit() else 0
    api = "http://127.0.0.1:8640" if ON_RV else "http://%s:8640" % RV_TS
    health = fetch_json(api + "/health", 4.0)
    loaded = None
    if pids and health and health.get("status") == "ok":
        models = fetch_json(api + "/v1/models", 4.0)
        name = ((models or {}).get("models") or [{}])[0].get("model", "") if models else ""
        for key, (path, disp, _c) in LLM_MODELS_RV.items():
            if path.lower() in name.lower():
                loaded = key
                break
        if loaded is None and name:
            loaded = "custom"
    return {"running": bool(pids), "loaded": loaded, "healthy": bool(health and health.get("status") == "ok")}

def _redmini_req(url, body=None):
    req = urllib.request.Request(url,
        data=json.dumps(body).encode() if body else None,
        headers={"X-Token": "redmini-exit-toggle-2026", "Content-Type": "application/json"} if body else {})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read())

def rv_redmini_state():
    try:
        d = _redmini_req("https://redmini.tailb6b666.ts.net/redmini-exit/api/state")
        return {"id": "redmini", "name": "redmini WiFi bypass", "on": d.get("enabled", False),
                "status": ("via redsv" if d.get("enabled") else "direct") if d.get("ts_ok") else "unreachable"}
    except Exception as e:
        return {"id": "redmini", "name": "redmini WiFi bypass", "on": False,
                "status": "unreachable: %s" % str(e)[:80]}

def rv_obsidian_state():
    cmd = ("python3 -c \"import os,time;"
           "p=os.path.expanduser('~/.config/obsidian-headless/sync/"
           "d4dd8c8bba944e53a9a1f050a07e422d/sync.log');"
           "print(int(time.time()-os.path.getmtime(p)))\"")
    out, _ = wsl_pm2_cmd(cmd, 30)
    try:
        age = int(out.strip().splitlines()[-1])
    except Exception:
        return {"state": "UNKNOWN", "age_s": None}
    if age <= 120:
        return {"state": "SYNCED", "age_s": age}
    if age <= 600:
        return {"state": "STALE", "age_s": age}
    return {"state": "STUCK", "age_s": age}

_RV_CACHE = {"data": None, "at": 0.0}
_RV_LOCK = threading.Lock()

def rv_state_cached(max_age=10.0):
    with _RV_LOCK:
        if _RV_CACHE["data"] and time.time() - _RV_CACHE["at"] < max_age:
            return _RV_CACHE["data"]
    d = rv_state_collect()
    with _RV_LOCK:
        _RV_CACHE["data"] = d
        _RV_CACHE["at"] = time.time()
    return d

# ═══════════════════════ comfy log tail ══════════════════════════════════
COMFY_LOG_SSH_TARGET = "nothings@100.77.237.11"
COMFY_LOG_PATH = "/mnt/e/comfy_port/ComfyUI/user/comfyui_8188.log"

def comfy_tail_worker():
    """redsv role: tail redrevival's comfy log over SSH every 3s (id_ed25519 key)."""
    while True:
        try:
            out = subprocess.run(
                ["setsid", "-w"] + SSH_RV + ["tail -n 400 %s" % COMFY_LOG_PATH],
                capture_output=True, text=True, timeout=20)
            if out.returncode == 0 and out.stdout.strip():
                lines = [l.rstrip("\r") for l in out.stdout.splitlines() if l.strip()]
                with S.lock:
                    S.comfy_log = {"lines": lines[-200:], "detail": "live (3s SSH poll)"}
            else:
                with S.lock:
                    S.comfy_log["detail"] = "ssh poll error: %s" % (out.stderr or "rc=%d" % out.returncode)[:120]
        except Exception as e:
            with S.lock:
                S.comfy_log["detail"] = "poll error: %s" % str(e)[:120]
        time.sleep(3)

def comfy_log_payload():
    if ON_RV:
        try:
            with open(r"E:\comfy_port\ComfyUI\user\comfyui_8188.log" if os.name == "nt"
                      else "/mnt/e/comfy_port/ComfyUI/user/comfyui_8188.log",
                      "r", encoding="utf-8", errors="replace") as f:
                lines = [l.rstrip("\r\n") for l in f.readlines()[-200:]]
            return {"up": bool(lines), "detail": "local file", "lines": lines}
        except Exception as e:
            return {"up": False, "detail": str(e)[:120], "lines": []}
    with S.lock:
        return {"up": bool(S.comfy_log["lines"]), "detail": S.comfy_log.get("detail", ""),
                "lines": list(S.comfy_log["lines"])}

# ═══════════════════════ peer fetch (HA) ═════════════════════════════════
_LAST_PEER = {"data": None, "at": 0.0}
_PEER_LOCK = threading.Lock()

def peer_fetch_loop():
    """Background: refresh peer /api/local every 20s. Failures are cached too
    (with a shorter TTL) so /api/state never blocks on a dead peer."""
    while True:
        d = fetch_json(PEER_URL + "/api/local", 12.0) if PEER_URL else None
        with _PEER_LOCK:
            if d and not d.get("error"):
                _LAST_PEER["data"] = d
                _LAST_PEER["at"] = time.time()
            elif _LAST_PEER.get("fail_at", 0) < time.time() - 20:
                # record the failed attempt (keep last good data underneath)
                _LAST_PEER["fail_at"] = time.time()
                if _LAST_PEER["data"] is None:
                    _LAST_PEER["data"] = {"error": "peer unreachable", "peer": PEER_URL}
                elif not isinstance(_LAST_PEER["data"], dict) or not _LAST_PEER["data"].get("error"):
                    pass  # keep serving last good peer data as stale
        time.sleep(20)

def peer_state():
    """Pure cache read — never blocks. stale=last good data older than 60s."""
    with _PEER_LOCK:
        d = _LAST_PEER["data"]
        age = round(time.time() - _LAST_PEER["at"], 0) if _LAST_PEER["at"] else None
    out = dict(d) if isinstance(d, dict) else {"error": "peer never reached", "peer": PEER_URL}
    out["stale"] = bool(age is None or age > 60)
    out["age_s"] = age
    return out

# ═══════════════════════ toggles ═════════════════════════════════════════
def _peer_post(path, payload, timeout=30):
    req = urllib.request.Request(PEER_URL + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-Token": TOKEN})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read()), r.status
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode()), e.code
        except Exception:
            return {"error": "peer http %d" % e.code}, e.code
    except Exception as e:
        return {"error": str(e)[:150]}, 0

def _peer_loopback_fallback(payload, timeout=35):
    """Peer deck unreachable directly → SSH to peer, curl its loopback."""
    if ROLE == "redsv":
        script = ("curl -s -m 30 -X POST http://127.0.0.1:%d/api/toggle "
                  "-H 'Content-Type: application/json' -H 'X-Token: %s' -d '%s'"
                  % (8778, TOKEN, json.dumps(payload).replace("'", "'\\''")))
        out, err = ssh_rv(script, timeout=timeout)
    else:
        script = "curl -s -m 30 -X POST http://127.0.0.1:%d/api/toggle -H 'Content-Type: application/json' -H 'X-Token: %s' -d \"%s\"" % (8768, TOKEN, json.dumps(payload).replace('"', '\\"'))
        out, err = run(SSH_SV + [script], timeout=timeout)
    try:
        return json.loads(out.strip().splitlines()[-1])
    except Exception:
        return {"ok": False, "msg": ("peer fallback failed: %s %s" % (out[:100], err[:100])).strip()}

# ── redsv native executors ────────────────────────────────────────────────
def t_svpm2(ident, action, force):
    verb = "start" if action == "on" else "stop"
    out, err = run(["bash", "-lc", "export PATH=$HOME/.local/bin:$PATH; pm2 %s %s" % (verb, ident)], timeout=45)
    lines = ((out or "") + (err or "")).strip().splitlines()
    return {"ok": True, "msg": "pm2 %s %s: %s" % (verb, ident, lines[-1][:120] if lines else "?")}

def t_svdocker(ident, action, force):
    verb = "start" if action == "on" else "stop"
    if action == "off" and ident == "comfyui-redsv":
        st = sv_comfy()
        if (st.get("running") or st.get("pending")) and not force:
            return {"ok": False, "conflict": True, "msg": "redsv ComfyUI has jobs queued — confirm force"}
    out, err = run(["bash", "-lc", "docker %s %s" % (verb, ident)], timeout=45)
    txt = (out or err or "").strip()
    return {"ok": True, "msg": "docker %s %s: %s" % (verb, ident, txt[:120] or "done")}

def t_svcomfy(ident, action, force):
    return t_svdocker("comfyui-redsv", action, force)

# ── redrevival native executors (proven tmp-status) ──────────────────────
def _ps(script, timeout=20):
    return ps_cmd(script, timeout)

def t_rvapp(ident, action, force):
    pname = APPS_RV[ident][0]
    if action == "on":
        if not ON_RV:
            return {"ok": False, "msg": "app start requires the redrevival deck instance (cutover)"}
        exe = APPS_EXE.get(ident)
        if not exe:
            return {"ok": False, "msg": "no exe configured for " + ident}
        if os.name != "nt":
            return {"ok": False, "msg": "app start requires Windows-native deck (pythonw)"}
        subprocess.Popen([exe], cwd=exe.rsplit("\\", 1)[0],
                         creationflags=0x00000008 | 0x00000200)  # DETACHED|NEW_PG
        return {"ok": True, "msg": "starting " + pname}
    _ps("Get-Process -Name '%s' -ErrorAction SilentlyContinue | ForEach-Object { $_.CloseMainWindow() }" % pname, 15)
    time.sleep(6)
    out, _ = _ps("(Get-Process -Name '%s' -ErrorAction SilentlyContinue).Count" % pname)
    if out.strip().isdigit() and int(out.strip()) > 0:
        _ps("Stop-Process -Name '%s' -Force" % pname, 15)
        return {"ok": True, "msg": pname + " force-killed"}
    return {"ok": True, "msg": pname + " closed gracefully"}

def t_rvsvc(ident, action, force):
    sname = SERVICES_RV[ident][0]
    verb = "Start-Service" if action == "on" else "Stop-Service -Force"
    out, err = _ps("%s -Name '%s'; (Get-Service -Name '%s').Status" % (verb, sname, sname), 30)
    return {"ok": True, "msg": "%s -> %s" % (sname, (out or err).strip()[:120])}

def t_rvpm2(ident, action, force):
    verb = "start" if action == "on" else "stop"
    out, err = wsl_pm2_cmd("export PATH=/home/nothings/.local/bin:$PATH; pm2 %s %s" % (verb, ident), 45)
    lines = ((out or "") + (err or "")).strip().splitlines()
    return {"ok": True, "msg": "pm2 %s %s: %s" % (verb, ident, lines[-1][:120] if lines else "?")}

def t_rvcomfy(ident, action, force):
    if action == "on":
        if not ON_RV:
            return {"ok": False, "msg": "comfy start requires the redrevival deck instance (cutover)"}
        q = rv_comfy_api("/queue")
        if q is not None:
            return {"ok": False, "msg": "ComfyUI already running"}
        env = os.environ.copy()
        env.update({"HF_HUB_CACHE": r"E:\comfy_port\HuggingFaceHub",
                    "TORCH_HOME": r"E:\comfy_port\TorchHome",
                    "PYTHONPYCACHEPREFIX": r"E:\comfy_port\pycache",
                    "PATH": r"E:\comfy_port\MinGit\cmd;E:\comfy_port\python_standalone\Scripts"})
        args = ["-s", r"E:\comfy_port\ComfyUI\main.py", "--listen", "0.0.0.0", "--port", "8188",
                "--tls-keyfile", r"E:\comfy_port\ComfyUI\ssl\server.key",
                "--tls-certfile", r"E:\comfy_port\ComfyUI\ssl\server.crt",
                "--enable-cors-header", "*", "--use-pytorch-cross-attention", "--enable-assets"]
        logf = open(r"E:\comfy_port\redrevival-status\comfy_start.log", "ab", buffering=0)
        subprocess.Popen([r"E:\comfy_port\python_standalone\python.exe"] + args,
                         cwd=r"E:\comfy_port\ComfyUI", env=env, stdout=logf, stderr=logf,
                         creationflags=0x00000008 | 0x00000200)
        return {"ok": True, "msg": "ComfyUI starting on :8188"}
    q = rv_comfy_api("/queue")
    if (q and (q.get("queue_running") or q.get("queue_pending"))) and not force:
        return {"ok": False, "conflict": True, "msg": "jobs in queue — confirm to force stop"}
    pids = rv_comfy_pids()
    if not pids:
        return {"ok": False, "msg": "ComfyUI not running"}
    pidlist = ",".join(str(p) for p in pids)
    _ps("Stop-Process -Id %s -Force" % pidlist, 15)
    return {"ok": True, "msg": "ComfyUI stopped (pids %s)" % pidlist}

def t_rvllm(ident, action, force):
    if action == "off":
        _ps("Stop-Process -Name 'llama-server' -Force -ErrorAction SilentlyContinue", 15)
        return {"ok": True, "msg": "llama-server stopped (VRAM freed)"}
    if ident not in LLM_MODELS_RV:
        return {"ok": False, "msg": "unknown model: %s" % ident}
    q = rv_comfy_api("/queue")
    if q and (q.get("queue_running") or q.get("queue_pending")):
        return {"ok": False, "msg": "ComfyUI has jobs running — wait or stop first"}
    if not ON_RV:
        return {"ok": False, "msg": "llm start requires the redrevival deck instance (cutover)"}
    path, disp, ctx = LLM_MODELS_RV[ident]
    args = [r"D:\ai\llama\llama-server.exe", "-m", path, "--port", "8640", "--host", "0.0.0.0",
            "-ngl", "99", "-c", str(ctx), "--flash-attn", "on",
            "-ctk", "q8_0", "-ctv", "q8_0", "--no-warmup", "--metrics"]
    logf = open(r"D:\ai\llama\server.log", "ab", buffering=0)
    subprocess.Popen(args, cwd=r"D:\ai\llama", stdout=logf, stderr=logf,
                     creationflags=0x00000008 | 0x00000200)
    return {"ok": True, "msg": "starting %s on :8640" % disp}

def t_rvfree(ident, action, force):
    """ComfyUI VRAM flush (guard: queue idle)."""
    q = rv_comfy_api("/queue")
    if q is not None and (q.get("queue_running") or q.get("queue_pending")):
        return {"ok": False, "msg": "queue busy — refusing to flush mid-job"}
    body = json.dumps({"unload_models": True, "free_memory": True}).encode()
    req = urllib.request.Request("https://127.0.0.1:8188/free", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30, context=_insecure_ctx()) as r:
            r.read()
        return {"ok": True, "msg": "VRAM flushed"}
    except Exception as e:
        return {"ok": False, "msg": "flush failed: %s" % str(e)[:120]}

def t_rvtyphoon(ident, action, force):
    """Typhoon on redrevival :8641 — start/stop llama-server.exe (model load = VRAM in use).
    Refuses to start while ComfyUI has jobs; stop always allowed (frees ~3.3GB VRAM)."""
    if action == "off":
        _ps("Stop-Process -Name 'llama-server' -Force -ErrorAction SilentlyContinue", 15)
        return {"ok": True, "msg": "typhoon rv stopped — VRAM freed"}
    q = rv_comfy_api("/queue")
    if q and (q.get("queue_running") or q.get("queue_pending")):
        return {"ok": False, "msg": "ComfyUI has jobs running — wait for idle first"}
    st = rv_typhoon_state()
    if st.get("api_ok"):
        return {"ok": True, "msg": "already running on :8641"}
    args = [r"D:\ai\llama\llama-server.exe",
            "-m", r"D:\ai\models\typhoon-translate1.5-4b.i1-Q6_K.gguf",
            "--port", "8641", "--host", "0.0.0.0", "-ngl", "99", "-c", "8192",
            "--flash-attn", "on", "-ctk", "q8_0", "-ctv", "q8_0",
            "--no-warmup", "--metrics"]
    script = ("Start-Process -FilePath 'D:\\ai\\llama\\llama-server.exe' "
              "-ArgumentList '-m','D:\\ai\\models\\typhoon-translate1.5-4b.i1-Q6_K.gguf',"
              "'--port','8641','--host','0.0.0.0','-ngl','99','-c','8192',"
              "'--flash-attn','on','-ctk','q8_0','-ctv','q8_0','--no-warmup','--metrics' "
              "-RedirectStandardOutput 'D:\\ai\\llama\\typhoon-8641.log' "
              "-RedirectStandardError 'D:\\ai\\llama\\typhoon-8641.err.log' -WindowStyle Hidden")
    _ps(script, 20)
    # wait briefly for model load (loads in <1s on the 5060 Ti)
    for _ in range(10):
        time.sleep(1)
        if fetch_json("http://127.0.0.1:8641/health", 1.5) is not None:
            return {"ok": True, "msg": "typhoon rv UP on :8641 (full GPU, ~98 tok/s)"}
    return {"ok": True, "msg": "start sent — check card state"}

def t_tyendpoint(ident, action, force):
    """Switch ST translate shim endpoint: ident 'rv' → 127.0.0.1:8641, 'sv' → redsv:1240.
    Also auto-starts the target backend (rv needs its llama-server up; sv needs pm2 app)."""
    port = 8641 if ident == "rv" else 1240
    # auto-start target backend
    if port == 8641:
        st = rv_typhoon_state()
        if not st.get("api_ok"):
            first = t_rvtyphoon("typhoon-rv", "on", force)
            if not first.get("ok"):
                return first
    else:
        # probe sv typhoon over the network (loopback :1240 only exists ON redsv)
        sv_ok = fetch_json("http://%s:1240/health" % SV_TS, 4.0) is not None
        if not sv_ok:
            if ROLE == "redsv":
                t_svpm2("typhoon-translate", "on", force)
            else:
                ssh_cmd = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "BatchMode=yes",
                           "-i", os.path.expanduser("~/dashboard_redsv_key"), "nothings@" + SV_TS]
                run(ssh_cmd + ["export PATH=/home/nothings/.local/bin:$PATH; pm2 start typhoon-translate"], timeout=45)
            for _ in range(8):
                time.sleep(1)
                if fetch_json("http://%s:1240/health" % SV_TS, 3.0) is not None:
                    break
    r = _shim_set_endpoint(port)
    if not r.get("ok"):
        return {"ok": False, "msg": "shim rewrite failed: %s" % r.get("msg")}
    extra = ""
    if port == 1240 and rv_typhoon_state().get("api_ok"):
        stop_res = t_rvtyphoon("typhoon-rv", "off", force)
        if stop_res.get("ok"):
            extra = " · rv typhoon stopped (VRAM freed)"
    backend = "rv :8641" if port == 8641 else "sv :1240"
    return {"ok": True, "msg": "%s | running on: %s%s" % (r.get("msg") or "endpoint updated", backend, extra)}

def _llama_busy(port):
    """True if llama.cpp on :port has requests processing right now."""
    m = fetch("http://127.0.0.1:%d/metrics" % port, 2.0)
    if not m:
        return False
    mv = parse_prom(m, "llamacpp:requests_processing")
    return mv.get("llamacpp:requests_processing", 0) > 0

def _pm2_app_status(name):
    out, _ = run(["bash", "-lc",
                  "export PATH=$HOME/.local/bin:$PATH; pm2 jlist 2>/dev/null | python3 -c "
                  "\"import json,sys; d=json.load(sys.stdin); "
                  "print(next((p['pm2_env']['status'] for p in d if p['name']=='%s'),'stopped'))\"" % name], timeout=20)
    st = (out or "").strip().splitlines()
    return st[-1] if st else "unknown"

def _pm2_raw(cmd, timeout=45):
    out, err = run(["bash", "-lc", "export PATH=$HOME/.local/bin:$PATH; pm2 %s" % cmd], timeout=timeout)
    lines = ((out or "") + (err or "")).strip().splitlines()
    return lines[-1][:140] if lines else "?"

_BOOST_LAST_BUSY = {"ts": 0.0}

def sv_boost_state():
    """Typhoon boost mode state on redsv (Qwythos swapped out, typhoon full-GPU :1240)."""
    d = {"on": False, "idle_s": None, "qwythos": _pm2_app_status("llama-chat")}
    if _pm2_app_status("typhoon-boost") == "online":
        d["on"] = fetch_json("http://127.0.0.1:1240/health", 2.0) is not None
        d["busy"] = _llama_busy(1240)
        d["idle_s"] = round(time.time() - _BOOST_LAST_BUSY.get("ts", 0))
    return d

def t_svboost(ident, action, force):
    """redsv boost mode: swap Qwythos out, run Typhoon full-GPU on :1240 until
    stopped (or 5-min idle watchdog), then restore Qwythos + CPU typhoon.
    Port stays :1240 so the ST shim never changes."""
    if action == "on":
        # never kill a busy chat
        if _llama_busy(1238):
            return {"ok": False, "msg": "Qwythos is serving requests — try again when idle"}
        if _pm2_app_status("typhoon-boost") == "online":
            return {"ok": True, "msg": "boost already running on :1240"}
        msgs = []
        # shim must point at sv :1240 (boost keeps the port)
        ep = typhoon_endpoint_state()
        if ep.get("sel") != "sv":
            r = _shim_set_endpoint(1240)
            msgs.append("shim->sv" if r.get("ok") else "shim FAILED")
        # stop CPU typhoon (port clash) and Qwythos (VRAM)
        if _pm2_app_status("typhoon-translate") == "online":
            msgs.append("cpu typhoon stopped: " + _pm2_raw("stop typhoon-translate"))
        if _pm2_app_status("llama-chat") == "online":
            msgs.append("qwythos stopped: " + _pm2_raw("stop llama-chat"))
        # full-GPU typhoon on :1240
        args = ("-m /mnt/i/ai-stack/models/typhoon-translate-1.5/typhoon-translate1.5-4b.i1-Q6_K.gguf "
                "--port 1240 --host 0.0.0.0 -ngl 99 -c 8192 -np 2 --no-warmup --metrics "
                "-ctk q8_0 -ctv q8_0")
        msgs.append("boost: " + _pm2_raw("start /home/nothings/llama.cpp/build/bin/llama-server --name typhoon-boost -- %s" % args))
        for _ in range(20):
            time.sleep(1)
            if fetch_json("http://127.0.0.1:1240/health", 1.5) is not None:
                _BOOST_LAST_BUSY["ts"] = time.time()
                msgs.append("BOOST UP on :1240 (full GPU)")
                return {"ok": True, "msg": " | ".join(msgs)}
        return {"ok": False, "msg": " | ".join(msgs) + " | boost did not come up"}
    # off → restore everything
    msgs = []
    if _pm2_app_status("typhoon-boost") == "online":
        msgs.append("boost removed: " + _pm2_raw("delete typhoon-boost"))
    if _pm2_app_status("typhoon-translate") != "online":
        msgs.append("cpu typhoon: " + _pm2_raw("start typhoon-translate"))
    if _pm2_app_status("llama-chat") != "online":
        msgs.append("qwythos: " + _pm2_raw("start llama-chat"))
    for _ in range(15):
        time.sleep(1)
        if fetch_json("http://127.0.0.1:1238/health", 2.0) is not None:
            msgs.append("qwythos UP on :1238")
            return {"ok": True, "msg": " | ".join(msgs)}
    return {"ok": True, "msg": " | ".join(msgs) + " | qwythos still loading"}

def _boost_watchdog():
    """Auto-restore Qwythos after 5 min of boost idleness."""
    while True:
        time.sleep(30)
        try:
            if _pm2_app_status("typhoon-boost") != "online":
                continue
            if _llama_busy(1240):
                _BOOST_LAST_BUSY["ts"] = time.time()
                continue
            idle = time.time() - _BOOST_LAST_BUSY.get("ts", 0)
            if idle > 300:
                log("boost idle %.0fs — auto-restoring Qwythos" % idle)
                t_svboost("boost", "off", False)
        except Exception as e:
            log("boost watchdog error: %s" % str(e)[:120])

def t_rvredmini(ident, action, force):
    try:
        d = _redmini_req("https://redmini.tailb6b666.ts.net/redmini-exit/api/toggle", {"action": action})
        return {"ok": bool(d.get("ok")), "msg": d.get("msg") or d.get("error") or "done"}
    except Exception as e:
        return {"ok": False, "msg": str(e)[:120]}

def t_rvresurrect(ident, action, force):
    """pm2 resurrect on redrevival (native wsl / interop)."""
    out, err = wsl_pm2_cmd("export PATH=/home/nothings/.local/bin:$PATH; pm2 resurrect", 60)
    txt = ((out or "") + (err or "")).strip().splitlines()
    return {"ok": True, "msg": "pm2 resurrect: %s" % (txt[-1][:120] if txt else "done")}

def t_rocinante(ident, action, force):
    """M3: swap redsv :1238 between Qwythos and Rocinante via pm2 llama-chat.
    PM2 app llama-chat runs Qwythos; Rocinante mode = stop llama-chat, start
    llama-chat with Rocinante args is NOT pm2-managed — so we only support
    stop (return to M1-compatible state) and report honestly."""
    if action == "on":
        return {"ok": False, "msg": "Rocinante swap: start it on redsv manually (llama.cpp with Rocinante gguf) — deck toggles llama-chat off first"}
    return t_svpm2("llama-chat", "off", force)

def t_svresurrect(ident, action, force):
    """pm2 resurrect on the host that owns this kind (redsv native / rv or pi over ssh)."""
    if ROLE == "redsv":
        out, err = run(["bash", "-lc", "export PATH=$HOME/.local/bin:$PATH; pm2 resurrect"], timeout=60)
    elif ident == "pi":
        out, err = run(SSH_PI + ["bash -lc 'export PATH=$PATH:/usr/local/bin:/usr/bin; pm2 resurrect'"], timeout=60)
    else:  # redrevival via its deck peer or ssh
        out, err = run(SSH_RV + ["bash -lc 'export PATH=/home/nothings/.local/bin:$PATH; pm2 resurrect'"], timeout=60)
    txt = ((out or "") + (err or "")).strip().splitlines()
    return {"ok": True, "msg": "pm2 resurrect: %s" % (txt[-1][:120] if txt else "done")}

# kind → (host, fn)
NATIVE_SV = {"svpm2": t_svpm2, "svdocker": t_svdocker, "svcomfy": t_svcomfy,
             "swap-rocinante": t_rocinante, "svresurrect": t_svresurrect,
             "svboost": t_svboost}
NATIVE_RV = {"rvapp": t_rvapp, "rvsvc": t_rvsvc, "rvpm2": t_rvpm2,
             "rvcomfy": t_rvcomfy, "rvllm": t_rvllm, "rvfree": t_rvfree,
             "rvtyphoon": t_rvtyphoon, "tyendpoint": t_tyendpoint,
             "rvredmini": t_rvredmini, "rvresurrect": t_rvresurrect}

def do_toggle(payload):
    kind = payload.get("kind", "")
    action = payload.get("action", "on")
    log("toggle request: kind=%s id=%s action=%s (role=%s)" % (kind, payload.get("id", ""), action, ROLE))
    if action not in ("on", "off"):
        return 400, {"error": "bad action"}
    ident = payload.get("id", "")
    force = bool(payload.get("force", False))
    if kind in NATIVE_SV and ROLE == "redsv":
        res = NATIVE_SV[kind](ident, action, force)
    elif kind in NATIVE_RV and ROLE == "redrevival":
        res = NATIVE_RV[kind](ident, action, force)
    elif kind in NATIVE_SV or kind in NATIVE_RV:
        # cross-host: peer deck first, SSH loopback fallback
        res, code = _peer_post("/api/toggle", payload, timeout=75)
        if code == 0 or (res.get("error") and "unreachable" in str(res.get("error"))):
            res = _peer_loopback_fallback(payload)
    else:
        return 400, {"error": "unknown kind: %s" % kind}
    return (409 if res.get("conflict") else 200), res

# ═══════════════════════ aggregation ═════════════════════════════════════
_LOCAL_CACHE = {"data": None, "at": 0.0}
_LOCAL_LOCK = threading.Lock()

def local_state_cached(max_age=20.0):
    """Background-refreshed local snapshot; /api/state returns it instantly."""
    if _LOCAL_CACHE["data"] and time.time() - _LOCAL_CACHE["at"] < max_age:
        return _LOCAL_CACHE["data"]
    d = collect_sv() if ROLE == "redsv" else rv_state_cached(0)
    _LOCAL_CACHE["data"] = d
    _LOCAL_CACHE["at"] = time.time()
    return d

def full_state():
    now = time.time()
    local = dict(local_state_cached())
    local["ts_time"] = round(now, 1)
    peer = peer_state()
    with S.lock:
        return {
            "role": ROLE,
            "now": now,
            "self": {"host": ROLE, **local},
            "peer": {"host": "redrevival" if ROLE == "redsv" else "redsv", **peer},
            "comfy_log_detail": S.comfy_log.get("detail", ""),
        }

# ═══════════════════════ HTTP server ═════════════════════════════════════
class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass

    def _send(self, obj, code=200, ctype="application/json"):
        body = (json.dumps(obj).encode() if ctype == "application/json" else body_bytes[0])
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "html" in ctype or ctype == "text/html" else ""))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Token")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Token")
        self.end_headers()

    def do_GET(self):
        global body_bytes
        path = self.path.split("?", 1)[0]
        # strip /deck prefix when fronted by a path mapping
        if path.startswith("/deck"):
            path = path[len("/deck"):] or "/"
        if path == "/api/state":
            return self._send(full_state())
        if path == "/api/local":
            try:
                d = local_state_cached()
                return self._send({"host": ROLE, **d})
            except Exception as e:
                return self._send({"host": ROLE, "error": str(e)[:200]})
        if path == "/api/comfy-log":
            return self._send(comfy_log_payload())
        if path in ("/", "/index.html"):
            try:
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    body_bytes = [f.read()]
                return self._send(None, 200, "text/html")
            except FileNotFoundError:
                return self._send({"error": "index.html missing"}, 404)
        # dev-only: serve mockups/ layout candidates (no traversal)
        if path.startswith("/mockups/"):
            base = os.path.join(HERE, "mockups")
            fn = os.path.normpath(os.path.join(base, path[len("/mockups/"):]))
            if fn.startswith(base) and os.path.isfile(fn):
                with open(fn, "rb") as f:
                    body_bytes = [f.read()]
                return self._send(None, 200, "text/html")
            return self._send({"error": "not found"}, 404)
        self._send({"error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/deck"):
            path = path[len("/deck"):] or "/"
        if self.headers.get("X-Token") != TOKEN:
            return self._send({"error": "bad token"}, 403)
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n).decode() if n else "{}"
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except Exception:
            return self._send({"error": "bad json"}, 400)
        if path == "/api/toggle":
            try:
                code, res = do_toggle(payload)
                return self._send(res, code)
            except Exception as e:
                return self._send({"error": str(e)[:200]}, 500)
        if path == "/api/comfy-free":
            if ROLE == "redrevival":
                return self._send(t_rvfree("free", "on", False))
            res, _c = _peer_post("/api/comfy-free", {}, timeout=40)
            if _c == 0:
                res = _peer_loopback_fallback({"kind": "rvfree", "action": "on", "path": "comfy-free"})
            return self._send(res)
        if path == "/api/refresh":
            # invalidate caches so next /api/state collects fresh
            with _RV_LOCK:
                _RV_CACHE["data"] = None
            with _LOCAL_LOCK:
                _LOCAL_CACHE["at"] = 0.0
            return self._send({"ok": True, "state": full_state()})
        self._send({"error": "not found"}, 404)

body_bytes = [b""]
TS = socketserver.ThreadingMixIn
class Server(TS, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

def main():
    log("deck %s role=%s port=%d peer=%s" % ("→" , ROLE, PORT, PEER_URL or "NONE"))
    ev = threading.Event()
    threading.Thread(target=peer_fetch_loop, daemon=True).start()
    if ROLE == "redsv":
        # warm the local cache in background so /api/state is instant
        def sv_loop():
            while True:
                try:
                    local_state_cached(0)
                except Exception as e:
                    log("sv loop: %s" % e)
                ev.wait(20.0)
        threading.Thread(target=sv_loop, daemon=True).start()
        threading.Thread(target=_boost_watchdog, daemon=True).start()
        threading.Thread(target=comfy_tail_worker, daemon=True).start()
        for fn in (poll_zai, poll_minimax, poll_tavily, poll_openai, poll_openrouter, poll_elevenlabs):
            threading.Thread(target=fn, daemon=True, args=(ev,)).start()
        # poll_xai disabled 2026-11-29 (user: xAI API product removed — no quotas to poll).
        # Retired & kept for re-enable: poll_xai, ollama, kilo, opengo (see ai-status history).
    else:
        def rv_loop():
            while True:
                try:
                    rv_state_cached(0)  # force refresh
                except Exception as e:
                    log("rv loop: %s" % e)
                ev.wait(15.0)
        threading.Thread(target=rv_loop, daemon=True).start()
    Server(("0.0.0.0", PORT), Handler).serve_forever()

if __name__ == "__main__":
    main()
