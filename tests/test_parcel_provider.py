"""The parcel provider: Parcel faked, Redis faked (fakeredis), the broker faked.

Ported from countdown-server's tests/providers/test_parcel_provider.py, whose provider this replaces: the same keys,
values and TTLs, so a screen can't tell which wrote them. The store contract's parcels.json (countdown_api.fixtures) is
the stored shape. Parcel's own API is never called: the provider is given a fake for it, and the client is tested
against `responses`. Nor is the broker's internal API, which lists the devices to poll with their keys. The devices
polled are those both subscribed (`v1:sub:parcel`, the runner's ids) and listed by the broker.

A cycle a config save started (a nudge) asks only the devices whose key is new; the runner doesn't say which a cycle
is, so the provider goes by its own clock (see ParcelProvider.fetch). `run_cycle` takes it outright, as the old
provider's `nudged` did.
"""

import asyncio
import json
import logging
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import fakeredis
import pytest
import requests
import responses

from countdown_api import fixtures, internal
from countdown_api import keys as api_keys
from countdown_api import models as store_models
from countdown_providers.broker import InternalApiError, InternalClient
from countdown_providers.parcel import client
from countdown_providers.parcel import main as parcel
from countdown_providers.parcel.main import (
    DELIVERED_KEPT_S,
    MIN_GAP_S,
    STATUS_TTL_S,
    TTL_S,
    ParcelProvider,
)
from countdown_providers.runner import ProviderRunner
from countdown_providers.sharding import Shard
from countdown_shared.store import keys
from countdown_shared.store import parcels as stored_parcels

FIXTURE = fixtures.load("parcels.json")
DEVICE = FIXTURE["device_id"]
# 10:00 in London, in October (BST): a waking hour, and on one of the provider's ticks.
NOW = datetime(2026, 10, 17, 9, 0, tzinfo=UTC)
NOW_S = NOW.timestamp()
KEY = "fake-parcel-key"
CARRIERS = {"dhl": "DHL", "rmg": "Royal Mail"}
JOBS = keys.RENDER_JOBS
SCREENS = keys.RENDER_SCREENS


def parcels_key(device_id):
    return keys.parcels(device_id)


def status_key(device_id):
    return api_keys.parcels_status(device_id)


def delivery(number="JD1", status_code=2, **extra):
    return {
        "carrier_code": "dhl",
        "description": "Shoes",
        "status_code": status_code,
        "tracking_number": number,
        "events": [],
        **extra,
    }


class FakeParcel:
    """Parcel's view-deliveries, as a provider's `deliveries`: answers what it was given, or raises it."""

    def __init__(self, answer=None):
        self.answer = [delivery()] if answer is None else answer
        self.keys = []

    def __call__(self, api_key):
        self.keys.append(api_key)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class FakeBroker:
    """The broker's internal API, as the provider's `client`: a target for each device in `keys`.

    `windows` has a device's (days_ahead, kept_hours) if not (None, 4). `error` is raised instead of answering, and
    `answer`, if set, is answered instead of the targets. `subscribed` is what's in `v1:sub:parcel` (every device in
    `keys` unless set), the ids the runner hands the provider.
    """

    def __init__(self, keys):
        self.keys = keys
        self.windows = {}
        self.error = None
        self.answer = None
        self.subscribed = None
        self.paths = []

    def ids(self):
        return sorted(self.keys if self.subscribed is None else self.subscribed)

    def get_json(self, path):
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        if self.answer is not None:
            return self.answer
        return {
            "targets": [
                {
                    "device_id": device_id,
                    "api_key": api_key,
                    "timezone": "Europe/London",
                    "days_ahead": self.windows.get(device_id, (None, 4))[0],
                    "kept_hours": self.windows.get(device_id, (None, 4))[1],
                }
                for device_id, api_key in sorted(self.keys.items())
            ]
        }


class Clock:
    def __init__(self, now=NOW_S):
        self.now = now

    def __call__(self):
        return self.now


class Run:
    """A cycle of the provider, as a tick or (with `nudged` set) as a config save starts one."""

    def __init__(self, provider, broker):
        self.provider = provider
        self.broker = broker
        self.nudged = False

    def __call__(self):
        return self.provider.run_cycle(self.broker.ids(), nudged=self.nudged)


@pytest.fixture
def sync_store():
    """Return the provider's own (synchronous) client, which decodes, as the old provider's did."""
    return fakeredis.FakeRedis(decode_responses=True)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def device_keys():
    """Return the decrypted Parcel keys by device id: the devices the broker lists, each with its owner's key."""
    return {DEVICE: KEY}


@pytest.fixture
def broker(device_keys):
    return FakeBroker(device_keys)


@pytest.fixture
def fake():
    return FakeParcel()


