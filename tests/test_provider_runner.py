"""The providers' shared loop (countdown_providers.runner), against fakeredis: no real Redis or API."""

import asyncio
import json
import signal
from datetime import UTC, datetime

import fakeredis
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from countdown_providers import runner as runner_module
from countdown_providers.config import (
    DEFAULT_REDIS_URL,
    REDIS_CONNECT_TIMEOUT_S,
    REDIS_HEALTH_CHECK_S,
    SYNC_REDIS_TIMEOUT_S,
    Settings,
)
from countdown_providers.runner import PACE_TTL_S, ProviderRunner, next_tick, serve, serve_all
from countdown_providers.sharding import Shard, shard_of
from countdown_shared.store import keys
from countdown_shared.store.models import StopDepartures

FETCHED_AT = datetime(2026, 10, 17, 12, 0, tzinfo=UTC)
# Long enough that a test only gets a second cycle by nudging (or a short interval of its own).
NEVER_S = 3600


class FakeProvider:
    """Returns a StopDepartures for every id it's asked for, except those in `missing`; records each call.

    `fetched` is set once it has been called `enough` times, for the loop tests to wait on.
    """

    name = "fake"
    ttl_s = 120

    def __init__(self, interval_s: float = NEVER_S, missing: frozenset[str] = frozenset(), enough: int = 1):
        self.interval_s = interval_s
        self.missing = missing
        self.calls: list[list[str]] = []
        self.enough = enough
        self.fetched = asyncio.Event()

    def output_key(self, item_id):
        return keys.departures(item_id)

    async def fetch(self, ids):
        self.calls.append(ids)
        if len(self.calls) >= self.enough:
            self.fetched.set()
        return {
            item_id: StopDepartures(fetched_at=FETCHED_AT, stop_id=item_id, name=item_id, mode="bus")
            for item_id in ids
            if item_id not in self.missing
        }


@pytest.fixture
def redis():
    return fakeredis.FakeAsyncRedis(decode_responses=True)


def subscribe(redis, *ids, source="fake"):
    asyncio.run(redis.sadd(keys.subscription(source), *ids))


# --- Sharding --------------------------------------------------------------------


def test_shard_of_is_deterministic():
    # Fixed values, so they can't come from a per-process hash (Python's hash() of a str changes from run to run), and
    # a change to the hash, which would move ids between shards, shows up here.
    ids = ("490000123W", "940GZZLUKNG", "NSR:StopPlace:58366", "london-gb-2643743")
    assert [shard_of(item_id, 4) for item_id in ids] == [1, 3, 1, 1]
    assert shard_of("490000123W", 1000) == 441
    assert shard_of("490000123W", 1) == 0


def test_shard_of_spreads_ids():
    counts = [0, 0, 0, 0]
    for n in range(1000):
        counts[shard_of(f"stop-{n}", 4)] += 1
    assert all(200 <= count <= 300 for count in counts), counts


def test_every_id_is_owned_by_exactly_one_shard():
    shards = [Shard(index, 3) for index in range(3)]
    for n in range(100):
        assert sum(shard.owns(f"stop-{n}") for shard in shards) == 1


@pytest.mark.parametrize(("index", "count"), [(0, 0), (1, 1), (-1, 2)])
def test_bad_shard_is_refused(index, count):
    with pytest.raises(ValueError, match="SHARD_"):
        Shard(index, count)


def test_settings_from_env():
    settings = Settings.from_env(
        {"REDIS_URL": "redis://example:1/2", "REDIS_PASSWORD": "pw", "SHARD_INDEX": "1", "SHARD_COUNT": "3"}
    )
    assert settings == Settings("redis://example:1/2", "pw", Shard(1, 3))
    assert "pw" not in repr(settings)


def test_settings_defaults():
    assert Settings.from_env({"REDIS_PASSWORD": ""}) == Settings(DEFAULT_REDIS_URL, None, Shard(0, 1))


# --- Ticks -----------------------------------------------------------------------


def test_next_tick_is_epoch_aligned():
    assert next_tick(1000.0, 30) == 1020.0
    assert next_tick(1019.9, 30) == 1020.0
    # Exactly on a tick: that one's just run, so the next.
    assert next_tick(1020.0, 30) == 1050.0


