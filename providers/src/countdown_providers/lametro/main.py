"""The LA Metro provider: `v1:sub:lametro`'s rail stations and bus stops to `v1:departures:<stop id>`.

A stop id names its feed, as Metro's rail and bus GTFS stop ids overlap (81403 is in both):

- `LAMETRO:rail:<GTFS parent station>` (`LAMETRO:rail:80122S`, 7th Street / Metro Center Station): the trains both
  ways from all of the station's platforms (its child stops, `80122` for the A and E lines and `80211` for the B and D).
- `LAMETRO:bus:<GTFS stop_id>` (`LAMETRO:bus:3`): one side of the street, as Metro's bus stops have no parent stations.

Metro's predictions are Swiftly's GTFS-realtime TripUpdates, one feed for rail (agency `lametro-rail`) and one for bus
(`lametro`), each the whole network's (FEED_URL, with the key in the `Authorization` header, SWIFTLY_API_KEY). Each feed
is fetched at most once a cycle, whatever the batches, and kept for the cycle's other batches (FEED_REUSE), and only
while one of its stops is subscribed. A feed that can't be fetched leaves out its stops, so their stored departures stay
until their TTL rather than be written as "nothing due". A stop with nothing due is still written, with no departures.
Without a key the provider writes nothing, and says so once.

Each departure's line is a rail line's letter (route_id 801 is A, 802 B, 803 C, 804 E, 805 D, 807 K) or a bus route's
route_short_name; its destination the name of its trip's last stop (a rail platform's station's; for a bus trip, its
last stop time's destination_code where there is one, as many end at a layover past where the bus says it goes), as
Metro's trips have empty headsigns; its platform null; its vehicle id the GTFS-realtime trip id; its mode metro for
rail and bus for bus. A trip ending at the stop isn't a departure there.

The names, lines and each trip's last stop come from the static GTFS, one zip per feed (RAIL_GTFS_URL, BUS_GTFS_URL),
loaded when a stop of its feed is first asked for and again once a day (STATIC_EVERY); a failed load keeps the last
good copy. The bus zip's stop_times.txt is some 300 MB, so it's read as a stream and only each trip's last stop kept.
The bus route ids carry a suffix that changes at each shake-up (`2-13201`), so a realtime trip's line is found through
its trip id, or, for a trip the static GTFS doesn't have, its route id without the suffix.

Metro's terms (developer.metro.net/terms-conditions) ask that Metro be credited as the data's source and the data not be
altered: the times are stored as the feed predicts them, and the kiosk shows the credit.

The HTTP calls are synchronous (requests), so each batch runs in a worker thread (asyncio.to_thread), like the MTA's.
"""

import asyncio
import csv
import io
import logging
import os
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal

from google.transit import gtfs_realtime_pb2

from countdown_providers.api_calls import CallCounter
from countdown_providers.config import Settings
from countdown_providers.runner import serve
from countdown_shared.core.http_session import DEFAULT_TIMEOUT, retrying_session
from countdown_shared.core.log_format import configure_logging, error_reason
from countdown_shared.store import keys
from countdown_shared.store.models import Departure, StopDepartures

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    import requests

logger = logging.getLogger(__name__)

type Kind = Literal["rail", "bus"]

# Metro's static GTFS, rail and bus, as developer.metro.net links them.
RAIL_GTFS_URL = "https://gitlab.com/LACMTA/gtfs_rail/raw/master/gtfs_rail.zip"
BUS_GTFS_URL = "https://gitlab.com/LACMTA/gtfs_bus/raw/master/gtfs_bus.zip"
# Swiftly's GTFS-realtime TripUpdates for an agency, a protobuf, with the API key as the `Authorization` header's whole
# value (Swiftly's help centre, "API Use-cases: Real-time passenger information applications and integrations").
FEED_URL = "https://api.goswift.ly/real-time/{agency}/gtfs-rt-trip-updates"


@dataclass(frozen=True)
class Feed:
    """One of Metro's two networks: its Swiftly agency, its static GTFS and its stops' mode."""

    agency: str
    static_url: str
    mode: str


