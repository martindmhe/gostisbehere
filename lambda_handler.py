"""AWS Lambda entry point (resy-booker). Events:

    {"action": "book", "plan_id": "..."}                       # from the plan's schedule
    {"action": "book", "plan_id": "...", "test": true,         # manage.py plan test:
     "day": "YYYY-MM-DD"}                                       #   dry run right now
    {"action": "health"}                                       # daily schedule

Secrets come from SSM: /resy/api_key, /resy/email, /resy/password, and optionally
/resy/auth_token (a cached token: used when it outlives the drop, so a run doesn't depend
on logging in from an AWS address; refreshed in SSM whenever a login succeeds). The
payment method is the plan's payment_method_id if set, else the account's default card.
"""
from __future__ import annotations

import asyncio
import os
import tomllib
from datetime import UTC, datetime, timedelta

import boto3

import store
from auth import ensure_token, jwt_expiry
from cli import config_from_spec, prepare
from resy_booker import run

PREFIX = os.environ.get("RESY_SECRETS_PREFIX", "/resy/")
SECRETS = {"RESY_API_KEY": "api_key", "RESY_EMAIL": "email", "RESY_PASSWORD": "password"}
OPTIONAL = {"RESY_AUTH_TOKEN": "auth_token"}
TOKEN_WARN_DAYS = 7


def _load_secrets() -> list[str]:
    """Export the SSM secrets as env vars; return the required names that are missing."""
    names = [PREFIX + n for n in (*SECRETS.values(), *OPTIONAL.values())]
    resp = boto3.client("ssm", region_name=store.REGION).get_parameters(
        Names=names, WithDecryption=True)
    got = {p["Name"].removeprefix(PREFIX): p["Value"] for p in resp["Parameters"]}
    for env, name in (*SECRETS.items(), *OPTIONAL.items()):
        if name in got:
            os.environ[env] = got[name]
    # Never let a stale card id from the environment override the account's own cards.
    os.environ.pop("RESY_PAYMENT_METHOD_ID", None)
    os.environ.pop("PAYMENT_METHOD_ID", None)
    return [PREFIX + n for n in SECRETS.values() if n not in got]


def _save_token_if_new(token: str | None) -> None:
    """After a successful login, cache the fresh token for later runs (best effort)."""
    if token and token != os.environ.get("RESY_AUTH_TOKEN"):
        try:
            boto3.client("ssm", region_name=store.REGION).put_parameter(
                Name=PREFIX + "auth_token", Value=token, Type="SecureString", Overwrite=True)
            os.environ["RESY_AUTH_TOKEN"] = token
            print(f"[auth] cached the new token in SSM (valid until {jwt_expiry(token):%Y-%m-%d})")
        except Exception as e:  # noqa: BLE001 — caching is an optimization
            print(f"[auth] couldn't cache the new token in SSM: {e!r}")


def _notify(subject: str, message: str) -> None:
    arn = os.environ.get("RESY_NOTIFY_TOPIC_ARN")
    if not arn:
        print("[notify] RESY_NOTIFY_TOPIC_ARN not set — skipping")
        return
    boto3.client("sns", region_name=store.REGION).publish(
        TopicArn=arn, Subject=subject[:100], Message=message)


def _book(event: dict, context) -> dict:
    plan_id = event["plan_id"]
    test = bool(event.get("test"))
    print(f"[plan] {plan_id}{' (TEST: dry run now)' if test else ''}")
    plan = store.get_plan(plan_id)
    if not plan:
        return {"ok": False, "error": f"no plan {plan_id}"}
    if not test and not store.claim(plan_id):
        print(f"[plan] status is {plan.get('status')!r}, not pending — not running it")
        return {"ok": False, "error": f"plan is {plan.get('status')}"}

    spec = tomllib.loads(plan["plan_toml"])
    if event.get("day"):
        spec["day"] = event["day"]
    label = f"{plan.get('venue_name', plan_id)} on {spec.get('day')}"
    result: dict = {"log_stream": getattr(context, "log_stream_name", None)}
    try:
        missing = _load_secrets()
        if missing:
            raise SystemExit(f"missing SSM parameters: {', '.join(missing)}")
        cfg = config_from_spec(spec, dry_run=test, now=test)
        prepare(cfg)
        _save_token_if_new(cfg.auth_token)
        outcome = asyncio.run(run(cfg)) or {}
        result.update(outcome)
        ok = outcome.get("outcome") in ("booked", "dry_run")
    except SystemExit as e:  # prepare()/config raise SystemExit with a readable reason
        ok, result["error"] = False, str(e)
    except Exception as e:  # noqa: BLE001 — record every failure on the plan
        ok, result["error"] = False, f"{type(e).__name__}: {e}"
    print(f"[plan] result: {result}")

    if test:
        verdict = "chain OK" if ok else "FAILED"
        _notify(f"[TEST] Resy {verdict}: {label}", _describe(label, result))
        return {"ok": ok, "test": True, **result}

    status = "booked" if ok else "failed"
    store.set_status(plan_id, status, result)
    headline = f"BOOKED {label} at {result.get('slot')}" if ok else f"FAILED {label}"
    _notify(f"Resy: {headline}", _describe(label, result))
    return {"ok": ok, "status": status, **result}