# --- A cycle ---------------------------------------------------------------------


def test_cycle_writes_every_subscribed_id_with_its_ttl(redis):
    subscribe(redis, "a", "b", "c")
    provider = FakeProvider()

    assert asyncio.run(ProviderRunner(provider, redis).run_cycle()) == 3

    for stop_id in ("a", "b", "c"):
        stored = StopDepartures.model_validate_json(asyncio.run(redis.get(keys.departures(stop_id))))
        assert stored.stop_id == stop_id
        assert stored.departures == []  # nothing due is still written
        assert 0 < asyncio.run(redis.ttl(keys.departures(stop_id))) <= 120


def test_cycle_with_no_subscriptions_writes_nothing(redis):
    provider = FakeProvider()
    assert asyncio.run(ProviderRunner(provider, redis).run_cycle()) == 0
    assert provider.calls == []


def test_cycle_fetches_in_batches(redis):
    subscribe(redis, *[f"s{n}" for n in range(5)])
    provider = FakeProvider()
    asyncio.run(ProviderRunner(provider, redis, batch_size=2).run_cycle())
    assert [len(call) for call in provider.calls] == [2, 2, 1]


def test_a_provider_can_ask_for_its_own_batch_size(redis):
    subscribe(redis, *[f"s{n}" for n in range(25)])
    provider = FakeProvider()
    provider.batch_size = 100  # e.g. one request for what every id shares

    asyncio.run(ProviderRunner(provider, redis).run_cycle())

    assert [len(call) for call in provider.calls] == [25]


def test_cycle_only_fetches_its_shard(redis):
    ids = [f"stop-{n}" for n in range(20)]
    subscribe(redis, *ids)
    shard = Shard(1, 3)
    provider = FakeProvider()

    asyncio.run(ProviderRunner(provider, redis, shard=shard).run_cycle())

    fetched = [item_id for call in provider.calls for item_id in call]
    assert fetched == sorted(item_id for item_id in ids if shard.owns(item_id))
    assert fetched  # the test means something
    for item_id in ids:
        assert (asyncio.run(redis.exists(keys.departures(item_id))) == 1) == shard.owns(item_id)


def test_cycle_skips_ids_the_provider_did_not_return(redis):
    subscribe(redis, "good", "unknown")
    asyncio.run(ProviderRunner(FakeProvider(missing=frozenset({"unknown"})), redis).run_cycle())
    assert asyncio.run(redis.exists(keys.departures("good"))) == 1
    assert asyncio.run(redis.exists(keys.departures("unknown"))) == 0


def test_cycle_ignores_ids_it_did_not_ask_for(redis):
    subscribe(redis, "asked")

    class Overeager(FakeProvider):
        async def fetch(self, ids):
            return await super().fetch([*ids, "not-asked"])

    asyncio.run(ProviderRunner(Overeager(), redis).run_cycle())
    assert asyncio.run(redis.exists(keys.departures("not-asked"))) == 0


def test_cycle_survives_a_provider_exception(redis, caplog):
    subscribe(redis, "a", "b", "c")
    provider = FakeProvider()
    original = provider.fetch

    async def fail_first_batch(ids):
        if not provider.calls:
            provider.calls.append(ids)
            msg = "API down"
            raise RuntimeError(msg)
        return await original(ids)

    provider.fetch = fail_first_batch

    assert asyncio.run(ProviderRunner(provider, redis, batch_size=2).run_cycle()) == 1
    assert asyncio.run(redis.exists(keys.departures("c"))) == 1
    assert "couldn't fetch 2 ids" in caplog.text


def test_unreachable_redis_is_logged_not_raised(caplog):
    class Unreachable(fakeredis.FakeAsyncRedis):
        async def smembers(self, name):
            msg = "Connection refused"
            raise RedisConnectionError(msg)

    asyncio.run(ProviderRunner(FakeProvider(), Unreachable(decode_responses=True))._try_cycle())
    assert "couldn't reach Redis" in caplog.text


# --- The loop --------------------------------------------------------------------


