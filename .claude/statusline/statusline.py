#!/usr/bin/env python3
"""
Claude Code status line script.
Reads Claude Code session JSON from stdin, prints a compact one-line status.

Set CC_STATUS_DEBUG=1 to emit diagnostic output on stderr.
"""

import datetime
import hashlib
import json
import os
import re
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Optional


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

@dataclass
class StatusEnvironment:
    provider: str  # claude | zai | local | deepseek | fireworks | minimax | kimi | unknown
    billing: str   # subscription | api | local
    profile: str   # free-form label, e.g. claude-max / glm-plan / deepseek-api
    model: str     # normalized display name
    pricing_key: str = ""  # raw model identifier used for pricing lookup (e.g. "deepseek-v4-pro")


@dataclass
class QuotaSummary:
    five_hour_pct: Optional[float]
    five_hour_reset_at: Optional[float]   # epoch seconds
    seven_day_pct: Optional[float]
    seven_day_reset_at: Optional[float]   # epoch seconds
    mcp_pct: Optional[float]
    stale: bool = field(default=False)


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------

def load_status_input(stdin_text: str) -> dict:
    try:
        return json.loads(stdin_text)
    except (json.JSONDecodeError, ValueError):
        return {}


# ---------------------------------------------------------------------------
# Provider / billing detection
# ---------------------------------------------------------------------------

_KNOWN_PROVIDERS = {"claude", "zai", "ccr", "local", "deepseek", "fireworks", "minimax", "kimi", "mock", "unknown"}
_KNOWN_BILLINGS = {"subscription", "api", "local"}

_PROFILE_DEFAULTS = {
    "claude":    "claude-max",
    "zai":       "glm-plan",
    "ccr":       "ccr-plan",
    "local":     "local",
    "deepseek":  "deepseek-api",
    "fireworks": "fireworks-api",
    "minimax":   "minimax-api",
    "kimi":      "kimi-api",
    "unknown":   "unknown",
}


def _is_ccr_token(auth_token: Optional[str]) -> bool:
    """claude-code-router client API keys use the ccr- prefix."""
    return bool(auth_token) and auth_token.strip().lower().startswith("ccr-")


def _infer_provider_billing(base_url: Optional[str], auth_token: Optional[str] = None) -> tuple:
    """Return (provider, billing) inferred from ANTHROPIC_BASE_URL and auth token."""
    # A ccr- router token identifies the gateway even when the URL alone is ambiguous.
    if _is_ccr_token(auth_token):
        return "ccr", "subscription"

    if not base_url:
        return "claude", "subscription"

    url = base_url.lower()

    # claude-code-router gateway — must be checked before the localhost/LAN
    # heuristics: claude-router.localhost and LAN-hosted routers proxy
    # subscription providers, they do not serve local models.
    if "claude-router" in url:
        return "ccr", "subscription"

    if "127.0.0.1" in url or "localhost" in url:
        return "local", "local"
    # Private RFC-1918 ranges (LAN)
    if re.search(r'192\.168\.|^https?://10\.\d|172\.(1[6-9]|2\d|3[01])\.', url):
        return "local", "local"
    if "api.z.ai" in url or "open.bigmodel.cn" in url or "dev.bigmodel.cn" in url:
        return "zai", "subscription"
    if "api.deepseek.com" in url:
        return "deepseek", "api"
    if "fireworks.ai" in url:
        return "fireworks", "api"
    if "minimax.io" in url:
        return "minimax", "api"
    if "moonshot.ai" in url:
        return "kimi", "api"

    return "unknown", "api"


# Router alias prefixes (claude-code-router zai-/ocg- model aliases) — stripped
# so family detection and pricing lookups see the underlying model id.
_VENDOR_PREFIX_RE = re.compile(r'^(?:zai|ocg)-', re.IGNORECASE)


def _strip_vendor_prefix(name: str) -> str:
    return _VENDOR_PREFIX_RE.sub('', name, count=1)


def _normalize_model_name(raw: str, provider: str) -> str:
    """Strip context-window suffixes and router alias prefixes, return a display name."""
    clean = _strip_vendor_prefix(re.sub(r'\[.*?\]', '', raw).strip())
    lower = clean.lower()

    # Concrete families first — a name like "deepseek-v4-flash-haiku" carries a
    # tier keyword but is not a Claude model, so prefix matches outrank the
    # generic opus/sonnet/haiku keywords below.
    # GLM family
    if lower.startswith("glm"):
        suffix = clean[3:]  # e.g. "-4.7", "-5.1"
        if provider == "fireworks":
            return f"Fireworks GLM{suffix}"
        return f"GLM{suffix}"

    if lower.startswith("deepseek"):
        return "DeepSeek"
    if lower.startswith("minimax"):
        return "MiniMax"
    if lower.startswith("kimi"):
        return "Kimi"

    # Claude family — match by tier keyword present in the name
    if "opus" in lower:
        return "Opus"
    if "sonnet" in lower:
        return "Sonnet"
    if "haiku" in lower:
        return "Haiku"

    # Local models — append " local" if not already present
    if provider == "local":
        base = re.sub(r'[^a-zA-Z0-9]', '', clean.split()[0]).capitalize() or "Local"
        if "local" in lower:
            return clean
        return f"{base} local"

    return clean or "Claude"


def detect_environment(env: dict, status_input: dict) -> StatusEnvironment:
    """Build StatusEnvironment from env vars and status JSON."""
    # Explicit overrides
    provider_ov = env.get("CC_STATUS_PROVIDER", "").strip()
    billing_ov  = env.get("CC_STATUS_BILLING",  "").strip()
    profile_ov  = env.get("CC_STATUS_PROFILE",  "").strip()
    model_ov    = env.get("CC_STATUS_MODEL",    "").strip()

    base_url = env.get("ANTHROPIC_BASE_URL", "").strip()
    auth_token = env.get("ANTHROPIC_AUTH_TOKEN", "").strip()
    inferred_provider, inferred_billing = _infer_provider_billing(base_url or None, auth_token or None)

    provider = provider_ov if provider_ov in _KNOWN_PROVIDERS else inferred_provider
    billing  = billing_ov  if billing_ov  in _KNOWN_BILLINGS  else inferred_billing

    profile  = profile_ov if profile_ov else _PROFILE_DEFAULTS.get(provider, "unknown")

    # Model name: explicit override → ANTHROPIC_MODEL → JSON display_name
    raw_model = model_ov or env.get("ANTHROPIC_MODEL", "")
    json_name = (status_input.get("model") or {}).get("display_name", "")
    if raw_model:
        model = _normalize_model_name(raw_model, provider)
        pricing_key = _pricing_key(raw_model)
    elif json_name:
        model = _normalize_model_name(json_name, provider)
        pricing_key = _pricing_key(json_name)
    else:
        model = "Claude"
        pricing_key = ""

    return StatusEnvironment(
        provider=provider, billing=billing, profile=profile, model=model, pricing_key=pricing_key
    )


def _pricing_key(raw_model: str) -> str:
    """Strip context suffix (e.g. '[500k]') and router alias prefix, lowercase for pricing lookup."""
    cleaned = _strip_vendor_prefix(re.sub(r'\[.*?\]', '', raw_model).strip()).lower()
    return cleaned


# ---------------------------------------------------------------------------
# Segment formatters
# ---------------------------------------------------------------------------

def format_context_segment(status_input: dict) -> str:
    ctx = status_input.get("context_window") or {}
    pct = ctx.get("used_percentage")
    return f"ctx {int(pct)}%" if pct is not None else "ctx ?"