def make_provider(store, clock, broker, fake, carrier_names=lambda: CARRIERS):
    return ParcelProvider(broker, store, clock=clock, deliveries=fake, carrier_names=carrier_names)


@pytest.fixture
def provider(sync_store, clock, broker, fake):
    return make_provider(sync_store, clock, broker, fake)


@pytest.fixture
def run(provider, broker):
    return Run(provider, broker)


def stored(store, key=None):
    value = store.get(key or parcels_key(DEVICE))
    return None if value is None else json.loads(value)


def test_writes_the_parcels_in_the_stored_shape(run, sync_store, fake):
    fake.answer = [
        delivery("JD1", 4, date_expected="2026-10-17 00:00:00"),
        delivery("JD3", 8),
        delivery("JD2", 2, timestamp_expected=int(datetime(2026, 10, 16, 23, 30, tzinfo=UTC).timestamp())),
    ]

    assert run() == 2

    value = stored(sync_store)
    store_models.ParcelList.model_validate(value)
    assert value["fetched_at"].startswith("2026-10-17T09:00:00")
    # By expected date, undated last; 23:30 UTC on the 16th is the 17th in London (BST).
    assert [(p["tracking_number"], p["status"], p["expected_date"]) for p in value["parcels"]] == [
        ("JD1", "out_for_delivery", "2026-10-17"),
        ("JD2", "in_transit", "2026-10-17"),
        ("JD3", "ordered", None),
    ]
    assert value["parcels"][0]["carrier"] == "DHL"
    assert 0 < sync_store.ttl(parcels_key(DEVICE)) <= TTL_S == FIXTURE["ttl_s"] == keys.PARCELS_TTL_S
    assert sync_store.get(status_key(DEVICE)) == "ok" == FIXTURE["status"]
    assert 0 < sync_store.ttl(status_key(DEVICE)) <= STATUS_TTL_S == FIXTURE["status_ttl_s"]
    assert parcels_key(DEVICE) == FIXTURE["key"]
    assert status_key(DEVICE) == FIXTURE["status_key"]


def test_the_value_is_the_old_providers_byte_for_byte_and_reads_as_the_renderers(run, sync_store):
    """countdown-server's provider wrote ParcelList's model_dump_json, which the renderer's notices read back."""
    run()

    value = sync_store.get(parcels_key(DEVICE))
    model = store_models.ParcelList.model_validate_json(value)
    assert value == model.model_dump_json(exclude_none=False)
    assert stored_parcels.read(sync_store, DEVICE) == model


def test_the_key_goes_to_parcel_and_never_to_the_logs(run, clock, fake, caplog):
    caplog.set_level("DEBUG")
    fake.answer = client.InvalidKeyError("Parcel refused the key")

    run()
    clock.now += MIN_GAP_S
    run.nudged = True
    run()

    assert fake.keys[0] == KEY
    assert KEY not in caplog.text


@pytest.mark.parametrize(
    ("code", "expected"),
    [(0, "delivered"), (1, "unknown"), (2, "in_transit"), (3, "exception"), (4, "out_for_delivery"), (5, "unknown"),
     (6, "exception"), (7, "exception"), (8, "ordered"), (99, "unknown"), (None, "unknown")],
)  # fmt: skip
def test_maps_every_status_code(run, sync_store, fake, code, expected):
    fake.answer = [delivery(status_code=code)]

    run()

    assert stored(sync_store)["parcels"][0]["status"] == expected


def test_a_parcel_that_leaves_the_active_list_stays_as_delivered_for_a_few_hours(run, sync_store, fake, clock):
    run()
    fake.answer = []

    clock.now += parcel.INTERVAL_S
    run()

    [kept] = stored(sync_store)["parcels"]
    assert (kept["tracking_number"], kept["status"]) == ("JD1", "delivered")
    delivered_at = kept["updated_at"]

    clock.now += DELIVERED_KEPT_S - MIN_GAP_S - 60
    run()
    assert stored(sync_store)["parcels"][0]["updated_at"] == delivered_at

    clock.now += MIN_GAP_S + 120
    run()
    assert stored(sync_store)["parcels"] == []


def test_updated_at_moves_only_when_the_status_does(run, sync_store, fake, clock):
    run()
    first = stored(sync_store)["parcels"][0]["updated_at"]

    clock.now += parcel.INTERVAL_S
    run()
    assert stored(sync_store)["parcels"][0]["updated_at"] == first

    clock.now += parcel.INTERVAL_S
    fake.answer = [delivery(status_code=4)]
    run()
    assert stored(sync_store)["parcels"][0]["updated_at"] != first


