#!/usr/bin/env python3
"""Setup helpers for the booker (the booker itself is resy_booker.py).

    python3 manage.py status            # env + token expiry + live account check
    python3 manage.py status --offline  # skip the network call
    python3 manage.py login             # log in with RESY_EMAIL/RESY_PASSWORD, show result
    python3 manage.py login --write-env # ...and save the fresh token into .env
    python3 manage.py venue <resy url>  # venue id, timezone, release policy + TOML snippet
    python3 manage.py venue <name>      # search by name (NYC by default; --near LAT,LONG)
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime

import httpx
from dotenv import load_dotenv

from auth import ENV_PATH, Account, fetch_account, jwt_expiry, login, write_env
from errors import LoginFailed, RateLimited, TokenExpired
from venues import NYC, Venue, get_venue, parse_resy_url, search_venues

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


def _print_venue(v: Venue, party: int | None, day: str | None) -> None:
    print(f"  venue     : {v.name} ({v.neighborhood}) — id {v.id}")
    print(f"  url       : {v.url}")
    print(f"  timezone  : {v.tz}")
    print(f"  party size: {v.min_party}–{v.max_party}")
    if v.policy_text:
        print(f"  policy    : {v.policy_text}")
    else:
        print("  policy    : no release policy stated on Resy — check the venue's site")
    if not v.allow_multiple:
        print("  note      : one reservation per person at this venue")
    if v.global_dining_access:
        print("  note      : some slots may be held for Amex Global Dining Access")

    if party and not (v.min_party <= party <= v.max_party):
        print(f"  WARNING   : seats={party} from the URL is outside {v.min_party}–{v.max_party}")
    print("\n# --- plan snippet (fill in day + times) ---")
    print(f"# {v.name} — {v.url}")
    print(f"venue_id   = {v.id}")
    print(f"party_size = {party or 2}")
    print(f'day        = "{day}"' if day else '# day      = "YYYY-MM-DD"')
    print('# times    = ["19:00", "19:30"]   # preferred, in order')
    print("\n[drop]")
    print(f'tz                  = "{v.tz}"')
    if v.release_days:
        print(f"release_days_before = {v.release_days}")
    else:
        print("# release_days_before = ?   # not stated on Resy")
    if v.release_time:
        print(f'release_time        = "{v.release_time}"')
    else:
        print('# release_time        = "HH:MM"   # not stated on Resy')


async def cmd_venue(args: argparse.Namespace) -> int:
    api_key = _env("RESY_API_KEY")
    if not api_key:
        print("Missing RESY_API_KEY")
        return 1
    query = " ".join(args.query)
    async with httpx.AsyncClient(timeout=10) as client:
        url = parse_resy_url(query)
        if url:
            venue = await get_venue(client, api_key, url.city_slug, url.venue_slug)
            if not venue:
                print(f"No venue at {url.city_slug}/{url.venue_slug}")
                return 1
            _print_venue(venue, url.seats, url.date)
            return 0
        if "resy.com" in query:
            print("That resy.com link isn't a venue page (expected /cities/<city>/venues/<name>)")
            return 1

        near = NYC
        if args.near:
            lat, lon = (float(x) for x in args.near.split(","))
            near = (lat, lon)
        hits = await search_venues(client, api_key, query, near=near)
        if not hits:
            print(f"No venues found for {query!r}")
            return 1
        if args.pick:
            choice = args.pick
        elif len(hits) == 1:
            choice = 1
        else:
            for i, h in enumerate(hits, 1):
                print(f"  {i}. {h.name} — {h.neighborhood}, {h.cuisine} (id {h.id})")
            if not sys.stdin.isatty():
                return 0
            raw = input(f"pick 1-{len(hits)} (enter to cancel): ").strip()
            if not raw.isdigit():
                return 0
            choice = int(raw)
        if not 1 <= choice <= len(hits):
            print(f"pick must be 1-{len(hits)}")
            return 1
        hit = hits[choice - 1]
        venue = await get_venue(client, api_key, hit.city_slug, hit.url_slug)
        if not venue:
            print(f"Couldn't load {hit.name}")
            return 1
        _print_venue(venue, None, None)
    return 0


def main() -> None:
    p = argparse.ArgumentParser(description="Resy booker setup helpers.")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status", help="Show credential/token status")
    s.add_argument("--offline", action="store_true", help="Skip the live account check")
    lg = sub.add_parser("login", help="Log in with RESY_EMAIL / RESY_PASSWORD")
    lg.add_argument("--write-env", action="store_true", help="Save the fresh token to .env")
    v = sub.add_parser("venue", help="Look up a venue by Resy URL or name")
    v.add_argument("query", nargs="+", help="A resy.com venue URL, or a restaurant name")
    v.add_argument("--near", metavar="LAT,LONG", help="Search near here instead of NYC")
    v.add_argument("--pick", type=int, metavar="N", help="Take the Nth search result")
    args = p.parse_args()
    handler = {"status": cmd_status, "login": cmd_login, "venue": cmd_venue}[args.cmd]
    raise SystemExit(asyncio.run(handler(args)))


if __name__ == "__main__":
    main()
