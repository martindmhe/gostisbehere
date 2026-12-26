"""Live login test: logs in to api.resy.com with RESY_EMAIL / RESY_PASSWORD and checks
that a token comes back. Needs RESY_API_KEY too (env or .env).

    python3 -m unittest tests.test_login -v
"""

from __future__ import annotations

import asyncio
import os
import sys
import unittest
from datetime import UTC, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

from auth import login  # noqa: E402

load_dotenv(
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
)


class LoginTest(unittest.TestCase):
    def test_login_returns_token(self) -> None:
        api_key, email, password = (
            os.environ.get(k) for k in ("RESY_API_KEY", "RESY_EMAIL", "RESY_PASSWORD")
        )
        print(f"api_key: {api_key}, email: {email}, password: {password}")
        self.assertTrue(
            api_key and email and password,
            "set RESY_API_KEY, RESY_EMAIL and RESY_PASSWORD",
        )

        async def do_login():
            async with httpx.AsyncClient(timeout=10) as client:
                return await login(client, api_key, email, password)

        account = asyncio.run(do_login())
        print(f"account: {account}")
        self.assertTrue(account.token, "login returned no token")
        self.assertIsNotNone(account.expires, "token has no parseable expiry")
        self.assertGreater(
            account.expires, datetime.now(UTC), "token is already expired"
        )


if __name__ == "__main__":
    unittest.main()
