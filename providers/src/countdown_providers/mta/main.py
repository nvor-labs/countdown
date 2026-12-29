"""The MTA providers: `v1:sub:mta`'s subway stations to `v1:departures:<stop id>`, and the subway's alerts.

Two providers in one process (runner.serve_all):

- **Departures** (MtaSubwayProvider). A stop id is `MTA:<GTFS parent station>` (`MTA:127`, Times Sq-42 St). NYC
  Transit publishes its trains' predictions as eight GTFS-realtime feeds, one per group of lines (FEEDS), each the whole
  network's for its lines. So every feed is fetched once a cycle, whatever the stations, and kept for the cycle's
  other batches (FEED_REUSE). A station's departures are the predictions for its two platforms, `<parent>N` and
  `<parent>S`, each labelled with the MTA's own name for its direction ("Uptown", "Manhattan"), from its station list
  (STATIONS_URL), and each train's destination is the station its trip ends at. A train ending its trip at the
  station isn't a departure. A station with nothing due is still written, with no departures.

  The stations' names and the lines' letters come from the static GTFS (STATIC_GTFS_URL), loaded as the provider
  starts and again once a day (STATIC_EVERY). A feed that can't be fetched leaves out the stations its lines serve
  (by the station list's daytime routes), so their stored departures stay until their TTL rather than be written as
  "nothing due"; the others are written as usual.

  Each departure's line is the trip's GTFS route id as the feed has it ("1", "A", "GS", "6X" for the 6's express),
  the same ids the alerts name their routes by.

- **Alerts** (MtaAlertsProvider). The MTA's subway service alerts (ALERTS_URL, its GTFS-realtime alerts as JSON), for
  the whole network at once, so one key, `v1:notices:mta-alerts`, written while any station is in `v1:sub:mta` and
  not asked for while none is. Each alert is kept to what a notice board uses (models.MtaAlert); planned work is kept
  with its active periods, and the reader picks out what's in force.

Every feed is keyless. The HTTP calls are synchronous (requests), so each batch runs in a worker thread
(asyncio.to_thread), like the TfL provider's.
"""

import asyncio
import csv
import io
import logging
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from google.transit import gtfs_realtime_pb2
from pydantic import ValidationError

from countdown_providers.api_calls import CallCounter
from countdown_providers.config import Settings
from countdown_providers.runner import serve_all
from countdown_shared.core.http_session import DEFAULT_TIMEOUT, retrying_session
from countdown_shared.core.log_format import configure_logging, error_reason
from countdown_shared.store import keys
from countdown_shared.store.models import Departure, StopDepartures
from countdown_shared.store.mta import MtaActivePeriod, MtaAlert, StoredMtaAlerts

if TYPE_CHECKING:
    from collections.abc import Callable

    import requests

logger = logging.getLogger(__name__)

# The subway's static GTFS (stops.txt, routes.txt). The MTA's developer page links to
# http://web.mta.info/developers/data/nyct/subway/google_transit.zip, which redirects here.
STATIC_GTFS_URL = "https://rrgtfsfeeds.s3.amazonaws.com/gtfs_subway.zip"
# The MTA's subway station list (the old web.mta.info Stations.csv, now on data.ny.gov): each GTFS stop's direction
# labels (north_direction_label, south_direction_label) and daytime routes. It returns 1000 rows unless given a $limit;
# the list has about 500.
STATIONS_URL = "https://data.ny.gov/resource/39hk-dx4f.csv?$limit=5000"
FEEDS_URL = "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/nyct%2Fgtfs"
ALERTS_URL = "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/camsys%2Fsubway-alerts.json"
# Each realtime feed, by the suffix of its URL (after FEEDS_URL), and the lines it predicts, as the station list's
# daytime routes name them: the shuttles are all S (the 42 St shuttle's in the first feed, Franklin Av's and
# Rockaway Park's in the A C E's), the Staten Island Railway SIR.
FEEDS: dict[str, frozenset[str]] = {
    "": frozenset({"1", "2", "3", "4", "5", "6", "7", "S"}),
    "-ace": frozenset({"A", "C", "E", "S"}),
    "-bdfm": frozenset({"B", "D", "F", "M"}),
    "-g": frozenset({"G"}),
    "-jz": frozenset({"J", "Z"}),
    "-nqrw": frozenset({"N", "Q", "R", "W"}),
    "-l": frozenset({"L"}),
    "-si": frozenset({"SIR"}),
}
STOP_PREFIX = "MTA:"
# How long the feeds fetched for one batch serve the next: the rest of the cycle's batches, not the next cycle's.
FEED_REUSE = timedelta(seconds=15)
# How often the static GTFS and the station list are loaded again, for new stations and renamed ones.
STATIC_EVERY = timedelta(days=1)
# The most departures kept for each direction of a station, soonest first: more than any screen shows.
PER_DIRECTION = 10
# A station's directions when the station list has no label for one (a terminal's), by the platform's suffix.
DEFAULT_DIRECTIONS = {"N": "Northbound", "S": "Southbound"}