def _describe(label: str, result: dict) -> str:
    lines = [label, ""]
    for key in ("outcome", "slot", "reservation_id", "payment_required", "total_due", "error",
                "log_stream"):
        if result.get(key) not in (None, ""):
            lines.append(f"{key}: {result[key]}")
    return "\n".join(lines)


def _health(event: dict, context) -> dict:
    problems: list[str] = []
    notes: list[str] = []
    now = datetime.now(UTC)
    plans = store.list_plans()
    pending = [p for p in plans if p.get("status") == "pending"
               and datetime.fromisoformat(p["drop_at"]) >= now]

    missing = _load_secrets()
    if missing:
        problems.append(f"missing SSM parameters: {', '.join(missing)}")
    else:
        # The token must outlive every pending drop; otherwise try a login now, days
        # ahead, instead of discovering the problem minutes before a drop.
        latest = max((datetime.fromisoformat(p["drop_at"]) for p in pending), default=now)
        needed = max(latest, now) + timedelta(hours=1)
        try:
            account, refreshed = asyncio.run(ensure_token(
                os.environ["RESY_API_KEY"], os.environ.get("RESY_AUTH_TOKEN"),
                os.environ["RESY_EMAIL"], os.environ["RESY_PASSWORD"], needed))
            if refreshed:
                _save_token_if_new(account.token)
            exp = account.expires
            if exp and exp - now < timedelta(days=TOKEN_WARN_DAYS):
                problems.append(f"token expires {exp:%Y-%m-%d} — run `manage.py login --push-aws`")
            elif exp:
                notes.append(f"token valid until {exp:%Y-%m-%d}")
        except Exception as e:  # noqa: BLE001
            problems.append(f"no usable token: {e} — run `manage.py login --push-aws`")

    upcoming = []
    for p in plans:
        pid, status = p["plan_id"], p.get("status")
        drop = datetime.fromisoformat(p["drop_at"])
        if status == "pending" and drop < now:
            store.set_status(pid, "missed", only_if={"pending"})
            problems.append(f"{pid}: drop {store.local_drop(p):%Y-%m-%d %H:%M %Z} passed "
                            "without a run — marked missed")
        elif status == "pending":
            upcoming.append(f"{pid}: drop {store.local_drop(p):%a %Y-%m-%d %H:%M %Z}")
            if not store.schedule_exists(pid):
                problems.append(f"{pid}: pending but its schedule is gone — republish it")
        elif status == "running" and datetime.fromisoformat(p["updated_at"]) < now - timedelta(minutes=30):
            problems.append(f"{pid}: stuck in 'running' — check `manage.py plan logs {pid}`")

    print(f"[health] problems={problems} notes={notes} upcoming={upcoming}")
    if problems or event.get("always_notify"):
        body = "\n".join(["Problems:", *problems] if problems else ["All good."])
        body += "\n\n" + "\n".join(notes)
        body += "\n\nUpcoming drops:\n" + ("\n".join(upcoming) or "none")
        _notify(f"Resy health: {len(problems)} problem(s)" if problems else "Resy health: OK", body)
    return {"ok": not problems, "problems": problems, "notes": notes, "upcoming": upcoming}


def handler(event: dict, context) -> dict:
    action = event.get("action")
    if action == "book":
        return _book(event, context)
    if action == "health":
        return _health(event, context)
    return {"ok": False, "error": f"unknown action {action!r}"}