def test_the_previous_list_is_read_back_from_the_store_so_a_restart_forgets_nothing(sync_store, clock, broker, fake):
    make_provider(sync_store, clock, broker, fake).run_cycle([DEVICE], nudged=False)
    fake.answer = []

    # A new process: nothing in memory, only what's stored.
    clock.now += parcel.INTERVAL_S
    make_provider(sync_store, clock, broker, fake).run_cycle([DEVICE], nudged=False)

    [kept] = stored(sync_store)["parcels"]
    assert (kept["tracking_number"], kept["status"]) == ("JD1", "delivered")


def _pool(store):
    store.hset(SCREENS, DEVICE, "screen")


def test_a_status_change_queues_a_render_and_no_change_does_not(run, sync_store, fake, clock):
    _pool(sync_store)

    run()
    assert sync_store.lrange(JOBS, 0, -1) == [DEVICE]
    sync_store.delete(JOBS, keys.render_queued(DEVICE))

    clock.now += parcel.INTERVAL_S
    run()
    assert sync_store.lrange(JOBS, 0, -1) == []

    clock.now += parcel.INTERVAL_S
    fake.answer = [delivery(status_code=4)]
    run()
    assert sync_store.lrange(JOBS, 0, -1) == [DEVICE]


def test_a_screen_the_pool_doesnt_render_is_not_queued(run, sync_store):
    run()

    assert sync_store.exists(JOBS) == 0


def test_a_401_writes_invalid_key_and_stops_asking_until_a_config_is_saved(run, sync_store, fake, clock):
    fake.answer = client.InvalidKeyError("Parcel refused the key")

    run()
    assert sync_store.get(status_key(DEVICE)) == "invalid_key"
    assert stored(sync_store) is None

    clock.now += parcel.INTERVAL_S
    run()
    assert len(fake.keys) == 1

    # Someone else's config save leaves it alone: its status key is still there.
    run.nudged = True
    run()
    assert len(fake.keys) == 1

    # The owner saves the key again, which deletes the status (and parcels) keys: the nudge tries it afresh at once,
    # and a good answer clears the status.
    sync_store.delete(status_key(DEVICE), parcels_key(DEVICE))
    fake.answer = [delivery()]
    run()
    assert len(fake.keys) == 2
    assert sync_store.get(status_key(DEVICE)) == "ok"


def test_a_refused_key_is_logged_as_not_asked_again_until_its_config_is_saved(run, fake, caplog):
    fake.answer = client.InvalidKeyError("Parcel refused the key")

    with caplog.at_level(logging.WARNING):
        run()

    assert "not asking again until its config is saved" in caplog.text


def test_a_429_writes_rate_limited_and_backs_off(run, sync_store, fake, clock):
    fake.answer = client.RateLimitedError(None)

    run()
    assert sync_store.get(status_key(DEVICE)) == "rate_limited"

    clock.now += parcel.BACKOFF_S - 1
    run()
    run.nudged = True
    run()
    assert len(fake.keys) == 1

    clock.now += 1
    fake.answer = [delivery()]
    run.nudged = False
    run()
    assert len(fake.keys) == 2
    assert sync_store.get(status_key(DEVICE)) == "ok"


def test_retry_after_sets_the_backoff_within_a_cap(run, provider, fake, clock):
    fake.answer = client.RateLimitedError(10 * parcel.MAX_BACKOFF_S)

    run()

    assert provider._backoff_until[DEVICE] == clock.now + parcel.MAX_BACKOFF_S


@pytest.mark.parametrize(("asked", "wait"), [(None, parcel.BACKOFF_S), (720, 720), (10**9, parcel.MAX_BACKOFF_S)])
def test_a_429_is_backing_off_until_the_key_may_be_asked_again(run, provider, fake, asked, wait):
    fake.answer = client.RateLimitedError(asked)

    run()

    assert provider.calls.end_run(NOW, NOW + timedelta(minutes=20)) == ("backing_off", NOW + timedelta(seconds=wait))


def test_other_failures_write_nothing(run, sync_store, fake):
    fake.answer = client.ParcelError("Parcel answered 500")

    assert run() == 0

    assert sync_store.keys("v1:parcels*") == []


def test_not_asked_overnight_but_asked_when_a_key_is_first_saved(run, fake, clock):
    # 01:00 in London.
    clock.now = datetime(2026, 10, 18, 0, 0, tzinfo=UTC).timestamp()
    assert run() == 0
    assert fake.keys == []

    run.nudged = True
    assert run() == 2
    assert len(fake.keys) == 1


def test_a_nudge_skips_keys_already_asked_and_the_gap_caps_the_rate(run, fake, clock):
    run()

    clock.now += MIN_GAP_S + 1
    run.nudged = True
    run()
    assert len(fake.keys) == 1

    # Even a tick right after another is held to the gap.
    run.nudged = False
    clock.now += parcel.INTERVAL_S
    run()
    run()
    assert len(fake.keys) == 2


