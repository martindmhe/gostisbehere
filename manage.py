#!/usr/bin/env python3
"""Setup helpers for the booker (the booker itself is resy_booker.py).

    python3 manage.py status            # env + token expiry + live account check
    python3 manage.py status --offline  # skip the network call
    python3 manage.py login             # log in with RESY_EMAIL/RESY_PASSWORD, show result
    python3 manage.py login --write-env # ...and save the fresh token into .env
"""
from __future__ import annotations

import argparse
import asyncio
import os
from datetime import UTC, datetime

import httpx
from dotenv import load_dotenv

from auth import Account, fetch_account, jwt_expiry, login
from errors import LoginFailed, RateLimited, TokenExpired

ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
load_dotenv(ENV_PATH)


def _env(name: str) -> str | None:
    v = os.environ.get(name)
    return None if not v or "PASTE" in v else v


def _describe_expiry(token: str | None) -> str:
    exp = jwt_expiry(token)
    if exp is None:
        return "unparseable" if token else "not set"
    left = exp - datetime.now(UTC)
    if left.total_seconds() <= 0:
        return f"EXPIRED {exp:%Y-%m-%d %H:%M} UTC"
    return f"valid until {exp:%Y-%m-%d %H:%M} UTC ({left.days}d {left.seconds // 3600}h left)"


def _print_account(acct: Account) -> None:
    name = f"{acct.first_name} {acct.last_name}".strip() or "(no name)"
    print(f"  account   : {name}")
    if not acct.payment_methods:
        print("  cards     : none on file (deposit venues will fail)")
    for m in acct.payment_methods:
        star = "  <- default" if m.get("id") == acct.default_payment_method_id else ""
        print(f"  card      : id={m.get('id')} {m.get('type', '')} {m.get('display', '')}{star}")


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


async def cmd_status(args: argparse.Namespace) -> int:
    api_key, token = _env("RESY_API_KEY"), _env("RESY_AUTH_TOKEN")
    have_creds = bool(_env("RESY_EMAIL") and _env("RESY_PASSWORD"))
    print(f"  api key   : {'set' if api_key else 'MISSING'}")
    print(f"  token     : {_describe_expiry(token)}")
    print(f"  login     : {'RESY_EMAIL + RESY_PASSWORD set (auto-refresh on)' if have_creds else 'not set (no auto-refresh)'}")
    pm = _env("RESY_PAYMENT_METHOD_ID") or _env("PAYMENT_METHOD_ID")
    print(f"  pay method: {pm or 'not set (default card used when logged in)'}")

    if args.offline or not api_key:
        return 0 if api_key else 1
    if not token:
        print("  live check: skipped, no token (run `manage.py login`)")
        return 0
    async with httpx.AsyncClient(timeout=10) as client:
        try:
            acct = await fetch_account(client, api_key, token)
        except TokenExpired as e:
            print(f"  live check: REJECTED — {e}")
            return 1
        except (RateLimited, httpx.HTTPError) as e:
            print(f"  live check: failed — {e!r}")
            return 1
    print("  live check: OK")
    _print_account(acct)
    return 0


async def cmd_login(args: argparse.Namespace) -> int:
    api_key, email, password = _env("RESY_API_KEY"), _env("RESY_EMAIL"), _env("RESY_PASSWORD")
    missing = [n for n, v in (("RESY_API_KEY", api_key), ("RESY_EMAIL", email),
                              ("RESY_PASSWORD", password)) if not v]
    if missing:
        print(f"Missing in env/.env: {', '.join(missing)}")
        return 1
    async with httpx.AsyncClient(timeout=10) as client:
        try:
            acct = await login(client, api_key, email, password)
        except (LoginFailed, RateLimited, httpx.HTTPError) as e:
            print(f"login failed: {e}")
            return 1
    print(f"  login     : OK, token {_describe_expiry(acct.token)}")
    _print_account(acct)
    if args.write_env:
        updates = {"RESY_AUTH_TOKEN": acct.token}
        if acct.default_payment_method_id and not _env("RESY_PAYMENT_METHOD_ID"):
            updates["RESY_PAYMENT_METHOD_ID"] = str(acct.default_payment_method_id)
        write_env(updates)
        print(f"  wrote     : {', '.join(updates)} -> {ENV_PATH}")
    return 0


def main() -> None:
    p = argparse.ArgumentParser(description="Resy booker setup helpers.")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status", help="Show credential/token status")
    s.add_argument("--offline", action="store_true", help="Skip the live account check")
    lg = sub.add_parser("login", help="Log in with RESY_EMAIL / RESY_PASSWORD")
    lg.add_argument("--write-env", action="store_true", help="Save the fresh token to .env")
    args = p.parse_args()
    handler = {"status": cmd_status, "login": cmd_login}[args.cmd]
    raise SystemExit(asyncio.run(handler(args)))


if __name__ == "__main__":
    main()
