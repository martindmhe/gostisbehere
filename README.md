# gostisbehere
wrath ayce.

An automated resy.com reservations bot, for restaurant reservations that drop at set times and fill quickly.

Originally built for and used to grab a reservation at Carbone NYC:

<img width="400" height="400" alt="carbone" src="https://github.com/user-attachments/assets/63c35e57-91ed-4a9b-8e3f-1c26e8f75959" />

> Automating Resy is against their terms of service and can get an account flagged.
> This is for booking your own table, at your own risk.

---

## Contents

- [How it works](#how-it-works)
- [Architecture](#architecture)
- [AWS in 2 minutes](#aws-in-2-minutes)
- [Setup](#setup)
- [Everyday use](#everyday-use)
- [Plan files](#plan-files)
- [What happens on drop day](#what-happens-on-drop-day)
- [Checking on runs](#checking-on-runs)
- [When to redeploy](#when-to-redeploy)
- [Safety](#safety)
- [Running by hand](#running-by-hand)
- [Repo layout](#repo-layout)
- [Troubleshooting](#troubleshooting)

---

## How it works

You describe the reservation you want once, as a **plan**: venue, day, party size,
preferred times, seating, and when the venue releases that day. The plan is stored in
AWS with an alarm set for 10 minutes before the drop. At that point AWS starts the
booker. It logs in, syncs its clock to Resy's, waits for the exact second, and books
the first matching slot. You get an email with the result.

The booker talks to Resy's own web API in three steps:

1. **find** (`/4/find`): poll for open slots on the day and pick the best match for your
   times and seating.
2. **details** (`/3/details`): swap that slot's token for a short-lived booking token.
3. **book** (`/3/book`): confirm the reservation, with a card if the venue takes a deposit.

**Direct mode** skips step 1. If the plan carries the slot's template IDs (`config_id`,
`mid_field`, `time`, `seating`), the booker builds the slot token itself and polls step 2
directly. That saves a round trip, but it pins one exact time and the IDs differ by
weekday. Find mode is the default.

---

## Architecture

```
YOUR LAPTOP                                   AWS (us-east-1)
───────────                                   ───────────────
./aws/deploy.sh ──secrets─────────────────▶   SSM  /resy/api_key, email, password
                ──code zip────────────────▶   Lambda  resy-booker
                ──creates─────────────────▶   DynamoDB table, SNS topic, IAM roles,
                                              daily "health" schedule

manage.py plan publish x.toml
                ──row (status=pending)────▶   DynamoDB  resy-plans
                ──one-off alarm───────────▶   Scheduler "plan-x"  at drop − 10 min

                                   at drop − 10 min:
                                   Scheduler ──starts──▶ Lambda
                                   Lambda: claim the row (pending → running)
                                           read secrets from SSM
                                           cached token, or log in → save token
                                           booker: clock sync → sleep → poll → book
                                           row → booked / failed, with the result
                                           SNS ──▶ your email
                                           print() output ──▶ CloudWatch Logs

manage.py plan list / logs   ◀──reads──   DynamoDB / CloudWatch
```

Every day at 09:00 New York time, the same function also runs a **health check**. It
makes sure a working token will last past every pending drop (logging in if not), marks
plans whose drop passed without a run as `missed`, and confirms every pending plan
still has its alarm. It emails you only when something is wrong.

No server runs between drops. Each run ends by itself and each plan's alarm deletes
itself after firing, so there is nothing to tear down.

---

## AWS in 2 minutes

Everything lives in one AWS account, in region **us-east-1**. Your laptop talks to AWS
with the credentials the AWS CLI stored in `~/.aws/`.

| Service | What it is | Used for |
|---|---|---|
| **SSM Parameter Store** | encrypted key/value settings | the secrets: `/resy/api_key`, `/resy/email`, `/resy/password`, plus `/resy/auth_token` (a cached login token) |
| **DynamoDB** | a key/value database | table `resy-plans`: one row per plan (its TOML, drop time, status, result) |
| **Lambda** | runs code on demand, no server | function `resy-booker`: this repo's booker, run once per plan |
| **EventBridge Scheduler** | timed triggers | one alarm per plan at drop − 10 min, plus the daily health check |
| **SNS** | notifications | topic `resy-notify`: emails you results and problems |
| **CloudWatch Logs** | log storage | every `print()` from every run |
| **IAM** | permissions | the two roles below |

**Lambda's limits shaped the design:**
- A run can last at most **15 minutes**, so it starts 10 minutes before the drop.
- Only **`/tmp`** is writable, so logs go to `/tmp/logs` (`RESY_LOGS_DIR`).
- Code is uploaded as a **zip** that `deploy.sh` builds in `build/` (gitignored).

**IAM roles.** AWS denies everything unless it's allowed. A role is a badge a service
wears. Its *trust policy* says who can wear it, and its *permissions policy* says what
the wearer can do.
- `ResyLambdaRole` (worn by the function): read `/resy/*`, write `/resy/auth_token`,
  read and write the `resy-plans` table, publish to `resy-notify`, read schedules.
  Nothing else.
- `ResySchedulerRole` (worn by the alarms): start `resy-booker`, nothing else.

**Cost:** effectively free. Runs fit in Lambda's free tier, the table bills per request
(pennies), and the scheduler and email are free at this volume. Only an EC2 instance
would cost money while idle, and none is used.

---

## Setup

**Requirements:** Python 3.11+, the AWS CLI (logged in), and
```
pip3 install "httpx[http2]>=0.27" python-dotenv boto3
```
`boto3` is only needed for the `plan publish/list/cancel/test/logs` commands.

**1. `.env`** in the repo root (gitignored):
```
RESY_API_KEY=...            # the api_key="..." value from any api.resy.com request's
                            # Authorization header in DevTools (same for every user)
RESY_EMAIL=...              # your Resy login
RESY_PASSWORD=...
NOTIFY_EMAIL=...            # optional: where result emails go (defaults to RESY_EMAIL)
RESY_AUTH_TOKEN=...         # optional, local runs only: `manage.py login --write-env` fills it
RESY_PAYMENT_METHOD_ID=...  # optional, local runs only; AWS runs use the account's default card
```

**2. Check it works:**
```
python3 manage.py login     # logs in, shows the token's expiry and your cards
python3 manage.py status    # API key, token, credentials, live account check
```

**3. Deploy to AWS** (re-run any time, see [When to redeploy](#when-to-redeploy)):
```
./aws/deploy.sh
```
The first time, SNS emails a confirmation link to `NOTIFY_EMAIL` (or `RESY_EMAIL`).
**Click it**, or no notifications will arrive.

**4. Optional: give AWS a token up front.** Runs log in by themselves, and this just
avoids relying on that:
```
python3 manage.py login --push-aws
```

---

## Everyday use

**Create and schedule a plan:**
```
python3 manage.py plan add --publish                  # prompts for everything
python3 manage.py plan add "https://resy.com/cities/new-york-ny/venues/carbone" --publish
python3 manage.py plan add le gratin --pick 1 --publish
```
The wizard walks through it:
1. **Venue:** a Resy URL or a name.
2. **Day and party size:** checked against the venue's limits.
3. **Availability:** how far ahead the venue is bookable now, and whether your day is
   already released.
4. **Seating:** chosen from slots it samples on an open day (the same weekday if
   possible). "Any" is the default, because the sample only shows slots that are still
   open.
5. **Times and tolerance:** for example `19:00, 19:30` with ±30 minutes.
6. **Drop rule:** suggested from the venue's stated policy, or estimated from its
   calendar. You confirm it, and it shows the exact drop moment.

It writes `plans/<venue>-<day>.toml`, and with `--publish` it schedules it on AWS.

Without `--publish`, the file is a local draft. Edit it if you like, then:
```
python3 manage.py plan publish plans/carbone-2027-01-30.toml   # --force replaces an active plan
```

**Manage plans:**
```
python3 manage.py plan list                       # every plan: drop, status, result/error
python3 manage.py plan cancel <plan_id>           # deletes its alarm, marks it cancelled
python3 manage.py plan test <plan_id> --day YYYY-MM-DD   # dry run on AWS right now
python3 manage.py plan logs <plan_id>             # full log of its run
```
`plan test` is the way to rehearse. Pass `--day` an open day so there's something to
find. It runs find → details on AWS, stops before booking, leaves the plan's status
alone, and emails a `[TEST]` result.

**Look up a venue without making a plan:**
```
python3 manage.py venue "https://resy.com/cities/new-york-ny/venues/carbone"
python3 manage.py venue carbone        # search by name (NYC; --near LAT,LONG elsewhere)
```
It shows the venue ID, timezone, party limits and stated release policy, plus a plan
snippet. These lookups need only the API key.

---

## Plan files

```toml
# Carbone — https://resy.com/cities/new-york-ny/venues/carbone
venue_id   = 6194
day        = "2027-01-30"              # the day you want to dine
party_size = 2
times      = ["19:00", "19:30"]        # preferred, best first
tolerance  = 30                        # +/- minutes around each time
seating    = "Indoor Dining"           # optional: only slots in this seating
requires_payment = true                # optional: deposit venue, fail early if no card

[drop]
tz                  = "America/New_York"
release_days_before = 30               # released N days before `day`...
release_time        = "10:00"          # ...at this local time
# or instead: when = "2026-12-31 10:00"

# Direct mode (optional, skips /find, pins one exact time):
# config_id = 3593817
# mid_field = 2                        # the meal service: 1 = lunch, 2 = dinner
# time      = "19:00:00"
```

| Key | Meaning |
|---|---|
| `times`, `tolerance` | Earlier entries win. Within one entry, the slot closest to that time wins. |
| `seating` | Matches either of Resy's names for a seating (the site label or the slot token's seating area), ignoring case. |
| `payment_method_id` | Optional card ID. Otherwise the account's default card is used for deposits. |
| `[drop]` | `tz` + `when`, or `tz` + `release_days_before` + `release_time`. |

The plan ID is the file name without `.toml`.

---

## What happens on drop day

```
drop − 10 min   alarm fires → Lambda starts, claims the plan (pending → running)
                loads secrets, uses the cached token or logs in, checks the card
                syncs its clock to Resy's server and sleeps
drop − 60 s     re-syncs the clock
drop − 5 s      opens the connection early and re-checks auth
drop − 1 s      starts polling find (or details, in direct mode) ~4×/second
match           details → book (retries book on "not available yet" until the window closes)
drop + 8 s      window closes if nothing matched
then            row → booked (with reservation ID) or failed (with the reason); email sent
```

**Plan statuses:**

| Status | Meaning |
|---|---|
| `pending` | scheduled, alarm set |
| `running` | the run has started and is waiting for or working the drop |
| `booked` | done, see the reservation ID |
| `failed` | ran, didn't book; the reason is in the result and the log |
| `cancelled` | you cancelled it |
| `missed` | the drop passed without a run (the health check flags this) |

---

## Checking on runs

From the terminal:
```
python3 manage.py plan list
python3 manage.py plan logs <plan_id>
aws logs tail /aws/lambda/resy-booker --region us-east-1 --since 1h --follow   # live
aws scheduler list-schedules --group-name resy --region us-east-1             # alarms still to fire
```

In the AWS console (switch the region to **us-east-1**):
- **DynamoDB → Tables → resy-plans → Explore items:** every plan's status and result.
- **CloudWatch → Log groups → /aws/lambda/resy-booker:** one stream per run, newest first.
- **EventBridge → Scheduler → Schedules** (group `resy`): upcoming alarms plus `health`.
- **SNS → Subscriptions:** whether your email is confirmed.

---

## When to redeploy

AWS runs the copy of the code and secrets from your last `./aws/deploy.sh`. Re-run it when:
- you change any booker code, or
- you change `RESY_API_KEY`, `RESY_EMAIL`, `RESY_PASSWORD` or `NOTIFY_EMAIL` in `.env`.

Adding, editing (re-publish) or cancelling plans **never** needs a redeploy.

How `.env` reaches AWS: deploy copies those three secrets into SSM as encrypted
parameters. `.env` itself is never uploaded. Each run reads the parameters into
environment variables inside its own process, so the booker reads them exactly as it
does locally.

---

## Safety

- **No automatic retries.** AWS normally retries a failed function. That's switched off,
  because a retry after a half-finished run could double-book.
- **Atomic claim.** A run must flip the plan from `pending` to `running` before doing
  anything, so the same plan can't run twice.
- **Fail early.** Auth, card and deposit checks all run 10 minutes before the drop. A
  card ID that isn't on the account stops the run then, not at `/book`.
- **AWS uses the account's own default card.** `RESY_PAYMENT_METHOD_ID` from `.env` is
  ignored there, unless the plan sets `payment_method_id`.
- **Cached token.** One flaky login can't sink a drop. Login also retries Resy's 5xx
  errors twice, but never a wrong password (419).
- **Least privilege.** Each IAM role can do only its one job.
- **Public repo:** never print tokens or headers. Plans, results and logs live only in
  your AWS account. Local plan files (`*.toml`) are gitignored.

---

## Running by hand

The booker still runs locally (or on any machine), no AWS needed:
```
python3 resy_booker.py plans/x.toml              # waits for the drop, then books
python3 resy_booker.py plans/x.toml --dry-run    # same, but stops before /book
python3 resy_booker.py plans/x.toml --now --dry-run   # treat "now" as the drop (test on an open day)
python3 resy_booker.py plans/x.toml --probe      # direct mode: one /details call, report, exit
```
Other flags: `--requires-payment`, `--log-requests` (full request/response log to
`logs/api_log.jsonl`), `--no-clock-sync`, `--clock-recalibrate-lead SEC`.

The machine has to stay awake until the drop. The old EC2 scripts (`aws/up.sh`,
`aws/sync.sh`, `aws/teardown.sh`) still work for running by hand on a rented server.
`teardown.sh` only removes that server and leaves the scheduler's secrets alone.

---

## Repo layout

| File | Role |
|---|---|
| `resy_booker.py` | the drop engine: clock sync, prewarm, polling, details, book; `run()` returns the outcome |
| `cli.py` | builds the config from a plan (`config_from_spec`), startup checks (`prepare`), command line |
| `client.py` | the three Resy calls (find, details, book) and response parsing |
| `slots.py` | slot matching (times, tolerance, seating) and direct-mode tokens |
| `clock.py` | syncs to Resy's server clock from HTTP `Date` headers |
| `config.py` | all settings, with defaults |
| `auth.py` | login, token expiry, cached-token check, `.env` writing |
| `venues.py` | venue lookup, search, availability calendar, slot sampling |
| `planner.py` | wizard logic: seating options, sample day, drop time, plan rendering |
| `manage.py` | the setup CLI: `status`, `login`, `venue`, `plan ...` |
| `store.py` | plans in DynamoDB, alarms in EventBridge Scheduler |
| `lambda_handler.py` | the AWS entry point: `book`, `book` + `test`, `health` |
| `aws/deploy.sh` | creates or updates all the AWS pieces |
| `api_log.py`, `errors.py` | request logging, exception types |
| `tests/` | `test_login.py` (live login), `test_venue.py` (live Carbone lookup) |

Tests hit the real API: `python3 -m unittest tests.test_venue -v`.

---

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `419 Unauthorized` from login | wrong email or password in `.env`. Fix it, then `./aws/deploy.sh`. |
| `Payment method N isn't on this Resy account` | the card ID belongs to a different Resy account. Remove it to use the default card. |
| health email: `no usable token` | AWS can't log in and its cached token is expiring: `manage.py login --push-aws`. |
| a plan is `missed` | its alarm didn't fire (deleted, or published too late). Re-publish if the drop is still ahead. |
| a plan is stuck `running` | the run crashed hard: `manage.py plan logs <id>`. |
| `failed: No matching slot appeared` | nothing matching was released in the window: wrong drop time or day, sold out instantly, or too-narrow times or seating. |
| `too late to schedule` | the drop is less than 10 minutes away. Run it by hand instead. |
| no emails | the SNS subscription isn't confirmed (SNS → Subscriptions). Unconfirmed ones expire after 3 days; re-running deploy after that sends a new link. |
