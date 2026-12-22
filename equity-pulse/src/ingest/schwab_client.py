"""Strictly read-only Charles Schwab OAuth 2.0, Market Data, and Accounts API client.

Safety boundary (`.agents/AGENTS.md` Rule 1):
- NEVER places, previews, replaces, or cancels orders.
- Hard runtime guardrail (`_assert_readonly_request`) blocks EVERY non-GET request except the
  OAuth2 token exchange/refresh `POST` to `https://api.schwabapi.com/v1/oauth/token`, and blocks
  any GET outside `/marketdata/v1/` and `/trader/v1/accounts`.
- Secrets and OAuth tokens are read from `.env` and stored only in `data/schwab_tokens.json`
  (gitignored); tokens and secrets are never printed or logged.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import math
import os
import stat
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from src.config import DATA_DIR, load_env

SCHWAB_AUTHORIZE_URL = "https://api.schwabapi.com/v1/oauth/authorize"
SCHWAB_TOKEN_URL = "https://api.schwabapi.com/v1/oauth/token"
SCHWAB_MARKETDATA_BASE = "https://api.schwabapi.com/marketdata/v1"
SCHWAB_TRADER_BASE = "https://api.schwabapi.com/trader/v1"
DEFAULT_CALLBACK_URL = "https://127.0.0.1:8182"
DEFAULT_TOKEN_FILE = "schwab_tokens.json"

# Hard allowlist for read-only defense-in-depth
_ALLOWED_GET_PREFIXES = (
    f"{SCHWAB_MARKETDATA_BASE}/",
    f"{SCHWAB_TRADER_BASE}/accounts",
)
_FORBIDDEN_PATH_TOKENS = ("previeworder", "replaceorder", "cancelorder")


class SchwabReadOnlyViolationError(RuntimeError):
    """Raised immediately if any caller attempts an order-routing or non-read-only Schwab request."""


class SchwabAuthError(RuntimeError):
    """Raised when Schwab credentials or OAuth tokens are missing, invalid, or expired."""


def _assert_readonly_request(method: str, url: str) -> None:
    """Enforce strictly read-only API access at the HTTP boundary."""
    m = str(method or "").strip().upper()
    u = str(url or "").strip()
    low = u.lower()

    if any(tok in low for tok in _FORBIDDEN_PATH_TOKENS):
        raise SchwabReadOnlyViolationError(f"Blocked forbidden order endpoint: {m} {u}")

    if m == "POST":
        if u == SCHWAB_TOKEN_URL:
            return
        raise SchwabReadOnlyViolationError(
            f"Blocked non-OAuth POST request ({u}): Equity Pulse is strictly read-only."
        )

    if m != "GET":
        raise SchwabReadOnlyViolationError(
            f"Blocked HTTP method {m} ({u}): Equity Pulse permits read-only GET requests only."
        )

    if not any(u.startswith(prefix) for prefix in _ALLOWED_GET_PREFIXES):
        raise SchwabReadOnlyViolationError(
            f"Blocked GET outside read-only Market Data / Accounts allowlist: {u}"
        )


def default_token_path(data_dir: Path | None = None) -> Path:
    raw = os.environ.get("SCHWAB_TOKEN_PATH", "").strip()
    if raw:
        p = Path(raw)
        if not p.is_absolute():
            p = (data_dir or DATA_DIR).parent / p if not raw.startswith("data") else (data_dir or DATA_DIR).parent / raw
        return p
    return (data_dir or DATA_DIR) / DEFAULT_TOKEN_FILE


def get_schwab_credentials() -> tuple[str, str, str]:
    """Return `(app_key, app_secret, callback_url)` from environment after loading `.env`."""
    load_env()
    key = os.environ.get("SCHWAB_APP_KEY", "").strip()
    secret = os.environ.get("SCHWAB_APP_SECRET", "").strip()
    callback = os.environ.get("SCHWAB_CALLBACK_URL", "").strip() or DEFAULT_CALLBACK_URL
    return key, secret, callback


def schwab_configured(token_path: Path | None = None) -> bool:
    """True when `SCHWAB_APP_KEY` and `SCHWAB_APP_SECRET` are set in environment/`.env`."""
    key, secret, _ = get_schwab_credentials()
    return bool(key and secret)


def schwab_ready(token_path: Path | None = None) -> bool:
    """True when Schwab credentials AND a non-expired refresh token file exist locally."""
    if not schwab_configured():
        return False
    tpath = token_path or default_token_path()
    if not tpath.exists():
        return False
    try:
        tok = json.loads(tpath.read_text(encoding="utf-8"))
        ref_tok = str(tok.get("refresh_token") or "").strip()
        ref_exp = float(tok.get("refresh_expires_at") or 0.0)
        return bool(ref_tok) and (ref_exp == 0.0 or time.time() < ref_exp - 60.0)
    except Exception:
        return False


def build_authorize_url(app_key: str, callback_url: str = DEFAULT_CALLBACK_URL) -> str:
    """Build the 3-legged Charles Schwab OAuth2 browser login URL."""
    params = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": app_key.strip(),
            "redirect_uri": callback_url.strip(),
        }
    )
    return f"{SCHWAB_AUTHORIZE_URL}?{params}"


def extract_code_from_callback(raw_input: str) -> str:
    """Extract and URL-decode the OAuth `code` from a full redirect URL or raw authorization code."""
    text = str(raw_input or "").strip()
    if not text:
        raise SchwabAuthError("Empty callback URL or authorization code.")
    if "code=" in text:
        parsed = urllib.parse.urlparse(text)
        qs = urllib.parse.parse_qs(parsed.query)
        codes = qs.get("code")
        if codes and codes[0].strip():
            return urllib.parse.unquote(codes[0].strip())
        # Fallback if user pasted query fragment without scheme
        qs2 = urllib.parse.parse_qs(text.split("?", 1)[-1])
        codes2 = qs2.get("code")
        if codes2 and codes2[0].strip():
            return urllib.parse.unquote(codes2[0].strip())
    return urllib.parse.unquote(text)


def _basic_auth_header(app_key: str, app_secret: str) -> str:
    raw = f"{app_key}:{app_secret}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _write_token_file(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    os.replace(tmp, path)


class SchwabReadOnlyClient:
    """Thread-safe, strictly read-only Charles Schwab Market Data & Accounts REST client."""

    def __init__(
        self,
        app_key: str | None = None,
        app_secret: str | None = None,
        callback_url: str | None = None,
        token_path: Path | None = None,
        timeout: float = 15.0,
        session: requests.Session | None = None,
    ) -> None:
        env_key, env_secret, env_cb = get_schwab_credentials()
        self.app_key = (app_key if app_key is not None else env_key).strip()
        self.app_secret = (app_secret if app_secret is not None else env_secret).strip()
        self.callback_url = (callback_url if callback_url is not None else env_cb).strip() or DEFAULT_CALLBACK_URL
        self.token_path = Path(token_path) if token_path is not None else default_token_path()
        self.timeout = float(timeout)
        self.session = session or requests.Session()
        self._lock = threading.Lock()
        self._tokens: dict[str, Any] | None = None

    def _require_credentials(self) -> None:
        if not self.app_key or not self.app_secret:
            raise SchwabAuthError(
                "Missing SCHWAB_APP_KEY or SCHWAB_APP_SECRET in .env. "
                "Add them to equity-pulse/.env (never commit .env) and run `python -m src.cli schwab-auth`."
            )

    def load_tokens(self) -> dict[str, Any] | None:
        if self._tokens is not None:
            return self._tokens
        if not self.token_path.exists():
            return None
        try:
            data = json.loads(self.token_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._tokens = data
                return data
        except Exception:
            return None
        return None

    def token_status(self) -> dict[str, Any]:
        """Return non-secret diagnostic status of credentials and local OAuth tokens."""
        tok = self.load_tokens()
        now = time.time()
        acc_exp = float((tok or {}).get("access_expires_at") or 0.0)
        ref_exp = float((tok or {}).get("refresh_expires_at") or 0.0)
        return {
            "credentials_configured": bool(self.app_key and self.app_secret),
            "callback_url": self.callback_url,
            "token_file": str(self.token_path),
            "token_file_exists": self.token_path.exists(),
            "access_token_valid": bool((tok or {}).get("access_token")) and now < acc_exp - 30.0,
            "access_expires_in_min": round(max(0.0, acc_exp - now) / 60.0, 1) if acc_exp else None,
            "refresh_token_valid": bool((tok or {}).get("refresh_token")) and now < ref_exp - 60.0,
            "refresh_expires_in_days": round(max(0.0, ref_exp - now) / 86400.0, 2) if ref_exp else None,
        }

    def _store_oauth_response(self, data: dict[str, Any], prior_refresh_exp: float | None = None) -> dict[str, Any]:
        now = time.time()
        expires_in = float(data.get("expires_in") or 1800)
        # Schwab refresh tokens last 7 days from authorization (rolling or fixed 7d window)
        new_refresh = data.get("refresh_token")
        refresh_exp = now + 7 * 86400.0 if (prior_refresh_exp is None or new_refresh) else prior_refresh_exp
        stored = {
            "access_token": str(data["access_token"]),
            "refresh_token": str(new_refresh or (self._tokens or {}).get("refresh_token") or ""),
            "token_type": str(data.get("token_type") or "Bearer"),
            "scope": str(data.get("scope") or "api"),
            "obtained_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "access_expires_at": round(now + expires_in, 2),
            "refresh_expires_at": round(refresh_exp, 2),
        }
        _write_token_file(self.token_path, stored)
        self._tokens = stored
        return stored

    def exchange_authorization_code(self, raw_code_or_url: str) -> dict[str, Any]:
        """Exchange a 3-legged OAuth authorization code (or full redirect URL) for local tokens."""
        self._require_credentials()
        code = extract_code_from_callback(raw_code_or_url)
        _assert_readonly_request("POST", SCHWAB_TOKEN_URL)
        resp = self.session.post(
            SCHWAB_TOKEN_URL,
            headers={
                "Authorization": _basic_auth_header(self.app_key, self.app_secret),
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.callback_url,
            },
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise SchwabAuthError(f"Schwab token exchange failed (HTTP {resp.status_code}). Re-verify callback URL and fresh code.")
        data = resp.json()
        if "access_token" not in data:
            raise SchwabAuthError("Schwab token response did not include an access_token.")
        self._store_oauth_response(data)
        return self.token_status()

    def refresh_access_token(self) -> str:
        """Refresh the 30-minute access token using the stored 7-day refresh token."""
        self._require_credentials()
        tok = self.load_tokens()
        if not tok or not tok.get("refresh_token"):
            raise SchwabAuthError("No Schwab refresh token found. Run `python -m src.cli schwab-auth` first.")
        _assert_readonly_request("POST", SCHWAB_TOKEN_URL)
        resp = self.session.post(
            SCHWAB_TOKEN_URL,
            headers={
                "Authorization": _basic_auth_header(self.app_key, self.app_secret),
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "refresh_token",
                "refresh_token": str(tok["refresh_token"]),
            },
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise SchwabAuthError(
                f"Schwab token refresh failed (HTTP {resp.status_code}). "
                "Your 7-day refresh token may have expired; re-run `python -m src.cli schwab-auth`."
            )
        data = resp.json()
        if "access_token" not in data:
            raise SchwabAuthError("Schwab refresh response did not include an access_token.")
        stored = self._store_oauth_response(data, prior_refresh_exp=float(tok.get("refresh_expires_at") or 0.0) or None)
        return str(stored["access_token"])

    def _get_valid_access_token(self) -> str:
        with self._lock:
            tok = self.load_tokens()
            if not tok or not tok.get("access_token"):
                raise SchwabAuthError("Not authenticated with Schwab. Run `python -m src.cli schwab-auth`.")
            exp = float(tok.get("access_expires_at") or 0.0)
            if time.time() >= exp - 120.0:
                return self.refresh_access_token()
            return str(tok["access_token"])

    def _request_get(self, url: str, params: dict[str, Any] | None = None) -> Any:
        """Execute a strictly read-only GET request with automatic single-retry refresh on HTTP 401."""
        _assert_readonly_request("GET", url)
        token = self._get_valid_access_token()
        for attempt in (1, 2):
            resp = self.session.get(
                url,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                params=params,
                timeout=self.timeout,
            )
            if resp.status_code == 401 and attempt == 1:
                with self._lock:
                    token = self.refresh_access_token()
                continue
            resp.raise_for_status()
            return resp.json()
        raise SchwabAuthError("Schwab API GET failed after token refresh.")

    # ---- Market Data (Read-Only) ----

    def get_quotes(self, symbols: list[str], *, fields: str = "quote,fundamental,reference") -> dict[str, Any]:
        """Fetch live batch quotes for equities/ETFs from `/marketdata/v1/quotes`."""
        cleaned = [str(s).strip().upper() for s in symbols if str(s).strip()]
        if not cleaned:
            return {}
        merged: dict[str, Any] = {}
        for i in range(0, len(cleaned), 100):
            batch = cleaned[i : i + 100]
            data = self._request_get(
                f"{SCHWAB_MARKETDATA_BASE}/quotes",
                params={"symbols": ",".join(batch), "fields": fields, "indicative": "false"},
            )
            if isinstance(data, dict):
                merged.update(data)
        return merged

    def get_option_chain(
        self,
        symbol: str,
        *,
        contract_type: str = "ALL",
        strike_count: int = 24,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> dict[str, Any]:
        """Fetch live option chain with Greeks and bid/ask quotes from `/marketdata/v1/chains`."""
        params: dict[str, Any] = {
            "symbol": str(symbol).strip().upper(),
            "contractType": contract_type,
            "strikeCount": int(strike_count),
            "includeUnderlyingQuote": "true",
            "strategy": "SINGLE",
        }
        if from_date:
            params["fromDate"] = from_date
        if to_date:
            params["toDate"] = to_date
        data = self._request_get(f"{SCHWAB_MARKETDATA_BASE}/chains", params=params)
        return data if isinstance(data, dict) else {}

    # ---- Accounts & Open Orders (Read-Only GET Only) ----

    def get_account_numbers(self) -> list[dict[str, str]]:
        """List linked Schwab account numbers and encrypted hash values (`GET /trader/v1/accounts/accountNumbers`)."""
        data = self._request_get(f"{SCHWAB_TRADER_BASE}/accounts/accountNumbers")
        return data if isinstance(data, list) else []

    def get_accounts(self, *, include_positions: bool = True) -> list[dict[str, Any]]:
        """Fetch balances and positions for linked accounts (`GET /trader/v1/accounts`)."""
        params = {"fields": "positions"} if include_positions else None
        data = self._request_get(f"{SCHWAB_TRADER_BASE}/accounts", params=params)
        return data if isinstance(data, list) else []

    def get_account(self, account_hash: str, *, include_positions: bool = True) -> dict[str, Any]:
        """Fetch balances and positions for one account hash (`GET /trader/v1/accounts/{hash}`)."""
        params = {"fields": "positions"} if include_positions else None
        data = self._request_get(f"{SCHWAB_TRADER_BASE}/accounts/{account_hash}", params=params)
        return data if isinstance(data, dict) else {}

    def get_orders(
        self,
        account_hash: str,
        *,
        from_entered_time: str,
        to_entered_time: str,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch read-only orders for one account hash (`GET /trader/v1/accounts/{hash}/orders`)."""
        params: dict[str, Any] = {
            "fromEnteredTime": from_entered_time,
            "toEnteredTime": to_entered_time,
        }
        if status:
            params["status"] = status
        data = self._request_get(f"{SCHWAB_TRADER_BASE}/accounts/{account_hash}/orders", params=params)
        return data if isinstance(data, list) else []


