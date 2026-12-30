"""The LA Metro provider against mocked feeds (responses): rail stations' and bus stops' departures.

The realtime feeds are GTFS-realtime protobufs, built here with gtfs-realtime-bindings; the static GTFS, rail and bus,
are zips of a few stops, routes and trips, built here too.
"""

import asyncio
import csv
import io
import zipfile
from datetime import UTC, datetime, timedelta

import fakeredis
import pytest
import requests
import responses
from google.transit import gtfs_realtime_pb2

from countdown_providers.gtfs import STATIC_EVERY
from countdown_providers.lametro.main import (
    BUS_GTFS_URL,
    FEED_URL,
    RAIL_GTFS_URL,
    LaMetroProvider,
    base_route,
    parse_stop_id,
)
from countdown_providers.runner import ProviderRunner
from countdown_shared.store import keys
from countdown_shared.store.models import StopDepartures

NOW = datetime(2026, 12, 1, 17, 0, tzinfo=UTC)
KEY = "test-key"
RAIL_FEED_URL = FEED_URL.format(agency="lametro-rail")
BUS_FEED_URL = FEED_URL.format(agency="lametro")

STOPS_HEADER = ["stop_id", "stop_name", "location_type", "parent_station"]
RAIL_STOPS = [
    ["80101S", "Downtown Long Beach Station", "1", ""],
    ["80101", "Downtown Long Beach Station", "0", "80101S"],
    ["80122S", "7th Street / Metro Center Station", "1", ""],
    ["80122", "7th Street / Metro Center Station - Metro A & E Lines", "0", "80122S"],
    ["80211", "7th Street / Metro Center Station - Metro B & D Lines", "0", "80122S"],
    ["80122A", "7th Street / Metro Center Station - 7th & Figueroa Elevator", "2", "80122S"],
    ["80139S", "APU / Citrus College Station", "1", ""],
    ["80139", "APU / Citrus College Station", "0", "80139S"],
    ["80201S", "Union Station", "1", ""],
    ["80201", "Union Station - Metro B & D Lines", "0", "80201S"],
    ["80214S", "North Hollywood Station", "1", ""],
    ["80214", "North Hollywood Station - Metro B Line", "0", "80214S"],
    # Its id is a bus stop's too.
    ["81403S", "Rail Overlap Station", "1", ""],
    ["81403", "Rail Overlap Station", "0", "81403S"],
]
RAIL_ROUTES = [["801", ""], ["802", ""]]
# trip_id, route_id, its stops in order.
RAIL_TRIPS = [
    ("A-south", "801", ["80139", "80122", "80101"]),
    ("A-north", "801", ["80101", "80122", "80139"]),
    ("B-west", "802", ["80201", "80211", "80214"]),
    ("B-ends", "802", ["80214", "80211"]),
]
BUS_STOPS = [
    ["3", "Jefferson / 10th", "", ""],
    ["81403", "Bus Overlap / Stop", "", ""],
    ["9", "Vermont / Athens Station", "", ""],
    ["15", "Westwood / Wilshire", "", ""],
    ["20", "Quiet / Corner", "", ""],
    ["99", "Vermont Station Layover", "", ""],
]
BUS_ROUTES = [["2-13201", "2"], ["10-13201", "10/48"]]
BUS_TRIPS = [
    ("2-east", "2-13201", ["15", "3", "9"]),
    ("10-west", "10-13201", ["9", "81403", "3", "15"]),
    # Ends at a layover past the stop it says it goes to.
    ("206-layover", "2-13201", ["20", "9", "99"]),
]
# Each trip's last stop time's destination_code, where Metro's GTFS gives one: the bus's sign.
DESTINATION_CODES = {"206-layover": "Vermont / Athens Station"}


def csv_text(header: list[str], rows: list[list[str]]) -> str:
    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(header)
    writer.writerows(rows)
    return text.getvalue()


