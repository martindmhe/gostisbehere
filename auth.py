from __future__ import annotations

import asyncio
import base64
import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx

from client import BASE, raise_for_resy
from errors import LoginFailed, RateLimited, TokenExpired

# UNVERIFIED against a DevTools capture (shape taken from the web app's login flow):
URL_LOGIN = (
    f"{BASE}/3/auth/password"  # POST, form-encoded: email, password -> {token, ...}
)
URL_USER = f"{BASE}/2/user"  # GET, authed -> profile + payment_methods

LOGIN_ATTEMPTS = 3

ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")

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


def in_ci() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


def write_env(updates: dict[str, str], path: str | None = None) -> None:
    """Set KEY=value lines in .env in place, keeping comments and other keys."""
    path = path or ENV_PATH
    lines: list[str] = []
    if os.path.exists(path):
        with open(path) as f:
            lines = f.read().splitlines()
    pending = dict(updates)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if not line.lstrip().startswith("#") and key in pending:
            lines[i] = f"{key}={pending.pop(key)}"
    lines += [f"{k}={v}" for k, v in pending.items()]
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")


def mask_in_ci(secret: str) -> None:
    """GitHub Actions only masks values stored as secrets. A token minted at runtime
    isn't one, so register it explicitly before anything could print it."""
    if secret and in_ci():
        print(f"::add-mask::{secret}")


# ── account / login (network) ────────────────────────────────────────────────


@dataclass
class Account:
    token: str | None = None
    first_name: str = ""
    last_name: str = ""
    payment_methods: list[dict] = field(default_factory=list)
    default_payment_method_id: int | None = None
    verified: bool = True  # False: token used without a successful live check

    def card_ids(self) -> set[int]:
        return {int(m["id"]) for m in self.payment_methods if m.get("id")}

    def cards_summary(self) -> str:
        """Last-4s only — safe for public CI logs."""
        return (
            ", ".join(f"…{m.get('display', '?')}" for m in self.payment_methods)
            or "none"
        )

    @property
    def expires(self) -> datetime | None:
        return jwt_expiry(self.token)


def _parse_account(payload: dict, token: str | None) -> Account:
    methods = payload.get("payment_methods") or []
    default = next((m.get("id") for m in methods if m.get("is_default")), None)
    if default is None:
        default = payload.get("payment_method_id") or (
            methods[0].get("id") if methods else None
        )
    return Account(
        token=token,
        first_name=payload.get("first_name") or "",
        last_name=payload.get("last_name") or "",
        payment_methods=methods,
        default_payment_method_id=int(default) if default else None,
    )


async def login(
    client: httpx.AsyncClient, api_key: str, email: str, password: str
) -> Account:
    # Resy's login has returned a one-off 500 (seen 2026-12-27 from Lambda; the next call
    # worked), so retry server errors briefly. A wrong password is a 419: never retried.
    for attempt in range(LOGIN_ATTEMPTS):
        resp = await client.post(
            URL_LOGIN,
            headers=base_headers(api_key),
            data={"email": email, "password": password},
        )
        if resp.status_code < 500 or attempt == LOGIN_ATTEMPTS - 1:
            break
        print(f"[auth] login HTTP {resp.status_code}, retrying ({attempt + 1}/{LOGIN_ATTEMPTS - 1})")
        await asyncio.sleep(2 * (attempt + 1))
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
    """Live auth check: raises TokenExpired if Resy rejects the token."""
    resp = await client.get(URL_USER, headers=base_headers(api_key, token))
    if resp.status_code == 419:  # Resy's own auth-failure code
        raise TokenExpired(f"419 from {resp.url}: {resp.text[:200]}")
    raise_for_resy(resp)
    resp.raise_for_status()
    return _parse_account(resp.json(), token)


async def ensure_token(
    api_key: str,
    token: str | None,
    email: str | None,
    password: str | None,
    needed_until: datetime,
) -> tuple[Account, bool]:
    """Get a working token before the run. Returns (account, refreshed).

    A cached token that lasts until `needed_until` is checked with one throwaway
    /2/user call; if Resy rejects it, or it's missing/expiring, log in instead.
    Raises LoginFailed if a login is needed but impossible or rejected."""
    async with httpx.AsyncClient(timeout=10) as client:
        if token_valid_until(token, needed_until):
            try:
                return await fetch_account(client, api_key, token), False
            except TokenExpired:
                print("[auth] cached token rejected by Resy — logging in")
                reason = "was rejected by Resy"
            except (RateLimited, httpx.HTTPError) as e:
                # Unconfirmed, but valid by its own expiry: don't fail the run on a
                # flaky probe. The pre-drop warm-up re-checks auth anyway.
                print(
                    f"[auth] couldn't verify cached token ({e!r}) — using it unverified"
                )
                return Account(token=token, verified=False), False
        else:
            exp = jwt_expiry(token)
            reason = (
                "is missing/unparseable"
                if exp is None
                else f"expires {exp:%Y-%m-%d %H:%M} UTC, before {needed_until:%Y-%m-%d %H:%M %Z}"
            )
        if not (email and password):
            raise LoginFailed(
                f"RESY_AUTH_TOKEN {reason}, and RESY_EMAIL / RESY_PASSWORD aren't set to log in."
            )
        return await login(client, api_key, email, password), True


def needed_until_for_drop(drop: datetime, lag_s: float) -> datetime:
    """A token must outlive the whole poll window, plus slack."""
    return drop + timedelta(seconds=lag_s) + timedelta(minutes=30)
