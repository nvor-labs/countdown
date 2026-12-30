"""The MTA providers against mocked MTA feeds (responses): the subway's departures, and its alerts.

The realtime feeds are GTFS-realtime protobufs, built here with gtfs-realtime-bindings; the static GTFS is a zip of a
few stops, built here too, and the station list a few of its rows.
"""

import asyncio
import csv
import io
import json
import zipfile
from datetime import UTC, datetime, timedelta

import fakeredis
import pytest
import requests
import responses
from google.transit import gtfs_realtime_pb2

from countdown_providers.gtfs import STATIC_EVERY
from countdown_providers.mta.main import (
    ALERTS_URL,
    FEEDS,
    FEEDS_URL,
    STATIC_GTFS_URL,
    STATIONS_URL,
    MtaAlertsProvider,
    MtaSubwayProvider,
    parent_of,
)
from countdown_providers.runner import ProviderRunner
from countdown_shared.store import keys
from countdown_shared.store.models import StopDepartures
from countdown_shared.store.mta import StoredMtaAlerts

NOW = datetime(2026, 12, 1, 17, 0, tzinfo=UTC)

STOPS = [
    ("101", "Van Cortlandt Park-242 St"),
    ("101N", "Van Cortlandt Park-242 St"),
    ("101S", "Van Cortlandt Park-242 St"),
    ("127", "Times Sq-42 St"),
    ("127N", "Times Sq-42 St"),
    ("127S", "Times Sq-42 St"),
    ("142", "South Ferry"),
    ("142N", "South Ferry"),
    ("142S", "South Ferry"),
    ("247", "Flatbush Av-Brooklyn College"),
    ("247S", "Flatbush Av-Brooklyn College"),
    ("A27", "42 St-Port Authority Bus Terminal"),
    ("A27N", "42 St-Port Authority Bus Terminal"),
    ("A27S", "42 St-Port Authority Bus Terminal"),
    ("420", "Bowling Green"),
    ("420N", "Bowling Green"),
    ("420S", "Bowling Green"),
]
STATIONS = [
    {
        "gtfs_stop_id": "127",
        "daytime_routes": "1 2 3",
        "north_direction_label": "Uptown & The Bronx",
        "south_direction_label": "Downtown & Brooklyn",
    },
    {
        "gtfs_stop_id": "A27",
        "daytime_routes": "A C E",
        "north_direction_label": "Uptown - Queens",
        "south_direction_label": "Downtown & Brooklyn",
    },
    {
        "gtfs_stop_id": "420",
        "daytime_routes": "4 5",
        "north_direction_label": "Uptown & The Bronx",
        "south_direction_label": "",
    },
]


