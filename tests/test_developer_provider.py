"""The developer provider: what it writes to the store, the pace it asks for, and the renders it queues.

Ported from countdown-server's tests/providers/test_developer_provider.py, whose provider this replaces: the same keys,
values, TTLs and pace, so a screen can't tell which wrote them. The store contract's developer.json
(countdown_api.fixtures) is the stored value, which the renderer's tests (test_developer_client.py) read too. The
devices to poll are those both subscribed (`v1:sub:developer`, the runner's ids) and listed by the broker's internal
API (here a fake client's), with their owners' GitHub tokens.
"""

import asyncio
import itertools
import json
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import fakeredis
import pytest
import redis
import requests
import responses

from countdown_api import fixtures, internal
from countdown_api import models as api_models
from countdown_providers.broker import InternalApiError, InternalClient
from countdown_providers.developer import github
from countdown_providers.developer import main as developer
from countdown_providers.developer.main import (
    IDLE_INTERVAL_S,
    TARGETS_PATH,
    TTL_S,
    DeveloperProvider,
)
from countdown_providers.devices import BURST_INTERVAL_S, PACE_S
from countdown_providers.runner import ProviderRunner
from countdown_providers.sharding import Shard
from countdown_shared.store import keys, render_queue
from countdown_shared.store.developer import StoredDeveloper

FIXTURE = fixtures.load("developer.json")
FETCHED_AT = datetime.fromisoformat(FIXTURE["fetched_at"]).timestamp()
GITHUB = FIXTURE["github"]
# A release that just finished, still on the panel for github.SHOWN_AFTER.
JUST_DONE_GITHUB = GITHUB | {
    "releases": [{**GITHUB["releases"][0], "state": "done", "finished": "2026-10-17T11:59:00+00:00"}]
}
# No release on the panel: none running, and none finished within github.SHOWN_AFTER.
IDLE_GITHUB = GITHUB | {"releases": []}
JOBS = keys.RENDER_JOBS
SCREENS = keys.RENDER_SCREENS


def stored_key(device_id):
    return keys.developer(device_id)


def pace_key(device_id):
    return keys.pace(keys.DEVELOPER, device_id)


class FakeClient:
    """The internal API as the provider sees it: the broker's list of devices to poll, or a failure to answer.

    `subscribed` is what the broker wrote to `v1:sub:developer`, the ids the runner hands the provider.
    """

    def __init__(self):
        self.targets = []
        self.subscribed = []
        self.error = None
        self.paths = []

    def get_json(self, path):
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        return {"targets": [dict(target) for target in self.targets]}


class Clock:
    def __init__(self, now=FETCHED_AT):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def sync_store():
    """Return the provider's own (synchronous) client, which decodes, as the old provider's did."""
    return fakeredis.FakeRedis(decode_responses=True)


@pytest.fixture
def client():
    return FakeClient()


@pytest.fixture
def provider(sync_store, client):
    return DeveloperProvider(client, sync_store, clock=lambda: FETCHED_AT)


@pytest.fixture
def device(client):
    """Add a device as the broker lists one with the panel on (its id and its owner's token), and subscribe it."""
    ids = (f"device-{n}" for n in itertools.count(1))

    def _make(*, enabled=True, subscribed=True, token="github_pat_abc"):
        device_id = next(ids)
        if enabled:  # The broker lists only the devices with the panel on.
            client.targets.append({"device_id": device_id, "github_token": token})
        if subscribed:
            client.subscribed.append(device_id)
        return device_id

    return _make


def _patches(github=GITHUB, **summary):
    return (
        patch("countdown_providers.developer.github.summary", **({"return_value": github} | summary)),
        patch("countdown_providers.developer.github.copilot_premium_requests", return_value=280),
        patch("countdown_providers.developer.main.ai_plans.plans", return_value=FIXTURE["plans"]),
    )


def _run(provider, github=GITHUB, ids=None):
    summary_patch, copilot_patch, plans_patch = _patches(github)
    with summary_patch as summary, copilot_patch, plans_patch:
        provider.run_cycle(sorted(provider.client.subscribed) if ids is None else ids)
    return summary


def _stored(store, key):
    value = store.get(key)
    return None if value is None else json.loads(value)


def test_writes_the_panels_data_in_the_stored_shape(provider, sync_store, device):
    device_id = device()

    _run(provider)

    assert _stored(sync_store, stored_key(device_id)) == FIXTURE
    assert 0 < sync_store.ttl(stored_key(device_id)) <= TTL_S == keys.DEVELOPER_TTL_S