FEEDS: dict[Kind, Feed] = {
    "rail": Feed(agency="lametro-rail", static_url=RAIL_GTFS_URL, mode="metro"),
    "bus": Feed(agency="lametro", static_url=BUS_GTFS_URL, mode="bus"),
}
# Each rail line's letter, by its GTFS route_id: Metro's rail routes have no route_short_name.
RAIL_LETTERS = {"801": "A", "802": "B", "803": "C", "804": "E", "805": "D", "807": "K"}
STOP_PREFIX = "LAMETRO:"
# How long the feeds fetched for one batch serve the next: the rest of the cycle's batches, not the next cycle's.
FEED_REUSE = timedelta(seconds=15)
# How often the static GTFS is loaded again: the bus routes change at each shake-up.
STATIC_EVERY = timedelta(days=1)
# The most departures kept for a stop, soonest first: more than any screen shows.
PER_STOP = 20
# The static GTFS's download can be 22 MB (bus).
STATIC_TIMEOUT = 120

_SKIPPED = gtfs_realtime_pb2.TripUpdate.StopTimeUpdate.SKIPPED
_NO_DATA = gtfs_realtime_pb2.TripUpdate.StopTimeUpdate.NO_DATA
_CANCELED = gtfs_realtime_pb2.TripDescriptor.CANCELED


def parse_stop_id(stop_id: str) -> tuple[Kind, str] | None:
    """Return the feed and GTFS stop of `LAMETRO:<rail|bus>:<id>` (`LAMETRO:bus:3` -> bus, 3); None for any other."""
    kind, _, gtfs_id = stop_id.removeprefix(STOP_PREFIX).partition(":")
    if not stop_id.startswith(STOP_PREFIX) or not gtfs_id:
        return None
    if kind == "rail":
        return "rail", gtfs_id
    if kind == "bus":
        return "bus", gtfs_id
    return None


def base_route(route_id: str) -> str:
    """Return a route id without the shake-up's suffix (`2-13201` -> `2`); a rail route's (`801`) as it is."""
    base, _, suffix = route_id.rpartition("-")
    return base if base and suffix.isdigit() else route_id


@dataclass(frozen=True, slots=True)
class Trip:
    """What a scheduled trip says, as the static GTFS has it."""

    line: str
    last_stop: str
    destination: str


@dataclass(frozen=True)
class StaticData:
    """One feed's static GTFS, kept to what departures need."""

    # The stops a subscription may name, each with the stops its trains or buses call at: a rail station's platforms,
    # a bus stop itself.
    stops: dict[str, tuple[str, ...]]
    # Every stop's name to show: a stop that can be subscribed to's, and a destination's (a rail platform's station's).
    names: dict[str, str]
    # Each route's line by its route id without the suffix, for a realtime trip the static GTFS doesn't have.
    lines: dict[str, str]
    # By trip id.
    trips: dict[str, Trip]
    loaded_at: datetime

    def line_of(self, route_id: str) -> str:
        """Return the line of a realtime route id."""
        base = base_route(route_id)
        return self.lines.get(base) or RAIL_LETTERS.get(base) or base


@dataclass(frozen=True, slots=True)
class Call:
    """One trip's predicted call at a stop."""

    at: datetime
    trip_id: str
    line: str
    destination: str


@dataclass
class Snapshot:
    """One feed's predictions, by stop, as fetched at `fetched_at`; `failed` if it couldn't be fetched."""

    fetched_at: datetime
    calls: dict[str, list[Call]] = field(default_factory=dict)
    failed: bool = False


def _rows(archive: zipfile.ZipFile, name: str) -> Iterator[dict[str, str]]:
    """Stream a GTFS file's rows, never holding the whole file."""
    with archive.open(name) as raw, io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as text:
        yield from csv.DictReader(text)


