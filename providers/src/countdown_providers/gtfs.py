"""What the providers of departures from a GTFS-realtime feed share: its static GTFS, kept a day, and reading it."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from google.transit import gtfs_realtime_pb2

from countdown_providers.base import BatchProvider, utc_now
from countdown_providers.departures import DeparturesMixin
from countdown_shared.core.http_session import DEFAULT_TIMEOUT
from countdown_shared.core.log_format import error_reason
from countdown_shared.store.models import StopDepartures

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    import requests

# How often the static GTFS is loaded again, for what's new or renamed.
STATIC_EVERY = timedelta(days=1)
# How long the feeds fetched for one batch serve the next: the rest of the cycle's batches, not the next cycle's.
FEED_REUSE = timedelta(seconds=15)


@dataclass(frozen=True, kw_only=True)
class StaticGtfs:
    """What a provider keeps of a static GTFS, which it adds its own fields for."""

    loaded_at: datetime


class GtfsProvider[N: str, S: StaticGtfs](DeparturesMixin, BatchProvider[StopDepartures], ABC):
    """A provider of the departures in a network's (or several networks', each an N) GTFS-realtime feeds."""

    # The feeds are fetched once a cycle however many stops, so a few large batches cost no more than one.
    batch_size = 100

    def __init__(self, session: requests.Session, now: Callable[[], datetime] = utc_now) -> None:
        """Ask the API through `session`; `now` stamps fetched_at (a parameter for the tests)."""
        super().__init__(session, now)
        self.static: dict[N, S] = {}

    @abstractmethod
    def _static_name(self, network: N) -> str:
        """Return what the log calls the network's static GTFS."""

    @abstractmethod
    def _load_static(self, network: N, last: S | None, now: datetime) -> S:
        """Load the network's static GTFS, as of `now`; `last` is the one loaded before, if any."""

    def _static(self, network: N) -> S:
        """Return the network's static data, loaded again if older than STATIC_EVERY; the last one if that fails."""
        now = self.now()
        last = self.static.get(network)
        if last is not None and now - last.loaded_at < STATIC_EVERY:
            return last
        try:
            static = self._load_static(network, last, now)
        except Exception as e:
            if last is None:
                raise
            self.logger.warning(
                "Couldn't load %s again; keeping the last: %s", self._static_name(network), error_reason(e)
            )
            # Not asked again until a cycle STATIC_EVERY on.
            static = replace(last, loaded_at=now)
        self.static[network] = static
        return static

    def _read_feed(self, url: str, headers: Mapping[str, str] | None = None) -> gtfs_realtime_pb2.FeedMessage:
        """Fetch and read the realtime feed at `url`; raises if either fails."""
        response = self.session.get(url, headers=headers, timeout=DEFAULT_TIMEOUT)
        response.raise_for_status()
        feed = gtfs_realtime_pb2.FeedMessage()
        feed.ParseFromString(response.content)
        return feed