# A test that waits this long has failed; none takes more than a fraction of a second.
WAIT_S = 2


async def run_until_fetched(runner):
    """Start runner.run(), wait until its provider has been called `enough` times, then stop it and let it finish."""
    task = asyncio.create_task(runner.run())
    try:
        await asyncio.wait_for(runner.provider.fetched.wait(), WAIT_S)
    finally:
        runner.stop()
        await asyncio.wait_for(task, WAIT_S)


def test_run_does_a_cycle_at_once_and_stops_when_asked(redis):
    subscribe(redis, "a")
    provider = FakeProvider()
    asyncio.run(run_until_fetched(ProviderRunner(provider, redis)))
    assert provider.calls == [["a"]]


def test_run_cycles_on_each_tick(redis):
    subscribe(redis, "a")
    provider = FakeProvider(interval_s=0.02, enough=3)
    asyncio.run(run_until_fetched(ProviderRunner(provider, redis)))
    assert provider.calls == [["a"]] * 3


def test_run_wakes_early_on_a_subscription_change(redis):
    provider = FakeProvider()  # ticks hourly: only a nudge can run the second cycle
    runner = ProviderRunner(provider, redis)

    async def scenario():
        task = asyncio.create_task(runner.run())
        # Wait for the listener to subscribe (the first cycle, with nothing subscribed, fetches nothing). Redis has
        # no event for that, so poll.
        async with asyncio.timeout(WAIT_S):
            while not (await redis.pubsub_numsub(keys.SUB_CHANGED))[0][1]:  # noqa: ASYNC110 -- nothing to wait on
                await asyncio.sleep(0.01)
        await redis.sadd(keys.subscription("fake"), "new")
        await redis.publish(keys.SUB_CHANGED, "")
        await asyncio.wait_for(provider.fetched.wait(), WAIT_S)
        runner.stop()
        await asyncio.wait_for(task, WAIT_S)

    asyncio.run(scenario())
    assert provider.calls == [["new"]]
    assert asyncio.run(redis.exists(keys.departures("new"))) == 1


async def wait_for_listener(redis, channel):
    """Wait for a runner's listener to subscribe to `channel`. Redis has no event for that, so poll."""
    async with asyncio.timeout(WAIT_S):
        while not (await redis.pubsub_numsub(channel))[0][1]:  # noqa: ASYNC110 -- nothing to wait on
            await asyncio.sleep(0.01)


def test_run_wakes_early_on_a_channel_the_provider_asks_for(redis):
    """E.g. `v1:location:changed`: provider-locations has placed a postcode a provider of notices about it needs."""
    subscribe(redis, "a")
    provider = FakeProvider(enough=2)  # ticks hourly: only the message can run the second cycle
    provider.wakes_on = ("v1:fake:changed",)
    runner = ProviderRunner(provider, redis)

    async def scenario():
        task = asyncio.create_task(runner.run())
        await wait_for_listener(redis, "v1:fake:changed")
        assert (await redis.pubsub_numsub(keys.SUB_CHANGED))[0][1] == 1  # and still on subscription changes
        await redis.publish("v1:fake:changed", "")
        await asyncio.wait_for(provider.fetched.wait(), WAIT_S)
        runner.stop()
        await asyncio.wait_for(task, WAIT_S)

    asyncio.run(scenario())
    assert provider.calls == [["a"], ["a"]]


def test_stop_finishes_the_current_cycle(redis):
    subscribe(redis, "a", "b")
    started = asyncio.Event()
    release = asyncio.Event()

    class Slow(FakeProvider):
        async def fetch(self, ids):
            started.set()
            await release.wait()
            return await super().fetch(ids)

    provider = Slow()
    runner = ProviderRunner(provider, redis)

    async def scenario():
        task = asyncio.create_task(runner.run())
        await asyncio.wait_for(started.wait(), WAIT_S)
        runner.stop()  # mid-cycle, as SIGTERM would
        release.set()
        await asyncio.wait_for(task, WAIT_S)

    asyncio.run(scenario())
    # The cycle it was in still wrote its keys, and no other cycle began.
    assert asyncio.run(redis.exists(keys.departures("a"))) == 1
    assert len(provider.calls) == 1


