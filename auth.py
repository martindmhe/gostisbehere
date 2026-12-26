from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from client import BASE, raise_for_resy
from errors import LoginFailed

# UNVERIFIED against a DevTools capture (shape taken from the web app's login flow):
URL_LOGIN = f"{BASE}/3/auth/password"   # POST, form-encoded: email, password -> {token, ...}
URL_USER = f"{BASE}/2/user"             # GET, authed -> profile + payment_methods

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def base_headers(api_key: str, auth_token: str | None = None) -> dict:
    h = {
        "Authorization": f'ResyAPI api_key="{api_key}"',
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://resy.com",
        "Referer": "https://resy.com/",
        "User-Agent": USER_AGENT,
        "X-Origin": "https://resy.com",
    }
    if auth_token:
        h["X-Resy-Auth-Token"] = auth_token
        h["X-Resy-Universal-Auth"] = auth_token
    return h


# ── local token inspection (no network) ──────────────────────────────────────

def jwt_expiry(token: str | None) -> datetime | None:
    """Read the `exp` claim of a JWT without verifying it. None if unparseable."""
    if not token or token.count(".") != 2:
        return None
    try:
        seg = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))
        return datetime.fromtimestamp(int(claims["exp"]), UTC)
    except (ValueError, KeyError, TypeError):
        return None


def token_valid_until(token: str | None, moment: datetime) -> bool:
    """True if the token parses and doesn't expire before `moment` (tz-aware)."""
    exp = jwt_expiry(token)
    return exp is not None and exp > moment


def mask_in_ci(secret: str) -> None:
    """GitHub Actions only masks values stored as secrets. A token minted at runtime
    isn't one, so register it explicitly before anything could print it."""
    if secret and os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{secret}")


# ── account / login (network) ────────────────────────────────────────────────

@dataclass
class Account:
    token: str | None = None
    first_name: str = ""
    last_name: str = ""
    payment_methods: list[dict] = field(default_factory=list)
    default_payment_method_id: int | None = None

    @property
    def expires(self) -> datetime | None:
        return jwt_expiry(self.token)


def _parse_account(payload: dict, token: str | None) -> Account:
    methods = payload.get("payment_methods") or []
    default = next((m.get("id") for m in methods if m.get("is_default")), None)
    if default is None:
        default = payload.get("payment_method_id") or (methods[0].get("id") if methods else None)
    return Account(
        token=token,
        first_name=payload.get("first_name") or "",
        last_name=payload.get("last_name") or "",
        payment_methods=methods,
        default_payment_method_id=int(default) if default else None,
    )


async def login(client: httpx.AsyncClient, api_key: str, email: str, password: str) -> Account:
    resp = await client.post(
        URL_LOGIN,
        headers=base_headers(api_key),
        data={"email": email, "password": password},
    )
    if resp.status_code == 429 or "text/html" in resp.headers.get("content-type", ""):
        raise_for_resy(resp)  # rate limit / Cloudflare -> RateLimited
    if not (200 <= resp.status_code < 300):
        raise LoginFailed(f"HTTP {resp.status_code} from login: {resp.text[:200]}")
    payload = resp.json()
    token = payload.get("token")
    if not token:
        raise LoginFailed(f"login returned no token; keys: {sorted(payload.keys())}")
    mask_in_ci(token)
    return _parse_account(payload, token)


async def fetch_account(client: httpx.AsyncClient, api_key: str, token: str) -> Account:
    """Live auth check: raises TokenExpired on 401/403."""
    resp = await client.get(URL_USER, headers=base_headers(api_key, token))
    raise_for_resy(resp)
    resp.raise_for_status()
    return _parse_account(resp.json(), token)


async def ensure_token(
    api_key: str,
    token: str | None,
    email: str | None,
    password: str | None,
    needed_until: datetime,
) -> Account | None:
    """Return a freshly logged-in Account if the current token won't last until
    `needed_until` and credentials are available; None if the current token is fine.
    Raises LoginFailed if a login is needed but impossible or rejected."""
    if token_valid_until(token, needed_until):
        return None
    if not (email and password):
        exp = jwt_expiry(token)
        why = "missing/unparseable" if exp is None else f"expires {exp:%Y-%m-%d %H:%M} UTC"
        raise LoginFailed(
            f"RESY_AUTH_TOKEN {why}, before it's needed ({needed_until:%Y-%m-%d %H:%M %Z}), "
            "and RESY_EMAIL / RESY_PASSWORD aren't set to refresh it."
        )
    async with httpx.AsyncClient(timeout=10) as client:
        return await login(client, api_key, email, password)


def needed_until_for_drop(drop: datetime, lag_s: float) -> datetime:
    """A token must outlive the whole poll window, plus slack."""
    return drop + timedelta(seconds=lag_s) + timedelta(minutes=30)
