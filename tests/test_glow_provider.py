"""The glow provider: Glowmarkt mocked (responses), Redis faked (fakeredis), the broker's internal API faked.

The store contract's glow_energy.json (countdown_api.fixtures), which countdown-server's tests read too: what Glowmarkt
answers, what the provider asks it, and the `v1:energy:<device id>` value that comes of it, which the runner must write
exactly as countdown-server's glow-provider did. The accounts come from the broker's internal API, here a fake, or the
real client against a mocked broker where how it fails matters. Ported from countdown-server's
tests/providers/test_glow.py.
"""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import fakeredis
import pytest
import requests
import responses

from countdown_api import fixtures, internal
from countdown_providers.broker import InternalApiError, InternalClient
from countdown_providers.glow import glowmarkt, main
from countdown_providers.glow.main import GlowProvider
from countdown_providers.runner import ProviderRunner
from countdown_shared.store import keys, reader
from countdown_shared.store.energy import StoredEnergy

FIXTURE = fixtures.load("glow_energy.json")
DEVICE = FIXTURE["device_id"]
OTHER = "other-device"
RESOURCE = FIXTURE["stored"]["resource_id"]
READINGS_URL = f"{glowmarkt.BASE_URL}/resource/{RESOURCE}/readings"
NOW = datetime.fromisoformat(FIXTURE["now"]).astimezone(UTC)
BROKER_URL = "http://broker.test"
TARGETS_URL = BROKER_URL + main.TARGETS_PATH


def target(device_id, *, username="me@example.com", password="hunter2", timezone="Europe/London"):
    """Return a device's account, as the internal API gives it."""
    return {"device_id": device_id, "username": username, "password": password, "timezone": timezone}


class FakeBroker:
    """The broker's internal API: answers `targets`, or raises `error` if it's set."""

    def __init__(self):
        self.targets = []
        self.error = None
        self.paths = []

    def get_json(self, path):
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        return {"targets": [dict(t) for t in self.targets]}


class FakeGlowmarkt:
    """Glowmarkt answering as in the fixture, for any account but the ones told to fail."""

    def __init__(self, rsps):
        self.rsps = rsps
        self.wrong_usernames = set()
        self.tokens = []
        self.expired = set()
        rsps.add_callback(responses.POST, f"{glowmarkt.BASE_URL}/auth", callback=self.auth)
        rsps.add(responses.GET, f"{glowmarkt.BASE_URL}/virtualentity", json=FIXTURE["virtualentity"])
        rsps.add_callback(responses.GET, READINGS_URL, callback=self.readings)

    def auth(self, request):
        body = json.loads(request.body)
        if body["username"] in self.wrong_usernames:
            return 401, {}, json.dumps({"valid": False})
        token = self.tokens.pop(0) if self.tokens else FIXTURE["auth"]["token"]
        return 200, {}, json.dumps(FIXTURE["auth"] | {"token": token})

    def readings(self, request):
        if request.headers["token"] in self.expired:
            return 401, {}, json.dumps({"error": "token expired"})
        period = request.params["period"]
        if request.params != FIXTURE["requests"][period]:
            return 200, {}, json.dumps({"status": "OK", "data": []})  # another zone's, or another time's
        return 200, {}, json.dumps(FIXTURE["readings"][period])

    def calls_to(self, path):
        return [c for c in self.rsps.calls if c.request.url.split("?")[0].endswith(path)]


class Clock:
    """The provider's `now`: the fixture's time until a test moves it."""

    def __init__(self):
        self.at = NOW

    def __call__(self):
        return self.at

    def next_tick(self):
        """Move on to the next tick of the provider's interval: every account is fetched again."""
        self.at += timedelta(seconds=main.INTERVAL_S)


@pytest.fixture
def glow_api():
    """Fake Glowmarkt; anything else asked of the network fails the test."""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        yield FakeGlowmarkt(rsps)


@pytest.fixture
def redis():
    return fakeredis.FakeAsyncRedis(decode_responses=True)


@pytest.fixture
def broker():
    return FakeBroker()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def provider(broker, clock):
    return GlowProvider(broker, now=clock)


def subscribe(redis, *device_ids):
    asyncio.run(redis.sadd(keys.subscription(keys.GLOW), *device_ids))


def cycle(provider, redis):
    """Run one of the runner's cycles; return how many keys it wrote."""
    return asyncio.run(ProviderRunner(provider, redis).run_cycle())


def stored(redis, device_id):
    return asyncio.run(redis.get(keys.energy(device_id)))