def _reset_countdown(epoch: Optional[float]) -> str:
    if not epoch:
        return ""
    remaining = epoch - time.time()
    if remaining <= 0:
        return "now"
    h = int(remaining // 3600)
    m = int((remaining % 3600) // 60)
    return f"{h}:{m:02d}"


def _format_reset_tail(epoch: Optional[float]) -> str:
    """
    Reset tail for GLM quota segments.

    past:          'reset now'
    <= 24h out:    'reset at 20:13 (in 4:29)' — local wall clock + countdown
    >= 24h out:    'resets in 3d' — whole days, floored (1.4 days -> 1d)

    Wall-clock times are local; the Z.ai back office shows them in Beijing
    time (UTC+8), so the two differ by the timezone offset only.
    """
    if not epoch:
        return ""
    remaining = epoch - time.time()
    if remaining <= 0:
        return "reset now"
    if remaining >= 24 * 3600:
        return f"resets in {int(remaining // 86400)}d"
    h = int(remaining // 3600)
    m = int((remaining % 3600) // 60)
    wall = datetime.datetime.fromtimestamp(epoch).strftime("%H:%M")
    return f"reset at {wall} (in {h}:{m:02d})"


def format_claude_rate_limits(status_input: dict) -> list:
    """Rate-limit segments from built-in Claude Code fields (subscription only)."""
    rl = status_input.get("rate_limits") or {}
    if not rl:
        return []

    segments = []

    five_h = rl.get("five_hour") or {}
    pct_5h = five_h.get("used_percentage")
    if pct_5h is not None:
        seg = f"5h {int(pct_5h)}%"
        cd = _reset_countdown(five_h.get("resets_at"))
        if cd:
            seg += f" reset {cd}"
        segments.append(seg)

    seven_d = rl.get("seven_day") or {}
    pct_7d = seven_d.get("used_percentage")
    if pct_7d is not None:
        segments.append(f"7d {int(pct_7d)}%")

    return segments


_BUCKET_KEYS = ("input", "output", "cache_write", "cache_read")
_BUCKET_FIELD_MAP = {
    "input_tokens": "input",
    "output_tokens": "output",
    "cache_creation_input_tokens": "cache_write",
    "cache_read_input_tokens": "cache_read",
}
_PRICE_FIELD_MAP = {
    "input": "input_per_million",
    "output": "output_per_million",
    "cache_write": "cache_write_per_million",
    "cache_read": "cache_read_per_million",
}


def _safe_session_key(session_id: Optional[str]) -> str:
    if not session_id:
        return "no-session"
    return hashlib.sha256(str(session_id).encode()).hexdigest()[:16]


def _atomic_write_json(path: str, data: dict) -> None:
    cache_dir = os.path.dirname(path)
    os.makedirs(cache_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=cache_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def load_pricing_config() -> dict:
    """Load repo default pricing, then merge user override on top."""
    here = os.path.dirname(os.path.abspath(__file__))
    default_path = os.path.join(here, "pricing.default.json")
    user_path = os.path.expanduser("~/.config/claude-statusline/pricing.json")

    config: dict = {"version": 1, "currency": "USD", "providers": {}}
    for path in (default_path, user_path):
        try:
            with open(path) as f:
                loaded = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        _merge_pricing(config, loaded)
    return config


def _merge_pricing(base: dict, overlay: dict) -> None:
    """Deep-merge overlay providers/models into base; overlay wins per-model."""
    for key in ("version", "currency"):
        if key in overlay:
            base[key] = overlay[key]
    overlay_providers = overlay.get("providers") or {}
    base_providers = base.setdefault("providers", {})
    for provider, pdata in overlay_providers.items():
        if not isinstance(pdata, dict):
            continue
        bp = base_providers.setdefault(provider, {"models": {}})
        ov_models = pdata.get("models") or {}
        bp_models = bp.setdefault("models", {})
        for model_key, model_price in ov_models.items():
            if isinstance(model_price, dict):
                bp_models[model_key] = dict(model_price)


def lookup_model_pricing(config: dict, provider: str, pricing_key: str) -> Optional[dict]:
    """Return the pricing dict for (provider, pricing_key) or None."""
    if not provider or not pricing_key:
        return None
    providers = config.get("providers") or {}
    pdata = providers.get(provider) or {}
    models = pdata.get("models") or {}
    return models.get(pricing_key)


def extract_usage(status_input: dict):
    """
    Return (kind, value) where kind is one of:
      - "none": no usage available
      - "int": value is an int total token count
      - "buckets": value is a dict with bucket keys (input/output/cache_write/cache_read)
    """
    ctx = status_input.get("context_window") or {}
    raw = ctx.get("current_usage")
    if raw is None:
        return "none", None
    if isinstance(raw, int):
        return "int", raw
    if isinstance(raw, dict):
        buckets = {k: 0 for k in _BUCKET_KEYS}
        any_field = False
        for src, dest in _BUCKET_FIELD_MAP.items():
            v = raw.get(src)
            if isinstance(v, int):
                buckets[dest] = v
                any_field = True
        if any_field:
            return "buckets", buckets
        return "none", None
    return "none", None


def _cost_state_path(session_key: str) -> str:
    cache_dir = os.path.expanduser("~/.cache/claude-statusline")
    return os.path.join(cache_dir, f"cost-{session_key}.json")


def _read_cost_state(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _format_cost(amount: float) -> str:
    if amount <= 0:
        return "$0.00"
    if amount >= 0.01:
        return f"${amount:.2f}"
    # compact precision below 1 cent
    return f"${amount:.3f}" if amount >= 0.001 else f"${amount:.4f}"


def _has_all_bucket_prices(price: dict) -> bool:
    return all(isinstance(price.get(_PRICE_FIELD_MAP[b]), (int, float)) for b in _BUCKET_KEYS)


def compute_api_cost(status_input: dict, env: StatusEnvironment) -> list:
    """
    Run the cost engine for an API-billed render.
    Returns a list of segments (typically one element).
    """
    kind, value = extract_usage(status_input)
    if kind == "none":
        # No usage yet — emit nothing rather than a placeholder.
        return []

    pricing = load_pricing_config()
    price = lookup_model_pricing(pricing, env.provider, env.pricing_key)
    if not isinstance(price, dict):
        return ["cost ?"]

    blended_rate = price.get("blended_per_million")
    has_blended = isinstance(blended_rate, (int, float))
    has_buckets = _has_all_bucket_prices(price)

    # Determine whether we can price this render.
    if kind == "int" and not has_blended:
        return ["cost ?"]
    if kind == "buckets" and not has_buckets:
        # Fall back to blended on the sum, if available.
        if not has_blended:
            return ["cost ?"]

    session_id = status_input.get("session_id")
    session_key = _safe_session_key(session_id)
    state_path = _cost_state_path(session_key)
    state = _read_cost_state(state_path)

    total_cost = float(state.get("total_cost_usd") or 0.0)
    total_tokens = state.get("total_tokens") or {k: 0 for k in _BUCKET_KEYS}
    last_total = int(state.get("last_usage_total") or 0)
    last_buckets = state.get("last_buckets") or {k: 0 for k in _BUCKET_KEYS}
    fingerprints = list(state.get("seen_usage_fingerprints") or [])

    delta_cost = 0.0
    new_last_total = last_total
    new_last_buckets = dict(last_buckets)
    new_total_tokens = dict(total_tokens)

    if kind == "int":
        current_total = int(value)
        fp = hashlib.sha256(f"{env.provider}|{env.pricing_key}|{session_id}|int:{current_total}"
                            .encode()).hexdigest()[:16]
        if current_total > last_total and fp not in fingerprints:
            delta = current_total - last_total
            delta_cost = (delta / 1_000_000.0) * float(blended_rate)
            new_last_total = current_total
            new_total_tokens["input"] = int(new_total_tokens.get("input", 0)) + delta
            fingerprints.append(fp)
        else:
            # Repeated render or non-monotonic value: skip accumulation.
            pass
    else:  # buckets
        deltas = {}
        any_increase = False
        for b in _BUCKET_KEYS:
            cur = int(value.get(b, 0))
            prev = int(last_buckets.get(b, 0))
            d = cur - prev if cur >= prev else 0
            if d > 0:
                any_increase = True
            deltas[b] = d
        canon = json.dumps({k: int(value.get(k, 0)) for k in _BUCKET_KEYS}, sort_keys=True)
        fp = hashlib.sha256(f"{env.provider}|{env.pricing_key}|{session_id}|buckets:{canon}"
                            .encode()).hexdigest()[:16]
        if any_increase and fp not in fingerprints:
            if has_buckets:
                for b in _BUCKET_KEYS:
                    rate = float(price[_PRICE_FIELD_MAP[b]])
                    delta_cost += (deltas[b] / 1_000_000.0) * rate
            else:
                # blended fallback on summed delta
                summed = sum(deltas.values())
                delta_cost = (summed / 1_000_000.0) * float(blended_rate)
            for b in _BUCKET_KEYS:
                new_last_buckets[b] = int(value.get(b, 0))
                new_total_tokens[b] = int(new_total_tokens.get(b, 0)) + deltas[b]
            fingerprints.append(fp)

    total_cost += delta_cost

    # Persist updated state. Cap fingerprint history.
    fingerprints = fingerprints[-100:]
    new_state = {
        "version": 1,
        "session_id": session_id,
        "provider": env.provider,
        "model": env.model,
        "pricing_key": env.pricing_key,
        "total_cost_usd": round(total_cost, 6),
        "total_tokens": new_total_tokens,
        "last_usage_total": new_last_total,
        "last_buckets": new_last_buckets,
        "seen_usage_fingerprints": fingerprints,
        "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    try:
        _atomic_write_json(state_path, new_state)
    except Exception:
        pass

    return [_format_cost(total_cost)]


# ---------------------------------------------------------------------------
# GLM Coding Plan quota (Z.ai / Zhipu subscription)
# ---------------------------------------------------------------------------

_GLM_QUOTA_TTL = 60  # seconds


def derive_zai_usage_base_url(anthropic_base_url: str) -> str:
    """Extract scheme+host from ANTHROPIC_BASE_URL for Z.ai monitor API calls."""
    # urllib.parse available but keep dependencies minimal; simple split is reliable here
    # e.g. 'https://api.z.ai/api/anthropic' -> 'https://api.z.ai'
    for prefix in ("https://", "http://"):
        if anthropic_base_url.startswith(prefix):
            host_and_path = anthropic_base_url[len(prefix):]
            host = host_and_path.split("/")[0]
            return f"{prefix}{host}"
    return anthropic_base_url


def _glm_cache_path(token: str) -> str:
    token_hash = hashlib.sha256(token.encode()).hexdigest()[:16]
    cache_dir = os.path.expanduser("~/.cache/claude-statusline")
    return os.path.join(cache_dir, f"glm-quota-{token_hash}.json")


def read_glm_quota_cache(cache_path: str) -> Optional[dict]:
    """Return cached payload if it exists and is within TTL, else None."""
    try:
        with open(cache_path) as f:
            data = json.load(f)
        age = time.time() - data.get("_cached_at", 0)
        return data if age <= _GLM_QUOTA_TTL else None
    except Exception:
        return None


def _read_glm_quota_cache_any_age(cache_path: str) -> Optional[dict]:
    """Return cached payload regardless of age, for stale fallback."""
    try:
        with open(cache_path) as f:
            return json.load(f)
    except Exception:
        return None


def write_glm_quota_cache(cache_path: str, payload: dict) -> None:
    """Atomically write quota payload to cache (never stores raw token)."""
    cache_dir = os.path.dirname(cache_path)
    try:
        os.makedirs(cache_dir, exist_ok=True)
        data = dict(payload)
        data["_cached_at"] = time.time()
        fd, tmp = tempfile.mkstemp(dir=cache_dir, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            os.replace(tmp, cache_path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    except Exception:
        pass


def fetch_glm_quota(base_url: str, token: str, timeout_seconds: float = 2.0) -> dict:
    """
    Fetch quota/limit from Z.ai monitor API.
    Auth header mirrors the official plugin: raw token, no 'Bearer' prefix.
    Raises urllib.error.HTTPError / urllib.error.URLError / socket.timeout on failure.

    Note: Z.ai also signals failures (e.g. auth) inside an HTTP 200 body
    ({"code": 1000, "success": false}) — callers must validate the payload
    with _quota_payload_usable() before caching or rendering it.
    """
    url = f"{base_url}/api/monitor/usage/quota/limit"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": token,
            "Accept-Language": "en-US,en",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        return json.loads(resp.read())


def _item_pct(item: dict) -> Optional[float]:
    """Extract usage percentage from a quota item, with used/limit fallback."""
    pct = (
        item.get("percentage")
        or item.get("usedPercentage")
        or item.get("used_percentage")
    )
    if pct is None:
        used = item.get("used") or item.get("currentValue")
        limit = item.get("limit") or item.get("usage")
        if used is not None and limit:
            try:
                pct = float(used) / float(limit) * 100
            except (TypeError, ZeroDivisionError):
                return None
    if pct is not None:
        try:
            return float(pct)
        except (TypeError, ValueError):
            pass
    return None


def _item_reset_epoch(item: dict) -> Optional[float]:
    """Return nextResetTime converted from milliseconds to epoch seconds."""
    ms = item.get("nextResetTime")
    if ms is not None:
        try:
            return float(ms) / 1000.0
        except (TypeError, ValueError):
            pass
    return None


# unit enum on quota limit entries (cross-checked against Z.ai community
# tooling; undocumented officially): 5=minute, 3=hour, 1=day, 6=week.
_ZAI_UNIT_MINUTES = {
    5: 1,
    3: 60,
    1: 24 * 60,
    6: 7 * 24 * 60,
}
_FIVE_HOUR_MAX_MINUTES = 6 * 60


def _item_window_minutes(item: dict) -> Optional[float]:
    """
    Decode the unit/number window encoding into minutes; None when unknown.

    Only meaningful for window-type limits (TOKENS_LIMIT / CREDIT_LIMIT).
    TIME_LIMIT (monthly MCP) entries carry a bogus unit=5/number=1 marker.
    """
    unit = item.get("unit")
    number = item.get("number")
    multiplier = _ZAI_UNIT_MINUTES.get(unit) if isinstance(unit, int) else None
    if multiplier is None or not isinstance(number, (int, float)) or number <= 0:
        return None
    return number * multiplier


def _classify_window_items(items: list) -> tuple:
    """
    Return (five_hour_item, seven_day_item) — either may be None.

    When every duration decodes, the shortest window <= 6h is the 5-hour
    bucket and the longest is weekly; a single entry lands in whichever
    bucket its duration matches. If any duration is undecodable, fall back
    to nextResetTime ordering (soonest reset = 5-hour window) — that
    heuristic mislabels only when the weekly window is in its final hours,
    so decoding is preferred whenever available.
    """
    if not items:
        return None, None

    durations = [_item_window_minutes(it) for it in items]
    if all(d is not None for d in durations):
        ordered = sorted(zip(durations, items), key=lambda pair: pair[0])
        if len(ordered) >= 2:
            return ordered[0][1], ordered[-1][1]
        minutes, sole = ordered[0]
        if minutes <= _FIVE_HOUR_MAX_MINUTES:
            return sole, None
        return None, sole

    ordered = sorted(items, key=lambda x: x.get("nextResetTime") or float("inf"))
    if len(ordered) >= 2:
        return ordered[0], ordered[-1]
    return ordered[0], None


def _quota_limits_list(payload) -> Optional[list]:
    """Return the limits list from a quota payload, or None when absent."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if isinstance(data, dict):
        limits = data.get("limits")
    elif isinstance(data, list):
        limits = data
    else:
        limits = None
    return limits if isinstance(limits, list) else None


def parse_glm_quota(payload: dict) -> QuotaSummary:
    """
    Parse raw quota API response into QuotaSummary.

    Token-era response (before the credit-system migration):
      { "data": { "limits": [
          { "type": "TOKENS_LIMIT", "percentage": 5,  "nextResetTime": <ms>, ... },  # 5h window
          { "type": "TOKENS_LIMIT", "percentage": 27, "nextResetTime": <ms>, ... },  # 7d window
          { "type": "TIME_LIMIT",   "percentage": 1,  "nextResetTime": <ms>, ... }   # monthly MCP
      ] } }

    Credit-era response (observed 2026-08): same envelope, windows arrive as
    CREDIT_LIMIT with a unit/number-encoded window and credit amounts:
      { "data": { "limits": [
          { "type": "CREDIT_LIMIT", "unit": 3, "number": 5, "usage": 12000,          # 5h credits
            "currentValue": 208, "remaining": 11791, "percentage": 1,
            "nextResetTime": <ms> },
          { "type": "CREDIT_LIMIT", "unit": 6, "number": 1, "usage": 60000,          # weekly credits
            "currentValue": 22027, "remaining": 37972, "percentage": 36,
            "nextResetTime": <ms> } ], "level": "pro" } }

    Window limits (TOKENS_LIMIT or CREDIT_LIMIT — same fields, same window
    encoding) are classified by _classify_window_items; TIME_LIMIT stays the
    monthly MCP bucket. `usage` is the window allowance, `currentValue` the
    spent amount, `percentage` the used share.
    """
    limits = _quota_limits_list(payload) or []

    window_items = []
    mcp_pct: Optional[float] = None

    for item in limits:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type", "")
        if item_type in ("TOKENS_LIMIT", "CREDIT_LIMIT"):
            window_items.append(item)
        elif item_type == "TIME_LIMIT":
            mcp_pct = _item_pct(item)

    five_h_item, seven_d_item = _classify_window_items(window_items)

    return QuotaSummary(
        five_hour_pct=_item_pct(five_h_item) if five_h_item else None,
        five_hour_reset_at=_item_reset_epoch(five_h_item) if five_h_item else None,
        seven_day_pct=_item_pct(seven_d_item) if seven_d_item else None,
        seven_day_reset_at=_item_reset_epoch(seven_d_item) if seven_d_item else None,
        mcp_pct=mcp_pct,
    )


def format_glm_quota_segment(summary: QuotaSummary) -> list:
    segments = []

    if summary.five_hour_pct is not None:
        seg = f"5h {int(summary.five_hour_pct)}%"
        tail = _format_reset_tail(summary.five_hour_reset_at)
        if tail:
            seg += f" {tail}"
        if summary.stale:
            seg += " stale"
        segments.append(seg)

    if summary.seven_day_pct is not None:
        seg = f"7d {int(summary.seven_day_pct)}%"
        tail = _format_reset_tail(summary.seven_day_reset_at)
        if tail:
            seg += f" {tail}"
        segments.append(seg)

    if summary.mcp_pct is not None:
        segments.append(f"MCP {int(summary.mcp_pct)}%")

    return segments if segments else ["quota ?"]


def _quota_payload_usable(payload) -> bool:
    """
    True when the payload carries real limit entries.

    Z.ai reports some failures (e.g. expired tokens) as HTTP 200 bodies like
    {"code": 1000, "msg": "Authentication Failed", "success": false}; those
    must not be cached over previously good data.
    """
    limits = _quota_limits_list(payload)
    return limits is not None and len(limits) > 0


def _quota_auth_failure(payload) -> bool:
    """Detect in-body auth failures (HTTP 200 + code 1000 / auth message)."""
    if not isinstance(payload, dict) or payload.get("success") is not False:
        return False
    if payload.get("code") == 1000:
        return True
    msg = str(payload.get("msg") or "").lower()
    return "auth" in msg or "token" in msg


def format_glm_subscription_quota(env: StatusEnvironment) -> list:
    """
    Fetch and format GLM Coding Plan quota from Z.ai monitor API.
    Uses cached data within TTL; falls back to stale cache on network failure.
    """
    base_url = os.environ.get("ANTHROPIC_BASE_URL", "").strip()
    token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "").strip()

    if not base_url or not token:
        return ["quota ?"]

    usage_base = derive_zai_usage_base_url(base_url)
    cache_path = _glm_cache_path(token)

    cached = read_glm_quota_cache(cache_path)
    if cached is not None:
        return format_glm_quota_segment(parse_glm_quota(cached))

    try:
        raw = fetch_glm_quota(usage_base, token, timeout_seconds=2.0)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            # Auth failure — stale data is equally untrustworthy
            return ["quota ?"]
        # 429 / 5xx — fall through to stale cache
        raw = None
    except (urllib.error.URLError, socket.timeout, OSError, json.JSONDecodeError):
        raw = None
    except Exception:
        raw = None

    if raw is not None:
        if _quota_payload_usable(raw):
            write_glm_quota_cache(cache_path, raw)
            return format_glm_quota_segment(parse_glm_quota(raw))
        if _quota_auth_failure(raw):
            # In-body auth failure — same policy as HTTP 401/403
            return ["quota ?"]
        # Unusable body without auth signal — fall through to stale cache

    stale = _read_glm_quota_cache_any_age(cache_path)
    if stale is not None:
        summary = parse_glm_quota(stale)
        summary.stale = True
        return format_glm_quota_segment(summary)

    return ["quota ?"]


# ---------------------------------------------------------------------------
# claude-code-router quota (GET /v1/quota on the gateway)
# ---------------------------------------------------------------------------

def fetch_ccr_quota(base_url: str, token: str, timeout_seconds: float = 2.0) -> dict:
    """
    Fetch provider quota snapshots from a claude-code-router gateway.

    The gateway authenticates with the same ccr- client key Claude Code uses,
    and answers within its own ~1.5s timeout race, so the caller's timeout is
    a backstop. Raises urllib.error.HTTPError / URLError / socket.timeout.
    """
    url = f"{base_url}/v1/quota"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
        return json.loads(resp.read())


def parse_ccr_quota(payload) -> Optional[QuotaSummary]:
    """
    Map a /v1/quota response into a QuotaSummary via its zai provider entry.

    Provider entries are keyed by display name ("Z.ai (Global) - Coding Plan"),
    so zai is recognized by a case-insensitive "z.ai" substring. Meter values:
    used is the percentage number, resetAt an ISO-8601 UTC string. Returns None
    when the payload carries no usable zai entry (absent or status "error") —
    callers treat that like a failed fetch, never caching it over good data.
    """
    providers = payload.get("providers") if isinstance(payload, dict) else None
    if not isinstance(providers, list):
        return None

    entry = next(
        (
            p for p in providers
            if isinstance(p, dict) and "z.ai" in str(p.get("provider") or "").lower()
        ),
        None,
    )
    if entry is None or entry.get("status") in ("error", "unsupported"):
        return None

    meters = {
        m.get("id"): m
        for m in (entry.get("meters") or [])
        if isinstance(m, dict)
    }

    def meter_pct(meter_id: str) -> Optional[float]:
        used = meters.get(meter_id, {}).get("used")
        try:
            return float(used) if used is not None else None
        except (TypeError, ValueError):
            return None

    def meter_reset_epoch(meter_id: str) -> Optional[float]:
        iso = meters.get(meter_id, {}).get("resetAt")
        if not iso:
            return None
        try:
            parsed = datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
            return parsed.timestamp()
        except ValueError:
            return None

    return QuotaSummary(
        five_hour_pct=meter_pct("five_hour_quota"),
        five_hour_reset_at=meter_reset_epoch("five_hour_quota"),
        seven_day_pct=meter_pct("weekly_quota"),
        seven_day_reset_at=meter_reset_epoch("weekly_quota"),
        mcp_pct=None,
    )


def _ccr_cache_path(token: str) -> str:
    token_hash = hashlib.sha256(token.encode()).hexdigest()[:16]
    cache_dir = os.path.expanduser("~/.cache/claude-statusline")
    return os.path.join(cache_dir, f"ccr-quota-{token_hash}.json")


def format_ccr_quota(env: StatusEnvironment) -> list:
    """
    Fetch and format quota segments from the claude-code-router gateway.

    Same cache/TTL/stale policy as the direct zai path, keyed by the router
    token so several sessions behind one gateway share a single cache file.
    """
    base_url = os.environ.get("ANTHROPIC_BASE_URL", "").strip()
    token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "").strip()

    if not base_url or not token:
        return ["quota ?"]

    gateway_base = derive_zai_usage_base_url(base_url)
    cache_path = _ccr_cache_path(token)

    cached = read_glm_quota_cache(cache_path)
    if cached is not None:
        summary = parse_ccr_quota(cached)
        if summary is not None:
            return format_glm_quota_segment(summary)

    try:
        raw = fetch_ccr_quota(gateway_base, token, timeout_seconds=2.0)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return ["quota ?"]
        raw = None
    except (urllib.error.URLError, socket.timeout, OSError, json.JSONDecodeError):
        raw = None
    except Exception:
        raw = None

    if isinstance(raw, dict):
        summary = parse_ccr_quota(raw)
        if summary is not None:
            write_glm_quota_cache(cache_path, raw)
            return format_glm_quota_segment(summary)
        # Usable envelope without a zai entry (e.g. upstream errored) — do not
        # cache over previously good data; fall through to stale cache.

    stale = _read_glm_quota_cache_any_age(cache_path)
    if stale is not None:
        summary = parse_ccr_quota(stale)
        if summary is not None:
            summary.stale = True
            return format_glm_quota_segment(summary)

    return ["quota ?"]


# ---------------------------------------------------------------------------
# Z.ai peak hours (credit-rate windows)
# ---------------------------------------------------------------------------

# Peak = Mon-Fri 14:00-18:00 UTC+8 (06:00-10:00 UTC); weekends are off-peak
# all day. Off-peak model usage is charged at 50% of the standard credit rate
# (docs.z.ai/devpack/overview; legacy plans charged 3x peak / 1x off-peak per
# /devpack/notice/usage-revision). Purely clock-derived — no Z.ai endpoint
# exposes the window.
_ZAI_PEAK_START_UTC_HOUR = 6
_ZAI_PEAK_END_UTC_HOUR = 10
_ZAI_PEAK_WARN_SECONDS = 3600  # show "peak starting" within 1h of the window


def zai_peak_state(now_epoch: Optional[float] = None) -> dict:
    """
    Clock-derived peak-hours state.

    Returns {'is_peak': bool, 'boundary': epoch seconds of the next
    transition (None if undecodable), 'kind': 'end' when inside the peak
    window, else 'start'}.
    """
    dt = datetime.datetime.fromtimestamp(
        now_epoch if now_epoch is not None else time.time(),
        datetime.timezone.utc,
    )
    is_peak = (
        dt.weekday() < 5
        and _ZAI_PEAK_START_UTC_HOUR <= dt.hour < _ZAI_PEAK_END_UTC_HOUR
    )
    if is_peak:
        boundary = dt.replace(
            hour=_ZAI_PEAK_END_UTC_HOUR, minute=0, second=0, microsecond=0
        )
        return {"is_peak": True, "boundary": boundary.timestamp(), "kind": "end"}

    day = dt.date()
    for offset in range(8):
        candidate_date = day + datetime.timedelta(days=offset)
        if candidate_date.weekday() >= 5:
            continue
        start = datetime.datetime.combine(
            candidate_date,
            datetime.time(_ZAI_PEAK_START_UTC_HOUR, 0),
            tzinfo=datetime.timezone.utc,
        )
        if start > dt:
            return {"is_peak": False, "boundary": start.timestamp(), "kind": "start"}
    return {"is_peak": False, "boundary": None, "kind": "start"}


def _format_countdown_short(seconds: float) -> str:
    """H:MM at an hour or more, M:SS inside the final hour."""
    if seconds >= 3600:
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        return f"{h}:{m:02d}"
    m = int(seconds // 60)
    s = int(seconds % 60)
    return f"{m}:{s:02d}"


def ccr_quota_has_zai() -> bool:
    """True when the last seen /v1/quota payload carried a zai provider entry."""
    token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "").strip()
    if not token:
        return False
    payload = _read_glm_quota_cache_any_age(_ccr_cache_path(token))
    providers = payload.get("providers") if isinstance(payload, dict) else None
    if not isinstance(providers, list):
        return False
    return any(
        isinstance(p, dict) and "z.ai" in str(p.get("provider") or "").lower()
        for p in providers
    )


def format_zai_peak_segments(env: StatusEnvironment,
                             now_epoch: Optional[float] = None) -> tuple:
    """
    Prefix/suffix segments for the peak-hours note (zai subscription only —
    also behind the ccr router when the gateway fronts a zai provider):

      during peak:  prefix '🔥 PEAK HOURS', suffix
                    'Peak hours end at 20:00 (in 3:50)'
      <1h before:   suffix '⚠️ Peak hours start at 16:00 (in 13:25)'
      otherwise:    nothing

    Wall-clock times are local, matching the quota reset rendering.
    """
    if env.billing != "subscription":
        return [], []
    if env.provider == "ccr":
        if not ccr_quota_has_zai():
            return [], []
    elif env.provider != "zai":
        return [], []

    now = now_epoch if now_epoch is not None else time.time()
    state = zai_peak_state(now)
    boundary = state.get("boundary")
    if boundary is None:
        return [], []
    remaining = boundary - now
    wall = datetime.datetime.fromtimestamp(boundary).strftime("%H:%M")

    if state["kind"] == "end":
        return (
            ["🔥 PEAK HOURS"],
            [f"Peak hours end at {wall} (in {_format_countdown_short(remaining)})"],
        )
    if 0 < remaining <= _ZAI_PEAK_WARN_SECONDS:
        return (
            [],
            [f"⚠️ Peak hours start at {wall} (in {_format_countdown_short(remaining)})"],
        )
    return [], []


# ---------------------------------------------------------------------------
# Prompt cache freshness
#
# The main line's payload carries the expiry once a response has landed. Until
# then, which includes a session just resumed, the clock is the timestamp of the
# last response in the transcript: resuming writes to the file, so its mtime is
# only the last resort. Subagent rows get no expiry; each agent appends to its
# own transcript as it works, and that file's mtime is their clock.
#
# The TTL is not a constant either: 1h for allowlisted query sources on a
# subscription, 5m otherwise, dropping back to 5m in overage, and an agent can be
# given its own override — the main thread caches for an hour while the agents it
# spawns cache for five minutes. So it is read back from the usage the last call
# recorded rather than assumed.
# ---------------------------------------------------------------------------

_CACHE_TTL_1H = 3600
_CACHE_TTL_5M = 300

# Two passes: the small read covers the common case, the large one rescues a
# transcript whose tail is one enormous tool result.
_TRANSCRIPT_TAIL_LIMITS = (64 * 1024, 512 * 1024)

# A handful of cache-read-only turns is normal and worth reading past; this many
# in a row means the provider does not report buckets at all, and the larger read
# would only cost time.
_UNDECIDED_TURNS_GIVE_UP = 20


def _read_transcript_tail(path: str, limit: int) -> list:
    """Return the last complete JSONL lines of a transcript, oldest first."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - limit))
            chunk = f.read()
    except (OSError, ValueError):
        return []
    if size > limit:
        # The read almost certainly began mid-line; that fragment is not JSON.
        _, _, chunk = chunk.partition(b"\n")
    return chunk.decode("utf-8", "replace").splitlines()


def _ttl_from_usage(usage: dict) -> Optional[int]:
    creation = usage.get("cache_creation")
    if not isinstance(creation, dict):
        return None
    if creation.get("ephemeral_1h_input_tokens"):
        return _CACHE_TTL_1H
    if creation.get("ephemeral_5m_input_tokens"):
        return _CACHE_TTL_5M
    return None


def _scan_for_ttl(lines: list) -> tuple:
    """(ttl, turns that recorded usage but no bucket) over a tail, newest first."""
    undecided = 0
    for line in reversed(lines):
        if '"usage"' not in line:
            continue
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        message = entry.get("message") if isinstance(entry, dict) else None
        usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(usage, dict):
            continue
        ttl = _ttl_from_usage(usage)
        if ttl is not None:
            return ttl, undecided
        undecided += 1
    return None, undecided


def read_cache_ttl(path: str) -> tuple:
    """(ttl in seconds or None, whether any API call is recorded at all).

    A turn that only read the cache writes neither counter, so walk back until
    one of them is decisive rather than reading the last entry alone. A provider
    that never attributes a bucket at all writes zeros on every single turn,
    which the larger read would never rescue — so stop once the tail has said
    that clearly enough.

    The second value separates "this provider does not report a lifetime" from
    "nothing has happened here yet": the first is worth reporting as idle time,
    the second is a transcript with no clock in it.
    """
    if not path:
        return None, False
    try:
        size = os.path.getsize(path)
    except (OSError, ValueError):
        return None, False
    undecided = 0
    for limit in _TRANSCRIPT_TAIL_LIMITS:
        ttl, undecided = _scan_for_ttl(_read_transcript_tail(path, limit))
        if ttl is not None:
            return ttl, True
        if undecided >= _UNDECIDED_TURNS_GIVE_UP or size <= limit:
            break
    return None, undecided > 0


def detect_cache_ttl(path: str) -> Optional[int]:
    """How long the last call's cache entry lives, in seconds, or None."""
    return read_cache_ttl(path)[0]


def last_activity_epoch(path: str) -> Optional[float]:
    """When this transcript was last written — the last thing its author did."""
    if not path:
        return None
    try:
        return os.stat(path).st_mtime
    except (OSError, ValueError):
        return None


def _parse_iso_epoch(value) -> Optional[float]:
    """Epoch seconds of a transcript ISO-8601 timestamp, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def last_assistant_epoch(path: str) -> Optional[float]:
    """Epoch of the newest assistant entry that carries a timestamp, or None.

    Entries Claude Code writes itself (an API error, "No response requested.")
    are passed over: no model answered, so no cache was renewed.
    """
    if not path:
        return None
    try:
        size = os.path.getsize(path)
    except (OSError, ValueError):
        return None
    for limit in _TRANSCRIPT_TAIL_LIMITS:
        for line in reversed(_read_transcript_tail(path, limit)):
            if '"assistant"' not in line:
                continue
            try:
                entry = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(entry, dict) or entry.get("type") != "assistant":
                continue
            message = entry.get("message")
            if isinstance(message, dict) and message.get("model") == "<synthetic>":
                continue
            epoch = _parse_iso_epoch(entry.get("timestamp"))
            if epoch is not None:
                return epoch
        if size <= limit:
            break
    return None


def cache_seconds_left(path: str, now: Optional[float] = None) -> tuple:
    """(seconds of prompt cache left, ttl) for a transcript; negative when cold.

    The clock is the last assistant entry's own ``timestamp`` (not the file
    mtime, which any later write moves) and the TTL is the 5m/1h bucket the last
    call recorded, so a 5m entry (overage) is seen as such. ``(None, None)``
    when there is no assistant entry with a timestamp, or no recorded bucket to
    count down from.
    """
    try:
        last = last_assistant_epoch(path)
        if last is None:
            return None, None
        ttl = read_cache_ttl(path)[0]
        if not ttl:
            return None, None
        current = time.time() if now is None else now
        return last + ttl - current, ttl
    except Exception:  # noqa: BLE001 - a reading helper must never raise
        return None, None


def format_cache_age(seconds: float) -> str:
    """Coarse duration for the cache cell: 45s, 58m, 2h15m."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def cache_state(last_activity: Optional[float], ttl: Optional[int],
                now_epoch: Optional[float] = None) -> Optional[tuple]:
    """(word, duration, colour) for the prompt cache, or None with no clock.

    Warm counts down what is left; once expired the countdown is meaningless,
    so a cold entry reports how long it has been idle instead. Without a TTL
    there is no state to claim — GLM and other non-Anthropic providers report
    cache reads but never attribute a 5m/1h bucket — so that case reports the
    one fact there is: how long since the last thing happened.
    """
    if last_activity is None:
        return None
    now = time.time() if now_epoch is None else now_epoch
    if not ttl:
        return "idle", format_cache_age(now - last_activity), "2"
    remaining = last_activity + ttl - now
    if remaining <= 0:
        return "cold", format_cache_age(now - last_activity), "2"
    # Warn inside the last tenth of the window, but never on less than a minute
    # of warning — a 5m TTL would otherwise flip to yellow at 30s.
    warn_at = max(60.0, ttl * 0.1)
    return "warm", format_cache_age(remaining), ("33" if remaining < warn_at else "32")


_TTL_SECONDS = {"5m": _CACHE_TTL_5M, "1h": _CACHE_TTL_1H}


def cache_state_from_payload(prompt_cache, now_epoch: Optional[float] = None) -> Optional[tuple]:
    """(word, duration, colour) from Claude Code's own prompt-cache block.

    The status line payload carries `prompt_cache` for the main conversation
    once the first response lands: the harness's own ledger of what the last
    request wrote, including the TTL it asked for and when the prefix goes
    cold. That beats reading the transcript back, so it is tried first — and
    its `warm` knows something the transcript cannot show, that the last
    response reported no cache tokens at all.

    Returns None when the block is absent or carries no clock, leaving the
    caller to fall back to the transcript.
    """
    if not isinstance(prompt_cache, dict):
        return None
    expires_at = prompt_cache.get("expires_at")
    ttl = _TTL_SECONDS.get(prompt_cache.get("ttl"))
    if not isinstance(expires_at, (int, float)) or isinstance(expires_at, bool) or ttl is None:
        return None
    now = time.time() if now_epoch is None else now_epoch
    last_activity = expires_at - ttl
    state = cache_state(last_activity, ttl, now)
    if state and state[0] == "warm" and prompt_cache.get("warm") is False:
        # The harness says the prefix is gone; its word beats our arithmetic.
        return "cold", format_cache_age(now - last_activity), "2"
    return state


def format_cache_segment(status_input: dict) -> list:
    """['warm 58m'] / ['cold 2h15m'] / ['idle 12m'] — this session's cache life."""
    state = cache_state_from_payload(status_input.get("prompt_cache"))
    if state is None:
        # A resumed session before its first response, older Claude Code, or a
        # provider the ledger records no lifetime for.
        path = status_input.get("transcript_path")
        if not isinstance(path, str):
            return []
        ttl, recorded = read_cache_ttl(path)
        if ttl is None and not recorded:
            # A session that has not called the API yet has no cache to report.
            return []
        # Resuming writes to the transcript without calling the API, so its
        # mtime would restart the countdown; the last response does not move.
        last = last_assistant_epoch(path)
        state = cache_state(last_activity_epoch(path) if last is None else last, ttl)
    return [f"{state[0]} {state[1]}"] if state else []


# ---------------------------------------------------------------------------
# Pending timers (CronCreate jobs + /loop wakeup), task 59
#
# Session-only cron jobs live in Claude Code's memory; timers_hook.py mirrors
# them into ~/.claude/timers/<key>.json (key = _safe_session_key). This
# segment only reads that mirror and the transcript tail; it never writes the
# mirror, so the hook stays its only writer.
# ---------------------------------------------------------------------------

_TIMERS_MIRROR_VERSION = 1
_TIMERS_TRANSCRIPT_TAIL = 512 * 1024
_TIMERS_OVERDUE_DROP_SECONDS = 6 * 3600   # overdue and not seen firing: due, then gone
_TIMERS_SEARCH_HORIZON_SECONDS = 31 * 86400
_TIMERS_LABEL_CHARS = 24
_TIMERS_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _timers_state_dir() -> str:
    # Same resolution as timers_hook.py (the env override keeps tests off the
    # real ~/.claude/timers; both sides of the contract honor it).
    return os.environ.get("CLAUDE_TIMERS_STATE_DIR") \
        or os.path.expanduser("~/.claude/timers")


def _parse_cron_field(field: str, lo: int, hi: int) -> Optional[frozenset]:
    """Allowed values of one cron field; None when the field is ``*``."""
    if field == "*":
        return None
    values = set()
    for part in field.split(","):
        step = 1
        base = part
        if "/" in part:
            base, step_text = part.split("/", 1)
            step = int(step_text)
        if step < 1:
            raise ValueError(f"step {step}")
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            start, end = int(a), int(b)
        else:
            start = int(base)
            end = hi if step != 1 else start   # "5/15" runs to the field top
        if not (lo <= start <= hi and lo <= end <= hi and start <= end):
            raise ValueError(f"{part} out of range {lo}-{hi}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


def _parse_cron(expr) -> Optional[tuple]:
    """(minutes, hours, doms, months, dows) — each a frozenset or None for ``*``.

    Five Vixie-style fields; anything else (named months/days, @macros, six
    fields) is unparseable and the caller falls back to the human schedule.
    """
    if not isinstance(expr, str):
        return None
    fields = expr.split()
    if len(fields) != 5:
        return None
    minute, hour, dom, month, dow = fields
    return (
        _parse_cron_field(minute, 0, 59),
        _parse_cron_field(hour, 0, 23),
        _parse_cron_field(dom, 1, 31),
        _parse_cron_field(month, 1, 12),
        _parse_cron_field(dow, 0, 6),
    )


def _next_cron_fire(expr, after_epoch: float, limit_epoch: float) -> Optional[float]:
    """Next local time the 5-field cron matches, strictly after ``after_epoch``.

    Walks candidate days (cheap: no datetime built for rejected days) and only
    then the allowed hours × minutes, so a cron that matches nothing within the
    horizon costs ~31 day checks, not 45k minute steps. Returns None past the
    horizon or when the expression does not parse.
    """
    try:
        parsed = _parse_cron(expr)
    except (ValueError, TypeError):
        return None
    if parsed is None:
        return None
    minutes, hours, doms, months, dows = parsed
    minute_vals = sorted(minutes) if minutes is not None else range(60)
    hour_vals = sorted(hours) if hours is not None else range(24)
    dom_restricted = doms is not None
    dow_restricted = dows is not None

    def cron_dow(d: datetime.date) -> int:
        # Vixie cron numbers Sunday=0..Saturday=6; Python's weekday() is
        # Monday=0..Sunday=6.
        return (d.weekday() + 1) % 7

    day = datetime.datetime.fromtimestamp(after_epoch).date()
    while True:
        day_start = datetime.datetime.combine(day, datetime.time(0, 0)).timestamp()
        if day_start > limit_epoch:
            return None
        if (months is None or day.month in months) and (
            (dom_restricted and dow_restricted
             and (day.day in doms or cron_dow(day) in dows))
            or (dom_restricted and not dow_restricted and day.day in doms)
            or (dow_restricted and not dom_restricted and cron_dow(day) in dows)
            or (not dom_restricted and not dow_restricted)
        ):
            for h in hour_vals:
                for m in minute_vals:
                    t = datetime.datetime(day.year, day.month, day.day, h, m).timestamp()
                    if t > after_epoch:
                        return t if t <= limit_epoch else None
        day += datetime.timedelta(days=1)


def _truncate_label(text, limit: int = _TIMERS_LABEL_CHARS) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _format_timer_time(epoch: float, now: float) -> str:
    """``HH:MM`` inside 24 h, else ``Dec 31 23:07`` (fixed English months)."""
    dt = datetime.datetime.fromtimestamp(epoch)
    if epoch - now < 24 * 3600:
        return dt.strftime("%H:%M")
    return f"{_TIMERS_MONTHS[dt.month - 1]} {dt.day} {dt.strftime('%H:%M')}"


def _collect_fired_timers(transcript_path) -> tuple:
    """(ids of fired cron jobs, epochs of fired loop wakeups) from the tail.

    A fired timer is a ``type: "user"`` transcript entry with
    ``turnOrigin: "scheduled"``: cron jobs carry the job id in
    ``scheduledTaskId``, a /loop wakeup carries ``wakeupSource: "loop_wakeup"``
    and an internal id nothing else knows — hence the separate lists.
    """
    fired_ids = set()
    wakeup_fires = []
    if not isinstance(transcript_path, str) or not transcript_path:
        return fired_ids, wakeup_fires
    for line in reversed(_read_transcript_tail(transcript_path, _TIMERS_TRANSCRIPT_TAIL)):
        if '"scheduled"' not in line:
            continue
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(entry, dict) or entry.get("type") != "user" \
                or entry.get("turnOrigin") != "scheduled":
            continue
        task_id = entry.get("scheduledTaskId")
        if isinstance(task_id, str) and task_id:
            fired_ids.add(task_id)
        if entry.get("wakeupSource") == "loop_wakeup":
            stamp = _parse_iso_epoch(entry.get("timestamp"))
            if stamp is not None:
                wakeup_fires.append(stamp)
    return fired_ids, wakeup_fires


def format_timers_segment(status_input: dict, now: Optional[float] = None) -> list:
    """``['⏰ 17:02 "Dec 7 release, she…"']`` — this session's pending timers.

    Pruning happens in memory only (fired, expired, restart-killed, >6 h
    overdue without a firing record); the mirror on disk is the hook's alone.
    Any failure costs this segment, never the line.
    """
    try:
        session_id = status_input.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return []
        now = time.time() if now is None else now
        path = os.path.join(_timers_state_dir(), f"{_safe_session_key(session_id)}.json")
        try:
            with open(path) as f:
                mirror = json.load(f)
        except (OSError, json.JSONDecodeError, ValueError):
            return []
        if not isinstance(mirror, dict) or mirror.get("v") != _TIMERS_MIRROR_VERSION:
            return []
        crons = mirror.get("crons")
        if not isinstance(crons, list):
            crons = []
        wakeup = mirror.get("wakeup") if isinstance(mirror.get("wakeup"), dict) else None

        fired_ids, wakeup_fires = _collect_fired_timers(status_input.get("transcript_path"))
        wakeup_fired = False
        if wakeup is not None:
            try:
                wakeup_fired = any(
                    stamp >= float(wakeup.get("fire_at") or 0) - 5
                    and stamp >= float(wakeup.get("set_at") or 0)
                    for stamp in wakeup_fires)
            except Exception:
                wakeup = None          # malformed wakeup: skip the record

        entries = []   # (sort_time, due, has_time, label)

        def add_timer(fire_at, label, human, due, has_time):
            if due:
                entries.append((fire_at, True, False, label))
            elif has_time:
                entries.append((fire_at, False, True, label))
            else:
                entries.append((None, False, False, human))

        for job in crons:
            if not isinstance(job, dict):
                continue
            try:  # a corrupt record costs itself, never the whole segment
                job_id = job.get("id")
                recurring = bool(job.get("recurring"))
                if not recurring and isinstance(job_id, str) and job_id in fired_ids:
                    continue                   # one-shots auto-delete after firing
                if recurring and job.get("expires_at") is not None \
                        and now > float(job.get("expires_at")):
                    continue                   # recurring jobs auto-expire (maxAgeMs)
                label = job.get("label") or job.get("human") or ""
                human = job.get("human") or job.get("label") or ""
                next_fire = job.get("next_fire_at")
                next_fire = float(next_fire) if isinstance(next_fire, (int, float)) else None
                if recurring:
                    # next_fire_at while it is in the future; otherwise recompute
                    # from the cron (the recorded value has gone stale, e.g. the
                    # job fired while the agent was busy).
                    if next_fire is not None and next_fire > now:
                        add_timer(next_fire, label, human, False, True)
                        continue
                    expires = job.get("expires_at")
                    horizon = min(float(expires) if expires is not None else now + _TIMERS_SEARCH_HORIZON_SECONDS,
                                  now + _TIMERS_SEARCH_HORIZON_SECONDS)
                    computed = _next_cron_fire(job.get("cron"), now, horizon)
                    if computed is None:
                        add_timer(None, label, human, False, False)
                    else:
                        add_timer(computed, label, human, False, True)
                else:
                    if next_fire is None:
                        add_timer(None, label, human, False, False)
                    elif next_fire > now:
                        add_timer(next_fire, label, human, False, True)
                    elif now - next_fire > _TIMERS_OVERDUE_DROP_SECONDS:
                        continue               # record scrolled out of the tail; give up
                    else:
                        add_timer(next_fire, label, human, True, False)
            except Exception:
                continue

        if wakeup is not None and not wakeup_fired:
            fire_at = wakeup.get("fire_at")
            label = wakeup.get("label") or ""
            if isinstance(fire_at, (int, float)):
                fire_at = float(fire_at)
                if fire_at > now:
                    add_timer(fire_at, label, label, False, True)
                elif now - fire_at <= _TIMERS_OVERDUE_DROP_SECONDS:
                    add_timer(fire_at, label, label, True, False)

        if not entries:
            return []
        entries.sort(key=lambda e: (e[0] is None, e[0] if e[0] is not None else 0.0, e[3]))
        fire_at, due, has_time, label = entries[0]
        shown = _truncate_label(label)
        if len(entries) == 1:
            if due:
                return [f'⏰ due "{shown}"']
            if has_time:
                return [f'⏰ {_format_timer_time(fire_at, now)} "{shown}"']
            return [f'⏰ "{shown}"']
        if due:
            state = "due"
        elif has_time:
            state = f"next {_format_timer_time(fire_at, now)}"
        else:
            state = ""
        return [f'⏰ {len(entries)} · {state} "{shown}"' if state
                else f'⏰ {len(entries)} · "{shown}"']
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def render_status_line(status_input: dict, env: StatusEnvironment) -> str:
    # Quota first: the ccr peak-hours check reads the cache the quota fetch warms.
    quota_segments: list = []
    if env.billing == "subscription":
        if env.provider == "claude":
            quota_segments = format_claude_rate_limits(status_input)
        elif env.provider == "zai":
            quota_segments = format_glm_subscription_quota(env)
        elif env.provider == "ccr":
            quota_segments = format_ccr_quota(env)
    elif env.billing == "api":
        quota_segments = compute_api_cost(status_input, env)
    # local: no extras

    peak_prefix, peak_suffix = format_zai_peak_segments(env)

    # First segment: model + effort + billing hint for plan/subscription providers
    model_label = env.model
    if env.provider in ("zai", "ccr") and env.billing == "subscription":
        model_label = f"{model_label} plan"
    effort = (status_input.get("effort") or {}).get("level")
    if effort:
        model_label = f"{model_label} · {effort}"

    # Only present once the main thread is running a named agent.
    agent_segments = []
    agent_name = (status_input.get("agent") or {}).get("name")
    if agent_name:
        agent_segments.append(f"agent {agent_name}")

    parts = [*peak_prefix, model_label, *agent_segments,
             format_context_segment(status_input), *format_cache_segment(status_input),
             *format_timers_segment(status_input),
             *quota_segments, *peak_suffix]
    return " | ".join(parts)


# ---------------------------------------------------------------------------
# Diagnostics  (CC_STATUS_DIAGNOSTIC=1)
# ---------------------------------------------------------------------------

def _build_diagnostic_record(status_input: dict, env: StatusEnvironment) -> dict:
    """
    Build a sanitized snapshot safe for appending to the diagnostic JSONL.
    Excluded: workspace paths, cwd, prompts, completions, command text, tokens.
    """
    ctx = status_input.get("context_window") or {}
    raw_cost = status_input.get("cost")
    cost_usd = None
    if isinstance(raw_cost, dict):
        cost_usd = raw_cost.get("total_cost_usd")

    session_id = status_input.get("session_id")
    if session_id:
        session_key = hashlib.sha256(str(session_id).encode()).hexdigest()[:12]
    else:
        session_key = "no-session"

    # current_usage may be null, int, or dict depending on Claude Code version
    current_usage = ctx.get("current_usage")

    prompt_cache = status_input.get("prompt_cache")
    if not isinstance(prompt_cache, dict):
        prompt_cache = None

    return {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "session_key": session_key,
        "provider": env.provider,
        "billing": env.billing,
        "model": env.model,
        "context_window": {
            "used_percentage": ctx.get("used_percentage"),
            "context_window_size": ctx.get("context_window_size"),
            "current_usage": current_usage,
        },
        "cost": {
            "total_cost_usd": cost_usd,
        },
        # Which source answered the cache cell: the harness's own ledger, or the
        # transcript fallback. Counts and token totals are left out; whether the
        # block arrived is the question a diagnostic run is asking.
        "prompt_cache": {
            "present": prompt_cache is not None,
            "ttl": (prompt_cache or {}).get("ttl"),
        },
    }


def _session_state_path(session_key: str) -> str:
    cache_dir = os.path.expanduser("~/.cache/claude-statusline")
    return os.path.join(cache_dir, f"session-{session_key}.json")


def write_session_effort_state(status_input: dict) -> None:
    """Publish the resolved effort level for subagent.py to inherit. Never raises.

    A subagent only carries its own effort when its agent definition pins one;
    otherwise it runs at the session effort. Only this script is handed that
    value, so it caches it for the per-subagent status line to pick up.
    """
    level = (status_input.get("effort") or {}).get("level")
    if not level:
        return
    try:
        session_key = _safe_session_key(status_input.get("session_id"))
        _atomic_write_json(_session_state_path(session_key), {
            "effort": level,
            "model_id": (status_input.get("model") or {}).get("id", ""),
            "updated_at": time.time(),
        })
    except Exception:
        pass


def maybe_write_diagnostic(status_input: dict, env: StatusEnvironment) -> None:
    """Append one diagnostic record if CC_STATUS_DIAGNOSTIC=1. Never raises."""
    if os.environ.get("CC_STATUS_DIAGNOSTIC", "") != "1":
        return
    try:
        record = _build_diagnostic_record(status_input, env)
        diag_dir = os.path.expanduser("~/.cache/claude-statusline/diagnostics")
        os.makedirs(diag_dir, exist_ok=True)
        diag_file = os.path.join(diag_dir, f"{record['session_key']}.jsonl")
        with open(diag_file, "a") as f:
            f.write(json.dumps(record) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    debug = os.environ.get("CC_STATUS_DEBUG", "").strip() == "1"

    try:
        raw = sys.stdin.read()
        if debug:
            print(f"[CC_STATUS_DEBUG] stdin: {raw[:300]}", file=sys.stderr)

        status_input = load_status_input(raw)
        env = detect_environment(dict(os.environ), status_input)

        if debug:
            print(f"[CC_STATUS_DEBUG] env: {env}", file=sys.stderr)

        write_session_effort_state(status_input)
        if env.provider == "claude" and env.billing == "subscription":
            try:
                import limits_sampler  # absent unless the `limits` feature installed it
            except Exception:
                limits_sampler = None
            if limits_sampler is not None:
                limits_sampler.observe(status_input, env.provider, env.billing)
        maybe_write_diagnostic(status_input, env)
        print(render_status_line(status_input, env))
    except Exception as exc:
        if os.environ.get("CC_STATUS_DEBUG", "") == "1":
            print(f"[CC_STATUS_DEBUG] error: {exc}", file=sys.stderr)
        print("Claude | ctx ?")
    sys.exit(0)


if __name__ == "__main__":
    main()