def _last_stops(archive: zipfile.ZipFile) -> dict[str, tuple[str, str]]:
    """Return each trip's last stop and its stop time's destination_code (or ""), by trip id.

    Reads stop_times.txt as a stream (the bus's is some 300 MB), keeping one row a trip.
    """
    last: dict[str, tuple[int, str, str]] = {}
    with archive.open("stop_times.txt") as raw, io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as text:
        reader = csv.reader(text)
        header = next(reader)
        trip_at, stop_at, sequence_at = header.index("trip_id"), header.index("stop_id"), header.index("stop_sequence")
        destination_at = header.index("destination_code") if "destination_code" in header else None
        for row in reader:
            sequence = int(row[sequence_at])
            known = last.get(row[trip_at])
            if known is None or sequence > known[0]:
                destination = row[destination_at] if destination_at is not None else ""
                last[row[trip_at]] = (sequence, row[stop_at], destination)
    return {trip_id: (stop, destination) for trip_id, (_, stop, destination) in last.items()}


def _read_stops(archive: zipfile.ZipFile) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """Return every stop's own name, each platform's parent station, and the stations (location_type 1)."""
    own_names: dict[str, str] = {}
    parents: dict[str, str] = {}
    stations: list[str] = []
    for row in _rows(archive, "stops.txt"):
        stop_id = row.get("stop_id") or ""
        if not stop_id:
            continue
        own_names[stop_id] = row.get("stop_name") or ""
        location_type = row.get("location_type") or "0"
        if location_type == "1":
            stations.append(stop_id)
        elif location_type == "0" and (parent := row.get("parent_station")):
            parents[stop_id] = parent
    return own_names, parents, stations


def _read_routes(kind: Kind, archive: zipfile.ZipFile) -> dict[str, str]:
    """Return each route's line by its route id: a rail line's letter, a bus route's short name."""
    route_lines: dict[str, str] = {}
    for row in _rows(archive, "routes.txt"):
        route_id = row.get("route_id") or ""
        base = base_route(route_id)
        short_name = row.get("route_short_name") or ""
        route_lines[route_id] = (RAIL_LETTERS.get(base) if kind == "rail" else None) or short_name or base
    return route_lines


def _read_trips(
    kind: Kind, archive: zipfile.ZipFile, route_lines: dict[str, str], names: dict[str, str]
) -> dict[str, Trip]:
    """Return each trip's line, last stop and destination, by trip id.

    A rail trip's destination is its last stop's station's name (`names`). A bus trip's is its last stop time's
    destination_code where the GTFS has one, as a fifth of Metro's bus trips end at a layover ("Vermont Station
    Layover") past the stop the bus says it goes to ("Vermont / Athens Station"); else its last stop's name.
    """
    last_stops = _last_stops(archive)
    trips: dict[str, Trip] = {}
    for row in _rows(archive, "trips.txt"):
        trip_id = row.get("trip_id") or ""
        if not trip_id or trip_id not in last_stops:
            continue
        last_stop, destination_code = last_stops[trip_id]
        destination = (destination_code if kind == "bus" else "") or names.get(last_stop, "")
        route_id = row.get("route_id") or ""
        trip = Trip(route_lines.get(route_id) or base_route(route_id), last_stop, destination)
        trips[trip_id] = trip
        # The bus trips' other id, in case the realtime feed names them by it.
        if event_id := row.get("trip_id_event"):
            trips.setdefault(event_id, trip)
    return trips


def read_static(kind: Kind, gtfs_zip: bytes, loaded_at: datetime) -> StaticData:
    """Read one feed's static GTFS: its stops and stations, its routes' lines and its trips' last stops."""
    with zipfile.ZipFile(io.BytesIO(gtfs_zip)) as archive:
        own_names, parents, stations = _read_stops(archive)
        stops: dict[str, tuple[str, ...]]
        if kind == "rail":
            platforms: dict[str, list[str]] = {station: [] for station in stations}
            for stop_id, parent in parents.items():
                if parent in platforms:
                    platforms[parent].append(stop_id)
            stops = {station: tuple(children) for station, children in platforms.items()}
            # A rail platform goes by its station's name ("Downtown Long Beach Station"), not its own ("... - Metro A
            # Line").
            names = {stop_id: own_names.get(parents.get(stop_id, ""), name) for stop_id, name in own_names.items()}
        else:
            stops = {stop_id: (stop_id,) for stop_id in own_names}
            names = own_names
        route_lines = _read_routes(kind, archive)
        trips = _read_trips(kind, archive, route_lines, names)
    lines = {base_route(route_id): line for route_id, line in route_lines.items()}
    return StaticData(stops=stops, names=names, lines=lines, trips=trips, loaded_at=loaded_at)