def static_zip(stops: list[list[str]], routes: list[list[str]], trips: list[tuple[str, str, list[str]]]) -> bytes:
    """Return a static GTFS of `stops`, `routes` and `trips`, each trip's stop times in order."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("stops.txt", csv_text(STOPS_HEADER, stops))
        archive.writestr("routes.txt", csv_text(["route_id", "route_short_name"], routes))
        archive.writestr(
            "trips.txt",
            csv_text(["route_id", "trip_id", "trip_headsign"], [[route, trip, ""] for trip, route, _ in trips]),
        )
        # Out of order, as nothing promises they're sorted.
        times = [
            [trip, str(sequence), stop, DESTINATION_CODES.get(trip, "")]
            for trip, _, stops in trips
            for sequence, stop in enumerate(stops, 1)
        ]
        header = ["trip_id", "stop_sequence", "stop_id", "destination_code"]
        archive.writestr("stop_times.txt", csv_text(header, times[::-1]))
    return buffer.getvalue()


def at(minutes: float, start: datetime = NOW) -> int:
    return int((start + timedelta(minutes=minutes)).timestamp())


def feed(*trips: tuple[str, str, list[tuple[str, float]]], start: datetime = NOW) -> bytes:
    """Return a GTFS-realtime feed of `trips`: each a trip id, route id and (stop id, minutes from `start`) calls."""
    message = gtfs_realtime_pb2.FeedMessage()
    message.header.gtfs_realtime_version = "2.0"
    message.header.timestamp = int(NOW.timestamp())
    for index, (trip_id, route_id, calls) in enumerate(trips):
        entity = message.entity.add()
        entity.id = str(index)
        entity.trip_update.trip.trip_id = trip_id
        entity.trip_update.trip.route_id = route_id
        for stop_id, minutes in calls:
            update = entity.trip_update.stop_time_update.add()
            update.stop_id = stop_id
            update.arrival.time = at(minutes, start)
            update.departure.time = at(minutes, start)
    return message.SerializeToString()


RAIL_TRIPS_NOW = (
    ("A-south", "801", [("80122", 2), ("80101", 30)]),
    ("A-north", "801", [("80122", 4), ("80139", 50)]),
    ("B-west", "802", [("80211", 3), ("80214", 20)]),
    # Already left.
    ("A-gone", "801", [("80122", -1), ("80101", 25)]),
    # Ends at 7th Street / Metro Center: not a departure there.
    ("B-ends", "802", [("80211", 6)]),
    ("Overlap", "801", [("81403", 7), ("80101", 20)]),
)
BUS_TRIPS_NOW = (
    ("2-east", "2-13201", [("3", 1), ("9", 10)]),
    ("10-west", "10-13201", [("81403", 5), ("3", 8), ("15", 20)]),
    # A trip the static GTFS doesn't have: its line from its route id, its destination from its last call.
    ("new-trip", "2-13301", [("3", 12), ("15", 30)]),
)
RAIL = feed(*RAIL_TRIPS_NOW)
BUS = feed(*BUS_TRIPS_NOW)


@pytest.fixture
def metro():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.get(RAIL_GTFS_URL, body=static_zip(RAIL_STOPS, RAIL_ROUTES, RAIL_TRIPS))
        rsps.get(BUS_GTFS_URL, body=static_zip(BUS_STOPS, BUS_ROUTES, BUS_TRIPS))
        rsps.get(RAIL_FEED_URL, body=RAIL)
        rsps.get(BUS_FEED_URL, body=BUS)
        yield rsps


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def provider(clock: Clock | None = None, api_key: str | None = KEY) -> LaMetroProvider:
    return LaMetroProvider(requests.Session(), api_key, now=clock or Clock())


def fetch(lametro: LaMetroProvider, ids: list[str]) -> dict[str, StopDepartures]:
    return asyncio.run(lametro.fetch(ids))


def calls_to(metro, url: str) -> int:
    return sum(call.request.url == url for call in metro.calls)


@pytest.mark.parametrize(
    ("stop_id", "parsed"),
    [
        ("LAMETRO:rail:80122S", ("rail", "80122S")),
        ("LAMETRO:bus:3", ("bus", "3")),
        ("LAMETRO:tram:3", None),
        ("LAMETRO:bus:", None),
        ("MTA:127", None),
    ],
)
def test_a_stop_id_names_its_feed_and_gtfs_stop(stop_id, parsed):
    assert parse_stop_id(stop_id) == parsed


@pytest.mark.parametrize(("route_id", "base"), [("2-13201", "2"), ("801", "801"), ("910/950-13201", "910/950")])
def test_a_bus_route_id_loses_its_shake_up_suffix(route_id, base):
    assert base_route(route_id) == base


def test_a_rail_station_is_every_platforms_trains_both_ways_by_letter_and_destination(metro):
    stored = fetch(provider(), ["LAMETRO:rail:80122S"])["LAMETRO:rail:80122S"]

    assert (stored.stop_id, stored.name, stored.mode, stored.modes) == (
        "LAMETRO:rail:80122S",
        "7th Street / Metro Center Station",
        "metro",
        [],
    )
    assert stored.fetched_at == NOW
    assert [(d.line, d.destination, d.expected_at, d.vehicle_id) for d in stored.departures] == [
        ("A", "Downtown Long Beach Station", NOW + timedelta(minutes=2), "A-south"),
        ("B", "North Hollywood Station", NOW + timedelta(minutes=3), "B-west"),
        ("A", "APU / Citrus College Station", NOW + timedelta(minutes=4), "A-north"),
    ]
    assert {(d.platform, d.mode, d.scheduled) for d in stored.departures} == {(None, "metro", False)}
    # The Swiftly key goes as the Authorization header, and only to Swiftly.
    feed_call = next(call for call in metro.calls if call.request.url == RAIL_FEED_URL)
    assert feed_call.request.headers["Authorization"] == KEY
    static_call = next(call for call in metro.calls if call.request.url == RAIL_GTFS_URL)
    assert "Authorization" not in static_call.request.headers


def test_a_bus_stop_is_its_routes_short_names_to_their_last_stops(metro):
    stored = fetch(provider(), ["LAMETRO:bus:3"])["LAMETRO:bus:3"]

    assert (stored.name, stored.mode) == ("Jefferson / 10th", "bus")
    assert [(d.line, d.destination, d.expected_at, d.vehicle_id) for d in stored.departures] == [
        ("2", "Vermont / Athens Station", NOW + timedelta(minutes=1), "2-east"),
        ("10/48", "Westwood / Wilshire", NOW + timedelta(minutes=8), "10-west"),
        ("2", "Westwood / Wilshire", NOW + timedelta(minutes=12), "new-trip"),
    ]
    assert {(d.platform, d.mode, d.scheduled) for d in stored.departures} == {(None, "bus", False)}
    # The rail feed isn't asked for while no rail station is.
    assert calls_to(metro, RAIL_FEED_URL) == calls_to(metro, RAIL_GTFS_URL) == 0


def test_a_bus_trip_ending_at_a_layover_goes_where_its_sign_says(metro):
    metro.replace(responses.GET, BUS_FEED_URL, body=feed(("206-layover", "2-13201", [("20", 2), ("9", 5), ("99", 8)])))

    stored = fetch(provider(), ["LAMETRO:bus:20"])["LAMETRO:bus:20"]

    assert [(d.line, d.destination) for d in stored.departures] == [("2", "Vermont / Athens Station")]


def test_a_stop_id_in_both_feeds_stays_apart(metro):
    results = fetch(provider(), ["LAMETRO:rail:81403S", "LAMETRO:bus:81403", "LAMETRO:rail:81403"])

    rail, bus = results["LAMETRO:rail:81403S"], results["LAMETRO:bus:81403"]
    assert rail.name == "Rail Overlap Station"
    assert [(d.line, d.vehicle_id) for d in rail.departures] == [("A", "Overlap")]
    assert bus.name == "Bus Overlap / Stop"
    assert [(d.line, d.vehicle_id) for d in bus.departures] == [("10/48", "10-west")]
    # A platform isn't a rail stop id: the station is.
    assert "LAMETRO:rail:81403" not in results


def test_a_stop_with_nothing_due_is_written_with_no_departures(metro):
    stored = fetch(provider(), ["LAMETRO:bus:20"])["LAMETRO:bus:20"]

    assert stored.departures == []
    assert stored.name == "Quiet / Corner"


def test_a_stop_the_gtfs_doesnt_know_is_left_out_and_logged(metro, caplog):
    with caplog.at_level("WARNING", logger="countdown_providers.lametro.main"):
        results = fetch(provider(), ["LAMETRO:bus:404", "MTA:127", "LAMETRO:bus:3"])

    assert list(results) == ["LAMETRO:bus:3"]
    assert caplog.messages == [
        "MTA:127 isn't an LA Metro stop id",
        "LAMETRO:bus:404 isn't a stop LA Metro's bus GTFS knows",
    ]


def test_without_a_key_nothing_is_fetched_or_written(metro, caplog):
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    with caplog.at_level("WARNING", logger="countdown_providers.lametro.main"):
        lametro = provider(api_key=None)

        async def cycle():
            await redis.sadd(keys.subscription(keys.LAMETRO), "LAMETRO:bus:3", "LAMETRO:rail:80122S")
            runner = ProviderRunner(lametro, redis)
            return await runner.run_cycle() + await runner.run_cycle()

        assert asyncio.run(cycle()) == 0

    assert asyncio.run(redis.get(keys.departures("LAMETRO:bus:3"))) is None
    assert len(metro.calls) == 0
    assert caplog.messages == ["No SWIFTLY_API_KEY: LA Metro's departures won't be fetched"]


def test_each_feed_is_fetched_once_a_cycle_however_many_batches(metro):
    clock = Clock()
    lametro = provider(clock)

    fetch(lametro, ["LAMETRO:rail:80122S", "LAMETRO:bus:3"])
    clock.now += timedelta(seconds=2)
    second = fetch(lametro, ["LAMETRO:rail:80201S", "LAMETRO:bus:15"])

    assert set(second) == {"LAMETRO:rail:80201S", "LAMETRO:bus:15"}
    assert calls_to(metro, RAIL_FEED_URL) == calls_to(metro, BUS_FEED_URL) == 1
    # The static GTFS is loaded once, not every batch.
    assert calls_to(metro, RAIL_GTFS_URL) == calls_to(metro, BUS_GTFS_URL) == 1

    clock.now += timedelta(seconds=LaMetroProvider.interval_s)
    fetch(lametro, ["LAMETRO:rail:80122S", "LAMETRO:bus:3"])
    assert calls_to(metro, RAIL_FEED_URL) == calls_to(metro, BUS_FEED_URL) == 2
    assert calls_to(metro, RAIL_GTFS_URL) == calls_to(metro, BUS_GTFS_URL) == 1


def test_a_feed_that_fails_leaves_out_only_its_stops(metro, caplog):
    metro.replace(responses.GET, RAIL_FEED_URL, status=503)
    clock = Clock()
    lametro = provider(clock)

    with caplog.at_level("WARNING", logger="countdown_providers.lametro.main"):
        results = fetch(lametro, ["LAMETRO:rail:80122S", "LAMETRO:bus:3"])
        # Not asked again in the same cycle.
        clock.now += timedelta(seconds=2)
        fetch(lametro, ["LAMETRO:rail:80201S", "LAMETRO:bus:15"])

    assert list(results) == ["LAMETRO:bus:3"]
    assert caplog.messages[:2] == [
        "Couldn't fetch LA Metro's lametro-rail feed: HTTPError 503",
        "No departures for LAMETRO:rail:80122S this cycle: LA Metro's rail feed couldn't be read",
    ]
    assert calls_to(metro, RAIL_FEED_URL) == 1


def test_no_feed_at_all_fails_the_batch(metro):
    metro.replace(responses.GET, RAIL_FEED_URL, status=503)
    metro.replace(responses.GET, BUS_FEED_URL, status=401)

    with pytest.raises(RuntimeError, match="none of LA Metro's feeds"):
        fetch(provider(), ["LAMETRO:rail:80122S", "LAMETRO:bus:3"])


def test_the_static_gtfs_is_loaded_again_a_day_later_and_the_last_kept_if_that_fails(metro, caplog):
    clock = Clock()
    lametro = provider(clock)
    fetch(lametro, ["LAMETRO:bus:3"])

    clock.now += STATIC_EVERY
    metro.replace(responses.GET, BUS_GTFS_URL, status=500)
    metro.replace(responses.GET, BUS_FEED_URL, body=feed(("2-east", "2-13201", [("3", 1), ("9", 10)]), start=clock.now))
    with caplog.at_level("WARNING", logger="countdown_providers.lametro.main"):
        stored = fetch(lametro, ["LAMETRO:bus:3"])["LAMETRO:bus:3"]

    assert stored.name == "Jefferson / 10th"
    assert [(d.line, d.destination) for d in stored.departures] == [("2", "Vermont / Athens Station")]
    assert caplog.messages == ["Couldn't load LA Metro's bus GTFS again; keeping the last: HTTPError 500"]
    assert calls_to(metro, BUS_GTFS_URL) == 2

    # Not asked again until a day after the failure.
    clock.now += timedelta(hours=1)
    fetch(lametro, ["LAMETRO:bus:3"])
    assert calls_to(metro, BUS_GTFS_URL) == 2


def test_a_new_static_gtfs_replaces_the_last(metro):
    clock = Clock()
    lametro = provider(clock)
    fetch(lametro, ["LAMETRO:bus:3"])

    clock.now += STATIC_EVERY
    shaken_up = [("2-east", "2-13301", ["15", "3", "9"])]
    metro.replace(responses.GET, BUS_GTFS_URL, body=static_zip(BUS_STOPS, [["2-13301", "2"]], shaken_up))
    metro.replace(responses.GET, BUS_FEED_URL, body=feed(*BUS_TRIPS_NOW, start=clock.now))
    stored = fetch(lametro, ["LAMETRO:bus:3"])["LAMETRO:bus:3"]

    lines = [(d.line, d.vehicle_id) for d in stored.departures]
    assert lines == [("2", "2-east"), ("10", "10-west"), ("2", "new-trip")]


def test_the_runner_writes_each_stops_departures_under_its_stop_id(metro):
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)

    async def cycle():
        await redis.sadd(keys.subscription(keys.LAMETRO), "LAMETRO:rail:80122S", "LAMETRO:bus:20")
        return await ProviderRunner(provider(), redis).run_cycle()

    assert asyncio.run(cycle()) == 2
    stored = StopDepartures.model_validate_json(asyncio.run(redis.get(keys.departures("LAMETRO:rail:80122S"))))
    assert len(stored.departures) == 3
    assert 0 < asyncio.run(redis.ttl(keys.departures("LAMETRO:rail:80122S"))) <= keys.DEPARTURES_TTL_S
