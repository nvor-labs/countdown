"""The bins provider: each household's bin collection days, from Binable, written to `v1:bins:<SHA1 of the address>`.

It reads the broker's addresses (`v1:sub:address`, "<street>|<house_number>|<postcode>|<city>", one per notice board
with an address set) and asks Binable (https://binable.app, POST /api/fetch) for each one's collection calendar, which
Binable has from whoever empties the bins there (Oslo kommune, the NYC Department of Sanitation or a London borough,
say), Oslo's about three months ahead. The country it asks in follows the postcode, as the broker writes it: four
digits is Norway, five the US, anything else the UK. A calendar changes a few times a year, so each address is asked
about twice a day and kept for a day and a half: Binable being down for a day changes nothing on the screens.

Binable answers in one of two shapes: each kind of waste at the top level, beside `address` and `provider`, or under
`collections` with a `typeMap` of its German labels. Both are read, and only the kinds of waste with a day ahead kept.
An address Binable has no provider for (400) or no calendar for (404) is written as not found, so a board shows no bin
notice rather than wait for one. Its rate limits are tight (an anonymous client is cut off after a handful of
requests), so it's asked with the BINABLE_API_KEY, one address after another, and after a 429 nothing more is asked
until the next cycle, in this batch or the cycle's later ones: those addresses keep what was stored.

Binable's New York calendars are the plain weekly pattern, holidays included. So a New York address is stored without
the days the city's 311 calendar (nyc311.py) says collections are suspended on, Christmas Day say, among today and
the next three there. 311 is asked about a day once a cycle, and only while there's a New York address to ask for;
when it can't say, the days stay as Binable had them.

Addresses are where people live: they're never logged, only counted.

The HTTP calls are synchronous (requests), so they run in a worker thread (asyncio.to_thread), like the other
providers'.
"""

import asyncio
import logging
import os
from datetime import UTC, date, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from countdown_providers.api_calls import CallCounter
from countdown_providers.bins.nyc311 import CollectionsCalendar
from countdown_providers.config import Settings
from countdown_providers.runner import serve
from countdown_shared.core.http_session import DEFAULT_TIMEOUT, retrying_session
from countdown_shared.core.log_format import configure_logging
from countdown_shared.notices.norway_feed import is_norwegian_postcode
from countdown_shared.notices.us_feed import is_us_zip
from countdown_shared.store import keys
from countdown_shared.store.bins import BinCollection, StoredBinCollections

if TYPE_CHECKING:
    from collections.abc import Callable

    import requests

logger = logging.getLogger(__name__)

BINABLE_URL = "https://binable.app/api/fetch"
# Binable's answers for an address it can't give days for: no provider for it (400), or one without its calendar (404).
NOT_FOUND = (HTTPStatus.BAD_REQUEST, HTTPStatus.NOT_FOUND)
# The members of an answer that aren't kinds of waste.
NOT_FRACTIONS = frozenset({"address", "provider", "empty", "typeMap", "collections", "error"})
# After a 429, nothing more is asked for this long: longer than a cycle's batches take, well within its interval.
RATE_LIMIT_BACKOFF = timedelta(hours=1)
# Binable's name for who empties New York's bins: its calendars there include the days the city suspends collections.
NEW_YORK_PROVIDER = "NYC Department of Sanitation"


class RateLimitedError(Exception):
    """Binable said this client has asked too often (a 429)."""


def parse_member(member: str) -> dict[str, str] | None:
    """Return Binable's address fields for a v1:sub:address `member`, or None if it isn't one."""
    parts = member.split("|")
    if len(parts) != 4 or not all(part.strip() for part in parts):  # noqa: PLR2004 -- street, number, postcode, city
        return None
    street, house_number, postcode, city = (part.strip() for part in parts)
    return {"street": street, "houseNumber": house_number, "zip": postcode, "city": city, "country": country(postcode)}


def country(postcode: str) -> str:
    """Return the country Binable is asked in for `postcode`, in the broker's canonical form."""
    if is_norwegian_postcode(postcode):
        return "NO"
    if is_us_zip(postcode):
        return "US"
    return "GB"


def collections(answer: dict[str, Any], today: date) -> list[BinCollection]:
    """Return each kind of waste in Binable's `answer` with a day from `today` on, its days ahead earliest first."""
    nested = answer.get("collections")
    fractions = nested if isinstance(nested, dict) else {k: v for k, v in answer.items() if k not in NOT_FRACTIONS}
    found = []
    for fraction, value in fractions.items():
        if not isinstance(value, dict):
            continue
        days = sorted({day for day in (_day(text) for text in value.get("dates") or []) if day and day >= today})
        if days:
            found.append(BinCollection(fraction=fraction, dates=days))
    return found


