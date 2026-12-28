#!/usr/bin/env python3
"""Setup helpers for the booker (the booker itself is resy_booker.py).

python3 manage.py status            # env + token expiry + live account check
python3 manage.py status --offline  # skip the network call
python3 manage.py login             # log in with RESY_EMAIL/RESY_PASSWORD, show result
python3 manage.py login --write-env # ...and save the fresh token into .env
python3 manage.py venue <resy url>  # venue id, timezone, release policy + TOML snippet
python3 manage.py venue <name>      # search by name (NYC by default; --near LAT,LONG)
python3 manage.py plan add [url|name]  # build plans/<venue>-<day>.toml interactively
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tomllib
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv

from auth import ENV_PATH, Account, fetch_account, jwt_expiry, login, write_env
from errors import LoginFailed, RateLimited, TokenExpired
from planner import (
    drop_moment,
    nearest_slot,
    pick_sample_day,
    render_plan,
    seating_options,
)
from venues import (
    NYC,
    ResyUrl,
    Venue,
    find_open_slots,
    get_calendar,
    get_venue,
    parse_resy_url,
    search_venues,
)

load_dotenv(ENV_PATH)
PLANS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "plans")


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
        print(
            f"  card      : id={m.get('id')} {m.get('type', '')} {m.get('display', '')}{star}"
        )


async def cmd_status(args: argparse.Namespace) -> int:
    api_key, token = _env("RESY_API_KEY"), _env("RESY_AUTH_TOKEN")
    have_creds = bool(_env("RESY_EMAIL") and _env("RESY_PASSWORD"))
    print(f"  api key   : {'set' if api_key else 'MISSING'}")
    print(f"  token     : {_describe_expiry(token)}")
    print(
        f"  login     : {'RESY_EMAIL + RESY_PASSWORD set (auto-refresh on)' if have_creds else 'not set (no auto-refresh)'}"
    )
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
    api_key, email, password = (
        _env("RESY_API_KEY"),
        _env("RESY_EMAIL"),
        _env("RESY_PASSWORD"),
    )
    missing = [
        n
        for n, v in (
            ("RESY_API_KEY", api_key),
            ("RESY_EMAIL", email),
            ("RESY_PASSWORD", password),
        )
        if not v
    ]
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
    if args.push_aws:
        import boto3

        import store
        try:
            boto3.client("ssm", region_name=store.REGION).put_parameter(
                Name="/resy/auth_token", Value=acct.token, Type="SecureString", Overwrite=True)
        except _aws_errors() as e:
            print(f"AWS error: {e}")
            return 1
        print("  pushed    : /resy/auth_token (the scheduled runs use it until it expires)")
    return 0


def _print_venue_info(v: Venue) -> None:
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


def _print_venue(v: Venue, party: int | None, day: str | None) -> None:
    _print_venue_info(v)
    if party and not (v.min_party <= party <= v.max_party):
        print(
            f"  WARNING   : seats={party} from the URL is outside {v.min_party}–{v.max_party}"
        )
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


async def _resolve_venue(
    client: httpx.AsyncClient,
    api_key: str,
    query: str,
    near: str | None = None,
    pick: int | None = None,
    prompt: bool = True,
) -> tuple[Venue | None, ResyUrl | None]:
    """Resy URL or name -> Venue. For a name with several matches, asks which one
    (or lists them and returns None when prompt=False)."""
    url = parse_resy_url(query)
    if url:
        venue = await get_venue(client, api_key, url.city_slug, url.venue_slug)
        if not venue:
            print(f"No venue at {url.city_slug}/{url.venue_slug}")
        return venue, url
    if "resy.com" in query:
        print(
            "That resy.com link isn't a venue page (expected /cities/<city>/venues/<name>)"
        )
        return None, None

    where = NYC
    if near:
        lat, lon = (float(x) for x in near.split(","))
        where = (lat, lon)
    hits = await search_venues(client, api_key, query, near=where)
    if not hits:
        print(f"No venues found for {query!r}")
        return None, None
    choice = pick or (1 if len(hits) == 1 else None)
    if choice is None:
        for i, h in enumerate(hits, 1):
            print(
                f"  {i}. {h.name} — {h.neighborhood} ({h.city_slug}), {h.cuisine} (id {h.id})"
            )
        if not prompt:
            return None, None
        raw = input(f"pick 1-{len(hits)} (enter to cancel): ").strip()
        if not raw.isdigit():
            return None, None
        choice = int(raw)
    if not 1 <= choice <= len(hits):
        print(f"pick must be 1-{len(hits)}")
        return None, None
    hit = hits[choice - 1]
    venue = await get_venue(client, api_key, hit.city_slug, hit.url_slug)
    if not venue:
        print(f"Couldn't load {hit.name}")
    return venue, None


async def cmd_venue(args: argparse.Namespace) -> int:
    api_key = _env("RESY_API_KEY")
    if not api_key:
        print("Missing RESY_API_KEY")
        return 1
    async with httpx.AsyncClient(timeout=10) as client:
        venue, url = await _resolve_venue(
            client,
            api_key,
            " ".join(args.query),
            args.near,
            args.pick,
            prompt=sys.stdin.isatty(),
        )
    if not venue:
        return 1 if args.pick or url else 0
    _print_venue(venue, url.seats if url else None, url.date if url else None)
    return 0


# ── plan add ─────────────────────────────────────────────────────────────────


def _ask(prompt: str, default: object = None, parse=str, check=None):
    """Prompt until `parse` accepts the answer and `check` (returns an error or None) passes."""
    suffix = f" [{default}]" if default not in (None, "") else ""
    while True:
        raw = input(f"{prompt}{suffix}: ").strip()
        if not raw and default not in (None, ""):
            raw = str(default)
        if not raw:
            print("  required")
            continue
        try:
            value = parse(raw)
        except ValueError as e:
            print(f"  {e}")
            continue
        err = check(value) if check else None
        if err:
            print(f"  {err}")
            continue
        return value


def _yes(prompt: str, default: bool) -> bool:
    raw = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not raw else raw.startswith("y")


def _parse_hhmm(raw: str) -> str:
    h, sep, m = raw.partition(":")
    if not (sep and h.isdigit() and m.isdigit() and int(h) < 24 and int(m) < 60):
        raise ValueError("use 24h HH:MM, e.g. 19:30")
    return f"{int(h):02d}:{int(m):02d}"


def _parse_times(raw: str) -> list[str]:
    times = [_parse_hhmm(t.strip()) for t in raw.split(",") if t.strip()]
    if not times:
        raise ValueError("give at least one time")
    return times


async def cmd_plan_add(args: argparse.Namespace) -> int:
    api_key = _env("RESY_API_KEY")
    if not api_key:
        print("Missing RESY_API_KEY")
        return 1
    async with httpx.AsyncClient(timeout=10) as client:
        # 1. venue
        query = (
            " ".join(args.query) if args.query else _ask("Resy URL or restaurant name")
        )
        venue, url = await _resolve_venue(client, api_key, query, args.near, args.pick)
        if not venue:
            return 1
        _print_venue_info(venue)
        today = datetime.now(ZoneInfo(venue.tz)).date()

        # 2. day + party
        print()
        day = _ask(
            "Day to dine (YYYY-MM-DD)",
            url.date if url else None,
            date.fromisoformat,
            lambda d: None if d > today else f"must be after today ({today})",
        )
        party = _ask(
            "Party size",
            (url.seats if url else None) or 2,
            int,
            lambda n: (
                None
                if venue.min_party <= n <= venue.max_party
                else f"{venue.name} takes {venue.min_party}–{venue.max_party}"
            ),
        )

        # 3. what's bookable now, and an open day to learn seating from
        cal = await get_calendar(
            client, api_key, venue.id, party, today, today + timedelta(days=120)
        )
        horizon = (cal.last_day - today).days if cal.last_day else None
        if cal.last_day:
            print(f"  bookable now through {cal.last_day} ({horizon} days out)")
        target_status = cal.status.get(day.isoformat())
        if target_status == "available":
            print(
                f"  NOTE: {day} has open slots right now — you could just book it on resy.com."
            )
        elif target_status:
            print(f"  NOTE: {day} is already released ({target_status}).")

        sample = pick_sample_day(cal.available_days(), day)
        options = []
        if sample:
            options = seating_options(
                await find_open_slots(client, api_key, venue.id, sample, party)
            )
            same = (
                "same weekday"
                if date.fromisoformat(sample).weekday() == day.weekday()
                else "different weekday"
            )
            print(f"  sampled seating from {sample} ({same})")
    # network done; the rest is questions

    # 4. seating
    option = None
    print()
    if not options:
        print("  No open days to sample seating from — the plan will take any seating.")
    else:
        print("Seating seen:")
        print("  0. any seating")
        for i, o in enumerate(options, 1):
            print(f"  {i}. {o.describe()}")
        print("  (the sample shows only slots still open, so a seating can be missing)")
        n = _ask(
            "Pick seating",
            0,
            int,
            lambda n: None if 0 <= n <= len(options) else f"pick 0-{len(options)}",
        )
        option = options[n - 1] if n else None

    # 5. times
    times = _ask(
        "Preferred times, best first (HH:MM, comma-separated)", None, _parse_times
    )
    tolerance = _ask(
        "Tolerance in minutes (+/- around each time)",
        30,
        int,
        lambda n: None if 0 <= n <= 180 else "0-180",
    )
    if option:
        for t in times:
            if not nearest_slot(option, t, tolerance):
                print(
                    f"  note: no open {option.seating} slot within ±{tolerance}m of {t} on "
                    f"{sample} (may just be booked up)"
                )

    # 6. drop rule
    print()
    if venue.release_days:
        print(
            f"  from the venue's policy: {venue.release_days} days before at {venue.release_time or '?'}"
        )
    elif horizon is not None:
        print(
            f"  from the calendar: bookable {horizon} days out (or {horizon + 1}, if today's "
            "drop hasn't happened yet)"
        )
    days_before = _ask(
        "Released how many days before the dining day",
        venue.release_days or horizon,
        int,
        lambda n: None if 0 <= n <= 365 else "0-365",
    )
    release_time = _ask(
        f"Release time, 24h {venue.tz}", venue.release_time, _parse_hhmm
    )
    drop = drop_moment(day, days_before, release_time, venue.tz)
    left = drop - datetime.now(ZoneInfo(venue.tz))
    if left.total_seconds() <= 0:
        print(f"  WARNING: that drop ({drop:%a %Y-%m-%d %H:%M %Z}) has already passed.")
        if not _yes("Write the plan anyway?", False):
            return 1
    else:
        print(
            f"  drop: {drop:%a %Y-%m-%d %H:%M %Z} (in {left.days}d {left.seconds // 3600}h)"
        )

    # 7. write
    requires_payment = bool(option.paid) if option else any(o.paid for o in options)
    text = render_plan(
        venue,
        day,
        party,
        times,
        tolerance,
        option,
        sample,
        days_before,
        release_time,
        requires_payment,
    )
    os.makedirs(PLANS_DIR, exist_ok=True)
    path = os.path.join(PLANS_DIR, f"{venue.url_slug}-{day.isoformat()}.toml")
    print("\n" + text)
    if os.path.exists(path) and not _yes(
        f"{os.path.relpath(path)} exists. Overwrite?", False
    ):
        return 1
    with open(path, "w") as f:
        f.write(text)
    print(f"wrote {os.path.relpath(path)}")
    if args.publish:
        return _publish_text(_plan_id_from_path(path), text, args.force)
    print(
        f"publish: python3 manage.py plan publish {os.path.relpath(path)}   "
        f"(or run it yourself: python3 resy_booker.py {os.path.relpath(path)})"
    )
    return 0


# ── plans in AWS (store.py; boto3 imported lazily so other commands don't need it) ──

def _plan_id_from_path(path: str) -> str:
    from store import plan_id_for
    stem = os.path.splitext(os.path.basename(path))[0]
    return plan_id_for(stem, "").rstrip("-")


def _venue_name_from(text: str, spec: dict) -> str:
    first = text.splitlines()[0] if text else ""
    if first.startswith("# ") and " — " in first:
        return first[2:].split(" — ")[0].strip()
    return f"venue {spec.get('venue_id')}"


def _aws_errors():
    from botocore.exceptions import BotoCoreError, ClientError
    return (BotoCoreError, ClientError)


def _publish_text(plan_id: str, text: str, force: bool) -> int:
    import store
    from cli import config_from_spec, plan_drop

    try:
        spec = tomllib.loads(text)
        config_from_spec(spec)  # same validation the booker runs (e.g. direct-mode pieces)
    except (tomllib.TOMLDecodeError, SystemExit) as e:
        print(f"plan is invalid: {e}")
        return 1
    drop = plan_drop(spec)
    try:
        fire = store.publish(plan_id, text, _venue_name_from(text, spec), drop, force=force)
    except ValueError as e:
        print(e)
        return 1
    except _aws_errors() as e:
        print(f"AWS error: {e}  (deployed yet? ./aws/deploy.sh)")
        return 1
    print(f"published {plan_id}")
    print(f"  drop : {drop:%a %Y-%m-%d %H:%M %Z}")
    print(f"  runs : {fire:%a %Y-%m-%d %H:%M %Z} (Lambda starts, waits for the drop)")
    return 0


async def cmd_plan_publish(args: argparse.Namespace) -> int:
    with open(args.file) as f:
        text = f.read()
    return _publish_text(_plan_id_from_path(args.file), text, args.force)


async def cmd_plan_list(args: argparse.Namespace) -> int:
    import store
    try:
        plans = store.list_plans()
    except _aws_errors() as e:
        print(f"AWS error: {e}")
        return 1
    if not plans:
        print("no plans published")
    for p in plans:
        result = json.loads(p.get("result") or "{}")
        detail = (f"reservation {result['reservation_id']} @ {result.get('slot')}"
                  if result.get("reservation_id") else (result.get("error") or "")[:70])
        print(f"  {p['plan_id']:<30} {p.get('venue_name', ''):<16} "
              f"drop {store.local_drop(p):%a %Y-%m-%d %H:%M %Z}  {p.get('status', ''):<9} {detail}")
    return 0


async def cmd_plan_cancel(args: argparse.Namespace) -> int:
    import store
    plan = store.get_plan(args.plan_id)
    if not plan:
        print(f"no plan {args.plan_id}")
        return 1
    store.cancel(args.plan_id)
    now = store.get_plan(args.plan_id) or {}
    print(f"{args.plan_id}: schedule deleted, status {now.get('status')}")
    return 0


async def cmd_plan_test(args: argparse.Namespace) -> int:
    """Invoke the deployed Lambda right now as a dry run (find -> details, no /book)."""
    import base64

    import boto3
    from botocore.config import Config as BotoConfig

    import store
    if not store.get_plan(args.plan_id):
        print(f"no plan {args.plan_id} — publish it first")
        return 1
    lam = boto3.client("lambda", region_name=store.REGION,
                       config=BotoConfig(read_timeout=900, retries={"max_attempts": 0}))
    event = {"action": "book", "plan_id": args.plan_id, "test": True}
    if args.day:
        event["day"] = args.day
    print(f"invoking {store.FUNCTION} (dry run{' on ' + args.day if args.day else ''})…")
    resp = lam.invoke(FunctionName=store.FUNCTION, InvocationType="RequestResponse",
                      LogType="Tail", Payload=json.dumps(event).encode())
    log_tail = base64.b64decode(resp.get("LogResult", "")).decode(errors="replace")
    out = json.loads(resp["Payload"].read() or b"{}")
    print("--- log tail ---\n" + log_tail.rstrip())
    print("--- result ---\n" + json.dumps(out, indent=2, default=str))
    if resp.get("FunctionError"):
        return 1
    return 0 if out.get("ok") else 1


async def cmd_plan_logs(args: argparse.Namespace) -> int:
    import boto3

    import store
    plan = store.get_plan(args.plan_id)
    if not plan:
        print(f"no plan {args.plan_id}")
        return 1
    stream = json.loads(plan.get("result") or "{}").get("log_stream")
    if not stream:
        print(f"{args.plan_id} hasn't run yet (status {plan.get('status')})")
        return 1
    logs = boto3.client("logs", region_name=store.REGION)
    events = logs.get_log_events(logGroupName=f"/aws/lambda/{store.FUNCTION}",
                                 logStreamName=stream, startFromHead=True)["events"]
    for e in events:
        print(e["message"].rstrip())
    return 0


def main() -> None:
    p = argparse.ArgumentParser(description="Resy booker setup helpers.")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status", help="Show credential/token status")
    s.add_argument("--offline", action="store_true", help="Skip the live account check")
    lg = sub.add_parser("login", help="Log in with RESY_EMAIL / RESY_PASSWORD")
    lg.add_argument(
        "--write-env", action="store_true", help="Save the fresh token to .env"
    )
    lg.add_argument("--push-aws", action="store_true",
                    help="Store the fresh token in SSM for the scheduled Lambda runs")
    v = sub.add_parser("venue", help="Look up a venue by Resy URL or name")
    v.add_argument(
        "query", nargs="+", help="A resy.com venue URL, or a restaurant name"
    )
    v.add_argument("--near", metavar="LAT,LONG", help="Search near here instead of NYC")
    v.add_argument("--pick", type=int, metavar="N", help="Take the Nth search result")
    plan = sub.add_parser("plan", help="Reservation plans")
    plan_sub = plan.add_subparsers(dest="plan_cmd", required=True)
    add = plan_sub.add_parser("add", help="Build a plan file interactively")
    add.add_argument(
        "query", nargs="*", help="Resy URL or restaurant name (else prompted)"
    )
    add.add_argument(
        "--near", metavar="LAT,LONG", help="Search near here instead of NYC"
    )
    add.add_argument("--pick", type=int, metavar="N", help="Take the Nth search result")
    add.add_argument("--publish", action="store_true", help="Publish to AWS when done")
    add.add_argument("--force", action="store_true", help="With --publish: replace an active plan")
    pub = plan_sub.add_parser("publish", help="Publish a plan file to AWS (schedules it)")
    pub.add_argument("file")
    pub.add_argument("--force", action="store_true", help="Replace an active/booked plan")
    plan_sub.add_parser("list", help="Published plans and their results")
    for name, help_text in (("cancel", "Delete a plan's schedule"),
                            ("logs", "Show the Lambda log of a plan's run")):
        c = plan_sub.add_parser(name, help=help_text)
        c.add_argument("plan_id")
    t = plan_sub.add_parser("test", help="Dry-run a published plan on AWS right now")
    t.add_argument("plan_id")
    t.add_argument("--day", help="Use this (open) day instead of the plan's, YYYY-MM-DD")
    args = p.parse_args()
    if args.cmd == "plan":
        handler = {"add": cmd_plan_add, "publish": cmd_plan_publish, "list": cmd_plan_list,
                   "cancel": cmd_plan_cancel, "test": cmd_plan_test,
                   "logs": cmd_plan_logs}[args.plan_cmd]
    else:
        handler = {"status": cmd_status, "login": cmd_login, "venue": cmd_venue}[args.cmd]
    try:
        raise SystemExit(asyncio.run(handler(args)))
    except (EOFError, KeyboardInterrupt):
        print("\ncancelled")
        raise SystemExit(130)


if __name__ == "__main__":
    main()