def parent_of(stop_id: str) -> str | None:
    """Return the GTFS parent station of `MTA:<parent>` (`MTA:127` -> `127`), or None for any other id."""
    if not stop_id.startswith(STOP_PREFIX):
        return None
    return stop_id.removeprefix(STOP_PREFIX) or None


@dataclass(frozen=True)
class Station:
    """A station as the station list has it: its direction labels, by platform suffix, and its daytime lines."""

    directions: dict[str, str]
    lines: frozenset[str]


@dataclass(frozen=True)
class StaticData:
    """What the static GTFS and the station list say: the stations' names and directions."""

    # Every stop's name (a parent station's and each of its platforms'), by GTFS stop id.
    names: dict[str, str]
    # By GTFS parent station; empty when the station list couldn't be read.
    stations: dict[str, Station]
    loaded_at: datetime


@dataclass(frozen=True)
class Call:
    """One train's predicted call at a platform."""

    at: datetime
    trip_id: str
    route_id: str
    # The stop its trip ends at.
    last_stop: str


@dataclass
class Snapshot:
    """Every feed's predictions, by platform, as fetched at `fetched_at`, and the feeds that couldn't be fetched."""

    fetched_at: datetime
    calls: dict[str, list[Call]] = field(default_factory=dict)
    failed: set[str] = field(default_factory=set)


def read_static(gtfs_zip: bytes, stations_csv: str | None, loaded_at: datetime) -> StaticData:
    """Read the static GTFS's stops, and the station list's directions and lines (if there is one)."""
    with zipfile.ZipFile(io.BytesIO(gtfs_zip)) as archive:
        stops = _rows(archive.read("stops.txt").decode("utf-8-sig"))
    names = {row["stop_id"]: row["stop_name"] for row in stops if row.get("stop_id") and row.get("stop_name")}
    stations: dict[str, Station] = {}
    for row in _rows(stations_csv or ""):
        stop_id = (row.get("gtfs_stop_id") or "").strip()
        if not stop_id:
            continue
        directions = {
            suffix: label
            for suffix, column in (("N", "north_direction_label"), ("S", "south_direction_label"))
            if (label := (row.get(column) or "").strip())
        }
        stations[stop_id] = Station(directions, frozenset((row.get("daytime_routes") or "").split()))
    return StaticData(names, stations, loaded_at)


def _rows(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text)))


def index_feed(feed: gtfs_realtime_pb2.FeedMessage, calls: dict[str, list[Call]]) -> None:
    """Add each trip's calls in `feed` to `calls`, by platform; not a trip's last, where it ends rather than leaves."""
    for entity in feed.entity:
        if not entity.HasField("trip_update"):
            continue
        update = entity.trip_update
        updates = list(update.stop_time_update)
        if not updates:
            continue
        last_stop = updates[-1].stop_id
        for stop_time in updates[:-1]:
            event = stop_time.departure if stop_time.HasField("departure") else stop_time.arrival
            if not event.time:
                continue
            calls.setdefault(stop_time.stop_id, []).append(
                Call(
                    at=datetime.fromtimestamp(event.time, UTC),
                    trip_id=update.trip.trip_id,
                    route_id=update.trip.route_id,
                    last_stop=last_stop,
                )
            )


def to_stop_departures(stop_id: str, parent: str, static: StaticData, snapshot: Snapshot) -> StopDepartures:
    """Turn the predictions at the station's two platforms into the stored model, soonest first."""
    station = static.stations.get(parent)
    departures: list[Departure] = []
    for suffix, default in DEFAULT_DIRECTIONS.items():
        direction = (station.directions.get(suffix) if station else None) or default
        due = sorted(
            (call for call in snapshot.calls.get(f"{parent}{suffix}", []) if call.at >= snapshot.fetched_at),
            key=lambda call: call.at,
        )
        departures += [
            Departure(
                line=call.route_id,
                destination=static.names.get(call.last_stop) or static.names.get(call.last_stop[:-1]) or "",
                expected_at=call.at,
                platform=direction,
                mode="subway",
                vehicle_id=call.trip_id or None,
                scheduled=False,
            )
            for call in due[:PER_DIRECTION]
        ]
    departures.sort(key=lambda departure: departure.expected_at)
    return StopDepartures(
        fetched_at=snapshot.fetched_at,
        stop_id=stop_id,
        name=static.names[parent],
        mode="subway",
        departures=departures,
    )