def fetch(provider, ids):
    return asyncio.run(provider.fetch(ids))


# --- What it writes ---------------------------------------------------------------------------


def test_it_reads_the_glow_subscriptions_and_writes_the_energy_keys():
    assert GlowProvider.name == keys.GLOW == "glow"
    assert GlowProvider.ttl_s == keys.ENERGY_TTL_S
    assert main.INTERVAL_S == 15 * 60
    assert GlowProvider(FakeBroker()).output_key(DEVICE) == f"v1:energy:{DEVICE}"


def test_writes_glowmarkts_answers_under_the_devices_key_with_a_ttl(provider, broker, redis, glow_api):
    """The contract's example, exactly as countdown-server's glow-provider wrote it."""
    broker.targets = [target(DEVICE)]
    subscribe(redis, DEVICE)

    assert cycle(provider, redis) == 1

    assert broker.paths == ["/internal/providers/glow/targets"]
    assert json.loads(stored(redis, DEVICE)) == FIXTURE["stored"]
    assert 23 * 60 * 60 < asyncio.run(redis.ttl(keys.energy(DEVICE))) <= keys.ENERGY_TTL_S
    sign_in = json.loads(glow_api.calls_to("/auth")[0].request.body)
    assert sign_in == {"username": "me@example.com", "password": "hunter2", "applicationId": glowmarkt.APPLICATION_ID}
    readings = glow_api.calls_to("/readings")
    assert len(readings) == 3
    assert all(c.request.headers["token"] == FIXTURE["auth"]["token"] for c in readings)


def test_the_renderers_read_what_it_writes(provider, broker, redis, glow_api):
    broker.targets = [target(DEVICE)]
    subscribe(redis, DEVICE)
    cycle(provider, redis)

    renderers = fakeredis.FakeRedis(decode_responses=True)
    renderers.set(keys.energy(DEVICE), stored(redis, DEVICE))
    read = reader.read(renderers, keys.energy(DEVICE), StoredEnergy)

    assert read.device_id == DEVICE
    assert read.fetched_at == NOW
    assert read.readings("PT1H").data == [tuple(pair) for pair in FIXTURE["readings"]["PT1H"]["data"]]


def test_asks_for_the_screens_own_zone(provider, broker, redis, glow_api):
    """A Norwegian screen's days are Oslo's: in September, two hours ahead of UTC, so offset=-120."""
    broker.targets = [target("oslo", timezone="Europe/Oslo")]
    subscribe(redis, "oslo")

    assert cycle(provider, redis) == 1

    assert json.loads(stored(redis, "oslo"))["offset"] == "-120"
    hourly = glow_api.calls_to("/readings")[0].request.params
    assert (hourly["from"], hourly["to"]) == ("2026-09-24T07:00:00", "2026-09-25T07:10:00")


def test_a_zone_it_doesnt_know_is_londons(provider, broker, redis, glow_api):
    broker.targets = [target(DEVICE, timezone="Nowhere/At_All")]
    subscribe(redis, DEVICE)

    assert cycle(provider, redis) == 1

    assert json.loads(stored(redis, DEVICE)) == FIXTURE["stored"]


def test_only_the_subscribed_devices_the_broker_has_an_account_for_are_fetched(provider, broker, redis, glow_api):
    """The ids are the runner's (its shard's of v1:sub:glow); the accounts the broker's. Only both are fetched."""
    broker.targets = [target(DEVICE), target("not-subscribed")]
    subscribe(redis, DEVICE, "no-account")

    assert cycle(provider, redis) == 1

    assert stored(redis, DEVICE) is not None
    assert stored(redis, "no-account") is None
    assert stored(redis, "not-subscribed") is None
    assert len(glow_api.calls_to("/auth")) == 1
    assert len(glow_api.calls_to("/readings")) == 3


def test_the_accounts_are_asked_for_once_a_cycle(provider, broker, redis, glow_api):
    broker.targets = [target(f"device-{n:02}") for n in range(25)]
    subscribe(redis, *(t["device_id"] for t in broker.targets))

    assert cycle(provider, redis) == 25

    assert broker.paths == [main.TARGETS_PATH]