def test_a_saved_key_is_asked_at_once_even_right_after_a_poll(run, sync_store, device_keys, fake, clock):
    run()

    # Saved again unchanged: the save deleted both keys, so the screen would show nothing until a tick.
    sync_store.delete(status_key(DEVICE), parcels_key(DEVICE))
    clock.now += 30
    run.nudged = True
    run()
    assert len(fake.keys) == 2
    assert stored(sync_store) is not None

    # A typo fixed a minute later is no different.
    device_keys[DEVICE] = "fixed-key-0987654321"
    clock.now += 30
    run()
    assert fake.keys[-1] == "fixed-key-0987654321"


def test_a_changed_key_is_asked_on_the_nudge(run, device_keys, fake, clock):
    run()
    device_keys[DEVICE] = "another-key-0987654321"

    clock.now += MIN_GAP_S + 1
    run.nudged = True
    run()

    assert fake.keys == [KEY, "another-key-0987654321"]


def test_only_the_devices_the_broker_lists_are_asked(run, broker, fake):
    # Subscribed, but the broker leaves it out: its parcels are off now, or its owner's key is gone or won't decrypt.
    broker.subscribed = [DEVICE, "nokey000000"]

    run()

    assert broker.paths == ["/internal/providers/parcel/targets"]
    assert fake.keys == [KEY]


def test_only_the_subscribed_devices_are_asked(run, broker, device_keys, fake):
    """Listed by the broker but not this runner's: another shard's, say."""
    device_keys["other"] = "other-key-0987654321"
    broker.subscribed = [DEVICE]

    run()

    assert fake.keys == [KEY]


def test_the_cycle_is_a_ticks_and_the_keys_the_contracts(provider):
    assert provider.interval_s == parcel.INTERVAL_S == 20 * 60
    assert provider.name == api_keys.PARCEL == "parcel"
    assert provider.ttl_s == api_keys.PARCELS_TTL_S
    assert provider.output_key(DEVICE) == FIXTURE["key"]


def test_carriers_fall_back_to_the_code_and_are_asked_once_a_day(sync_store, broker, clock, fake):
    calls = []

    def names():
        calls.append(1)
        msg = "down"
        raise client.ParcelError(msg)

    run = Run(make_provider(sync_store, clock, broker, fake, carrier_names=names), broker)
    run()
    clock.now += parcel.INTERVAL_S
    run()

    assert stored(sync_store)["parcels"][0]["carrier"] == "DHL"
    assert len(calls) == 1


# The client, against Parcel's documented API.


@responses.activate
def test_the_client_sends_the_key_in_a_header_only_and_asks_for_active():
    responses.get(client.DELIVERIES_URL, json={"success": True, "deliveries": [delivery()]})

    assert client.deliveries(KEY) == [delivery()]

    [call] = responses.calls
    assert call.request.headers["api-key"] == KEY
    url = call.request.url or ""
    assert parse_qs(urlsplit(url).query) == {"filter_mode": ["active"]}
    assert KEY not in url


@responses.activate
def test_the_client_uses_the_session_its_given():
    responses.get(client.DELIVERIES_URL, json={"success": True, "deliveries": []})
    session = requests.Session()
    session.headers["X-Test"] = "1"

    client.deliveries(KEY, session=session)

    assert responses.calls[0].request.headers["X-Test"] == "1"


@responses.activate
def test_the_client_raises_the_matching_error_and_none_carries_the_key():
    for status, error in ((401, client.InvalidKeyError), (429, client.RateLimitedError), (500, client.ParcelError)):
        responses.upsert(responses.GET, client.DELIVERIES_URL, status=status, headers={"Retry-After": "90"})
        with pytest.raises(error) as raised:
            client.deliveries(KEY)
        assert KEY not in str(raised.value)
        if isinstance(raised.value, client.RateLimitedError):
            assert raised.value.retry_after_s == 90


@responses.activate
def test_the_client_wraps_network_errors_and_bad_bodies():
    responses.get(client.DELIVERIES_URL, body=requests.ConnectionError(f"https://x/?api-key={KEY}"))
    with pytest.raises(client.ParcelError) as raised:
        client.deliveries(KEY)
    assert KEY not in str(raised.value)
    assert raised.value.__cause__ is None

    for body in ("not json", json.dumps({"success": False, "error_message": KEY}), json.dumps([1])):
        responses.upsert(responses.GET, client.DELIVERIES_URL, body=body)
        with pytest.raises(client.ParcelError) as raised:
            client.deliveries(KEY)
        assert KEY not in str(raised.value)


@responses.activate
def test_the_client_reads_carrier_names():
    responses.get(client.CARRIERS_URL, json={"dhl": {"name": "DHL"}, "odd": 1})

    assert client.carrier_names() == {"dhl": "DHL"}