def test_the_value_is_the_old_providers_byte_for_byte_and_reads_as_the_contracts(provider, sync_store, device):
    """countdown-server's provider wrote json.dumps of fetched_at's isoformat() and the snapshot: so does this."""
    device_id = device()

    _run(provider)

    value = sync_store.get(stored_key(device_id))
    snapshot = {"github": FIXTURE["github"], "plans": FIXTURE["plans"]}
    assert value == json.dumps({"fetched_at": "2026-10-17T12:00:00+00:00", **snapshot})
    api_models.StoredDeveloper.model_validate_json(value)
    # As the developer panel reads it.
    assert StoredDeveloper.model_validate_json(value).github is not None


def test_a_running_release_asks_for_a_faster_refresh_that_lapses(provider, sync_store, device):
    device_id = device()

    _run(provider)

    assert sync_store.get(pace_key(device_id)) == str(PACE_S)
    assert 0 < sync_store.ttl(pace_key(device_id)) <= keys.PACE_TTL_S


def test_a_release_just_finished_keeps_the_pace_while_it_shows(provider, sync_store, device):
    device_id = device()
    _run(provider)

    _run(provider, JUST_DONE_GITHUB)

    assert sync_store.get(pace_key(device_id)) == str(PACE_S)
    assert _stored(sync_store, stored_key(device_id))["github"]["releases"][0]["state"] == "done"


def test_the_pace_is_withdrawn_once_the_release_is_off_the_panel(provider, sync_store, device):
    device_id = device()
    _run(provider, JUST_DONE_GITHUB)

    _run(provider, IDLE_GITHUB)

    assert sync_store.get(pace_key(device_id)) is None


def _pool(store, *device_ids):
    """Put screens in the render pool, as the broker's services/render_screens.py does."""
    store.hset(SCREENS, mapping={device_id: f"screen-{device_id}" for device_id in device_ids})


def _jobs(store):
    """Return the render pool's queue, and take its jobs as the pool's worker would (pop, then claim: the flag goes)."""
    jobs = store.lrange(JOBS, 0, -1)
    store.delete(JOBS, *(keys.render_queued(device_id) for device_id in jobs))
    return jobs


def test_each_cycle_of_a_release_queues_a_render_of_the_screen(provider, sync_store, device):
    device_id = device()
    _pool(sync_store, device_id)

    _run(provider)
    assert _jobs(sync_store) == [device_id]

    _run(provider)
    assert _jobs(sync_store) == [device_id]


def test_a_render_still_queued_is_not_queued_twice(provider, sync_store, device):
    device_id = device()
    _pool(sync_store, device_id)

    _run(provider)
    _run(provider)

    assert sync_store.lrange(JOBS, 0, -1) == [device_id]


def test_the_cycle_that_finds_the_release_gone_queues_one_last_render(provider, sync_store, device):
    device_id = device()
    _pool(sync_store, device_id)
    _run(provider, JUST_DONE_GITHUB)
    assert _jobs(sync_store) == [device_id]

    _run(provider, IDLE_GITHUB)
    assert _jobs(sync_store) == [device_id]

    _run(provider, IDLE_GITHUB)
    assert _jobs(sync_store) == []


def test_no_release_queues_nothing(provider, sync_store, device):
    _pool(sync_store, device())

    _run(provider, IDLE_GITHUB)

    assert sync_store.exists(JOBS) == 0


def test_only_the_screens_with_a_release_are_queued(provider, sync_store, device):
    busy = device(token="busy")
    idle = device(token="idle")
    _pool(sync_store, busy, idle)

    summary_patch, copilot_patch, plans_patch = _patches(
        side_effect=lambda token, _cache, _calls: GITHUB if token == "busy" else IDLE_GITHUB
    )
    with summary_patch, copilot_patch, plans_patch:
        provider.run_cycle([busy, idle])

    assert _jobs(sync_store) == [busy]


def test_a_screen_with_its_own_renderer_is_not_queued(provider, sync_store, device):
    device()

    _run(provider)

    assert sync_store.exists(JOBS) == 0