def test_a_device_that_cant_sign_in_doesnt_stop_the_others(provider, broker, redis, glow_api, caplog):
    broker.targets = [target("a-wrong", username="wrong@example.com", password="wrong-password"), target(DEVICE)]
    subscribe(redis, "a-wrong", DEVICE)
    glow_api.wrong_usernames.add("wrong@example.com")

    assert cycle(provider, redis) == 1

    assert stored(redis, "a-wrong") is None
    assert stored(redis, DEVICE) is not None
    assert "HTTPError 401" in caplog.text
    for secret in ("wrong@example.com", "wrong-password", glowmarkt.BASE_URL):
        assert secret not in caplog.text


@pytest.mark.parametrize(
    "replaced",
    [
        (f"{glowmarkt.BASE_URL}/virtualentity", [{"resources": [{"name": "gas consumption", "resourceId": "gas"}]}]),
        (READINGS_URL, {"status": "OK"}),
    ],
    ids=["no-electricity", "no-data"],
)
def test_an_answer_without_readings_leaves_the_device_out(provider, broker, redis, glow_api, replaced):
    broker.targets = [target(DEVICE)]
    subscribe(redis, DEVICE)
    url, answer = replaced
    glow_api.rsps.replace(responses.GET, url, json=answer)

    assert cycle(provider, redis) == 0

    assert stored(redis, DEVICE) is None


# --- Signing in -------------------------------------------------------------------------------


def test_keeps_its_token_between_cycles(provider, broker, redis, glow_api, clock):
    broker.targets = [target(DEVICE)]
    subscribe(redis, DEVICE)

    cycle(provider, redis)
    clock.next_tick()
    cycle(provider, redis)

    assert len(glow_api.calls_to("/auth")) == 1
    assert len(glow_api.calls_to("/virtualentity")) == 1
    assert len(glow_api.calls_to("/readings")) == 6


def test_signs_in_again_when_the_token_has_expired(provider, broker, redis, glow_api, clock):
    broker.targets = [target(DEVICE)]
    subscribe(redis, DEVICE)
    cycle(provider, redis)
    asyncio.run(redis.delete(keys.energy(DEVICE)))
    glow_api.expired.add(FIXTURE["auth"]["token"])
    glow_api.tokens.append("glow-token-2")
    clock.next_tick()

    assert cycle(provider, redis) == 1

    assert stored(redis, DEVICE) is not None
    assert len(glow_api.calls_to("/auth")) == 2
    assert glow_api.calls_to("/readings")[-1].request.headers["token"] == "glow-token-2"


def test_a_change_of_password_signs_in_afresh(provider, broker, redis, glow_api, clock):
    broker.targets = [target(DEVICE)]
    subscribe(redis, DEVICE)
    cycle(provider, redis)
    broker.targets = [target(DEVICE, password="new-password")]
    clock.next_tick()

    cycle(provider, redis)

    sign_ins = [json.loads(c.request.body)["password"] for c in glow_api.calls_to("/auth")]
    assert sign_ins == ["hunter2", "new-password"]


def test_a_device_gone_from_the_accounts_is_signed_out(provider, broker, redis, glow_api, clock):
    broker.targets = [target(DEVICE)]
    subscribe(redis, DEVICE)
    cycle(provider, redis)
    broker.targets = []
    clock.next_tick()
    cycle(provider, redis)
    broker.targets = [target(DEVICE)]
    clock.next_tick()

    cycle(provider, redis)

    assert len(glow_api.calls_to("/auth")) == 2


def test_every_accounts_calls_to_glowmarkt_are_counted(provider, broker, redis, glow_api):
    glow_api.wrong_usernames.add("wrong@example.com")
    broker.targets = [target(DEVICE), target("another", username="wrong@example.com")]
    subscribe(redis, DEVICE, "another")

    cycle(provider, redis)

    counts = provider.calls.counts()
    assert (counts.worked, counts.refused) == (len(glow_api.rsps.calls) - 1, 1)


class Sessions:
    """GlowProvider's `new_account`: real accounts, each with a session whose close() is recorded."""

    def __init__(self):
        self.closed = []

    def __call__(self, username, password):
        session = requests.Session()
        session.close = lambda: self.closed.append(password)
        return glowmarkt.GlowmarktAccount(username, password, session)


def test_a_sign_in_forgotten_closes_its_session(broker, redis, glow_api, clock):
    sessions = Sessions()
    provider = GlowProvider(broker, now=clock, new_account=sessions)
    broker.targets = [target(DEVICE)]
    subscribe(redis, DEVICE)
    cycle(provider, redis)
    broker.targets = [target(DEVICE, password="new-password")]
    clock.next_tick()

    cycle(provider, redis)

    assert sessions.closed == ["hunter2"]