def test_stop_is_noticed_between_batches(redis):
    """A provider whose batches are slow (a background's picture takes a minute) stops after the one it's in."""
    subscribe(redis, "a", "b", "c")
    started = asyncio.Event()
    release = asyncio.Event()

    class Slow(FakeProvider):
        batch_size = 1

        async def fetch(self, ids):
            started.set()
            await release.wait()
            return await super().fetch(ids)

    provider = Slow()
    runner = ProviderRunner(provider, redis)

    async def scenario():
        task = asyncio.create_task(runner.run())
        await asyncio.wait_for(started.wait(), WAIT_S)
        runner.stop()
        release.set()
        await asyncio.wait_for(task, WAIT_S)

    asyncio.run(scenario())
    # The batch it was in was written; the others wait for the next start.
    assert provider.calls == [["a"]]
    assert asyncio.run(redis.exists(keys.departures("a"))) == 1
    assert asyncio.run(redis.exists(keys.departures("b"))) == 0


def test_settings_make_a_client_that_decodes_unless_asked_not_to():
    settings = Settings("redis://example:1/2", "pw")
    for decodes, client in ((True, settings.redis()), (False, settings.redis(decode_responses=False))):
        kwargs = client.connection_pool.connection_kwargs
        assert (kwargs["decode_responses"], kwargs["password"]) == (decodes, "pw")
    assert Settings().redis(decode_responses=False).connection_pool.connection_kwargs["decode_responses"] is False


def test_settings_make_a_client_that_times_out_connecting_and_checks_idle_connections():
    """No socket_timeout: the runner's subscription waits on its socket for as long as no message comes."""
    kwargs = Settings().redis().connection_pool.connection_kwargs

    assert kwargs["socket_connect_timeout"] == REDIS_CONNECT_TIMEOUT_S
    assert kwargs["socket_keepalive"] is True
    assert kwargs["health_check_interval"] == REDIS_HEALTH_CHECK_S
    assert kwargs.get("socket_timeout") is None


def test_settings_make_a_synchronous_client_to_the_same_redis_that_decodes():
    settings = Settings(redis_url="redis://redis.example:6380/2", redis_password="redis-secret")

    kwargs = settings.sync_redis().connection_pool.connection_kwargs

    assert (kwargs["host"], kwargs["port"], kwargs["db"]) == ("redis.example", 6380, 2)
    assert kwargs["password"] == "redis-secret"
    assert kwargs["decode_responses"] is True
    assert kwargs["socket_timeout"] == kwargs["socket_connect_timeout"] == SYNC_REDIS_TIMEOUT_S


def test_settings_synchronous_client_keeps_the_urls_own_password_without_one():
    settings = Settings(redis_url="redis://:url-secret@redis.example:6379/0")

    assert settings.sync_redis().connection_pool.connection_kwargs["password"] == "url-secret"


def test_written_value_is_the_models_json(redis):
    subscribe(redis, "a")
    asyncio.run(ProviderRunner(FakeProvider(), redis).run_cycle())
    assert json.loads(asyncio.run(redis.get(keys.departures("a")))) == {
        "fetched_at": "2026-10-17T12:00:00Z",
        "stop_id": "a",
        "name": "a",
        "mode": "bus",
        "stop_letter": None,
        "modes": [],
        "departures": [],
    }


# --- the pace: a provider asking the screen to refresh faster --------------------------------------------------------


class BurstyProvider(FakeProvider):
    """Asks for a 20 s pace for the ids in `bursty`."""

    def __init__(self, bursty: frozenset[str]):
        super().__init__()
        self.bursty = bursty

    def pace(self, item_id, fetched):
        return 20 if item_id in self.bursty else None


def pace_of(redis, item_id):
    return asyncio.run(redis.get(keys.pace("fake", item_id)))


def test_a_provider_that_asks_for_a_pace_gets_it_written_with_a_ttl(redis):
    subscribe(redis, "a", "b")

    asyncio.run(ProviderRunner(BurstyProvider(frozenset({"a"})), redis).run_cycle())

    assert pace_of(redis, "a") == "20"
    assert 0 < asyncio.run(redis.ttl(keys.pace("fake", "a"))) <= PACE_TTL_S
    assert pace_of(redis, "b") is None