def test_screens_of_one_account_share_one_ask_each_tick(run, sync_store, clock, fake, device_keys):
    """The key is the account's, so a second screen of the same owner reuses the first one's answer."""
    device_keys["second"] = KEY

    run()

    assert fake.keys == [KEY]
    assert stored(sync_store) is not None
    assert stored(sync_store, parcels_key("second")) == stored(sync_store)

    # A save asks afresh, whatever the other screen asked a moment ago.
    clock.now += 30
    run.nudged = True
    sync_store.delete(status_key("second"), parcels_key("second"))
    run()
    assert len(fake.keys) == 2


def _window(broker, days_ahead, kept_hours=4):
    broker.windows[DEVICE] = (days_ahead, kept_hours)


def test_a_window_shows_only_the_parcels_expected_by_then(broker, run, sync_store, fake):
    # NOW is the 17th; London.
    fake.answer = [
        delivery("LATE", date_expected="2026-10-16"),
        delivery("TODAY", date_expected="2026-10-17"),
        delivery("TOMORROW", date_expected="2026-10-18"),
        delivery("LATER", date_expected="2026-10-20"),
        delivery("UNDATED"),
        delivery("OUT", status_code=4, date_expected="2026-10-25"),
        delivery("HELD", status_code=3),
    ]
    _window(broker, 1)

    run()

    shown = {p["tracking_number"] for p in stored(sync_store)["parcels"]}
    assert shown == {"LATE", "TODAY", "TOMORROW", "OUT", "HELD"}


def test_any_day_shows_every_parcel(broker, run, sync_store, fake):
    fake.answer = [delivery("LATER", date_expected="2026-11-20"), delivery("UNDATED")]
    _window(broker, None)

    run()

    assert len(stored(sync_store)["parcels"]) == 2


def test_the_window_goes_by_the_screens_day(broker, run, sync_store, fake, clock):
    # 23:30 UTC on the 17th is 00:30 on the 18th in London: tomorrow's parcel is today's. (A nudge asks overnight.)
    clock.now = datetime(2026, 10, 17, 23, 30, tzinfo=UTC).timestamp()
    fake.answer = [delivery("D", date_expected="2026-10-18")]
    _window(broker, 0)

    run.nudged = True
    run()

    assert [p["tracking_number"] for p in stored(sync_store)["parcels"]] == ["D"]


@pytest.mark.parametrize("kept_hours", [0, 1, 24])
def test_a_delivered_parcel_stays_as_long_as_the_screen_says(broker, run, sync_store, fake, clock, kept_hours):  # noqa: PLR0913, PLR0917 -- the fixtures
    _window(broker, None, kept_hours)
    run()
    fake.answer = []

    clock.now += parcel.INTERVAL_S
    run()
    assert len(stored(sync_store)["parcels"]) == (1 if kept_hours else 0)

    clock.now += kept_hours * 60 * 60
    run()
    assert stored(sync_store)["parcels"] == []


def test_a_changed_window_is_redrawn_on_the_nudge_from_the_last_answer(broker, run, sync_store, fake, clock):
    fake.answer = [delivery("TODAY", date_expected="2026-10-17"), delivery("LATER", date_expected="2026-10-20")]
    run()
    assert len(stored(sync_store)["parcels"]) == 2

    _window(broker, 0)
    clock.now += 30
    run.nudged = True
    run()

    assert [p["tracking_number"] for p in stored(sync_store)["parcels"]] == ["TODAY"]
    assert len(fake.keys) == 1


# When the broker can't say which devices to poll.

BROKER_FAILURES = [
    pytest.param(InternalApiError("Internal API: GET answered 502", status=502, error="bad_gateway"), id="502"),
    pytest.param(InternalApiError("Internal API: GET failed (ReadTimeout)"), id="timeout"),
    pytest.param(InternalApiError("Internal API: GET couldn't connect (ConnectionError)"), id="unreachable"),
    pytest.param(InternalApiError("Internal API: no GET, as INTERNAL_API_TOKEN isn't set"), id="no token"),
]


@pytest.mark.parametrize("error", BROKER_FAILURES)
def test_a_broker_failure_skips_the_cycle_and_leaves_the_stored_parcels(run, sync_store, broker, fake, clock, error):  # noqa: PLR0913, PLR0917 -- the fixtures
    run()
    before = (stored(sync_store), sync_store.get(status_key(DEVICE)))

    broker.error = error
    clock.now += parcel.INTERVAL_S
    assert run() == 0

    assert len(fake.keys) == 1
    assert (stored(sync_store), sync_store.get(status_key(DEVICE))) == before


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param({}, id="no targets"),
        pytest.param({"targets": None}, id="targets not a list"),
        pytest.param({"targets": [{"device_id": DEVICE}]}, id="no key"),
        pytest.param({"targets": [{"device_id": DEVICE, "api_key": KEY, "timezone": "Europe/London",
                                   "days_ahead": None, "kept_hours": "4"}]}, id="hours not a number"),
        pytest.param({"targets": ["device"]}, id="target not an object"),
    ],
)  # fmt: skip
def test_an_answer_not_in_the_expected_shape_skips_the_cycle(run, sync_store, broker, fake, clock, caplog, answer):  # noqa: PLR0913, PLR0917 -- the fixtures
    run()
    before = stored(sync_store)

    broker.answer = answer
    clock.now += parcel.INTERVAL_S
    assert run() == 0

    assert len(fake.keys) == 1
    assert stored(sync_store) == before
    assert KEY not in caplog.text