def index_feed(feed: gtfs_realtime_pb2.FeedMessage, static: StaticData) -> dict[str, list[Call]]:
    """Return each trip's calls in `feed`, by stop; not where its trip ends rather than leaves, nor a skipped one."""
    calls: dict[str, list[Call]] = {}
    for entity in feed.entity:
        if not entity.HasField("trip_update"):
            continue
        update = entity.trip_update
        if update.trip.schedule_relationship == _CANCELED:
            continue
        updates = list(update.stop_time_update)
        if not updates:
            continue
        trip = static.trips.get(update.trip.trip_id)
        if trip is None:
            last_stop = updates[-1].stop_id
            line = static.line_of(update.trip.route_id)
            destination = static.names.get(last_stop, "")
        else:
            last_stop, line, destination = trip.last_stop, trip.line, trip.destination
        for stop_time in updates:
            if stop_time.stop_id == last_stop or stop_time.schedule_relationship in {_SKIPPED, _NO_DATA}:
                continue
            event = stop_time.departure if stop_time.departure.time else stop_time.arrival
            if not event.time:
                continue
            calls.setdefault(stop_time.stop_id, []).append(
                Call(datetime.fromtimestamp(event.time, UTC), update.trip.trip_id, line, destination)
            )
    return calls


def to_stop_departures(
    stop_id: str, kind: Kind, gtfs_id: str, static: StaticData, snapshot: Snapshot
) -> StopDepartures:
    """Turn the predictions at the stop (a station's every platform) into the stored model, soonest first."""
    mode = FEEDS[kind].mode
    due = sorted(
        (
            call
            for platform in static.stops[gtfs_id]
            for call in snapshot.calls.get(platform, [])
            if call.at >= snapshot.fetched_at
        ),
        key=lambda call: call.at,
    )
    return StopDepartures(
        fetched_at=snapshot.fetched_at,
        stop_id=stop_id,
        name=static.names.get(gtfs_id, ""),
        mode=mode,
        departures=[
            Departure(
                line=call.line,
                destination=call.destination,
                expected_at=call.at,
                platform=None,
                mode=mode,
                vehicle_id=call.trip_id or None,
                scheduled=False,
            )
            for call in due[:PER_STOP]
        ],
    )