def test_an_unsubscribed_device_is_signed_out(provider, broker, redis, glow_api, clock):
    broker.targets = [target(DEVICE), target(OTHER, username="other@example.com")]
    subscribe(redis, DEVICE, OTHER)
    cycle(provider, redis)
    asyncio.run(redis.srem(keys.subscription(keys.GLOW), OTHER))
    clock.next_tick()
    cycle(provider, redis)
    subscribe(redis, OTHER)
    clock.next_tick()

    cycle(provider, redis)

    assert len(glow_api.calls_to("/auth")) == 3


def test_with_nothing_subscribed_every_device_is_signed_out(broker, redis, glow_api, clock):
    """The runner doesn't call fetch() while `v1:sub:glow` is empty: the sign-ins go as it reads interval_s."""
    sessions = Sessions()
    provider = GlowProvider(broker, now=clock, new_account=sessions)
    broker.targets = [target(DEVICE)]
    subscribe(redis, DEVICE)
    cycle(provider, redis)
    asyncio.run(redis.delete(keys.subscription(keys.GLOW)))

    for _ in range(3):
        clock.next_tick()
        cycle(provider, redis)
        assert provider.interval_s == main.INTERVAL_S

    assert sessions.closed == ["hunter2"]
    subscribe(redis, DEVICE)
    clock.next_tick()
    cycle(provider, redis)
    assert len(glow_api.calls_to("/auth")) == 2


def test_the_targets_path_is_the_contracts():
    assert internal.LIST_GLOW_TARGETS.path() == main.TARGETS_PATH


# --- Nudges: a cycle the runner starts early, on a subscription change ------------------------


def test_a_nudge_only_fetches_accounts_new_since_the_last_tick(provider, broker, redis, glow_api, clock):
    broker.targets = [target(DEVICE)]
    subscribe(redis, DEVICE)
    cycle(provider, redis)
    broker.targets = [target(DEVICE), target("new-device")]
    subscribe(redis, "new-device")
    clock.at += timedelta(minutes=1)  # a config saved a minute later

    assert cycle(provider, redis) == 1

    assert stored(redis, "new-device") is not None
    assert len(glow_api.calls_to("/readings")) == 6


def test_a_nudge_fetches_an_account_whose_zone_changed(provider, broker, redis, glow_api, clock):
    broker.targets = [target(DEVICE)]
    subscribe(redis, DEVICE)
    cycle(provider, redis)
    broker.targets = [target(DEVICE, timezone="Europe/Oslo")]
    clock.at += timedelta(minutes=1)

    assert cycle(provider, redis) == 1

    assert json.loads(stored(redis, DEVICE))["offset"] == "-120"


def test_a_tick_after_a_nudge_fetches_every_account_again(provider, broker, redis, glow_api, clock):
    broker.targets = [target(DEVICE)]
    subscribe(redis, DEVICE)
    cycle(provider, redis)
    clock.at += timedelta(minutes=1)
    assert cycle(provider, redis) == 0

    clock.next_tick()

    assert cycle(provider, redis) == 1