def test_the_pace_is_deleted_when_the_provider_stops_asking(redis):
    subscribe(redis, "a")
    provider = BurstyProvider(frozenset({"a"}))
    runner = ProviderRunner(provider, redis)
    asyncio.run(runner.run_cycle())

    provider.bursty = frozenset()
    asyncio.run(runner.run_cycle())

    assert pace_of(redis, "a") is None


def test_a_provider_without_a_pace_writes_none(redis):
    subscribe(redis, "a")

    asyncio.run(ProviderRunner(FakeProvider(), redis).run_cycle())

    assert asyncio.run(redis.keys(f"{keys.PREFIX}:pace:*")) == []


# --- fixed ids: a provider that fetches the same thing for everyone, with no subscription ----------------------------


class FixedProvider(FakeProvider):
    """Always fetches "everyone", whatever `v1:sub:fake` holds."""

    fixed_ids = ("everyone",)


def test_a_provider_with_fixed_ids_fetches_them_with_nothing_subscribed(redis):
    provider = FixedProvider()

    assert asyncio.run(ProviderRunner(provider, redis).run_cycle()) == 1

    assert provider.calls == [["everyone"]]
    assert asyncio.run(redis.exists(keys.departures("everyone"))) == 1


def test_a_provider_with_fixed_ids_ignores_its_subscription_set(redis):
    subscribe(redis, "a", "b")
    provider = FixedProvider()

    asyncio.run(ProviderRunner(provider, redis).run_cycle())

    assert provider.calls == [["everyone"]]


def test_a_provider_with_fixed_ids_does_not_listen_for_subscription_changes(redis):
    async def listen(provider):
        await asyncio.wait_for(ProviderRunner(provider, redis)._listen_for_changes(), 0.2)

    asyncio.run(listen(FixedProvider()))  # returns at once: nothing to listen for
    with pytest.raises(TimeoutError):
        asyncio.run(listen(FakeProvider()))  # listens until cancelled


def test_a_provider_with_fixed_ids_still_wakes_on_a_channel_it_asks_for(redis):
    provider = FixedProvider()
    provider.wakes_on = ("v1:fake:changed",)
    assert ProviderRunner(provider, redis).wakes_on == ("v1:fake:changed",)
    assert ProviderRunner(FixedProvider(), redis).wakes_on == ()
    assert ProviderRunner(FakeProvider(), redis).wakes_on == (keys.SUB_CHANGED,)


def test_a_provider_with_fixed_ids_still_cycles_on_each_tick(redis):
    provider = FixedProvider(interval_s=0.02, enough=3)
    asyncio.run(run_until_fetched(ProviderRunner(provider, redis)))
    assert provider.calls == [["everyone"]] * 3


# --- announcing: a provider whose keys other providers read, telling them it has written something new --------------


class AnnouncingProvider(FakeProvider):
    """Says the ids in `news` are news, once each, and records what it was asked about; announces on v1:fake:news."""

    announces = "v1:fake:news"

    def __init__(self, news: set[str]):
        super().__init__()
        self.news = news
        self.asked: list[str] = []

    def is_news(self, item_id, written):
        self.asked.append(item_id)
        if item_id in self.news:
            self.news.discard(item_id)
            return True
        return False


def publishes(redis, monkeypatch) -> list[tuple[str, list[str]]]:
    """Record each PUBLISH on `redis`: its channel, and which of the departures keys were there by then."""
    published = []
    publish = redis.publish

    async def recording(channel, message):
        published.append((channel, sorted(await redis.keys(keys.departures("*")))))
        return await publish(channel, message)

    monkeypatch.setattr(redis, "publish", recording)
    return published


def test_a_batch_with_news_in_it_is_announced_once_its_written(redis, monkeypatch):
    subscribe(redis, "a", "b", "c", "d")
    published = publishes(redis, monkeypatch)
    provider = AnnouncingProvider({"b", "c"})

    asyncio.run(ProviderRunner(provider, redis, batch_size=2).run_cycle())

    # One message for a batch however much news is in it, after its keys are written; none for a batch without.
    assert published == [
        ("v1:fake:news", ["v1:departures:a", "v1:departures:b"]),
        ("v1:fake:news", ["v1:departures:a", "v1:departures:b", "v1:departures:c", "v1:departures:d"]),
    ]
    assert provider.asked == ["a", "b", "c", "d"]  # every value written, so none's news is lost


