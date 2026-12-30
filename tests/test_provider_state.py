"""How each provider says how it is after a run (runner, state): what it publishes, and that nothing else changes."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from importlib import import_module

import fakeredis
import pytest
import requests
import responses
from redis.exceptions import ConnectionError as RedisConnectionError
from test_provider_imports import PROVIDERS

from countdown_api import fixtures
from countdown_api.models import ProviderState
from countdown_providers.api_calls import CallCounter
from countdown_providers.floods.main import FloodsProvider
from countdown_providers.locations.reader import LocationReader
from countdown_providers.met_office.main import MetOfficeProvider
from countdown_providers.metalerts.main import MetAlertsProvider
from countdown_providers.music import spotify_api
from countdown_providers.nws.main import NwsProvider
from countdown_providers.runner import ProviderRunner
from countdown_providers.sharding import Shard
from countdown_providers.tfl_notices.main import TflRoadProvider
from countdown_shared.store import keys
from countdown_shared.store.models import StopDepartures
from countdown_shared.tfl.tfl_client import TflSource

RAN_AT = datetime(2026, 12, 22, 9, 15, tzinfo=UTC)
UK, NORWAY, US = "SE17 3LL", "0150", "10036"
# What every example is subscribed to, which no state may have in it.
SECRET = "SECRET"


class Clock:
    """The runner's clock, which only moves when a test says."""

    def __init__(self):
        self.now = RAN_AT.timestamp()

    def __call__(self):
        return self.now


class FakeProvider:
    """A provider whose fetch takes `takes_s` by the test's clock and ends its calls as `statuses` say."""

    id = "fake"
    name = "fake-source"
    ttl_s = 120
    interval_s = 300

    def __init__(self, clock, *statuses, takes_s=0.0, fails=False):
        self.clock = clock
        self.statuses = statuses
        self.takes_s = takes_s
        self.fails = fails
        self.calls = CallCounter(now=lambda: datetime.fromtimestamp(clock.now, UTC))
        self.session = self.calls.watch(requests.Session())

    def output_key(self, item_id):
        return keys.departures(item_id)

    async def fetch(self, ids):
        self.clock.now += self.takes_s
        for status in self.statuses:
            with responses.RequestsMock() as api:
                api.get(f"https://api.test/{ids[0]}", status=status)
                self.session.get(f"https://api.test/{ids[0]}")
        if self.fails:
            msg = "the API is down"
            raise RuntimeError(msg)
        return {i: StopDepartures(fetched_at=RAN_AT, stop_id=i, name=i, mode="bus") for i in ids}


class FixedProvider(FakeProvider):
    """One that fetches the same whoever subscribes to what."""

    fixed_ids = (SECRET,)


class Published:
    """Stands in for the StatePublisher, and checks that whatever is published is as the contract has it."""

    def __init__(self):
        self.states = []

    def publish(self, state):
        sent = state.model_dump_json()
        assert SECRET not in sent
        assert set(json.loads(sent)) == set(ProviderState.model_fields)  # the nulls are sent too
        assert state.api != "backing_off" or state.waiting_until is not None
        self.states.append(ProviderState.model_validate_json(sent))


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def redis():
    return fakeredis.FakeAsyncRedis(decode_responses=True)


@pytest.fixture
def run(redis, clock):
    """Run a provider once with `ids` subscribed, and return the states it published."""

    def _run(provider, *ids, shard=None):
        published = Published()
        runner = ProviderRunner(provider, redis, shard=shard, clock=clock, publisher=published)

        async def cycle():
            if ids:
                await redis.sadd(keys.subscription(provider.name), *ids)
            await runner._try_cycle()

        asyncio.run(cycle())
        return published.states

    return _run


# --- What a run says -------------------------------------------------------------


def test_a_run_says_how_it_went(run, clock):
    [state] = run(FakeProvider(clock, 200, 200, takes_s=1.8), SECRET, "another")

    assert state.model_dump() == {
        "provider": "fake",
        "source": "fake-source",
        "subscriptions": 2,
        "ran_at": RAN_AT,
        "took_s": 1.8,
        "interval_s": 300,
        "api": "ok",
        "waiting_until": None,
        "calls": {
            "since": RAN_AT,
            "worked": 2,
            "throttled": 0,
            "refused": 0,
            "server_error": 0,
            "no_answer": 0,
        },
    }