def test_a_github_failure_mid_release_queues_nothing(provider, sync_store, device):
    device_id = device()
    _pool(sync_store, device_id)
    _run(provider)
    _jobs(sync_store)

    with patch("countdown_providers.developer.github.summary", side_effect=requests.HTTPError("502")):
        provider.run_cycle([device_id])

    assert _jobs(sync_store) == []


def test_a_job_that_cant_be_queued_is_logged_by_type_and_the_cycle_goes_on(provider, sync_store, device):
    first = device()
    second = device()
    _pool(sync_store, first, second)
    # Only the job fails (its text quoting a key, as a failed command's would); the data and the pace still go in.
    script = Mock(side_effect=redis.ConnectionError(keys.render_queued(first)))
    failing = patch.object(sync_store, "register_script", return_value=script)

    with failing, patch.object(render_queue, "logger") as logger:
        _run(provider)

    for device_id in (first, second):
        assert _stored(sync_store, stored_key(device_id)) == FIXTURE
        assert sync_store.get(pace_key(device_id)) == str(PACE_S)
    assert logger.warning.call_count == 2
    assert "ConnectionError" in logger.warning.call_args.args
    assert first not in repr(logger.warning.call_args_list)


def test_it_polls_faster_while_a_release_runs_and_goes_back_after(provider, device):
    device()
    assert provider.interval_s == IDLE_INTERVAL_S

    _run(provider)
    assert provider.interval_s == BURST_INTERVAL_S

    _run(provider, JUST_DONE_GITHUB)
    assert provider.interval_s == BURST_INTERVAL_S

    _run(provider, IDLE_GITHUB)
    assert provider.interval_s == IDLE_INTERVAL_S


def test_a_device_without_a_token_still_gets_its_plans(provider, sync_store, device):
    device_id = device(token=None)

    with (
        patch("countdown_providers.developer.github.summary") as summary,
        patch("countdown_providers.developer.main.ai_plans.plans", return_value=FIXTURE["plans"]) as plans,
    ):
        provider.run_cycle([device_id])

    summary.assert_not_called()
    assert plans.call_args.kwargs == {"has_copilot": False}
    assert _stored(sync_store, stored_key(device_id)) == FIXTURE | {"github": None}
    assert sync_store.get(pace_key(device_id)) is None


def test_asks_the_broker_for_the_devices_to_poll(provider, client, device):
    device()

    _run(provider)

    assert client.paths == [TARGETS_PATH]
    assert TARGETS_PATH == "/internal/providers/developer/targets"


def test_a_device_the_broker_doesnt_list_is_not_polled(provider, sync_store, device):
    """Subscribed, but its panel is off now, or its owner's token won't decrypt (the broker leaves those out)."""
    device(enabled=False)

    summary = _run(provider)

    summary.assert_not_called()
    assert sync_store.keys("v1:*") == []


def test_a_device_the_broker_lists_but_isnt_subscribed_is_not_polled(provider, sync_store, device):
    """Another shard's, or one the broker's subscriptions haven't caught up with: the runner's ids decide."""
    device(subscribed=False)

    summary = _run(provider)

    summary.assert_not_called()
    assert sync_store.keys("v1:*") == []


def test_polls_everything_each_cycle_whether_or_not_anyone_is_looking(provider, device):
    device()

    first = _run(provider)
    second = _run(provider)

    assert (first.call_count, second.call_count) == (1, 1)


def test_a_github_failure_writes_nothing_and_keeps_the_pace_of_a_running_release(provider, sync_store, device):
    device_id = device()
    _run(provider)
    before = sync_store.get(stored_key(device_id))

    with patch("countdown_providers.developer.github.summary", side_effect=requests.HTTPError("502")):
        provider.run_cycle([device_id])

    assert sync_store.get(stored_key(device_id)) == before
    assert provider.interval_s == BURST_INTERVAL_S


def test_a_github_failure_is_logged_without_its_text(provider, device, caplog):
    """A requests error's text quotes the URL it asked for."""
    device_id = device()
    response = requests.Response()
    response.status_code = 502
    error = requests.HTTPError(
        "502 Server Error for url: https://api.github.com/repos/someone/secret", response=response
    )

    with patch("countdown_providers.developer.github.summary", side_effect=error), caplog.at_level(logging.WARNING):
        provider.run_cycle([device_id])

    assert "HTTPError 502" in caplog.text
    assert "api.github.com" not in caplog.text