# ---- Schwab Option Chain Parsing & Dealer Gamma Exposure (GEX) ----


def _f(val: Any) -> float | None:
    if val is None:
        return None
    try:
        x = float(val)
        return None if (math.isnan(x) or math.isinf(x)) else x
    except (TypeError, ValueError):
        return None


def _norm_iv(raw_iv: Any) -> float | None:
    """Schwab reports option `volatility` in percentage points (e.g. 42.5 -> 0.425)."""
    v = _f(raw_iv)
    if v is None or v <= 0 or v == -999.0:
        return None
    return v / 100.0 if v > 3.0 else v


def compute_gex_profile(raw_chain: dict[str, Any], spot_price: float | None, *, max_dte: int = 45) -> dict[str, Any]:
    """Compute Dealer Gamma Exposure (GEX), Call Wall, Put Wall, and Zero-Gamma flip from a Schwab option chain."""
    spot = _f(spot_price) or _f(raw_chain.get("underlyingPrice")) or _f((raw_chain.get("underlying") or {}).get("last"))
    if not spot or spot <= 0:
        return {"available": False, "reason": "missing spot price"}

    call_gex_by_strike: dict[float, float] = {}
    put_gex_by_strike: dict[float, float] = {}
    net_gex_by_strike: dict[float, float] = {}
    contracts_used = 0

    for side, map_key, sign in (("CALL", "callExpDateMap", 1.0), ("PUT", "putExpDateMap", -1.0)):
        exp_map = raw_chain.get(map_key) or {}
        if not isinstance(exp_map, dict):
            continue
        for exp_key, strikes_map in exp_map.items():
            # Schwab keys look like "2026-12-26:4"
            parts = str(exp_key).split(":")
            dte = int(parts[1]) if len(parts) > 1 and parts[1].lstrip("-").isdigit() else None
            if dte is not None and (dte < 0 or dte > max_dte):
                continue
            if not isinstance(strikes_map, dict):
                continue
            for strike_str, c_list in strikes_map.items():
                if not isinstance(c_list, list) or not c_list:
                    continue
                c = c_list[0]
                strike = _f(c.get("strikePrice")) or _f(strike_str)
                gamma = _f(c.get("gamma"))
                oi = _f(c.get("openInterest"))
                if strike is None or gamma is None or oi is None or oi <= 0 or gamma <= 0:
                    continue
                # Standard dollar-gamma exposure per 1% underlying move
                gex_usd = sign * gamma * oi * 100.0 * (spot * spot) * 0.01
                contracts_used += 1
                if side == "CALL":
                    call_gex_by_strike[strike] = call_gex_by_strike.get(strike, 0.0) + gex_usd
                else:
                    put_gex_by_strike[strike] = put_gex_by_strike.get(strike, 0.0) + abs(gex_usd)
                net_gex_by_strike[strike] = net_gex_by_strike.get(strike, 0.0) + gex_usd

    if not net_gex_by_strike or contracts_used == 0:
        return {"available": False, "reason": "no contracts with live gamma and open interest"}

    call_wall = max(call_gex_by_strike.items(), key=lambda kv: kv[1])[0] if call_gex_by_strike else None
    put_wall = max(put_gex_by_strike.items(), key=lambda kv: kv[1])[0] if put_gex_by_strike else None
    total_net_gex = sum(net_gex_by_strike.values())
    regime = "POSITIVE_GAMMA" if total_net_gex >= 0 else "NEGATIVE_GAMMA"

    # Approximate Zero-Gamma flip level: strike closest to spot where cumulative GEX changes sign
    ordered = sorted(net_gex_by_strike.items(), key=lambda kv: kv[0])
    cum = 0.0
    flips: list[float] = []
    prev_cum: float | None = None
    prev_k: float | None = None
    for k, val in ordered:
        cum += val
        if prev_cum is not None and ((prev_cum < 0 <= cum) or (prev_cum > 0 >= cum)) and prev_k is not None:
            flips.append((prev_k + k) / 2.0)
        prev_cum, prev_k = cum, k
    zero_gamma = min(flips, key=lambda lv: abs(lv - spot)) if flips else None

    cw_dist = round((call_wall - spot) / spot * 100.0, 2) if call_wall is not None else None
    pw_dist = round((put_wall - spot) / spot * 100.0, 2) if put_wall is not None else None
    parts = [f"{'Positive' if total_net_gex >= 0 else 'Negative'} GEX (${total_net_gex / 1e6:+.2f}M/1%)"]
    if call_wall is not None:
        parts.append(f"Call Wall ${call_wall:.2f} ({cw_dist:+.1f}%)")
    if put_wall is not None:
        parts.append(f"Put Wall ${put_wall:.2f} ({pw_dist:+.1f}%)")
    if zero_gamma is not None:
        parts.append(f"Zero-Gamma ${zero_gamma:.2f}")

    return {
        "available": True,
        "spot_price": round(spot, 2),
        "regime": regime,
        "net_gex_usd": round(total_net_gex, 2),
        "call_wall": round(call_wall, 2) if call_wall is not None else None,
        "put_wall": round(put_wall, 2) if put_wall is not None else None,
        "zero_gamma_level": round(zero_gamma, 2) if zero_gamma is not None else None,
        "call_wall_dist_pct": cw_dist,
        "put_wall_dist_pct": pw_dist,
        "contracts_used": contracts_used,
        "summary": " | ".join(parts),
    }