def test_a_tick_that_wakes_a_little_early_is_still_a_tick(provider, broker, redis, glow_api, clock):
    """The runner sleeps until the tick; one woken a moment before it mustn't be taken for a nudge and skip a tick."""
    interval = main.INTERVAL_S
    tick = (NOW.timestamp() // interval + 1) * interval
    broker.targets = [target(DEVICE)]
    subscribe(redis, DEVICE)
    cycle(provider, redis)

    clock.at = datetime.fromtimestamp(tick - 0.05, UTC)

    assert cycle(provider, redis) == 1


# --- The broker's internal API failing ------------------------------------------------------


@pytest.fixture
def real_client():
    """Return the real client, at a broker the test mocks (glow_api's responses), not waiting between its tries."""
    return InternalClient(BROKER_URL, "internal-token", sleep=lambda _: None)


@pytest.mark.parametrize(
    "failure",
    [{"status": 502}, {"status": 503}, {"body": requests.exceptions.ReadTimeout()}, {"status": 401}],
    ids=["bad-gateway", "unavailable", "timeout", "refused"],
)
def test_a_cycle_the_broker_cant_answer_keeps_whats_in_redis_and_signed_in(
    redis, real_client, glow_api, caplog, failure
):
    """A broker restarting behind a deploy, say: the cycle is skipped, the readings stay, nothing signs in again."""
    caplog.set_level(logging.INFO)
    clock = Clock()
    provider = GlowProvider(real_client, now=clock)
    subscribe(redis, DEVICE)
    glow_api.rsps.add(responses.GET, TARGETS_URL, json={"targets": [target(DEVICE)]})
    assert cycle(provider, redis) == 1
    written = stored(redis, DEVICE)

    glow_api.rsps.replace(responses.GET, TARGETS_URL, **failure)
    clock.next_tick()
    assert cycle(provider, redis) == 0

    assert stored(redis, DEVICE) == written
    assert asyncio.run(redis.ttl(keys.energy(DEVICE))) > 23 * 60 * 60
    assert len(glow_api.calls_to("/readings")) == 3
    assert "Couldn't read the Glowmarkt accounts" in caplog.text
    assert f"answered {failure['status']}" in caplog.text if "status" in failure else "ReadTimeout" in caplog.text
    for secret in ("me@example.com", "hunter2", "internal-token", BROKER_URL, RESOURCE, main.TARGETS_PATH):
        assert secret not in caplog.text

    glow_api.rsps.replace(responses.GET, TARGETS_URL, json={"targets": [target(DEVICE)]})
    clock.next_tick()
    assert cycle(provider, redis) == 1
    assert len(glow_api.calls_to("/auth")) == 1


def test_a_nudged_cycle_the_broker_cant_answer_forgets_nothing(provider, broker, redis, glow_api, clock):
    broker.targets = [target(DEVICE)]
    subscribe(redis, DEVICE)
    cycle(provider, redis)
    broker.error = InternalApiError("Internal API: GET answered 502", status=502)
    clock.at += timedelta(minutes=1)
    assert cycle(provider, redis) == 0

    broker.error = None
    clock.at += timedelta(minutes=1)

    assert cycle(provider, redis) == 0  # still nudged: what was written since the tick isn't fetched again
    assert len(glow_api.calls_to("/readings")) == 3


@pytest.mark.parametrize(
    "answer",
    [{}, {"targets": None}, {"targets": [{"device_id": DEVICE}]}, {"targets": ["not-an-object"]}],
    ids=["no-targets", "null", "missing-fields", "not-objects"],
)
def test_an_answer_of_the_wrong_shape_skips_the_cycle(redis, real_client, glow_api, caplog, answer):
    provider = GlowProvider(real_client, now=lambda: NOW)
    subscribe(redis, DEVICE)
    asyncio.run(redis.set(keys.energy(DEVICE), "kept", ex=keys.ENERGY_TTL_S))
    glow_api.rsps.add(responses.GET, TARGETS_URL, json=answer)

    assert cycle(provider, redis) == 0

    assert stored(redis, DEVICE) == "kept"
    assert "Couldn't read the Glowmarkt accounts" in caplog.text
    assert "not-an-object" not in caplog.text


def test_without_a_token_nothing_is_asked_or_written(redis, glow_api, caplog):
    provider = GlowProvider(InternalClient(BROKER_URL, None), now=lambda: NOW)
    subscribe(redis, DEVICE)

    assert cycle(provider, redis) == 0

    assert "INTERNAL_API_TOKEN" in caplog.text
    assert len(glow_api.rsps.calls) == 0


def test_no_subscribed_devices_asks_nothing(provider, broker, redis, glow_api):
    assert cycle(provider, redis) == 0
    assert fetch(provider, []) == {}

    assert broker.paths == []


# --- main() -----------------------------------------------------------------------------------


@pytest.fixture
def served(monkeypatch):
    """Stand in for the runner's serve: record what main() serves instead of running it."""
    calls = []

    async def serve(provider, settings):
        calls.append((provider, settings))

    monkeypatch.setattr(main, "serve", serve)
    monkeypatch.setattr(main, "configure_logging", lambda: None)
    return calls


def test_main_serves_the_provider_with_the_brokers_client(served, monkeypatch):
    monkeypatch.setenv("BROKER_INTERNAL_URL", BROKER_URL)
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")

    main.main()

    [(provider, settings)] = served
    assert isinstance(provider, GlowProvider)
    assert provider.client.base_url == BROKER_URL
    assert provider.client.has_token
    assert settings.broker_internal_url == BROKER_URL


def test_main_without_a_token_warns_and_still_starts(served, monkeypatch, caplog):
    """The image's smoke test starts every provider with an empty INTERNAL_API_TOKEN: it must start, not exit."""
    monkeypatch.setenv("INTERNAL_API_TOKEN", "")

    main.main()

    [(provider, _)] = served
    assert not provider.client.has_token
    assert "INTERNAL_API_TOKEN" in caplog.text