def test_one_failing_device_does_not_lose_the_others(provider, sync_store, device):
    broken = device(token="bad")
    fine = device(token="good")

    def summary(token, _cache, _calls):
        if token == "bad":
            msg = "401"
            raise requests.HTTPError(msg)
        return GITHUB

    summary_patch, copilot_patch, plans_patch = _patches(side_effect=summary)
    with summary_patch, copilot_patch, plans_patch:
        provider.run_cycle([broken, fine])

    assert sync_store.get(stored_key(broken)) is None
    assert _stored(sync_store, stored_key(fine)) == FIXTURE


def test_a_device_switched_off_stops_the_fast_polls(provider, client, device):
    device()
    _run(provider)
    client.targets.clear()

    _run(provider)

    assert provider.interval_s == IDLE_INTERVAL_S


def test_a_device_unsubscribed_stops_the_fast_polls(provider, client, device):
    device()
    _run(provider)
    client.subscribed.clear()

    _run(provider)

    assert provider.interval_s == IDLE_INTERVAL_S


def _published(store, *device_ids):
    return {key: (store.get(key), store.ttl(key)) for d in device_ids for key in (stored_key(d), pace_key(d))}


@pytest.mark.parametrize(
    "error",
    [
        InternalApiError("Internal API: GET answered 502", status=502),
        InternalApiError("Internal API: GET failed (ReadTimeout)"),
        InternalApiError("Internal API: GET couldn't connect (ConnectionError)"),
        InternalApiError("Internal API: no GET, as INTERNAL_API_TOKEN isn't set"),
    ],
)
def test_when_the_broker_cant_say_whats_wanted_the_cycle_is_skipped_and_the_store_left_alone(  # noqa: PLR0913, PLR0917 -- the fixtures
    provider, sync_store, client, device, error, caplog
):
    """A broker restarting behind a deploy: what's published stays until its TTL, and the burst goes on."""
    device_id = device(token="github_pat_secret")
    _pool(sync_store, device_id)
    _run(provider)
    _jobs(sync_store)
    before = _published(sync_store, device_id)
    client.error = error

    with caplog.at_level(logging.DEBUG):
        summary = _run(provider)

    summary.assert_not_called()
    assert _published(sync_store, device_id) == before
    assert sync_store.get(pace_key(device_id)) == str(PACE_S)
    assert provider.interval_s == BURST_INTERVAL_S
    assert _jobs(sync_store) == []
    [warning] = [record for record in caplog.records if record.levelno == logging.WARNING]
    # Its status and why (the error's own text has only the method and the status), never a token.
    assert str(error) in warning.getMessage()
    assert "github_pat" not in caplog.text

    # Once the broker answers again, the device is polled as before.
    client.error = None
    assert _run(provider).call_count == 1


def _answer(status, body):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    return response


@pytest.mark.parametrize(
    "failure",
    [
        Mock(return_value=_answer(502, {"error": "bad gateway", "targets": [{"github_token": "github_pat_leak"}]})),
        Mock(side_effect=requests.ReadTimeout("http://127.0.0.1:5001/internal/providers/developer/targets")),
    ],
)
def test_the_real_client_failing_on_a_502_or_a_timeout_skips_the_cycle(sync_store, failure, caplog):
    """Through InternalClient: its retries spent, the cycle ends with nothing written and no body or URL logged."""
    session = Mock(spec=requests.Session)
    session.request = failure
    client = InternalClient("http://127.0.0.1:5001", "internal-token", session=session, sleep=lambda _: None)
    provider = DeveloperProvider(client, sync_store, clock=lambda: FETCHED_AT)

    with caplog.at_level(logging.DEBUG), patch("countdown_providers.developer.github.summary") as summary:
        provider.run_cycle(["device-1"])

    summary.assert_not_called()
    assert sync_store.keys("*") == []
    assert "github_pat" not in caplog.text
    assert "/internal" not in caplog.text
    assert "internal-token" not in caplog.text


def test_the_broker_answering_without_its_targets_skips_the_cycle(provider, sync_store, client, device, caplog):
    device()
    client.get_json = Mock(return_value={"error": "something else"})

    with caplog.at_level(logging.WARNING):
        summary = _run(provider)

    summary.assert_not_called()
    assert sync_store.keys("*") == []
    assert len([record for record in caplog.records if record.levelno == logging.WARNING]) == 1


def _rate_limited(status=429, headers=None, text=""):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    response._content = text.encode()
    return requests.HTTPError(f"{status}", response=response)


