"""Plans in AWS: a DynamoDB row per plan + a one-off EventBridge Scheduler schedule that
invokes the booker Lambda shortly before the drop. Used by manage.py (your laptop, your
AWS CLI credentials) and by lambda_handler.py (the function's role).

Names are fixed conventions shared with aws/deploy.sh; override via env if needed.
"""
from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import ClientError

REGION = os.environ.get("RESY_AWS_REGION", "us-east-1")
TABLE = os.environ.get("RESY_PLANS_TABLE", "resy-plans")
FUNCTION = os.environ.get("RESY_FUNCTION", "resy-booker")
SCHEDULE_GROUP = os.environ.get("RESY_SCHEDULE_GROUP", "resy")
SCHEDULER_ROLE = os.environ.get("RESY_SCHEDULER_ROLE", "ResySchedulerRole")
LEAD_MIN = 10  # the Lambda starts this long before the drop (its limit is 15 min)

# pending -> running -> booked | failed;  pending -> cancelled | missed
ACTIVE = {"pending", "running"}


def _table():
    return boto3.resource("dynamodb", region_name=REGION).Table(TABLE)


def _scheduler():
    return boto3.client("scheduler", region_name=REGION)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def plan_id_for(venue_slug: str, day: str) -> str:
    return re.sub(r"[^a-z0-9-]", "-", f"{venue_slug}-{day}".lower())[:56]


def schedule_name(plan_id: str) -> str:
    return f"plan-{plan_id}"  # Scheduler names: <= 64 chars, [0-9a-zA-Z-_.]


# ── reads ────────────────────────────────────────────────────────────────────

def get_plan(plan_id: str) -> dict | None:
    return _table().get_item(Key={"plan_id": plan_id}).get("Item")


def list_plans() -> list[dict]:
    table, items, kwargs = _table(), [], {}
    while True:
        page = table.scan(**kwargs)
        items += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    return sorted(items, key=lambda p: p.get("drop_at", ""))


def schedule_exists(plan_id: str) -> bool:
    try:
        _scheduler().get_schedule(Name=schedule_name(plan_id), GroupName=SCHEDULE_GROUP)
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceNotFoundException":
            return False
        raise


# ── writes from your laptop ──────────────────────────────────────────────────

def publish(plan_id: str, plan_toml: str, venue_name: str, drop: datetime,
            *, force: bool = False) -> datetime:
    """Save the plan and (re)create its schedule. Returns when the Lambda will fire."""
    existing = get_plan(plan_id)
    if existing and existing.get("status") in ACTIVE | {"booked"} and not force:
        raise ValueError(f"{plan_id} is already {existing['status']} (use --force to replace)")
    fire = drop - timedelta(minutes=LEAD_MIN)
    if fire <= datetime.now(drop.tzinfo):
        raise ValueError(f"too late to schedule: the run would start at {fire:%Y-%m-%d %H:%M %Z}")

    sts = boto3.client("sts", region_name=REGION)
    account = sts.get_caller_identity()["Account"]
    fn_arn = boto3.client("lambda", region_name=REGION).get_function(
        FunctionName=FUNCTION)["Configuration"]["FunctionArn"]
    role_arn = f"arn:aws:iam::{account}:role/{SCHEDULER_ROLE}"

    _table().put_item(Item={
        "plan_id": plan_id,
        "plan_toml": plan_toml,
        "venue_name": venue_name,
        "drop_at": drop.astimezone(UTC).isoformat(),
        "drop_tz": str(drop.tzinfo),
        "fire_at": fire.astimezone(UTC).isoformat(),
        "status": "pending",
        "created_at": _now(),
        "updated_at": _now(),
    })

    sched = _scheduler()
    try:
        sched.delete_schedule(Name=schedule_name(plan_id), GroupName=SCHEDULE_GROUP)
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
    sched.create_schedule(
        Name=schedule_name(plan_id),
        GroupName=SCHEDULE_GROUP,
        ScheduleExpression=f"at({fire.strftime('%Y-%m-%dT%H:%M:%S')})",
        ScheduleExpressionTimezone=str(drop.tzinfo),
        FlexibleTimeWindow={"Mode": "OFF"},
        ActionAfterCompletion="DELETE",
        Target={
            "Arn": fn_arn,
            "RoleArn": role_arn,
            "Input": json.dumps({"action": "book", "plan_id": plan_id}),
            # Never re-fire a booking run: a retry after a partial success could double-book.
            "RetryPolicy": {"MaximumRetryAttempts": 0},
        },
    )
    return fire


def cancel(plan_id: str) -> None:
    try:
        _scheduler().delete_schedule(Name=schedule_name(plan_id), GroupName=SCHEDULE_GROUP)
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
    set_status(plan_id, "cancelled", only_if={"pending"})


# ── writes from the Lambda ───────────────────────────────────────────────────

def claim(plan_id: str) -> bool:
    """pending -> running, atomically. False if it was already claimed/cancelled."""
    try:
        _table().update_item(
            Key={"plan_id": plan_id},
            UpdateExpression="SET #s = :running, updated_at = :t",
            ConditionExpression="#s = :pending",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":running": "running", ":pending": "pending", ":t": _now()},
        )
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def set_status(plan_id: str, status: str, result: dict | None = None,
               only_if: set[str] | None = None) -> bool:
    names = {"#s": "status"}
    values: dict = {":s": status, ":t": _now()}
    expr = "SET #s = :s, updated_at = :t"
    if result is not None:
        expr += ", #r = :r"
        names["#r"] = "result"
        values[":r"] = json.dumps(result, default=str)
    kwargs = {}
    if only_if:
        keys = []
        for i, st in enumerate(sorted(only_if)):
            values[f":c{i}"] = st
            keys.append(f":c{i}")
        kwargs["ConditionExpression"] = f"#s IN ({', '.join(keys)})"
    try:
        _table().update_item(Key={"plan_id": plan_id}, UpdateExpression=expr,
                             ExpressionAttributeNames=names, ExpressionAttributeValues=values,
                             **kwargs)
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def local_drop(plan: dict) -> datetime:
    return datetime.fromisoformat(plan["drop_at"]).astimezone(ZoneInfo(plan.get("drop_tz") or "UTC"))
