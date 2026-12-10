"""A slow stand-in for the Yahoo fetcher (loaded through EP_ENRICH_FETCHER=tests.fake_fetcher:SlowFetcher)."""

import time
from datetime import date
from typing import Any


class SlowFetcher:
    def info(self, ticker: str) -> dict[str, Any]:
        time.sleep(3)
        return {"longName": f"{ticker} Inc", "sector": "Technology", "industry": "Software"}

    def closes(self, ticker: str, end: date) -> list[tuple[str, float]]:
        return []


class HungFetcher(SlowFetcher):
    """The first request never comes back within the run (a hung Yahoo call inside one candidate)."""

    def info(self, ticker: str) -> dict[str, Any]:
        time.sleep(300)
        return {}