@pytest.mark.parametrize(
    ("refusal", "status"),
    [
        (client.InvalidKeyError("Parcel refused the key"), "invalid_key"),
        (client.RateLimitedError(None), "rate_limited"),
    ],
)
def test_a_broker_failure_forgets_no_refused_or_backed_off_key(run, sync_store, broker, fake, clock, refusal, status):  # noqa: PLR0913, PLR0917 -- the fixtures
    """An empty cycle must not forget them, or the next tick asks Parcel with a key it refused or rate-limited."""
    fake.answer = refusal
    run()
    assert sync_store.get(status_key(DEVICE)) == status

    broker.error = InternalApiError("Internal API: GET answered 503", status=503)
    clock.now += parcel.INTERVAL_S
    run()

    broker.error = None
    fake.answer = [delivery()]
    clock.now += parcel.INTERVAL_S
    run()
    assert len(fake.keys) == 1
    assert sync_store.get(status_key(DEVICE)) == status


def test_a_device_gone_from_the_targets_is_forgotten(run, broker, device_keys, fake, clock):
    """Its refusal with it: listed again (its parcels switched back on), it's asked afresh."""
    fake.answer = client.InvalidKeyError("Parcel refused the key")
    run()
    device_keys.clear()
    clock.now += parcel.INTERVAL_S
    run()

    device_keys[DEVICE] = KEY
    fake.answer = [delivery()]
    clock.now += parcel.INTERVAL_S
    run()

    assert len(fake.keys) == 2


def test_a_broker_failure_is_logged_without_the_key_or_the_answer(run, broker, clock, caplog):
    caplog.set_level("DEBUG")
    run()
    broker.error = InternalApiError("Internal API: GET answered 502", status=502)
    clock.now += parcel.INTERVAL_S

    run()

    [warning] = [r for r in caplog.records if r.levelname == "WARNING"]
    assert "502" in warning.getMessage()
    assert KEY not in caplog.text
    assert "/internal/" not in caplog.text


# Under the runner: its ids from `v1:sub:parcel`, the provider's writes on its own client, and whether a cycle is a
# tick or a nudge told from a message on `v1:sub:changed`.


class Store:
    """One fake Redis, as the runner's asynchronous client and the provider's synchronous one."""

    def __init__(self):
        server = fakeredis.FakeServer()
        self.runner = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
        self.sync = fakeredis.FakeRedis(server=server, decode_responses=True)

    def subscribe(self, *device_ids):
        self.sync.sadd(keys.subscription(api_keys.PARCEL), *device_ids)


def test_the_runner_reads_the_subscriptions_and_the_provider_writes_the_contracts_keys(clock, broker, fake):
    store = Store()
    store.subscribe(DEVICE, "nokey000000")
    _pool(store.sync)
    runner = ProviderRunner(make_provider(store.sync, clock, broker, fake), store.runner)

    asyncio.run(runner.run_cycle())

    assert broker.paths == ["/internal/providers/parcel/targets"]
    assert fake.keys == [KEY]
    store_models.ParcelList.model_validate(stored(store.sync))
    assert 0 < store.sync.ttl(parcels_key(DEVICE)) <= keys.PARCELS_TTL_S
    assert store.sync.get(status_key(DEVICE)) == "ok"
    assert 0 < store.sync.ttl(status_key(DEVICE)) <= api_keys.PARCELS_STATUS_TTL_S
    assert store.sync.lrange(JOBS, 0, -1) == [DEVICE]
    assert not store.sync.exists(parcels_key("nokey000000"))


def test_the_broker_is_asked_once_a_cycle_however_many_devices(clock, broker, device_keys, fake):
    store = Store()
    for n in range(25):
        device_keys[f"device-{n}"] = f"key-{n}"
    store.subscribe(*device_keys)
    runner = ProviderRunner(make_provider(store.sync, clock, broker, fake), store.runner)

    asyncio.run(runner.run_cycle())

    assert broker.paths == ["/internal/providers/parcel/targets"]
    assert len(fake.keys) == 26