def test_so_does_one_whose_batch_raises(run, clock):
    [state] = run(FakeProvider(clock, 500, takes_s=10, fails=True), SECRET)

    assert (state.took_s, state.api, state.calls.server_error) == (10, "failing", 1)


def test_without_subscriptions_a_provider_is_asleep(run, clock):
    [state] = run(FakeProvider(clock))

    assert (state.source, state.subscriptions, state.api) == ("fake-source", 0, "ok")


def test_a_provider_that_always_runs_has_no_source_and_no_subscriptions(run, clock):
    [state] = run(FixedProvider(clock, 200))

    assert (state.source, state.subscriptions, state.calls.worked) == (None, None, 1)


def test_an_api_that_asks_to_slow_down_is_backing_off_until_the_next_run(run, clock):
    [state] = run(FakeProvider(clock, 429, takes_s=2, fails=True), SECRET)

    assert (state.api, state.waiting_until) == ("backing_off", RAN_AT + timedelta(seconds=300))
    assert state.calls.throttled == 1


def test_the_interval_is_the_one_after_the_run(run, clock):
    class Bursty(FakeProvider):
        """One whose run finds something worth looking at more often."""

        async def fetch(self, ids):
            self.interval_s = 20
            return {}

    [state] = run(Bursty(clock), SECRET)

    assert state.interval_s == 20


def test_only_a_shards_own_subscriptions_count_and_its_id_says_which(run, clock):
    ids = [f"{SECRET}-{n}" for n in range(20)]

    states = [run(FakeProvider(clock), *ids, shard=Shard(index, 2))[0] for index in (0, 1)]

    assert [state.provider for state in states] == ["fake-0", "fake-1"]
    assert sum(state.subscriptions for state in states) == 20


def test_a_clock_put_back_during_a_run_doesnt_lose_its_state(run, clock):
    [state] = run(FakeProvider(clock, takes_s=-5), SECRET)

    assert state.took_s == 0


# --- What doesn't stop a run -----------------------------------------------------


def test_a_run_that_cant_read_its_subscriptions_says_nothing(clock):
    """It fetched nothing, and how many it has isn't known: what it said last stands, and grows old."""

    class Unreachable(fakeredis.FakeAsyncRedis):
        async def smembers(self, name):
            msg = "Connection refused"
            raise RedisConnectionError(msg)

    published = Published()
    runner = ProviderRunner(FakeProvider(clock), Unreachable(decode_responses=True), clock=clock, publisher=published)

    asyncio.run(runner._try_cycle())

    assert published.states == []


def test_a_state_that_cant_be_told_doesnt_end_the_loop(redis, clock, caplog):
    class Broken:
        def publish(self, state):
            raise RuntimeError(SECRET)

    runner = ProviderRunner(FakeProvider(clock), redis, clock=clock, publisher=Broken())

    asyncio.run(runner._try_cycle())

    assert "couldn't say how it is" in caplog.text
    assert SECRET not in caplog.text


def test_a_run_writes_the_same_whether_or_not_it_says_how_it_is(run, redis, clock):
    async def written():
        return {key: await redis.get(key) for key in await redis.keys("v1:departures:*")}

    asyncio.run(redis.sadd(keys.subscription("fake-source"), "a", "b"))
    asyncio.run(ProviderRunner(FakeProvider(clock), redis, clock=clock)._try_cycle())
    before = asyncio.run(written())
    asyncio.run(redis.delete(*before))

    run(FakeProvider(clock))

    assert before
    assert asyncio.run(written()) == before


# --- Every provider --------------------------------------------------------------