class MtaSubwayProvider:
    """Departures for New York City subway stations, from NYC Transit's GTFS-realtime feeds (keyless)."""

    id = "mta"
    name = keys.MTA
    ttl_s = keys.DEPARTURES_TTL_S
    interval_s = 30
    # The feeds are fetched once a cycle however many stations, so a few large batches cost no more than one.
    batch_size = 100

    def __init__(self, session: requests.Session, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        """Ask the MTA through `session`; `now` stamps fetched_at (a parameter for the tests)."""
        self.session = session
        self.calls = CallCounter()
        self.now = now
        self.static: StaticData | None = None
        self.snapshot: Snapshot | None = None

    def output_key(self, item_id: str) -> str:
        """Write to the shared departures namespace."""
        return keys.departures(item_id)

    async def fetch(self, ids: list[str]) -> dict[str, StopDepartures]:
        """Fetch the stations' departures, leaving out (and logging) those the MTA doesn't know or couldn't answer for.

        Raises (failing the batch) if the static GTFS has never been loaded or no feed could be fetched.
        """
        return await asyncio.to_thread(self._fetch_blocking, ids)

    def _fetch_blocking(self, ids: list[str]) -> dict[str, StopDepartures]:
        static = self._static()
        snapshot = self._snapshot()
        results: dict[str, StopDepartures] = {}
        for stop_id in ids:
            parent = parent_of(stop_id)
            if parent is None or parent not in static.names:
                logger.warning("%s isn't a subway station the MTA's GTFS knows", stop_id)
                continue
            if self._missing_feed(parent, static, snapshot):
                logger.warning("No departures for %s this cycle: a feed for its lines couldn't be fetched", stop_id)
                continue
            results[stop_id] = to_stop_departures(stop_id, parent, static, snapshot)
        return results

    @staticmethod
    def _missing_feed(parent: str, static: StaticData, snapshot: Snapshot) -> bool:
        """Whether a feed the station's lines are in failed; any failed feed, for one the station list doesn't have."""
        if not snapshot.failed:
            return False
        station = static.stations.get(parent)
        if station is None or not station.lines:
            return True
        return any(station.lines & FEEDS[suffix] for suffix in snapshot.failed)

    def _static(self) -> StaticData:
        """Return the static data, loaded again if it's older than STATIC_EVERY; the last one if that fails."""
        now = self.now()
        if self.static is not None and now - self.static.loaded_at < STATIC_EVERY:
            return self.static
        try:
            response = self.session.get(STATIC_GTFS_URL, timeout=60)
            response.raise_for_status()
            static = read_static(response.content, self._stations_csv(), now)
        except Exception as e:
            if self.static is None:
                raise
            logger.warning("Couldn't load the MTA's static GTFS again; keeping the last: %s", error_reason(e))
            # Not asked again until a cycle STATIC_EVERY on.
            self.static = StaticData(self.static.names, self.static.stations, now)
            return self.static
        if not static.stations and self.static is not None:
            static = StaticData(static.names, self.static.stations, now)
        self.static = static
        logger.info(
            "Loaded the MTA's static GTFS: %d stops, %d stations listed", len(static.names), len(static.stations)
        )
        return static

    def _stations_csv(self) -> str | None:
        """Return the MTA's station list; None if it can't be loaded (the directions fall back to north and south)."""
        try:
            response = self.session.get(STATIONS_URL, timeout=60)
            response.raise_for_status()
        except Exception as e:  # noqa: BLE001 -- the directions fall back to north and south
            logger.warning("Couldn't load the MTA's station list: %s", error_reason(e))
            return None
        return response.text

    def _snapshot(self) -> Snapshot:
        """Return every feed's predictions: this cycle's if another batch fetched them, else fetched now."""
        now = self.now()
        if self.snapshot is not None and now - self.snapshot.fetched_at < FEED_REUSE:
            return self.snapshot
        snapshot = Snapshot(fetched_at=now)
        for suffix in FEEDS:
            try:
                response = self.session.get(FEEDS_URL + suffix, timeout=DEFAULT_TIMEOUT)
                response.raise_for_status()
                feed = gtfs_realtime_pb2.FeedMessage()
                feed.ParseFromString(response.content)
            except Exception as e:  # noqa: BLE001 -- one feed mustn't lose the others' stations
                logger.warning("Couldn't fetch the MTA's nyct/gtfs%s feed: %s", suffix, error_reason(e))
                snapshot.failed.add(suffix)
                continue
            index_feed(feed, snapshot.calls)
        if len(snapshot.failed) == len(FEEDS):
            msg = "none of the MTA's subway feeds could be fetched"
            raise RuntimeError(msg)
        self.snapshot = snapshot
        return snapshot


def _english(text: dict[str, Any] | None) -> str | None:
    """Return a GTFS-realtime TranslatedString's English plain text (its "en", not "en-html"); None if it has none."""
    translations = (text or {}).get("translation") or []
    for language in ("en", None):
        for translation in translations:
            if translation.get("language") == language and translation.get("text"):
                return translation["text"]
    return None


def _period(period: dict[str, Any]) -> MtaActivePeriod:
    start, end = period.get("start"), period.get("end")
    return MtaActivePeriod(
        start=datetime.fromtimestamp(int(start), UTC) if start else None,
        end=datetime.fromtimestamp(int(end), UTC) if end else None,
    )


def to_alert(entity: dict[str, Any]) -> MtaAlert | None:
    """Turn one FeedEntity of the alerts feed into the stored MtaAlert; None for one that isn't an alert with text."""
    alert = entity.get("alert")
    header = _english((alert or {}).get("header_text"))
    if not entity.get("id") or not alert or not header:
        return None
    informed = alert.get("informed_entity") or []
    return MtaAlert(
        id=entity["id"],
        alert_type=(alert.get("transit_realtime.mercury_alert") or {}).get("alert_type") or None,
        # Each once, in the feed's order.
        route_ids=list(dict.fromkeys(item["route_id"] for item in informed if item.get("route_id"))),
        stop_ids=list(dict.fromkeys(item["stop_id"] for item in informed if item.get("stop_id"))),
        header_text=header,
        description_text=_english(alert.get("description_text")),
        active_periods=[_period(period) for period in alert.get("active_period") or []],
    )


def to_stored_alerts(payload: dict[str, Any], fetched_at: datetime) -> StoredMtaAlerts:
    """Turn the alerts feed into the stored model, leaving out (and counting in the log) any entity it can't read."""
    alerts: list[MtaAlert] = []
    unread = 0
    for entity in payload.get("entity") or []:
        try:
            alert = to_alert(entity)
        except ValidationError, TypeError, ValueError:
            alert = None
        if alert is None:
            unread += 1
            continue
        alerts.append(alert)
    if unread:
        logger.warning("Left out %d of the MTA's subway alerts that couldn't be read", unread)
    return StoredMtaAlerts(fetched_at=fetched_at, alerts=alerts)


class MtaAlertsProvider:
    """The subway's service alerts, for the whole network at once (keyless), while any station is subscribed."""

    id = "mta-alerts"
    name = keys.MTA
    ttl_s = keys.MTA_ALERTS_TTL_S
    # The MTA updates its alerts within a minute or two of a problem.
    interval_s = 2 * 60
    # Every subscribed station in one batch, so the feed is fetched once a cycle.
    batch_size = 10_000

    def __init__(self, session: requests.Session, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        """Ask the MTA through `session`; `now` stamps fetched_at (a parameter for the tests)."""
        self.session = session
        self.calls = CallCounter()
        self.now = now

    def output_key(self, item_id: str) -> str:  # noqa: ARG002 -- one key for the whole subway
        """Write to `v1:notices:mta-alerts`, whichever station: the one answer is for the whole subway."""
        return keys.MTA_ALERTS

    async def fetch(self, ids: list[str]) -> dict[str, StoredMtaAlerts]:
        """Fetch the subway's alerts if any station is subscribed; raises if the MTA can't be asked.

        Returned under one of the stations only: the runner writes a result per id, and every one would go to the same
        key. A failure raises, failing the batch, so the key keeps the last alerts until they expire.
        """
        if not ids:
            return {}
        return {ids[0]: await asyncio.to_thread(self._fetch_blocking)}

    def _fetch_blocking(self) -> StoredMtaAlerts:
        fetched_at = self.now()
        response = self.session.get(ALERTS_URL, timeout=DEFAULT_TIMEOUT)
        response.raise_for_status()
        stored = to_stored_alerts(response.json(), fetched_at)
        logger.debug("Fetched the MTA's subway alerts: %d", len(stored.alerts))
        return stored


def main() -> None:
    """Run the `countdown-provider-mta` console script. The MTA's feeds are keyless."""
    configure_logging()
    # countdown_shared's retrying sessions: retry connection errors and 502/503/504 with backoff. One each, as the two
    # run their batches in worker threads at once, and a requests session isn't shared across threads.
    providers = [MtaSubwayProvider(retrying_session()), MtaAlertsProvider(retrying_session())]
    for provider in providers:
        provider.calls.watch(provider.session)
    asyncio.run(serve_all(providers, Settings.from_env()))


if __name__ == "__main__":
    main()