def test_a_shard_asks_only_for_its_own_devices(clock, broker, device_keys, fake):
    store = Store()
    for n in range(8):
        device_keys[f"device-{n}"] = f"key-{n}"
    store.subscribe(*device_keys)
    shard = Shard(0, 2)
    runner = ProviderRunner(make_provider(store.sync, clock, broker, fake), store.runner, shard=shard)

    asyncio.run(runner.run_cycle())

    assert sorted(fake.keys) == sorted(key for device_id, key in device_keys.items() if shard.owns(device_id))
    assert 0 < len(fake.keys) < len(device_keys)


def _nudge(store):
    """Publish what the broker does after a config save, which wakes the runner for a cycle."""
    store.sync.publish(keys.SUB_CHANGED, "")


def test_a_cycle_after_a_message_on_sub_changed_is_a_nudge_and_one_without_a_tick(clock, broker, fake):
    store = Store()
    store.subscribe(DEVICE)
    fake.answer = client.InvalidKeyError("Parcel refused the key")
    runner = ProviderRunner(make_provider(store.sync, clock, broker, fake), store.runner)

    # The first cycle, as the process starts, is a tick's.
    asyncio.run(runner.run_cycle())
    assert len(fake.keys) == 1

    # The next tick: a refused key isn't asked again.
    clock.now += parcel.INTERVAL_S
    asyncio.run(runner.run_cycle())
    assert len(fake.keys) == 1

    # The owner saves the key again, which deletes the status key, and the broker's nudge runs a cycle.
    store.sync.delete(status_key(DEVICE))
    fake.answer = [delivery()]
    clock.now += 30
    _nudge(store)
    asyncio.run(runner.run_cycle())
    assert len(fake.keys) == 2
    assert store.sync.get(status_key(DEVICE)) == "ok"

    # The next cycle has had no message: a tick, which holds the key to the gap.
    asyncio.run(runner.run_cycle())
    assert len(fake.keys) == 2


def test_a_cycle_without_a_message_is_a_tick_whenever_it_starts(clock, broker, fake):
    store = Store()
    store.subscribe(DEVICE)
    fake.answer = client.InvalidKeyError("Parcel refused the key")
    runner = ProviderRunner(make_provider(store.sync, clock, broker, fake), store.runner)
    asyncio.run(runner.run_cycle())
    # Which a nudge would ask afresh, and a tick leaves alone: the key is the one Parcel refused.
    store.sync.delete(status_key(DEVICE))

    clock.now += parcel.INTERVAL_S - 0.5
    asyncio.run(runner.run_cycle())

    assert len(fake.keys) == 1


def test_a_nudge_just_after_a_tick_is_a_nudge_still(clock, broker, fake):
    """A key saved again right after a tick is asked at once."""
    store = Store()
    store.subscribe(DEVICE)
    runner = ProviderRunner(make_provider(store.sync, clock, broker, fake), store.runner)
    asyncio.run(runner.run_cycle())

    store.sync.delete(status_key(DEVICE), parcels_key(DEVICE))
    clock.now += 2
    _nudge(store)
    asyncio.run(runner.run_cycle())

    assert len(fake.keys) == 2
    assert stored(store.sync) is not None


def test_a_nudge_is_told_from_a_tick_by_the_clock_alone(clock, broker, fake):
    """Without listening on `v1:sub:changed` itself: a cycle between two ticks can only be a nudge's."""
    store = Store()
    store.subscribe(DEVICE)
    provider = make_provider(store.sync, clock, broker, fake)
    runner = ProviderRunner(provider, store.runner)
    asyncio.run(runner.run_cycle())
    store.sync.delete(status_key(DEVICE))

    clock.now += 60
    asyncio.run(runner.run_cycle())

    assert len(fake.keys) == 2
    assert not hasattr(provider, "_pubsub")


def test_a_cycle_a_moment_before_a_tick_is_that_ticks(clock, broker, fake):
    store = Store()
    store.subscribe(DEVICE)
    fake.answer = client.InvalidKeyError("Parcel refused the key")
    runner = ProviderRunner(make_provider(store.sync, clock, broker, fake), store.runner)
    asyncio.run(runner.run_cycle())
    store.sync.delete(status_key(DEVICE))

    # The runner's sleep ended a moment early: still the next tick's cycle, which leaves a refused key alone.
    clock.now += parcel.INTERVAL_S - 1
    asyncio.run(runner.run_cycle())

    assert len(fake.keys) == 1


def test_overnight_only_a_nudge_asks(broker, fake):
    store = Store()
    store.subscribe(DEVICE)
    # 01:00 in London, on a tick.
    clock = Clock(datetime(2026, 10, 18, 0, 0, tzinfo=UTC).timestamp())
    runner = ProviderRunner(make_provider(store.sync, clock, broker, fake), store.runner)

    asyncio.run(runner.run_cycle())
    assert fake.keys == []

    clock.now += parcel.INTERVAL_S
    asyncio.run(runner.run_cycle())
    assert fake.keys == []

    clock.now += 3 * 60
    _nudge(store)
    asyncio.run(runner.run_cycle())
    assert fake.keys == [KEY]


