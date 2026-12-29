"""The NWS provider: the National Weather Service's alerts in force at each US ZIP code, to `v1:notices:nws:<zip>`.

It reads the broker's postcodes (`v1:sub:postcode`) and keeps the US ZIP codes (five digits; the UK's and Norway's are
other providers'). Where each is, provider-locations has stored (Zippopotam's answer), read through LocationReader, and
the NWS is asked for the alerts active at that point (`/alerts/active?point=<lat>,<lon>`): a GeoJSON
FeatureCollection, one Feature per alert, each stored as the properties the notice board uses, under the NWS's own
names (models.NwsAlert), so whoever shows the notices words them. A ZIP code with none in force is still written, with
none; an alert that can't be read is left out, and counted in the log.

api.weather.gov wants every request to say who's asking (NWS_HEADERS: a generic client name, no one's email). A ZIP code
says where a screen is, so nothing logged names one, its place, or a URL with its coordinates in it: a failure is logged
by its reason (log_format.error_reason).

The HTTP calls are synchronous (requests), so each batch runs in a worker thread (asyncio.to_thread), like the TfL
provider's.
"""

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from countdown_providers.api_calls import CallCounter
from countdown_providers.config import Settings
from countdown_providers.locations.reader import LocationReader
from countdown_providers.runner import serve
from countdown_shared.core.http_session import DEFAULT_TIMEOUT, retrying_session
from countdown_shared.core.log_format import configure_logging, error_reason
from countdown_shared.notices.us_feed import NWS_ALERTS_URL, NWS_HEADERS, is_us_zip
from countdown_shared.store import keys
from countdown_shared.store.nws import NwsAlert, StoredNwsAlerts

if TYPE_CHECKING:
    from collections.abc import Callable

    import requests

    from countdown_shared.tfl.models import Postcode

logger = logging.getLogger(__name__)


def point(place: Postcode) -> str:
    """Return the NWS's `point` for a place: its latitude and longitude to four decimals, the most the NWS takes."""
    return f"{place.latitude:.4f},{place.longitude:.4f}"


def to_alerts(payload: dict[str, Any]) -> list[NwsAlert]:
    """Return the alerts in an /alerts/active answer, each Feature's properties, leaving out any unreadable."""
    alerts: list[NwsAlert] = []
    unread = 0
    for feature in payload.get("features") or []:
        properties = dict((feature or {}).get("properties") or {})
        properties.setdefault("id", (feature or {}).get("id"))
        try:
            alerts.append(NwsAlert.model_validate(properties))
        except ValidationError:  # not logged: its text quotes the alert, which names the area
            unread += 1
    if unread:
        logger.warning("Left out %d of the NWS's alerts for a subscribed ZIP code that couldn't be read", unread)
    return alerts


class NwsProvider:
    """The NWS's active alerts at each subscribed US ZIP code (keyless: it only wants a User-Agent)."""

    id = "nws"
    name = keys.POSTCODE
    ttl_s = keys.NWS_TTL_S
    # Alerts are issued minutes to hours ahead; the NWS updates its active list about every minute.
    interval_s = 5 * 60
    # A cycle as soon as provider-locations places a new ZIP code, not at the next tick.
    wakes_on = (keys.LOCATION_CHANGED,)

    def __init__(
        self,
        session: requests.Session,
        locations: LocationReader,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Ask the NWS through `session`, and the store where the ZIP codes are through `locations`.

        `now` stamps fetched_at (a parameter for the tests).
        """
        self.session = session
        self.locations = locations
        self.calls = CallCounter()
        self.now = now

    def covers(self, item_id: str) -> bool:
        """Whether it's a US ZIP code: the NWS has no alerts for any other postcode."""
        return is_us_zip(item_id)

    def output_key(self, item_id: str) -> str:
        """Write to `v1:notices:nws:<zip>`."""
        return keys.nws(item_id)

    async def fetch(self, ids: list[str]) -> dict[str, StoredNwsAlerts]:
        """Fetch the alerts at each US ZIP code, leaving out (and logging) any that can't be placed or fetched."""
        zip_codes = [postcode for postcode in ids if self.covers(postcode)]
        places = await self.locations.places(zip_codes, notices="NWS alerts")
        if not places:
            return {}
        # One thread for the whole batch, one request after another: the requests session isn't shared across threads.
        return await asyncio.to_thread(self._fetch_blocking, places)

    def _fetch_blocking(self, places: dict[str, Postcode]) -> dict[str, StoredNwsAlerts]:
        results: dict[str, StoredNwsAlerts] = {}
        for zip_code, place in places.items():
            fetched_at = self.now()
            try:
                response = self.session.get(
                    NWS_ALERTS_URL, params={"point": point(place)}, headers=NWS_HEADERS, timeout=DEFAULT_TIMEOUT
                )
                response.raise_for_status()
                alerts = to_alerts(response.json())
            except Exception as e:  # noqa: BLE001 -- one place mustn't lose the rest of the batch
                logger.warning("Couldn't fetch the NWS's alerts for a subscribed ZIP code: %s", error_reason(e))
                continue
            results[zip_code] = StoredNwsAlerts(fetched_at=fetched_at, postcode=zip_code, alerts=alerts)
        return results


def main() -> None:
    """Run the `countdown-provider-nws` console script. The NWS is keyless."""
    configure_logging()
    settings = Settings.from_env()
    # One client for the runner and the locations it reads.
    redis = settings.redis()
    # countdown_shared's retrying session: retries connection errors and 502/503/504 with backoff.
    session = retrying_session()
    provider = NwsProvider(session, LocationReader(redis))
    provider.calls.watch(session)
    asyncio.run(serve(provider, settings, redis=redis))


if __name__ == "__main__":
    main()