IDS = {
    "background",
    "bank-holidays",
    "bins",
    "developer",
    "entur",
    "entur-situations",
    "floods",
    "glow",
    "lametro",
    "locations",
    "met-office",
    "metalerts",
    "mta",
    "mta-alerts",
    "music",
    "nrk",
    "nws",
    "parcel",
    "tfl",
    "tfl-lines",
    "tfl-network",
    "tfl-roads",
    "tfl-stations",
    "tfl-timetable",
    "weather",
}
# Where each provider keeps the session it asks its API through, if that isn't `session`.
SESSIONS = {
    "entur": lambda provider: provider.source.client.session,
    "entur-situations": lambda provider: provider.client.session,
    "music": lambda _provider: spotify_api.SESSION,
    "parcel": lambda provider: provider._deliveries.keywords["session"],
    "tfl": lambda provider: provider.source.session,
    "tfl-timetable": lambda provider: provider.source.session,
    "tfl-lines": lambda provider: provider.tfl.session,
    "tfl-network": lambda provider: provider.tfl.session,
    "tfl-roads": lambda provider: provider.tfl.session,
    "tfl-stations": lambda provider: provider.tfl.session,
}
# Those that make their sessions during a run (their own tests check that they're watched), and the one that only asks
# a model.
NO_SESSION_YET = {"glow", "developer", "background"}


@pytest.fixture
def served(monkeypatch):
    """Return every provider, by ID, as the console scripts' own main() makes them."""
    monkeypatch.setattr(spotify_api, "SESSION", requests.Session())
    monkeypatch.setenv("SWIFTLY_API_KEY", "key")
    found = []

    async def serve_all(providers, settings, *, redis=None):
        found.extend(providers)

    async def serve(provider, settings, *, redis=None):
        found.append(provider)

    for name in PROVIDERS:
        main = import_module(f"countdown_providers.{name}.main")
        monkeypatch.setattr(main, "configure_logging", lambda: None)
        monkeypatch.setattr(main, "serve", serve, raising=False)
        monkeypatch.setattr(main, "serve_all", serve_all, raising=False)
        main.main()
    assert len({provider.id for provider in found}) == len(found)
    return {provider.id: provider for provider in found}


def test_every_provider_has_an_id_of_its_own(served):
    assert set(served) == IDS


def test_every_provider_counts_the_calls_to_its_api_and_no_others(served):
    with responses.RequestsMock(assert_all_requests_are_fired=False) as api:
        api.get("https://api.test/", status=500)
        for provider_id in IDS - NO_SESSION_YET:
            provider = served[provider_id]
            session = SESSIONS.get(provider_id, lambda provider: provider.session)(provider)

            session.get("https://api.test/")

            counts = {other: served[other].calls.counts().server_error for other in served}
            assert {other: count for other, count in counts.items() if count} == {provider_id: 1}
            provider.calls = CallCounter()
    assert served["music"].art.session is not spotify_api.SESSION


def country_providers():
    locations = LocationReader(fakeredis.FakeAsyncRedis(decode_responses=True))
    session = requests.Session()
    return [
        (NwsProvider(session, locations), US),
        (MetAlertsProvider(session), NORWAY),
        (FloodsProvider(session, locations), UK),
        (MetOfficeProvider(session, locations), UK),
        (TflRoadProvider(TflSource(session), locations), UK),
    ]


@pytest.mark.parametrize(("provider", "its_own"), country_providers(), ids=lambda value: getattr(value, "id", ""))
def test_a_provider_for_one_country_counts_only_that_ones_postcodes(redis, clock, provider, its_own):
    async def nothing(ids):
        return {}

    provider.fetch = nothing
    published = Published()
    runner = ProviderRunner(provider, redis, clock=clock, publisher=published)

    async def cycle(postcode):
        await redis.sadd(keys.subscription(keys.POSTCODE), postcode)
        await runner._try_cycle()

    for postcode in sorted({UK, NORWAY, US} - {its_own}):
        asyncio.run(cycle(postcode))
    asyncio.run(cycle(its_own))

    assert [state.subscriptions for state in published.states] == [0, 0, 1]
    assert {state.source for state in published.states} == {"postcode"}


def test_the_contracts_examples_are_states_a_provider_could_send():
    examples = fixtures.load("provider_states.json")

    for name, example in examples.items():
        if name != "about":
            state = ProviderState.model_validate(example)
            assert json.loads(state.model_dump_json()).keys() == example.keys()