@pytest.mark.parametrize(
    ("error", "wait"),
    [
        (_rate_limited(429, {"Retry-After": "90"}), 90),
        (_rate_limited(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(FETCHED_AT) + 600)}), 600),
        (_rate_limited(403, text='{"message": "You have exceeded a secondary rate limit"}'), 60),
    ],
)
def test_a_rate_limited_token_is_left_alone_until_github_says(sync_store, client, device, error, wait, caplog):  # noqa: PLR0913, PLR0917 -- the fixtures
    device_id = device()
    clock = Clock()
    provider = DeveloperProvider(client, sync_store, clock=clock)
    _run(provider)
    before = sync_store.get(stored_key(device_id))

    with patch("countdown_providers.developer.github.summary", side_effect=error), caplog.at_level(logging.WARNING):
        provider.run_cycle([device_id])
    assert "rate-limiting" in caplog.records[-1].getMessage()
    assert sync_store.get(stored_key(device_id)) == before

    clock.now += wait - 1
    assert _run(provider).call_count == 0  # still backing off: GitHub isn't asked

    clock.now += 1
    assert _run(provider).call_count == 1
    stamp = datetime.fromtimestamp(clock.now, UTC).isoformat()
    assert _stored(sync_store, stored_key(device_id))["fetched_at"] == stamp


def test_githubs_403_is_backing_off_until_its_reset_and_not_refused(sync_store, client, device):
    device_id = device()
    provider = DeveloperProvider(client, sync_store, clock=lambda: FETCHED_AT)
    reset = int(FETCHED_AT) + 600

    with responses.RequestsMock() as api:
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)}
        api.get(f"{github.API_URL}/user", status=403, headers=headers)
        provider.run_cycle([device_id])

    now, until = datetime.fromtimestamp(FETCHED_AT, UTC), datetime.fromtimestamp(reset, UTC)
    assert provider.calls.end_run(now, now + timedelta(minutes=2)) == ("backing_off", until)
    assert (provider.calls.counts().throttled, provider.calls.counts().refused) == (1, 0)


def test_a_403_for_a_missing_permission_is_refused(sync_store, client, device):
    """Copilot's usage, say, which not every token may read: the rest of the panel's calls work."""
    device_id = device()
    provider = DeveloperProvider(client, sync_store, clock=lambda: FETCHED_AT)

    with (
        patch("countdown_providers.developer.github.summary", return_value=GITHUB),
        responses.RequestsMock() as api,
    ):
        usage = f"{github.API_URL}/users/{GITHUB['login']}/settings/billing/premium_request/usage"
        api.get(usage, status=403, json={"message": "Resource not accessible by personal access token"})
        provider.run_cycle([device_id])

    assert (provider.calls.counts().throttled, provider.calls.counts().refused) == (0, 1)


def test_a_rate_limited_device_does_not_hold_up_the_others(sync_store, client, device):
    limited = device(token="limited")
    fine = device(token="fine")
    provider = DeveloperProvider(client, sync_store, clock=Clock())

    def summary(token, _cache, _calls):
        if token == "limited":
            raise _rate_limited(429, {"Retry-After": "300"})
        return GITHUB

    for _ in range(2):
        summary_patch, copilot_patch, plans_patch = _patches(side_effect=summary)
        with summary_patch as called, copilot_patch, plans_patch:
            provider.run_cycle([limited, fine])

    # The limited token was tried once, then left alone; the other was polled both times.
    assert [call.args[0] for call in called.call_args_list] == ["fine"]
    assert sync_store.get(stored_key(limited)) is None
    assert _stored(sync_store, stored_key(fine)) == FIXTURE


def test_a_403_that_isnt_a_rate_limit_does_not_back_off(sync_store, client, device):
    device_id = device()
    provider = DeveloperProvider(client, sync_store, clock=Clock())

    error = _rate_limited(403, text='{"message": "Bad credentials"}')
    with patch("countdown_providers.developer.github.summary", side_effect=error):
        provider.run_cycle([device_id])

    assert _run(provider).call_count == 1


# Through the runner, as it runs: its ids from `v1:sub:developer`, the provider's writes on its own client.


class Store:
    """One fake Redis, as the runner's asynchronous client and the provider's synchronous one."""

    def __init__(self):
        server = fakeredis.FakeServer()
        self.runner = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
        self.sync = fakeredis.FakeRedis(server=server, decode_responses=True)

    def subscribe(self, *device_ids):
        self.sync.sadd(keys.subscription(keys.DEVELOPER), *device_ids)


