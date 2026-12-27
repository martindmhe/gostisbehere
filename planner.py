"""Pure helpers for `manage.py plan add`: seating options from sampled slots, sample-day
choice, drop moment, and rendering the plan TOML."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from venues import Venue

# shift.service.type.id == the token's mid field. Observed on Carbone + Le Gratin.
SERVICE_NAMES = {1: "lunch", 2: "dinner"}


@dataclass
class Service:
    """One template within a seating: what direct mode needs, plus its times."""
    service_id: int        # token mid field
    config_id: int         # template id
    times: list[str] = field(default_factory=list)   # "HH:MM", sorted

    @property
    def name(self) -> str:
        return SERVICE_NAMES.get(self.service_id, f"service {self.service_id}")


@dataclass
class SeatingOption:
    seating: str                  # token's seating segment (direct mode needs this exact text)
    labels: set[str]              # every name Resy used for it (config.type too)
    services: list[Service]
    paid: bool
    deposit: float | None         # payment.deposit_fee, per person

    def describe(self) -> str:
        extra = sorted(lbl for lbl in self.labels if lbl != self.seating)
        name = self.seating + (f" (shown as {', '.join(extra)})" if extra else "")
        parts = [f"{s.name} {s.times[0]}–{s.times[-1]}" for s in self.services if s.times]
        money = f", ${self.deposit:g}/person deposit" if self.deposit else (", paid" if self.paid else "")
        return f"{name} — {'; '.join(parts)}{money}"


def _token_parts(token: str) -> list[str] | None:
    # rgs://resy/<venue>/<config_id>/<mid>/<day>/<day>/<HH:MM:SS>/<party>/<seating>
    if not token.startswith("rgs://resy/"):
        return None
    parts = token.removeprefix("rgs://resy/").split("/")
    return parts if len(parts) == 8 else None


def seating_options(slots: list[dict]) -> list[SeatingOption]:
    by_seating: dict[str, SeatingOption] = {}
    for slot in slots:
        cfg = slot.get("config") or {}
        parts = _token_parts(cfg.get("token") or "")
        if not parts:
            continue
        _, config_id, mid, _, _, hms, _, seating = parts
        opt = by_seating.setdefault(seating, SeatingOption(seating, {seating}, [], False, None))
        if cfg.get("type"):
            opt.labels.add(str(cfg["type"]))
        pay = slot.get("payment") or {}
        opt.paid = opt.paid or bool(pay.get("is_paid"))
        if pay.get("deposit_fee"):
            opt.deposit = max(opt.deposit or 0, float(pay["deposit_fee"]))
        svc = next((s for s in opt.services if s.config_id == int(config_id)), None)
        if svc is None:
            svc = Service(int(mid), int(config_id))
            opt.services.append(svc)
        svc.times.append(hms[:5])
    for opt in by_seating.values():
        for s in opt.services:
            s.times.sort()
        opt.services.sort(key=lambda s: s.times[0] if s.times else "")
    return list(by_seating.values())


def pick_sample_day(available: list[str], target: date) -> str | None:
    """An open day to learn seating from. Venues run different services on different
    weekdays, so prefer the target's weekday, then whatever is closest to it."""
    if not available:
        return None
    days = [date.fromisoformat(d) for d in available]
    return min(days, key=lambda d: (d.weekday() != target.weekday(), abs((d - target).days))).isoformat()


def drop_moment(day: date, days_before: int, hhmm: str, tz: str) -> datetime:
    h, m = map(int, hhmm.split(":"))
    d = day - timedelta(days=days_before)
    return datetime(d.year, d.month, d.day, h, m, tzinfo=ZoneInfo(tz))


def nearest_slot(option: SeatingOption | None, hhmm: str, tolerance_min: int) -> str | None:
    """Closest sampled slot time to `hhmm` within tolerance, or None."""
    if option is None:
        return None
    h, m = map(int, hhmm.split(":"))
    want = h * 60 + m
    best = None
    for s in option.services:
        for t in s.times:
            th, tm = map(int, t.split(":"))
            gap = abs(th * 60 + tm - want)
            if gap <= tolerance_min and (best is None or gap < best[0]):
                best = (gap, t)
    return best[1] if best else None


def render_plan(
    venue: Venue, day: date, party: int, times: list[str], tolerance: int,
    option: SeatingOption | None, sample_day: str | None,
    days_before: int, release_time: str, requires_payment: bool,
) -> str:
    q = lambda s: '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'  # noqa: E731
    lines = [
        f"# {venue.name} — {venue.url}",
        f"# written by `manage.py plan add` on {date.today().isoformat()}",
        f"venue_id   = {venue.id}",
        f'day        = "{day.isoformat()}"',
        f"party_size = {party}",
        "times      = [" + ", ".join(q(t) for t in times) + "]   # preferred, best first",
        f"tolerance  = {tolerance}   # +/- minutes around each preferred time",
    ]
    if option:
        lines.append(f"seating    = {q(option.seating)}   # only take slots in this seating")
    if requires_payment:
        fee = f"${option.deposit:g}/person " if option and option.deposit else ""
        lines.append(f"requires_payment = true   # {fee}deposit seen on {sample_day}")
    lines += [
        "",
        "[drop]",
        f"tz                  = {q(venue.tz)}",
        f"release_days_before = {days_before}",
        f"release_time        = {q(release_time)}",
    ]

    # Direct mode needs one exact sampled time; offer it commented out for the first pick.
    if option:
        exact = next(((s, times[0]) for s in option.services if times[0] in s.times), None)
        if exact:
            svc, t = exact
            lines += [
                "",
                "# Direct mode: skips /find and pins ONE exact time. IDs were seen on",
                f"# {sample_day}; they can change between drops, so re-check close to the drop.",
                f"# config_id = {svc.config_id}",
                f"# mid_field = {svc.service_id}   # {svc.name}",
                f'# time      = "{t}:00"',
            ]
    return "\n".join(lines) + "\n"