def parse_schwab_option_chain(
    raw_chain: dict[str, Any],
    as_of: dt.date,
    *,
    max_expirations: int = 2,
) -> tuple[float | None, list[tuple[str, pd.DataFrame, pd.DataFrame]], dict[str, Any]]:
    """Convert Schwab `/marketdata/v1/chains` response into `(spot, [(exp, calls_df, puts_df)], gex_profile)`."""
    from src.ingest.options_flow import select_target_expirations

    spot = _f(raw_chain.get("underlyingPrice")) or _f((raw_chain.get("underlying") or {}).get("last"))
    call_map = raw_chain.get("callExpDateMap") or {}
    put_map = raw_chain.get("putExpDateMap") or {}
    if not isinstance(call_map, dict):
        call_map = {}
    if not isinstance(put_map, dict):
        put_map = {}

    exp_keys_by_date: dict[str, list[str]] = {}
    for k in list(call_map.keys()) + list(put_map.keys()):
        d_str = str(k).split(":")[0][:10]
        exp_keys_by_date.setdefault(d_str, [])
        if k not in exp_keys_by_date[d_str]:
            exp_keys_by_date[d_str].append(k)

    target_dates = select_target_expirations(list(exp_keys_by_date.keys()), as_of=as_of, max_expirations=max_expirations)

    def _to_df(exp_map: dict[str, Any], raw_keys: list[str]) -> pd.DataFrame:
        rows: list[dict[str, Any]] = []
        for rk in raw_keys:
            strikes = exp_map.get(rk) or {}
            if not isinstance(strikes, dict):
                continue
            for strike_str, c_list in strikes.items():
                if not isinstance(c_list, list) or not c_list:
                    continue
                c = c_list[0]
                rows.append(
                    {
                        "strike": _f(c.get("strikePrice")) or _f(strike_str),
                        "bid": _f(c.get("bid")),
                        "ask": _f(c.get("ask")),
                        "lastPrice": _f(c.get("last")) or _f(c.get("mark")),
                        "volume": int(_f(c.get("totalVolume")) or 0),
                        "openInterest": int(_f(c.get("openInterest")) or 0),
                        "impliedVolatility": _norm_iv(c.get("volatility")),
                        "delta": _f(c.get("delta")),
                        "gamma": _f(c.get("gamma")),
                        "theta": _f(c.get("theta")),
                        "vega": _f(c.get("vega")),
                    }
                )
        return pd.DataFrame(rows) if rows else pd.DataFrame()

    chains: list[tuple[str, pd.DataFrame, pd.DataFrame]] = []
    for d_str in target_dates:
        keys = exp_keys_by_date.get(d_str, [])
        chains.append((d_str, _to_df(call_map, keys), _to_df(put_map, keys)))

    gex = compute_gex_profile(raw_chain, spot)
    return spot, chains, gex