def test_nothing_new_announces_nothing(redis, monkeypatch):
    subscribe(redis, "a", "b")
    published = publishes(redis, monkeypatch)
    provider = AnnouncingProvider({"a"})
    runner = ProviderRunner(provider, redis)

    asyncio.run(runner.run_cycle())
    asyncio.run(runner.run_cycle())  # "a" has been announced

    assert len(published) == 1


def test_an_id_that_wasnt_written_isnt_asked_about(redis, monkeypatch):
    subscribe(redis, "a", "gone")
    published = publishes(redis, monkeypatch)
    provider = AnnouncingProvider({"gone"})
    provider.missing = frozenset({"gone"})

    asyncio.run(ProviderRunner(provider, redis).run_cycle())

    assert provider.asked == ["a"]
    assert published == []


def test_a_provider_that_doesnt_announce_publishes_nothing(redis, monkeypatch):
    subscribe(redis, "a")
    published = publishes(redis, monkeypatch)

    asyncio.run(ProviderRunner(FakeProvider(), redis).run_cycle())

    assert published == []


# --- Serving -----------------------------------------------------------------------


class LoopingRunner:
    """Stands in for ProviderRunner: runs until stopped, and says when it has started and whether it was stopped."""

    def __init__(self, provider, redis):
        self.provider = provider
        self.redis = redis
        self.started = asyncio.Event()
        self.stopped = asyncio.Event()

    async def run(self):
        self.started.set()
        await self.stopped.wait()

    def stop(self):
        self.stopped.set()


def serve_until(serving, monkeypatch, signum: int, count: int) -> list[LoopingRunner]:
    """Run `serving` (a serve() or serve_all() of `count` providers) until its handler for `signum` is called."""
    made: list[LoopingRunner] = []

    def make_runner(provider, redis, *, shard, publisher):
        made.append(LoopingRunner(provider, redis))
        return made[-1]

    monkeypatch.setattr(runner_module, "ProviderRunner", make_runner)

    async def main():
        handlers = {}
        # The handlers it registers, rather than signals sent to the test process.
        monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", handlers.__setitem__)
        task = asyncio.create_task(serving)
        await asyncio.sleep(0)  # serve_all makes its runners and starts them
        assert len(made) == count
        await asyncio.wait_for(asyncio.gather(*(runner.started.wait() for runner in made)), timeout=5)
        assert set(handlers) == {signal.SIGINT, signal.SIGTERM}
        handlers[signum]()
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(main())
    return made


def test_serve_runs_its_provider_until_sigterm(monkeypatch):
    provider = FakeProvider()

    [runner] = serve_until(serve(provider, Settings()), monkeypatch, signal.SIGTERM, 1)

    assert runner.provider is provider
    assert runner.stopped.is_set()


def test_serve_all_runs_each_provider_on_one_connection_and_sigint_stops_them_all(monkeypatch):
    providers = [FakeProvider(), FakeProvider()]

    runners = serve_until(serve_all(providers, Settings()), monkeypatch, signal.SIGINT, 2)

    assert [r.provider for r in runners] == providers
    assert runners[0].redis is runners[1].redis
    assert all(r.stopped.is_set() for r in runners)


def test_serve_runs_on_the_client_its_given_and_closes_it(monkeypatch):
    """A main() whose provider reads the store too (where postcodes are) makes one client for both, and passes it."""
    provider = FakeProvider()
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    closed = []

    async def aclose():
        closed.append(True)

    monkeypatch.setattr(redis, "aclose", aclose)
    monkeypatch.setattr(Settings, "redis", lambda self: pytest.fail("made a second client"))

    [runner] = serve_until(serve(provider, Settings(), redis=redis), monkeypatch, signal.SIGTERM, 1)

    assert runner.redis is redis
    assert closed == [True]
