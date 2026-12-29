"""The weather provider: Open-Meteo's forecast for every subscribed place, written to `v1:weather:<location key>`.

Location keys come from the broker's place picker, the only place a screen's weather comes from:
`<name>-<country>-<GeoNames id>`, e.g. `london-gb-2643743` (the store contract's WeatherKey), so the id, last, finds
the place exactly (Open-Meteo's get-by-id, once per place). A key without one isn't a place, so it has no forecast.

Once it has written a place's first forecast, or its first since the last one expired (the place was dropped and
added again, or Open-Meteo was down that long), the runner publishes on `v1:weather:changed` (keys.WEATHER_CHANGED;
`announces` and `is_news`, see provider.Provider), which wakes the background provider: the config save's nudge runs
both at once, so it reads before the forecast is there, and would otherwise wait a whole interval.

It uses countdown_shared.weather.open_meteo's HTTP calls, which are synchronous (requests), so each batch runs in
a worker thread (asyncio.to_thread), like the TfL provider.

A location key says where a screen is (a town), and the logs go to the central log store, so nothing logged here names
one, nor a URL with its name or coordinates in it: a failure is logged by its reason (log_format.error_reason). Which
places have no forecast is in Redis: the keys in `v1:sub:weather` without a `v1:weather:` key.
"""

import asyncio
import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from countdown_providers.api_calls import CallCounter
from countdown_providers.config import Settings
from countdown_providers.runner import serve
from countdown_shared.core.http_session import retrying_session
from countdown_shared.core.log_format import configure_logging, error_reason
from countdown_shared.store import keys
from countdown_shared.store.models import StoredForecast
from countdown_shared.weather.open_meteo import fetch_forecast, place_coordinates

if TYPE_CHECKING:
    from collections.abc import Callable

    import requests

logger = logging.getLogger(__name__)

# A picked place's key ends in its country code (ISO 3166-1 alpha-2, lowercase) and GeoNames id: `...-gb-2643743`.
_PLACE_ID = re.compile(r"(?:^|-)[a-z]{2}-([0-9]+)\Z")


def place_id_of(location: str) -> int | None:
    """Return the GeoNames id at the end of a location key (`london-gb-2643743` -> 2643743), or None if it has none."""
    match = _PLACE_ID.search(location)
    return int(match[1]) if match else None


class WeatherProvider:
    """Weather for the subscribed places, from Open-Meteo (keyless, so no API key)."""

    id = "weather"
    name = keys.WEATHER
    ttl_s = keys.WEATHER_TTL_S
    # Open-Meteo updates its forecasts about hourly; ten minutes keeps "now" close without hammering it.
    interval_s = 10 * 60
    # Published on (by the runner) after writing a forecast that's news (is_news).
    announces = keys.WEATHER_CHANGED

    def __init__(self, session: requests.Session, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        """Ask Open-Meteo through `session`.

        `now` stamps fetched_at (a parameter for the tests).
        """
        self.session = session
        self.calls = CallCounter()
        self.now = now
        # Location key -> (latitude, longitude). Places don't move, so this only grows (a few dozen bytes each).
        self.coordinates: dict[str, tuple[float, float]] = {}
        # Location key -> when its last written forecast was fetched (is_news). Only grows, as `coordinates` does.
        self.announced: dict[str, datetime] = {}

    def output_key(self, item_id: str) -> str:
        """Write to `v1:weather:<location key>`."""
        return keys.weather(item_id)

    def is_news(self, item_id: str, written: StoredForecast) -> bool:
        """Say whether the runner should announce `written`: the place's first forecast, or first since one expired.

        Remembers each place's latest, so a refresh every interval isn't news.
        """
        previous = self.announced.get(item_id)
        self.announced[item_id] = written.fetched_at
        return previous is None or (written.fetched_at - previous).total_seconds() >= self.ttl_s

    async def fetch(self, ids: list[str]) -> dict[str, StoredForecast]:
        """Fetch each place's forecast, leaving out (and logging) any that fail or that aren't a place's key."""
        # One thread for the whole batch, one place after another: the requests session isn't shared across threads.
        return await asyncio.to_thread(self._fetch_blocking, ids)

    def _fetch_blocking(self, ids: list[str]) -> dict[str, StoredForecast]:
        """Fetch the forecasts for `ids`."""
        results: dict[str, StoredForecast] = {}
        for location in ids:
            try:
                forecast = self._fetch_place(location)
            except Exception as e:  # noqa: BLE001 -- one bad place mustn't lose the rest of the batch
                logger.warning("Couldn't fetch the weather for a subscribed place: %s", error_reason(e))
                continue
            if forecast is not None:
                results[location] = forecast
        return results

    def _fetch_place(self, location: str) -> StoredForecast | None:
        """Fetch the forecast where the place is; None for a key that isn't a picked place's."""
        coordinates = self._coordinates(location)
        if coordinates is None:
            logger.warning("A subscribed weather key has no GeoNames id, so it has no weather")
            return None
        fetched_at = self.now()
        forecast = fetch_forecast(self.session, *coordinates)
        return StoredForecast(fetched_at=fetched_at, location=location, forecast=forecast)

    def _coordinates(self, location: str) -> tuple[float, float] | None:
        """Look the place up once, by the GeoNames id the key ends in; None if it has none."""
        if location not in self.coordinates:
            place_id = place_id_of(location)
            if place_id is None:
                return None
            self.coordinates[location] = place_coordinates(self.session, place_id)
        return self.coordinates[location]


def main() -> None:
    """Run the `countdown-provider-weather` console script."""
    configure_logging()
    # countdown_shared's retrying session: retries connection errors and 502/503/504 with backoff.
    provider = WeatherProvider(retrying_session())
    provider.calls.watch(provider.session)
    asyncio.run(serve(provider, Settings.from_env()))


if __name__ == "__main__":
    main()