def _cycle(runner):
    summary_patch, copilot_patch, plans_patch = _patches()
    with summary_patch as summary, copilot_patch, plans_patch:
        asyncio.run(runner.run_cycle())
    return summary


def test_the_runner_reads_the_subscriptions_and_the_provider_writes_the_contracts_keys(client, device):
    store = Store()
    device_id = device()
    store.subscribe(device_id)
    _pool(store.sync, device_id)
    provider = DeveloperProvider(client, store.sync, clock=lambda: FETCHED_AT)

    _cycle(ProviderRunner(provider, store.runner))

    assert _stored(store.sync, stored_key(device_id)) == FIXTURE
    assert 0 < store.sync.ttl(stored_key(device_id)) <= keys.DEVELOPER_TTL_S
    assert store.sync.get(pace_key(device_id)) == str(PACE_S)
    assert 0 < store.sync.ttl(pace_key(device_id)) <= keys.PACE_TTL_S
    assert store.sync.lrange(JOBS, 0, -1) == [device_id]
    assert provider.name == keys.DEVELOPER
    assert provider.output_key(device_id) == stored_key(device_id)


def test_the_broker_is_asked_once_a_cycle_however_many_devices(client, device):
    store = Store()
    device_ids = [device() for _ in range(25)]
    store.subscribe(*device_ids)
    provider = DeveloperProvider(client, store.sync, clock=lambda: FETCHED_AT)

    summary = _cycle(ProviderRunner(provider, store.runner))

    assert client.paths == [TARGETS_PATH]
    assert summary.call_count == 25


def test_a_shard_polls_only_its_own_devices(client, device):
    store = Store()
    device_ids = [device() for _ in range(8)]
    store.subscribe(*device_ids)
    shard = Shard(0, 2)
    provider = DeveloperProvider(client, store.sync, clock=lambda: FETCHED_AT)

    _cycle(ProviderRunner(provider, store.runner, shard=shard))

    written = {device_id for device_id in device_ids if store.sync.exists(stored_key(device_id))}
    assert written == {device_id for device_id in device_ids if shard.owns(device_id)}
    assert 0 < len(written) < len(device_ids)


def test_the_burst_lasts_across_the_runners_cycles(client, device):
    """The provider lives as long as the process: what it saw last cycle sets this one's pace."""
    store = Store()
    device_id = device()
    store.subscribe(device_id)
    provider = DeveloperProvider(client, store.sync, clock=lambda: FETCHED_AT)
    runner = ProviderRunner(provider, store.runner)

    _cycle(runner)
    assert provider.interval_s == BURST_INTERVAL_S

    summary_patch, copilot_patch, plans_patch = _patches(IDLE_GITHUB)
    with summary_patch, copilot_patch, plans_patch:
        asyncio.run(runner.run_cycle())
    assert provider.interval_s == IDLE_INTERVAL_S
    assert store.sync.get(pace_key(device_id)) is None


def test_redis_down_fails_the_batch_and_the_runner_carries_on(client, device, caplog):
    store = Store()
    device_id = device()
    store.subscribe(device_id)
    server = fakeredis.FakeServer()
    server.connected = False  # every command on the provider's own client raises ConnectionError
    provider = DeveloperProvider(
        client, fakeredis.FakeRedis(server=server, decode_responses=True), clock=lambda: FETCHED_AT
    )

    with caplog.at_level(logging.ERROR):
        _cycle(ProviderRunner(provider, store.runner))

    assert "developer: couldn't fetch 1 ids: ConnectionError" in caplog.text


def test_main_starts_without_a_token_and_warns(monkeypatch, caplog):
    """The image's smoke test runs every provider with an empty INTERNAL_API_TOKEN: it must start, not exit."""
    monkeypatch.setenv("INTERNAL_API_TOKEN", "")
    monkeypatch.setattr(developer, "configure_logging", lambda: None)
    served = []

    async def serve(provider, settings, *, redis=None):
        served.append((provider, settings, redis))

    monkeypatch.setattr(developer, "serve", serve)

    with caplog.at_level(logging.WARNING):
        developer.main()

    [(provider, settings, _)] = served
    assert isinstance(provider, DeveloperProvider)
    assert isinstance(provider.client, InternalClient)
    assert not provider.client.has_token
    assert settings.internal_api_token is None
    assert "INTERNAL_API_TOKEN" in caplog.text


