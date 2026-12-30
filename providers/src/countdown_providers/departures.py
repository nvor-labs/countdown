"""What the providers of departures share: where and how often they write them, and looking each stop up once."""

from typing import TYPE_CHECKING

from countdown_shared.store import keys

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable


class DeparturesMixin:
    """A provider that writes stops' StopDepartures."""

    ttl_s = keys.DEPARTURES_TTL_S
    interval_s = 30

    def output_key(self, item_id: str) -> str:
        """Write to the shared departures namespace."""
        return keys.departures(item_id)


class StopLookupMixin[S]:
    """A provider that looks each stop up once, as what it needs of one doesn't change."""

    logger: logging.Logger
    # Stop id -> the stop it was resolved to. A stop is a few hundred bytes.
    stops: dict[str, S]
    # The warning for a stop the API doesn't know, with a %s for its id.
    unknown_stop: str

    def _stop(self, stop_id: str, resolve: Callable[[str], S | None]) -> S | None:
        """Return the stop, resolved the first time; None (and logged) if the API doesn't know it."""
        stop = self.stops.get(stop_id)
        if stop is None:
            # Not cached when it isn't known, so a stop the API learns about later is picked up.
            stop = resolve(stop_id)
            if stop is None:
                self.logger.warning(self.unknown_stop, stop_id)
                return None
            self.stops[stop_id] = stop
        return stop
