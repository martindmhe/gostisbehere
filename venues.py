"""Venue lookup: Resy URL or name -> venue_id, timezone, party limits, release policy.

Both endpoints need only the API key (no user token). CONFIRMED live 2026-12-26.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from auth import base_headers
from client import BASE

URL_VENUE = f"{BASE}/3/venue"  # GET ?url_slug=<venue>&location=<city slug or code>
URL_SEARCH = f"{BASE}/3/venuesearch/search"  # POST JSON {query, geo, types, per_page}

NYC = (40.7128, -74.0060)

# Resy reports POSIX-style zones; map to the IANA names the drop config uses.
TZ_ALIASES = {
    "EST5EDT": "America/New_York",
    "CST6CDT": "America/Chicago",
    "MST7MDT": "America/Denver",
    "MST": "America/Phoenix",
    "PST8PDT": "America/Los_Angeles",
}


@dataclass
class Venue:
    id: int
    name: str
    url_slug: str
    city_slug: str
    neighborhood: str
    tz: str
    min_party: int
    max_party: int
    allow_multiple: bool  # config.allow_multiple_resys: can you hold >1 resy here
    global_dining_access: bool  # some inventory may be held for Amex GDA cardholders
    policy_text: str  # the sentence the release suggestion came from, if any
    release_days: int | None
    release_time: str | None  # "HH:MM", venue-local

    @property
    def url(self) -> str:
        return f"https://resy.com/cities/{self.city_slug}/venues/{self.url_slug}"


@dataclass
class SearchHit:
    id: int
    name: str
    url_slug: str
    city_slug: str
    neighborhood: str
    cuisine: str


@dataclass
class ResyUrl:
    city_slug: str
    venue_slug: str
    date: str | None  # only kept when it's a future date: Resy autofills today's
    seats: int | None


def parse_resy_url(text: str, today: date | None = None) -> ResyUrl | None:
    """Accept resy.com/cities/<city>/venues/<venue> (and the legacy
    resy.com/cities/<city>/<venue>), with or without scheme and query string."""
    text = text.strip()
    if "resy.com" not in text:
        return None
    u = urlparse(text if "://" in text else f"https://{text}")
    parts = [p for p in u.path.split("/") if p]
    if len(parts) >= 4 and parts[0] == "cities" and parts[2] == "venues":
        city, venue = parts[1], parts[3]
    elif len(parts) == 3 and parts[0] == "cities":
        city, venue = parts[1], parts[2]
    else:
        return None

    q = parse_qs(u.query)
    day = (q.get("date") or [None])[0]
    try:
        # The site fills in today's date when none was chosen, so only a future
        # date means you actually picked it.
        if day and date.fromisoformat(day) <= (today or date.today()):
            day = None
    except ValueError:
        day = None
    seats = (q.get("seats") or [None])[0]
    return ResyUrl(city, venue, day, int(seats) if seats and seats.isdigit() else None)


def normalize_tz(raw: str | None) -> str:
    tz = TZ_ALIASES.get(raw or "", raw or "America/New_York")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        return "America/New_York"
    return tz


_DAYS = re.compile(
    r"(\d+)\s*(day|week)s?\s+(?:in\s+advance|ahead|out|prior|before)", re.I
)
_TIME = re.compile(
    r"\b(?:at|from|starting)\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\b"
    r"|\b(midnight|noon)\b",
    re.I,
)


def parse_release_policy(text: str) -> tuple[int | None, str | None, str]:
    """Best-effort read of e.g. 'up to 30 days in advance, starting at 10:00 AM EST'.
    Returns (days, "HH:MM", matched sentence). A suggestion for a human to confirm."""
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        m = _DAYS.search(sentence)
        if not m:
            continue
        days = int(m.group(1)) * (7 if m.group(2).lower() == "week" else 1)
        t = _TIME.search(sentence)
        hhmm = None
        if t and t.group(4):
            hhmm = "00:00" if t.group(4).lower() == "midnight" else "12:00"
        elif t:
            h = int(t.group(1)) % 12 + (12 if t.group(3).lower() == "p" else 0)
            hhmm = f"{h:02d}:{int(t.group(2) or 0):02d}"
        return days, hhmm, sentence.strip()
    return None, None, ""


def _parse_venue(d: dict) -> Venue:
    # need_to_know is where venues usually put booking rules; check it first.
    content = sorted(
        d.get("content") or [], key=lambda c: c.get("name") != "need_to_know"
    )
    days = hhmm = None
    sentence = ""
    for c in content:
        days, hhmm, sentence = parse_release_policy(
            re.sub(r"\s+", " ", c.get("body") or "")
        )
        if days:
            break
    loc = d.get("location") or {}
    return Venue(
        id=int(d["id"]["resy"]),
        name=d.get("name") or "",
        url_slug=d.get("url_slug") or "",
        city_slug=loc.get("url_slug") or "",
        neighborhood=loc.get("neighborhood") or "",
        tz=normalize_tz((d.get("locale") or {}).get("time_zone")),
        min_party=int(d.get("min_party_size") or 1),
        max_party=int(d.get("max_party_size") or 20),
        allow_multiple=bool((d.get("config") or {}).get("allow_multiple_resys")),
        global_dining_access=bool(d.get("is_global_dining_access")),
        policy_text=sentence,
        release_days=days,
        release_time=hhmm,
    )


async def get_venue(
    client: httpx.AsyncClient, api_key: str, city_slug: str, venue_slug: str
) -> Venue | None:
    resp = await client.get(
        URL_VENUE,
        headers=base_headers(api_key),
        params={"url_slug": venue_slug, "location": city_slug},
    )
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return _parse_venue(resp.json())


async def search_venues(
    client: httpx.AsyncClient,
    api_key: str,
    query: str,
    near: tuple[float, float] = NYC,
    limit: int = 5,
) -> list[SearchHit]:
    body = {
        "query": query,
        "geo": {"latitude": near[0], "longitude": near[1]},
        "types": ["venue"],
        "per_page": limit,
    }
    resp = await client.post(URL_SEARCH, headers=base_headers(api_key), json=body)
    resp.raise_for_status()
    hits = ((resp.json().get("search") or {}).get("hits")) or []
    return [
        SearchHit(
            id=int(h["id"]["resy"]),
            name=h.get("name") or "",
            url_slug=h.get("url_slug") or "",
            city_slug=(h.get("location") or {}).get("url_slug") or "",
            neighborhood=h.get("neighborhood") or "",
            cuisine=", ".join(h.get("cuisine") or []),
        )
        for h in hits
        if (h.get("id") or {}).get("resy")
    ]


URL_CALENDAR = f"{BASE}/4/venue/calendar"  # GET ?venue_id&num_seats&start_date&end_date
URL_FIND = f"{BASE}/4/find"


@dataclass
class Calendar:
    last_day: date | None  # furthest date currently bookable (the release horizon)
    status: dict[str, str]  # "YYYY-MM-DD" -> "available" | "sold-out" | "closed" ...

    def available_days(self) -> list[str]:
        return [d for d, s in self.status.items() if s == "available"]


async def get_calendar(
    client: httpx.AsyncClient,
    api_key: str,
    venue_id: int,
    party: int,
    start: date,
    end: date,
) -> Calendar:
    resp = await client.get(
        URL_CALENDAR,
        headers=base_headers(api_key),
        params={
            "venue_id": venue_id,
            "num_seats": party,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
        },
    )
    resp.raise_for_status()
    d = resp.json()
    last = d.get("last_calendar_day")
    return Calendar(
        last_day=date.fromisoformat(last) if last else None,
        status={
            s["date"]: (s.get("inventory") or {}).get("reservation") or ""
            for s in d.get("scheduled") or []
            if s.get("date")
        },
    )


async def find_open_slots(
    client: httpx.AsyncClient,
    api_key: str,
    venue_id: int,
    day: str,
    party: int,
) -> list[dict]:
    """Raw /find slots for one day. Works with the API key alone."""
    resp = await client.post(
        URL_FIND,
        headers=base_headers(api_key),
        json={
            "lat": 0,
            "long": 0,
            "day": day,
            "party_size": party,
            "venue_id": venue_id,
        },
    )
    resp.raise_for_status()
    venues = (resp.json().get("results") or {}).get("venues") or []
    return [s for v in venues for s in v.get("slots") or []]