def test_main_gives_the_provider_the_broker_and_the_token(monkeypatch, caplog):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    monkeypatch.setenv("BROKER_INTERNAL_URL", "http://127.0.0.1:5999")
    monkeypatch.setattr(developer, "configure_logging", lambda: None)
    served = []

    async def serve(provider, settings, *, redis=None):
        served.append(provider)

    monkeypatch.setattr(developer, "serve", serve)

    with caplog.at_level(logging.WARNING):
        developer.main()

    [provider] = served
    assert provider.client.has_token
    assert provider.client.base_url == "http://127.0.0.1:5999"
    assert "internal-token" not in caplog.text
    assert caplog.text == ""


# The store contract's internal API (countdown_api.internal): its path, and its examples of the broker's answers.

INTERNAL = fixtures.load("internal_providers.json")


def test_the_targets_path_is_the_contracts():
    assert (
        TARGETS_PATH == internal.LIST_DEVELOPER_TARGETS.path() == INTERNAL["operations"]["listDeveloperTargets"]["path"]
    )


def test_the_contracts_example_targets_are_polled_with_and_without_a_token(sync_store):
    example = INTERNAL["operations"]["listDeveloperTargets"]["answer"]
    api_models.InternalDeveloperTargets.model_validate(example)
    client = FakeClient()
    client.targets = example["targets"]
    with_token, without = (target["device_id"] for target in example["targets"])
    provider = DeveloperProvider(client, sync_store, clock=lambda: FETCHED_AT)

    summary = _run(provider, ids=[with_token, without])

    assert [call.args[0] for call in summary.call_args_list] == [example["targets"][0]["github_token"]]
    assert _stored(sync_store, stored_key(with_token))["github"] == GITHUB
    assert _stored(sync_store, stored_key(without))["github"] is None


@pytest.mark.parametrize(
    "refusal", [r for r in INTERNAL["refusals"] if r["operation"] == "listDeveloperTargets"], ids=lambda r: r["status"]
)
def test_the_contracts_refusals_skip_the_cycle_and_are_logged_by_status(sync_store, refusal, caplog):
    session = Mock(spec=requests.Session)
    session.request = Mock(return_value=_answer(refusal["status"], refusal["answer"]))
    client = InternalClient("http://127.0.0.1:5001", "internal-token", session=session, sleep=lambda _: None)
    provider = DeveloperProvider(client, sync_store, clock=lambda: FETCHED_AT)

    with caplog.at_level(logging.WARNING), patch("countdown_providers.developer.github.summary") as summary:
        assert provider.run_cycle(["a1b2c3d4e5f6"]) == 0

    summary.assert_not_called()
    assert sync_store.keys("*") == []
    assert str(refusal["status"]) in caplog.text
    assert "internal-token" not in caplog.text


def test_the_burst_ends_when_no_cycle_runs_because_nothing_is_subscribed(sync_store, client, device):
    """The runner doesn't call fetch() while `v1:sub:developer` is empty, so the burst can't wait for a cycle."""
    clock = Clock()
    provider = DeveloperProvider(client, sync_store, clock=clock)
    device()
    _run(provider)
    assert provider.interval_s == BURST_INTERVAL_S

    clock.now += IDLE_INTERVAL_S

    assert provider.interval_s == IDLE_INTERVAL_S


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ValueError("not JSON"), id="value"),
        pytest.param(KeyError("login"), id="key"),
        pytest.param(AttributeError("'list' object has no attribute 'get'"), id="attribute"),
        pytest.param(TypeError("list indices must be integers"), id="type"),
    ],
)
def test_an_answer_of_the_wrong_shape_loses_only_that_device(provider, sync_store, device, caplog, error):
    broken = device(token="bad")
    fine = device(token="good")

    def summary(token, _cache, _calls):
        if token == "bad":
            raise error
        return GITHUB

    summary_patch, copilot_patch, plans_patch = _patches(side_effect=summary)
    with summary_patch, copilot_patch, plans_patch, caplog.at_level(logging.WARNING):
        provider.run_cycle([broken, fine])

    assert sync_store.get(stored_key(broken)) is None
    assert _stored(sync_store, stored_key(fine)) == FIXTURE
    assert type(error).__name__ in caplog.text
    assert str(error) not in caplog.text