# ---- 7-Day Refresh Token Lifecycle Monitor & Interactive Renewal ----

DEFAULT_REAUTH_WARN_HOURS = 36.0


def check_schwab_reauth_needed(
    client: SchwabReadOnlyClient | None = None,
    *,
    warn_before_hours: float = DEFAULT_REAUTH_WARN_HOURS,
) -> dict[str, Any]:
    """Check whether Schwab's 7-day refresh token is missing, expired, or expiring within `warn_before_hours`."""
    cl = client or SchwabReadOnlyClient()
    st = cl.token_status()
    cmd = "python -m src.cli schwab-auth --open-browser"

    if not st["credentials_configured"]:
        return {
            "configured": False,
            "reauth_needed": False,
            "status_code": "NOT_CONFIGURED",
            "refresh_expires_in_hours": None,
            "refresh_expires_at": None,
            "message": "Schwab API credentials are not configured in .env.",
            "command": cmd,
        }

    tok = cl.load_tokens()
    if not tok or not tok.get("refresh_token"):
        return {
            "configured": True,
            "reauth_needed": True,
            "status_code": "MISSING_TOKEN",
            "refresh_expires_in_hours": 0.0,
            "refresh_expires_at": None,
            "message": "Schwab credentials are set, but no local OAuth token exists yet. Run schwab-auth to connect.",
            "command": cmd,
        }

    ref_exp = float(tok.get("refresh_expires_at") or 0.0)
    hours_left = (ref_exp - time.time()) / 3600.0 if ref_exp > 0 else 0.0
    exp_iso = (
        dt.datetime.fromtimestamp(ref_exp, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if ref_exp > 0
        else None
    )

    if hours_left <= 0.0:
        return {
            "configured": True,
            "reauth_needed": True,
            "status_code": "EXPIRED",
            "refresh_expires_in_hours": 0.0,
            "refresh_expires_at": exp_iso,
            "message": "Schwab 7-day refresh token has expired. Re-run schwab-auth to restore live Schwab data.",
            "command": cmd,
        }

    if hours_left <= float(warn_before_hours):
        return {
            "configured": True,
            "reauth_needed": True,
            "status_code": "EXPIRING_SOON",
            "refresh_expires_in_hours": round(hours_left, 1),
            "refresh_expires_at": exp_iso,
            "message": (
                f"Schwab 7-day refresh token expires in {hours_left:.1f} hours ({exp_iso}). "
                "Re-run schwab-auth to keep live Schwab quotes, GEX, and portfolio sync uninterrupted."
            ),
            "command": cmd,
        }

    return {
        "configured": True,
        "reauth_needed": False,
        "status_code": "OK",
        "refresh_expires_in_hours": round(hours_left, 1),
        "refresh_expires_at": exp_iso,
        "message": f"Schwab 7-day refresh token is healthy ({hours_left / 24.0:.1f} days remaining; expires {exp_iso}).",
        "command": cmd,
    }


def run_schwab_reauth_check(
    client: SchwabReadOnlyClient | None = None,
    *,
    warn_before_hours: float = DEFAULT_REAUTH_WARN_HOURS,
    open_browser: bool = False,
    notify: bool = False,
    dry_run: bool = False,
    force: bool = False,
    state_path: Path | None = None,
    out_md: Path | None = None,
    browser_opener: Any | None = None,
    input_fn: Any | None = None,
) -> dict[str, Any]:
    """Run the 7-day Schwab re-auth lifecycle check; optionally alert, write brief note, or launch interactive re-auth."""
    import webbrowser

    cl = client or SchwabReadOnlyClient()
    info = check_schwab_reauth_needed(cl, warn_before_hours=warn_before_hours)
    result: dict[str, Any] = dict(info, reauthenticated=False)

    if not info["reauth_needed"] and not force:
        return result

    if not info["configured"]:
        return result

    if out_md is not None:
        md_path = Path(out_md)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(
            f"- **Schwab API 7-Day Re-Auth ({info['status_code'].replace('_', ' ').title()})**: "
            f"{info['message']} Run `{info['command']}`.\n",
            encoding="utf-8",
        )
        result["out_md"] = str(md_path)

    if notify:
        from src.notify.push import _dispatch_channels, _load_alert_state, _save_alert_state

        today = dt.date.today()
        date_key = today.isoformat()
        st_path = state_path or (DATA_DIR / "schwab_reauth_alert_state.json")
        prior = _load_alert_state(st_path)
        alert_key = f"{date_key}|schwab_reauth|{info['status_code']}"
        if force or alert_key not in prior:
            body = (
                f"**Equity Pulse — Schwab 7-Day Re-Auth Needed ({info['status_code'].replace('_', ' ')})**\n"
                f"{info['message']}\n"
                f"Run in PowerShell: `{info['command']}`"
            )
            dispatch = _dispatch_channels(
                body,
                email_subject=f"Equity Pulse: Schwab 7-Day Re-Auth Due ({date_key})",
                email_body=body,
                dry_run=dry_run,
            )
            result["notification"] = dispatch
            if not dry_run and dispatch.get("sent"):
                prior[alert_key] = date_key
                _save_alert_state(st_path, prior, today)
        else:
            result["notification"] = {"skipped_reason": "already_notified_today", "sent": []}

    if open_browser:
        auth_url = build_authorize_url(cl.app_key, cl.callback_url)
        opener = browser_opener or webbrowser.open
        try:
            opener(auth_url)
        except Exception:
            pass
        reader = input_fn or input
        raw_cb = str(reader("Paste full Schwab redirect URL (or authorization code, blank to skip): ") or "").strip()
        if raw_cb:
            new_status = cl.exchange_authorization_code(raw_cb)
            result["reauthenticated"] = True
            result["token_status"] = new_status
            result["reauth_needed"] = False
            result["status_code"] = "OK"

    return result