def without(found: list[BinCollection], days: set[date]) -> list[BinCollection]:
    """Return `found` without `days`, leaving out a kind of waste with no other day."""
    kept = [BinCollection(fraction=c.fraction, dates=[day for day in c.dates if day not in days]) for c in found]
    return [collection for collection in kept if collection.dates]


def _day(text: object) -> date | None:
    try:
        return date.fromisoformat(str(text))
    except ValueError:
        return None


class BinsProvider:
    """Each household's bin collection days, from Binable (with an API key)."""

    id = "bins"
    name = keys.ADDRESS
    # A day and a half: a calendar runs months ahead, so a missed cycle or two show the same notice.
    ttl_s = keys.BINS_TTL_S
    # Twice a day, for calendars that change a few times a year.
    interval_s = 12 * 60 * 60
    # Few at a time, one after another: Binable's limits are tight.
    batch_size = 5

    def __init__(
        self,
        session: requests.Session,
        api_key: str | None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Ask Binable through `session` with `api_key`, if any; `now` stamps fetched_at (for the tests)."""
        self.session = session
        self.calls = CallCounter()
        self.headers = {"Authorization": f"ApiKey {api_key}"} if api_key else {}
        self.now = now
        # Until when Binable isn't asked, after a 429; None while it may be.
        self.rate_limited_until: datetime | None = None
        self.new_york_calendar = CollectionsCalendar(session, now)

    def output_key(self, item_id: str) -> str:
        """Write to `v1:bins:<SHA1 of the address>`."""
        return keys.bins(item_id)

    async def fetch(self, ids: list[str]) -> dict[str, StoredBinCollections]:
        """Fetch each address's collection days, leaving out (and logging, by count) any whose request fails."""
        # One thread for the whole batch, one address after another: the requests session isn't shared across threads.
        return await asyncio.to_thread(self._fetch_blocking, ids)

    def _fetch_blocking(self, ids: list[str]) -> dict[str, StoredBinCollections]:
        results: dict[str, StoredBinCollections] = {}
        failed = 0
        for asked, member in enumerate(ids):
            if self.rate_limited_until is not None and self.now() < self.rate_limited_until:
                logger.warning(
                    "Binable's rate limit is reached; %d addresses wait for the next cycle", len(ids) - asked
                )
                break
            address = parse_member(member)
            if address is None:
                failed += 1
                continue
            try:
                results[member] = self._fetch_one(address)
            except RateLimitedError:
                self.rate_limited_until = self.now() + RATE_LIMIT_BACKOFF
                self.calls.wait_until(self.rate_limited_until)
                logger.warning(
                    "Binable's rate limit is reached; %d addresses wait for the next cycle", len(ids) - asked
                )
                break
            except Exception as e:  # noqa: BLE001 -- one bad address mustn't lose the rest of the batch
                # Not the exception's text: Binable's errors name the address.
                logger.warning("Couldn't fetch an address's bin collection days from Binable: %s", type(e).__name__)
                failed += 1
        if failed:
            logger.warning("%d of %d addresses' bin collection days couldn't be fetched", failed, len(ids))
        logger.debug("Fetched %d addresses' bin collection days", len(results))
        return results

    def _fetch_one(self, address: dict[str, str]) -> StoredBinCollections:
        fetched_at = self.now()
        response = self.session.post(BINABLE_URL, json=address, headers=self.headers, timeout=DEFAULT_TIMEOUT)
        if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            raise RateLimitedError
        if response.status_code in NOT_FOUND:
            return StoredBinCollections(fetched_at=fetched_at, found=False, collections=[])
        response.raise_for_status()
        answer = response.json()
        found = collections(answer, fetched_at.date())
        provider = answer.get("provider")
        name = provider.get("name") if isinstance(provider, dict) else None
        if name == NEW_YORK_PROVIDER:
            found = without(found, self.new_york_calendar.suspended(day for c in found for day in c.dates))
        return StoredBinCollections(fetched_at=fetched_at, found=bool(found), provider=name, collections=found)


def main() -> None:
    """Run the `countdown-provider-bins` console script, with Binable's key from BINABLE_API_KEY."""
    configure_logging()
    api_key = os.environ.get("BINABLE_API_KEY") or None
    if api_key is None:
        logger.warning("No BINABLE_API_KEY: asking Binable anonymously, at its tighter rate limits")
    # countdown_shared's retrying session: retries connection errors and 502/503/504 with backoff (never a 429).
    provider = BinsProvider(retrying_session(), api_key)
    provider.calls.watch(provider.session)
    asyncio.run(serve(provider, Settings.from_env()))


if __name__ == "__main__":
    main()