def static_zip() -> bytes:
    """Return a static GTFS with just the stops the tests use."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        stops = io.StringIO()
        writer = csv.writer(stops)
        writer.writerow(["stop_id", "stop_name", "stop_lat", "stop_lon", "location_type", "parent_station"])
        for stop_id, name in STOPS:
            parent = stop_id[:-1] if stop_id[-1] in "NS" else ""
            writer.writerow([stop_id, name, "40.7", "-73.9", "" if parent else "1", parent])
        archive.writestr("stops.txt", stops.getvalue())
        archive.writestr("routes.txt", "route_id,agency_id,route_short_name\n1,MTA NYCT,1\nGS,MTA NYCT,S\n")
    return buffer.getvalue()


def stations_csv() -> str:
    text = io.StringIO()
    columns = ["gtfs_stop_id", "stop_name", "daytime_routes", "north_direction_label", "south_direction_label"]
    writer = csv.DictWriter(text, columns, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(STATIONS)
    return text.getvalue()


def at(minutes: float) -> int:
    return int((NOW + timedelta(minutes=minutes)).timestamp())


def feed(*trips: tuple[str, str, list[tuple[str, float]]]) -> bytes:
    """Return a GTFS-realtime feed of `trips`: each a trip id, route id and (stop id, minutes from NOW) calls."""
    message = gtfs_realtime_pb2.FeedMessage()
    message.header.gtfs_realtime_version = "1.0"
    message.header.timestamp = int(NOW.timestamp())
    for index, (trip_id, route_id, calls) in enumerate(trips):
        entity = message.entity.add()
        entity.id = str(index)
        entity.trip_update.trip.trip_id = trip_id
        entity.trip_update.trip.route_id = route_id
        for stop_id, minutes in calls:
            update = entity.trip_update.stop_time_update.add()
            update.stop_id = stop_id
            update.arrival.time = at(minutes)
            update.departure.time = at(minutes)
    return message.SerializeToString()


NUMBERED = feed(
    ("101450_1..N03R", "1", [("142N", -10), ("127N", 2), ("101N", 40)]),
    ("100900_2..S01R", "2", [("127S", 3), ("247S", 45)]),
    # Already left Times Sq.
    ("100800_1..S03R", "1", [("127S", -1), ("142S", 15)]),
    # The 6's express is its own route id, as the alerts name it.
    ("102000_6..N01X", "6X", [("127N", 5), ("101N", 30)]),
    # Ends at Times Sq: not a departure there.
    ("103000_GS.S01R", "GS", [("902S", -1), ("127S", 4)]),
)
ACE = feed(("1000_A..N55R", "A", [("A27N", 1), ("A02N", 30)]))


@pytest.fixture
def mta():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        rsps.get(STATIC_GTFS_URL, body=static_zip())
        rsps.get(STATIONS_URL, body=stations_csv())
        yield rsps


def answer_feeds(mta, failing: tuple[str, ...] = (), **bodies: bytes) -> None:
    for suffix in FEEDS:
        body = {"": NUMBERED, "-ace": ACE}.get(suffix, feed())
        if suffix in failing:
            mta.get(FEEDS_URL + suffix, status=503)
        else:
            mta.get(FEEDS_URL + suffix, body=bodies.get(suffix, body))


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def fetch(provider, ids: list[str]):
    return asyncio.run(provider.fetch(ids))


def feed_calls(mta) -> int:
    return sum(call.request.url.startswith(FEEDS_URL) for call in mta.calls)


@pytest.mark.parametrize(
    ("stop_id", "parent"), [("MTA:127", "127"), ("MTA:A27", "A27"), ("127", None), ("MTA:", None), ("NSR:1", None)]
)
def test_an_mta_stop_id_is_its_gtfs_parent_station(stop_id, parent):
    assert parent_of(stop_id) == parent


def test_a_stations_departures_are_both_its_platforms_soonest_first_by_direction(mta):
    answer_feeds(mta)

    stored = fetch(MtaSubwayProvider(requests.Session(), now=Clock()), ["MTA:127"])["MTA:127"]

    assert (stored.stop_id, stored.name, stored.mode, stored.modes) == ("MTA:127", "Times Sq-42 St", "subway", [])
    assert stored.fetched_at == NOW
    assert [(d.line, d.destination, d.expected_at, d.platform, d.vehicle_id) for d in stored.departures] == [
        ("1", "Van Cortlandt Park-242 St", NOW + timedelta(minutes=2), "Uptown & The Bronx", "101450_1..N03R"),
        ("2", "Flatbush Av-Brooklyn College", NOW + timedelta(minutes=3), "Downtown & Brooklyn", "100900_2..S01R"),
        ("6X", "Van Cortlandt Park-242 St", NOW + timedelta(minutes=5), "Uptown & The Bronx", "102000_6..N01X"),
    ]
    assert {(d.mode, d.scheduled) for d in stored.departures} == {("subway", False)}


def test_each_feed_is_fetched_once_a_cycle_however_many_batches(mta):
    answer_feeds(mta)
    clock = Clock()
    provider = MtaSubwayProvider(requests.Session(), now=clock)

    first = fetch(provider, ["MTA:127"])
    clock.now += timedelta(seconds=2)
    second = fetch(provider, ["MTA:A27"])

    assert set(first) == {"MTA:127"}
    assert [(d.line, d.platform) for d in second["MTA:A27"].departures] == [("A", "Uptown - Queens")]
    assert feed_calls(mta) == len(FEEDS)
    # The static GTFS and the station list are loaded once, not every batch.
    assert sum(call.request.url == STATIC_GTFS_URL for call in mta.calls) == 1

    clock.now += timedelta(seconds=provider.interval_s)
    fetch(provider, ["MTA:127"])
    assert feed_calls(mta) == 2 * len(FEEDS)


def test_a_station_with_nothing_due_is_written_with_no_departures(mta):
    answer_feeds(mta)

    stored = fetch(MtaSubwayProvider(requests.Session(), now=Clock()), ["MTA:420"])["MTA:420"]

    assert stored.departures == []
    assert stored.name == "Bowling Green"


def test_a_direction_the_station_list_has_no_label_for_is_named_by_the_compass(mta):
    answer_feeds(mta, **{"": feed(("1", "4", [("420S", 2), ("250S", 30)]))})

    stored = fetch(MtaSubwayProvider(requests.Session(), now=Clock()), ["MTA:420"])["MTA:420"]

    assert [d.platform for d in stored.departures] == ["Southbound"]


def test_a_station_the_gtfs_doesnt_know_is_left_out_and_logged(mta, caplog):
    answer_feeds(mta)

    with caplog.at_level("WARNING", logger="countdown_providers.mta.main"):
        results = fetch(MtaSubwayProvider(requests.Session(), now=Clock()), ["MTA:999", "490000123W", "MTA:127"])

    assert list(results) == ["MTA:127"]
    assert caplog.messages == [
        "MTA:999 isn't a subway station the MTA's GTFS knows",
        "490000123W isn't a subway station the MTA's GTFS knows",
    ]


def test_a_feed_that_fails_leaves_out_only_the_stations_its_lines_serve(mta, caplog):
    answer_feeds(mta, failing=("-ace",))

    with caplog.at_level("WARNING", logger="countdown_providers.mta.main"):
        results = fetch(MtaSubwayProvider(requests.Session(), now=Clock()), ["MTA:127", "MTA:A27"])

    # Times Sq's 1 2 3 are in the first feed; 42 St-Port Authority's A C E are in the one that failed, so it keeps what
    # was stored rather than be written as nothing due.
    assert list(results) == ["MTA:127"]
    assert caplog.messages == [
        "Couldn't fetch the MTA's nyct/gtfs-ace feed: HTTPError 503",
        "No departures for MTA:A27 this cycle: a feed for its lines couldn't be fetched",
    ]


def test_no_feed_at_all_fails_the_batch(mta):
    answer_feeds(mta, failing=tuple(FEEDS))

    with pytest.raises(RuntimeError, match="none of the MTA's subway feeds"):
        fetch(MtaSubwayProvider(requests.Session(), now=Clock()), ["MTA:127"])


def test_without_the_static_gtfs_the_batch_fails_until_it_loads():
    with responses.RequestsMock() as mta:
        mta.get(STATIC_GTFS_URL, status=500)
        with pytest.raises(requests.HTTPError):
            fetch(MtaSubwayProvider(requests.Session(), now=Clock()), ["MTA:127"])


def test_the_static_gtfs_is_loaded_again_a_day_later_and_the_last_kept_if_that_fails(mta, caplog):
    answer_feeds(mta)
    clock = Clock()
    provider = MtaSubwayProvider(requests.Session(), now=clock)
    fetch(provider, ["MTA:127"])

    clock.now += STATIC_EVERY
    mta.replace(responses.GET, STATIC_GTFS_URL, status=500)
    with caplog.at_level("WARNING", logger="countdown_providers.mta.main"):
        stored = fetch(provider, ["MTA:127"])["MTA:127"]

    assert stored.name == "Times Sq-42 St"
    assert caplog.messages == ["Couldn't load the MTA's static GTFS again; keeping the last: HTTPError 500"]
    assert sum(call.request.url == STATIC_GTFS_URL for call in mta.calls) == 2


def test_a_corrupt_static_gtfs_keeps_the_last(mta, caplog):
    answer_feeds(mta)
    clock = Clock()
    provider = MtaSubwayProvider(requests.Session(), now=clock)
    fetch(provider, ["MTA:127"])

    clock.now += STATIC_EVERY
    mta.replace(responses.GET, STATIC_GTFS_URL, body=b"not a zip")
    with caplog.at_level("WARNING", logger="countdown_providers.mta.main"):
        stored = fetch(provider, ["MTA:127"])["MTA:127"]

    assert stored.name == "Times Sq-42 St"
    assert caplog.messages == ["Couldn't load the MTA's static GTFS again; keeping the last: BadZipFile"]


def test_without_the_station_list_the_directions_are_north_and_south(mta):
    answer_feeds(mta)
    mta.replace(responses.GET, STATIONS_URL, status=500)

    stored = fetch(MtaSubwayProvider(requests.Session(), now=Clock()), ["MTA:127"])["MTA:127"]

    assert [d.platform for d in stored.departures] == ["Northbound", "Southbound", "Northbound"]


def test_the_runner_writes_each_stations_departures_under_its_stop_id(mta):
    answer_feeds(mta)
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)

    async def cycle():
        await redis.sadd(keys.subscription(keys.MTA), "MTA:127", "MTA:420")
        return await ProviderRunner(MtaSubwayProvider(requests.Session(), now=Clock()), redis).run_cycle()

    assert asyncio.run(cycle()) == 2
    stored = StopDepartures.model_validate_json(asyncio.run(redis.get(keys.departures("MTA:127"))))
    assert len(stored.departures) == 3
    assert 0 < asyncio.run(redis.ttl(keys.departures("MTA:127"))) <= keys.DEPARTURES_TTL_S


# --- Alerts ----------------------------------------------------------------------------------------------------------

ALERTS = {
    "header": {"gtfs_realtime_version": "1.0", "timestamp": int(NOW.timestamp())},
    "entity": [
        {
            "id": "lmm:alert:449781",
            "alert": {
                "active_period": [{"start": at(-19)}],
                "informed_entity": [
                    {"agency_id": "MTASBWY", "route_id": "1"},
                    {"agency_id": "MTASBWY", "route_id": "2"},
                    {"agency_id": "MTASBWY", "route_id": "1"},
                ],
                "header_text": {
                    "translation": [
                        {"text": "<p>Uptown [1] and [2] trains are delayed.</p>", "language": "en-html"},
                        {"text": "Uptown [1] and [2] trains are delayed.", "language": "en"},
                    ]
                },
                "transit_realtime.mercury_alert": {"alert_type": "Delays", "created_at": at(-19)},
            },
        },
        {
            "id": "lmm:alert:449790",
            "alert": {
                "active_period": [{"start": at(-60), "end": at(60 * 24)}],
                "informed_entity": [{"agency_id": "MTASBWY", "stop_id": "127N"}],
                "header_text": {"translation": [{"text": "The elevator is out of service.", "language": "en"}]},
                "description_text": {"translation": [{"text": "Take a downtown train.", "language": "en"}]},
            },
        },
        # Not an alert with a header: left out.
        {"id": "lmm:alert:1", "alert": {"informed_entity": [{"route_id": "A"}]}},
    ],
}


def test_the_alerts_are_each_alerts_routes_stops_english_texts_and_periods(mta, caplog):
    mta.get(ALERTS_URL, json=ALERTS)

    with caplog.at_level("WARNING", logger="countdown_providers.mta.main"):
        stored = fetch(MtaAlertsProvider(requests.Session(), now=Clock()), ["MTA:127", "MTA:A27"])

    assert list(stored) == ["MTA:127"]  # one answer, for the whole subway
    assert json.loads(stored["MTA:127"].model_dump_json()) == {
        "fetched_at": "2026-12-01T17:00:00Z",
        "alerts": [
            {
                "id": "lmm:alert:449781",
                "alert_type": "Delays",
                "route_ids": ["1", "2"],
                "stop_ids": [],
                "header_text": "Uptown [1] and [2] trains are delayed.",
                "description_text": None,
                "active_periods": [{"start": "2026-12-01T16:41:00Z", "end": None}],
            },
            {
                "id": "lmm:alert:449790",
                "alert_type": None,
                "route_ids": [],
                "stop_ids": ["127N"],
                "header_text": "The elevator is out of service.",
                "description_text": "Take a downtown train.",
                "active_periods": [{"start": "2026-12-01T16:00:00Z", "end": "2026-12-02T17:00:00Z"}],
            },
        ],
    }
    assert caplog.messages == ["Left out 1 of the MTA's subway alerts that couldn't be read"]


def test_the_alerts_arent_asked_for_while_no_station_is_subscribed():
    with responses.RequestsMock() as nothing:
        assert fetch(MtaAlertsProvider(requests.Session(), now=Clock()), []) == {}
        assert len(nothing.calls) == 0


def test_the_alerts_failing_fails_the_batch_so_the_last_ones_stay(mta):
    mta.get(ALERTS_URL, status=503)

    with pytest.raises(requests.HTTPError):
        fetch(MtaAlertsProvider(requests.Session(), now=Clock()), ["MTA:127"])


def test_the_runner_writes_the_alerts_to_one_key(mta):
    mta.get(ALERTS_URL, json=ALERTS)
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)

    async def cycle():
        await redis.sadd(keys.subscription(keys.MTA), "MTA:127", "MTA:A27")
        return await ProviderRunner(MtaAlertsProvider(requests.Session(), now=Clock()), redis).run_cycle()

    assert asyncio.run(cycle()) == 1
    stored = StoredMtaAlerts.model_validate_json(asyncio.run(redis.get("v1:notices:mta-alerts")))
    assert len(stored.alerts) == 2
    assert 0 < asyncio.run(redis.ttl("v1:notices:mta-alerts")) <= keys.MTA_ALERTS_TTL_S