def test_the_broker_unreachable_keeps_whats_stored_through_the_runner(clock, broker, fake):
    store = Store()
    store.subscribe(DEVICE)
    runner = ProviderRunner(make_provider(store.sync, clock, broker, fake), store.runner)
    asyncio.run(runner.run_cycle())
    before = (store.sync.get(parcels_key(DEVICE)), store.sync.get(status_key(DEVICE)))

    broker.error = InternalApiError("Internal API: GET couldn't connect (ConnectionError)")
    clock.now += parcel.INTERVAL_S
    assert asyncio.run(runner.run_cycle()) == 0

    assert (store.sync.get(parcels_key(DEVICE)), store.sync.get(status_key(DEVICE))) == before


def test_main_starts_without_a_token_and_warns(monkeypatch, caplog):
    """The image's smoke test runs every provider with an empty INTERNAL_API_TOKEN: it must start, not exit."""
    monkeypatch.setenv("INTERNAL_API_TOKEN", "")
    monkeypatch.setattr(parcel, "configure_logging", lambda: None)
    served = []

    async def serve(provider, settings, *, redis=None):
        served.append((provider, settings))

    monkeypatch.setattr(parcel, "serve", serve)

    with caplog.at_level(logging.WARNING):
        parcel.main()

    [(provider, settings)] = served
    assert isinstance(provider, ParcelProvider)
    assert isinstance(provider.client, InternalClient)
    assert not provider.client.has_token
    assert settings.internal_api_token is None
    assert "INTERNAL_API_TOKEN" in caplog.text


def test_the_parcel_provider_loads_none_of_the_developers_github():
    """It shares the developer package's render queue and store client, not its GitHub (and so YAML) code."""
    code = (
        "import sys, countdown_providers.parcel.main; "
        "print(sorted(m for m in ('countdown_providers.developer.main', 'yaml') if m in sys.modules))"
    )
    loaded = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout  # noqa: S603

    assert loaded.strip() == "[]"


# The store contract's internal API (countdown_api.internal): its path, and its examples of the broker's answers.

INTERNAL = fixtures.load("internal_providers.json")


def test_the_targets_path_is_the_contracts():
    path = INTERNAL["operations"]["listParcelTargets"]["path"]
    assert parcel.TARGETS_PATH == internal.LIST_PARCEL_TARGETS.path() == path


def test_the_contracts_example_targets_are_read_as_they_are_meant(sync_store, clock, fake):
    example = INTERNAL["operations"]["listParcelTargets"]["answer"]
    store_models.InternalParcelTargets.model_validate(example)

    assert parcel.wanted_from(example) == [
        parcel.Wanted("a1b2c3d4e5f6", "example-parcel-key-not-a-real-one", "Europe/London", None, 4 * 60 * 60),
        parcel.Wanted("c3d4e5f6a7b8", "example-parcel-key-not-a-real-one", "Europe/Oslo", 2, 24 * 60 * 60),
    ]

    broker = FakeBroker({})
    broker.answer = example
    broker.subscribed = [target["device_id"] for target in example["targets"]]
    Run(make_provider(sync_store, clock, broker, fake), broker)()

    # One account's two screens: Parcel is asked once, and both are written.
    assert fake.keys == ["example-parcel-key-not-a-real-one"]
    assert all(stored(sync_store, parcels_key(device_id)) is not None for device_id in broker.subscribed)


def test_a_target_in_a_zone_python_doesnt_know_goes_by_the_default(sync_store, clock, fake):
    answer = {
        "targets": [
            {"device_id": DEVICE, "api_key": KEY, "timezone": "Mars/Olympus", "days_ahead": 1, "kept_hours": 4},
            {"device_id": "other", "api_key": KEY, "timezone": "../etc", "days_ahead": None, "kept_hours": 4},
        ]
    }

    assert [want.zone for want in parcel.wanted_from(answer)] == [parcel.DEFAULT_ZONE, parcel.DEFAULT_ZONE]

    broker = FakeBroker({})
    broker.answer = answer
    broker.subscribed = [DEVICE]
    Run(make_provider(sync_store, clock, broker, fake), broker)()
    assert stored(sync_store) is not None


def test_main_closes_its_store_client_and_session_when_it_stops(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "")
    monkeypatch.setattr(parcel, "configure_logging", lambda: None)
    store, session = Mock(), Mock()
    monkeypatch.setattr(parcel.Settings, "sync_redis", lambda _self: store)
    monkeypatch.setattr(parcel.requests, "Session", lambda: session)

    async def serve(provider, settings, *, redis=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(parcel, "serve", serve)

    with pytest.raises(KeyboardInterrupt):
        parcel.main()

    store.close.assert_called_once()
    session.close.assert_called_once()