class LaMetroProvider:
    """Departures for LA Metro rail stations and bus stops, from Swiftly's GTFS-realtime feeds (SWIFTLY_API_KEY)."""

    id = "lametro"
    name = keys.LAMETRO
    ttl_s = keys.DEPARTURES_TTL_S
    interval_s = 30
    # Each feed is fetched once a cycle however many stops, so a few large batches cost no more than one.
    batch_size = 100

    def __init__(
        self,
        session: requests.Session,
        api_key: str | None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Ask Swiftly through `session` with `api_key` (none: write nothing); `now` stamps fetched_at."""
        self.session = session
        self.calls = CallCounter()
        self.api_key = api_key
        self.now = now
        self.static: dict[Kind, StaticData] = {}
        self.snapshots: dict[Kind, Snapshot] = {}
        if not api_key:
            logger.warning("No SWIFTLY_API_KEY: LA Metro's departures won't be fetched")

    def output_key(self, item_id: str) -> str:
        """Write to the shared departures namespace."""
        return keys.departures(item_id)

    async def fetch(self, ids: list[str]) -> dict[str, StopDepartures]:
        """Fetch the stops' departures, leaving out (and logging) those Metro doesn't know or couldn't answer for.

        Raises (failing the batch) if none of the feeds its stops need could be read.
        """
        return await asyncio.to_thread(self._fetch_blocking, ids)

    def _fetch_blocking(self, ids: list[str]) -> dict[str, StopDepartures]:
        if not self.api_key:
            return {}
        wanted: dict[str, tuple[Kind, str]] = {}
        for stop_id in ids:
            parsed = parse_stop_id(stop_id)
            if parsed is None:
                logger.warning("%s isn't an LA Metro stop id", stop_id)
                continue
            wanted[stop_id] = parsed

        ready = self._ready(dict.fromkeys(kind for kind, _ in wanted.values()))
        if wanted and not ready:
            msg = "none of LA Metro's feeds could be read"
            raise RuntimeError(msg)

        results: dict[str, StopDepartures] = {}
        for stop_id, (kind, gtfs_id) in wanted.items():
            if kind not in ready:
                logger.warning("No departures for %s this cycle: LA Metro's %s feed couldn't be read", stop_id, kind)
                continue
            static, snapshot = ready[kind]
            if gtfs_id not in static.stops:
                logger.warning("%s isn't a stop LA Metro's %s GTFS knows", stop_id, kind)
                continue
            results[stop_id] = to_stop_departures(stop_id, kind, gtfs_id, static, snapshot)
        return results

    def _ready(self, kinds: Iterable[Kind]) -> dict[Kind, tuple[StaticData, Snapshot]]:
        """Return each feed's static data and this cycle's predictions; not a feed either couldn't be read for."""
        ready: dict[Kind, tuple[StaticData, Snapshot]] = {}
        for kind in kinds:
            try:
                static = self._static(kind)
            except Exception as e:  # noqa: BLE001 -- one feed mustn't lose the other's stops
                logger.warning("Couldn't load LA Metro's %s GTFS: %s", kind, error_reason(e))
                continue
            snapshot = self._snapshot(kind, static)
            if not snapshot.failed:
                ready[kind] = (static, snapshot)
        return ready

    def _static(self, kind: Kind) -> StaticData:
        """Return the feed's static data, loaded again if older than STATIC_EVERY; the last one if that fails."""
        now = self.now()
        last = self.static.get(kind)
        if last is not None and now - last.loaded_at < STATIC_EVERY:
            return last
        try:
            response = self.session.get(FEEDS[kind].static_url, timeout=STATIC_TIMEOUT)
            response.raise_for_status()
            static = read_static(kind, response.content, now)
        except Exception as e:
            if last is None:
                raise
            logger.warning("Couldn't load LA Metro's %s GTFS again; keeping the last: %s", kind, error_reason(e))
            # Not asked again until a cycle STATIC_EVERY on.
            self.static[kind] = StaticData(last.stops, last.names, last.lines, last.trips, now)
            return self.static[kind]
        self.static[kind] = static
        logger.info("Loaded LA Metro's %s GTFS: %d stops, %d trips", kind, len(static.stops), len(static.trips))
        return static

    def _snapshot(self, kind: Kind, static: StaticData) -> Snapshot:
        """Return the feed's predictions: this cycle's if another batch fetched them (or failed to), else now's."""
        now = self.now()
        last = self.snapshots.get(kind)
        if last is not None and now - last.fetched_at < FEED_REUSE:
            return last
        snapshot = Snapshot(fetched_at=now)
        try:
            response = self.session.get(
                FEED_URL.format(agency=FEEDS[kind].agency),
                headers={"Authorization": self.api_key or "", "Accept": "application/x-protobuf"},
                timeout=DEFAULT_TIMEOUT,
            )
            response.raise_for_status()
            feed = gtfs_realtime_pb2.FeedMessage()
            feed.ParseFromString(response.content)
            snapshot.calls = index_feed(feed, static)
        except Exception as e:  # noqa: BLE001 -- its stops keep what was stored
            logger.warning("Couldn't fetch LA Metro's %s feed: %s", FEEDS[kind].agency, error_reason(e))
            snapshot.failed = True
        self.snapshots[kind] = snapshot
        return snapshot


def main() -> None:
    """Run the `countdown-provider-lametro` console script, with Swiftly's key from SWIFTLY_API_KEY."""
    configure_logging()
    # countdown_shared's retrying session: retries connection errors and 502/503/504 with backoff.
    provider = LaMetroProvider(retrying_session(), os.environ.get("SWIFTLY_API_KEY") or None)
    provider.calls.watch(provider.session)
    asyncio.run(serve(provider, Settings.from_env()))


if __name__ == "__main__":
    main()
