"""Live venue lookup test: resolves Carbone's Resy URL and checks what the plan needs.
Needs RESY_API_KEY (env or .env); no user token.

    python3 -m unittest tests.test_venue -v
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import httpx  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

from venues import get_venue, parse_resy_url  # noqa: E402

load_dotenv(os.path.join(ROOT, ".env"))

CARBONE_URL = "https://resy.com/cities/new-york-ny/venues/carbone?date=2026-12-26&seats=2"


class VenueTest(unittest.TestCase):
    def test_carbone_lookup(self) -> None:
        api_key = os.environ.get("RESY_API_KEY")
        self.assertTrue(api_key, "set RESY_API_KEY")

        url = parse_resy_url(CARBONE_URL)
        self.assertIsNotNone(url, "couldn't parse the Carbone URL")

        async def lookup():
            async with httpx.AsyncClient(timeout=10) as client:
                return await get_venue(client, api_key, url.city_slug, url.venue_slug)

        venue = asyncio.run(lookup())
        self.assertIsNotNone(venue, "Resy returned no venue for carbone")
        self.assertEqual(venue.id, 6194)
        self.assertEqual(venue.name, "Carbone")
        self.assertEqual(venue.tz, "America/New_York")
        self.assertEqual(venue.release_days, 30)
        self.assertEqual(venue.release_time, "10:00")


if __name__ == "__main__":
    unittest.main()
