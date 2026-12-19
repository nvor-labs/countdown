"""The NRK provider (countdown_providers.nrk), run by ProviderRunner against fakeredis, NRK and the broker faked.

Ported from countdown-server's tests/providers/test_nrk_provider.py, whose provider this replaces: the store contract's
podcasts.json is the stored value, the example touchscreen's owner's favourite (Dagsnytt 18) then its pinned show
(Abels tårn), as touchscreen.json's config pins it. Most tests run the runner's cycle, as it reads `v1:sub:nrk` (which
is what applies the podcasts permission: the targets don't) and writes what the provider returns.
"""

import asyncio
import subprocess
import sys
from datetime import datetime
from typing import Any

import fakeredis
import pytest
import requests
import responses

from countdown_api import fixtures, internal
from countdown_api import keys as store_keys
from countdown_api.models import PodcastProgress, StoredPodcasts
from countdown_providers.broker import InternalApiError
from countdown_providers.config import Settings
from countdown_providers.nrk import client, main, podcasts
from countdown_providers.nrk.main import INTERVAL_S, NrkProvider
from countdown_providers.runner import ProviderRunner
from countdown_providers.sharding import Shard

PODCASTS = fixtures.load("podcasts.json")
TOUCHSCREEN = fixtures.load("touchscreen.json")
SHOWS = {show["id"]: show for show in PODCASTS["value"]["shows"]}
DEVICE = PODCASTS["device_id"]
OTHER_DEVICE = "0000000000b2"
OWNER = "owner-1"
OTHER_OWNER = "owner-2"
NOW = datetime.fromisoformat(PODCASTS["value"]["fetched_at"]).timestamp()
PINNED = TOUCHSCREEN["config"]["podcasts"]["pinned"]
TARGETS = "/internal/providers/nrk/targets"
NRK_USER = "nrk-sub-1"
TOKEN = "nrk-access-token"
SECRETS = (TOKEN, NRK_USER, "stale-token", OWNER, OTHER_OWNER)


def token_path(owner):
    return f"/internal/providers/nrk/owners/{owner}/token"


# NRK's answers, in psapi's shapes, that make podcasts.json's example (countdown-server's tests/fake_nrk.py).


def _sizes(url):
    """Return a picture's sizes as NRK lists them, the 600 one being `url`."""
    if url is None:
        return []
    return [{"url": url.replace("-600", "-300"), "width": 300}, {"url": url, "width": 600}]


def catalogue(podcast_id):
    show = SHOWS[podcast_id]
    return {"series": {"id": podcast_id, "titles": {"title": show["title"]}, "squareImage": _sizes(show["image_url"])}}


def episodes(podcast_id):
    """Return radio/catalog/podcast/<id>/episodes for one of the example's shows, its dates in Oslo's time."""
    show = SHOWS[podcast_id]
    return {
        "_links": {
            "progresses": [
                {"href": f"/radio/userdata/{{userId}}/progress/podcast/{podcast_id}?contentIds=x", "templated": True}
            ]
        },
        "_embedded": {
            "episodes": [
                {
                    "episodeId": episode["id"],
                    "titles": {"title": episode["title"], "subtitle": "..."},
                    "date": episode["published_at"].replace("T17:00:00+00:00", "T18:00:00+01:00"),
                    "durationInSeconds": episode["duration_s"],
                    "duration": "PT1M",
                    # An episode without its own picture has the show's.
                    "squareImage": _sizes(episode["image_url"] or show["image_url"]),
                }
                for episode in show["episodes"]
            ]
        },
    }


def progresses(podcast_id):
    items = []
    for episode in SHOWS[podcast_id]["episodes"]:
        progress = episode["progress"]
        if progress is None:
            continue
        item: dict[str, Any] = {"id": f"{podcast_id}|{episode['id']}"}
        if progress["finished"]:
            item["progress"] = "finished"
        else:
            minutes, seconds = divmod(progress["position_s"], 60)
            item |= {"progress": "inProgress", "inProgress": {"time": f"PT{minutes}M{seconds}S", "percentage": 29}}
        items.append(item)
    return {"progresses": items}


FAVOURITES = {
    "favourites": [
        {
            "_links": {
                "self": {"href": f"/radio/userdata/{NRK_USER}/favourites/podcast/dagsnytt_atten"},
                "podcasts": {"href": "/radio/catalog/podcast/dagsnytt_atten"},
            },
            "id": "a7d81f683cac07298dac2d189409e15f",
            "favouriteContentId": "dagsnytt_atten",
            "favouriteContentType": "podcast",
            "favouriteSource": "manual",
        },
        # A radio series, not a podcast: left out.
        {
            "favouriteContentType": "series",
            "_links": {"self": {"href": f"/radio/userdata/{NRK_USER}/favourites/series/lordagsrevyen"}},
        },
    ]
}


class FakeNrk:
    """NRK's psapi calls (countdown_providers.nrk.client), answering the example, and what was asked of it."""

    def __init__(self):
        self.calls: list[tuple[str, ...]] = []
        self.fail: dict[str, Exception] = {}
        # The session each call was given.
        self.sessions: list[Any] = []

    def _call(self, name, *args, session=None):
        self.calls.append((name, *args))
        self.sessions.append(session)
        if name in self.fail:
            raise self.fail[name]

    def favourites(self, token, user_id, *, session=None):
        self._call("favourites", token, user_id, session=session)
        return FAVOURITES

    def podcast(self, podcast_id, *, session=None):
        self._call("podcast", podcast_id, session=session)
        if podcast_id not in SHOWS:
            msg = "no such show"
            raise client.NotFoundError(msg)
        return catalogue(podcast_id)

    def episodes(self, podcast_id, page_size, *, session=None):
        self._call("episodes", podcast_id, str(page_size), session=session)
        if podcast_id not in SHOWS:
            msg = "no such show"
            raise client.NotFoundError(msg)
        return episodes(podcast_id)

    def progresses(self, token, user_id, href, *, session=None):
        self._call("progresses", token, user_id, href, session=session)
        return progresses(href.split("/progress/podcast/")[1].split("?", 1)[0])


class FakeBroker:
    """The broker's internal API as the provider calls it: what it answers, scripted, and what it was asked."""

    def __init__(self):
        self.targets = [{"device_id": DEVICE, "owner_id": OWNER, "pinned": PINNED}]
        # By owner: the token answered, or an InternalApiError to raise. A renewal answers `renewed`'s.
        self.tokens: dict[str, object] = {OWNER: TOKEN, OTHER_OWNER: TOKEN}
        self.renewed: dict[str, object] = {}
        self.fail_targets: InternalApiError | None = None
        self.calls: list[tuple] = []

    def get_json(self, path):
        self.calls.append(("GET", path))
        assert path == TARGETS
        if self.fail_targets is not None:
            raise self.fail_targets
        return {"targets": self.targets}

    def post_json(self, path, body):
        self.calls.append(("POST", path, body))
        owner = path.removeprefix("/internal/providers/nrk/owners/").removesuffix("/token")
        answer = self.renewed.get(owner, self.tokens[owner]) if body["renew"] else self.tokens[owner]
        if isinstance(answer, InternalApiError):
            raise answer
        return {"access_token": answer, "nrk_user_id": NRK_USER}

    def posts(self):
        return [call for call in self.calls if call[0] == "POST"]


def not_linked():
    return InternalApiError("Internal API: POST answered 404", status=404, error="not_linked")


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


@pytest.fixture
def redis():
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    asyncio.run(redis.sadd(store_keys.subscription(store_keys.NRK), DEVICE))
    return redis


@pytest.fixture
def fake(monkeypatch):
    nrk = FakeNrk()
    for name in ("favourites", "podcast", "episodes", "progresses"):
        monkeypatch.setattr(client, name, getattr(nrk, name))
    return nrk


@pytest.fixture
def broker():
    return FakeBroker()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def provider(redis, fake, broker, clock):
    return NrkProvider(broker, redis, clock=clock)


@pytest.fixture
def runner(provider, redis):
    return ProviderRunner(provider, redis)


def cycle(runner):
    """Run one of the runner's cycles: read `v1:sub:nrk`, fetch, write; return how many keys it wrote."""
    return asyncio.run(runner.run_cycle())


def subscribe(redis, *device_ids):
    asyncio.run(redis.sadd(store_keys.subscription(store_keys.NRK), *device_ids))


def stored(redis, device_id=DEVICE):
    value = asyncio.run(redis.get(store_keys.podcasts(device_id)))
    return None if value is None else StoredPodcasts.model_validate_json(value)


def raw(redis, device_id=DEVICE):
    return asyncio.run(redis.get(store_keys.podcasts(device_id)))


def refuse(monkeypatch, fake, token="stale-token"):
    """Have NRK refuse `token` for the favourites and progress, as it does an expired one; return what it refused."""
    refused = []
    for name in ("favourites", "progresses"):
        real = getattr(fake, name)

        def refusing(given, *args, real=real, name=name, **kwargs):
            if given == token:
                refused.append(name)
                msg = f"NRK refused the {name} (401)"
                raise client.SessionRefusedError(msg)
            return real(given, *args, **kwargs)

        monkeypatch.setattr(client, name, refusing)
    return refused


def test_writes_the_favourites_then_the_pinned_shows_as_the_contracts_example(runner, redis):
    assert cycle(runner) == 1

    assert stored(redis) == StoredPodcasts.model_validate(PODCASTS["value"])
    assert 0 < asyncio.run(redis.ttl(store_keys.podcasts(DEVICE))) <= store_keys.PODCASTS_TTL_S == PODCASTS["ttl_s"]


def test_is_the_contracts_source_key_and_ttl(provider):
    assert provider.name == store_keys.NRK == "nrk"
    assert provider.output_key(DEVICE) == store_keys.podcasts(DEVICE) == f"v1:podcasts:{DEVICE}"
    assert provider.ttl_s == store_keys.PODCASTS_TTL_S
    assert provider.interval_s == INTERVAL_S == 15 * 60
    assert not hasattr(provider, "pace")


def test_asks_the_broker_for_the_targets_and_the_owners_token_once(runner, broker, redis):
    subscribe(redis, OTHER_DEVICE)
    broker.targets.append({"device_id": OTHER_DEVICE, "owner_id": OWNER, "pinned": []})

    assert cycle(runner) == 2

    assert broker.calls == [("GET", TARGETS), ("POST", token_path(OWNER), {"renew": False})]


def test_one_owners_many_devices_ask_for_their_token_once_a_cycle(runner, broker, redis):
    """Every device of the shard is one batch, so an owner's devices never split across two and ask twice."""
    devices = [f"{n:012x}" for n in range(1, 31)]
    subscribe(redis, *devices)
    broker.targets += [{"device_id": device_id, "owner_id": OWNER, "pinned": []} for device_id in devices]

    assert cycle(runner) == 31

    assert broker.calls == [("GET", TARGETS), ("POST", token_path(OWNER), {"renew": False})]


def test_asks_nrk_as_the_owner_for_their_favourites_and_progress(runner, fake):
    cycle(runner)

    assert ("favourites", TOKEN, NRK_USER) in fake.calls
    assert ("episodes", "dagsnytt_atten", "20") in fake.calls
    progress = [call for call in fake.calls if call[0] == "progresses"]
    assert [call[3].split("?")[0] for call in progress] == [
        "/radio/userdata/{userId}/progress/podcast/dagsnytt_atten",
        "/radio/userdata/{userId}/progress/podcast/abels_taarn",
    ]


def test_a_target_not_in_the_subscription_is_never_fetched(runner, broker, redis, fake):
    """The broker leaves out of `v1:sub:nrk` an owner who may not use podcasts; its targets don't."""
    broker.targets.append({"device_id": OTHER_DEVICE, "owner_id": OTHER_OWNER, "pinned": ["abels_taarn"]})

    assert cycle(runner) == 1

    assert stored(redis, OTHER_DEVICE) is None
    assert ("POST", token_path(OTHER_OWNER), {"renew": False}) not in broker.posts()
    # Only the subscribed device's owner was asked of NRK, and only once.
    assert [call for call in fake.calls if call[0] == "favourites"] == [("favourites", TOKEN, NRK_USER)]


def test_a_target_in_another_shard_is_never_fetched(provider, broker, redis):
    subscribe(redis, OTHER_DEVICE)
    broker.targets.append({"device_id": OTHER_DEVICE, "owner_id": OTHER_OWNER, "pinned": []})
    shard = next(Shard(index, 2) for index in range(2) if Shard(index, 2).owns(DEVICE))
    assert not shard.owns(OTHER_DEVICE)

    assert cycle(ProviderRunner(provider, redis, shard=shard)) == 1

    assert stored(redis, OTHER_DEVICE) is None
    assert ("POST", token_path(OTHER_OWNER), {"renew": False}) not in broker.posts()


def test_no_subscription_asks_nothing(runner, broker, redis, fake):
    asyncio.run(redis.delete(store_keys.subscription(store_keys.NRK)))

    assert cycle(runner) == 0
    assert broker.calls == []
    assert fake.calls == []


def test_a_pinned_favourite_is_listed_once_as_a_favourite(runner, broker, redis):
    broker.targets[0]["pinned"] = ["dagsnytt_atten"]

    cycle(runner)

    assert [(show.id, show.pinned) for show in stored(redis).shows] == [("dagsnytt_atten", False)]


def test_a_show_nrk_hasnt_is_left_out(runner, broker, redis):
    broker.targets[0]["pinned"] = ["gone_show", "abels_taarn"]

    cycle(runner)

    assert [show.id for show in stored(redis).shows] == ["dagsnytt_atten", "abels_taarn"]


def test_a_show_shared_by_two_devices_is_read_once(runner, broker, redis, fake):
    subscribe(redis, OTHER_DEVICE)
    broker.targets.append({"device_id": OTHER_DEVICE, "owner_id": OTHER_OWNER, "pinned": ["abels_taarn"]})

    assert cycle(runner) == 2

    assert [call for call in fake.calls if call[0] == "episodes"] == [
        ("episodes", "dagsnytt_atten", "20"),
        ("episodes", "abels_taarn", "20"),
    ]


def test_nrk_down_keeps_what_was_stored(runner, redis, fake, clock):
    cycle(runner)
    before = raw(redis)
    fake.fail["episodes"] = client.NrkError("NRK answered a show's episodes with 503")
    clock.now += INTERVAL_S

    assert cycle(runner) == 0

    assert raw(redis) == before


def test_favourites_nrk_cant_give_keep_what_was_stored(runner, redis, fake, clock, caplog):
    cycle(runner)
    before = raw(redis)
    fake.fail["favourites"] = client.NrkError("NRK answered the favourites with 500")
    clock.now += INTERVAL_S

    assert cycle(runner) == 0

    assert raw(redis) == before
    assert "couldn't read an owner's favourites" in caplog.text


def test_progress_nrk_cant_give_keeps_what_was_stored(runner, redis, fake, clock, caplog):
    cycle(runner)
    before = raw(redis)
    fake.fail["progresses"] = client.NrkError("NRK answered the progresses with 500")
    clock.now += INTERVAL_S

    assert cycle(runner) == 0

    assert raw(redis) == before
    assert "couldn't read an owner's progress" in caplog.text


def test_a_show_without_progress_has_none(runner, redis, fake):
    fake.fail["progresses"] = client.NotFoundError("NRK has nothing for the progresses")

    assert cycle(runner) == 1

    assert all(episode.progress is None for show in stored(redis).shows for episode in show.episodes)


def test_every_tick_reads_every_device_again(runner, fake, clock):
    cycle(runner)
    asked = len(fake.calls)
    clock.now += INTERVAL_S

    cycle(runner)

    assert len(fake.calls) == 2 * asked


def test_a_nudge_between_ticks_reads_only_the_devices_that_changed(runner, broker, fake, clock):
    """A config save anywhere nudges every provider: an unchanged device isn't read again before its next tick."""
    cycle(runner)
    asked = len(fake.calls)
    clock.now += 60

    assert cycle(runner) == 0
    assert len(fake.calls) == asked
    assert broker.posts() == [("POST", token_path(OWNER), {"renew": False})]

    broker.targets[0]["pinned"] = []
    assert cycle(runner) == 1
    assert len(fake.calls) > asked


def test_a_nudge_reads_a_device_whose_owner_changed(runner, broker, fake, clock):
    cycle(runner)
    asked = len(fake.calls)
    clock.now += 60
    broker.targets[0]["owner_id"] = OTHER_OWNER

    assert cycle(runner) == 1
    assert len(fake.calls) > asked


def test_a_nudge_reads_a_device_whose_list_a_new_link_deleted(runner, redis, clock):
    cycle(runner)
    # Signing in to NRK again (or unlinking and linking) deletes the list but changes nothing the device wants.
    asyncio.run(redis.delete(store_keys.podcasts(DEVICE)))
    clock.now += 60

    assert cycle(runner) == 1
    assert stored(redis).shows == StoredPodcasts.model_validate(PODCASTS["value"]).shows


def test_a_nudge_reads_a_new_device(runner, broker, redis, clock):
    cycle(runner)
    subscribe(redis, OTHER_DEVICE)
    broker.targets.append({"device_id": OTHER_DEVICE, "owner_id": OWNER, "pinned": []})
    clock.now += 60

    assert cycle(runner) == 1
    assert stored(redis, OTHER_DEVICE) is not None


def test_a_device_that_leaves_and_comes_back_is_read_at_once(runner, redis, broker, clock):
    cycle(runner)
    broker.targets = []
    clock.now += 60
    assert cycle(runner) == 0

    broker.targets = [{"device_id": DEVICE, "owner_id": OWNER, "pinned": PINNED}]
    clock.now += 60
    assert cycle(runner) == 1


def test_a_refused_token_is_renewed_once_and_asked_again(runner, broker, redis, fake, monkeypatch, caplog):  # noqa: PLR0913, PLR0917 -- the fixtures
    caplog.set_level("DEBUG")
    broker.tokens[OWNER] = "stale-token"
    broker.renewed[OWNER] = TOKEN
    refused = refuse(monkeypatch, fake)

    assert cycle(runner) == 1

    assert stored(redis) == StoredPodcasts.model_validate(PODCASTS["value"])
    assert broker.posts() == [
        ("POST", token_path(OWNER), {"renew": False}),
        ("POST", token_path(OWNER), {"renew": True}),
    ]
    assert refused == ["favourites"]
    assert [call[1] for call in fake.calls if call[0] == "favourites"] == [TOKEN]
    for secret in SECRETS:
        assert secret not in caplog.text


def test_a_token_refused_after_its_renewal_isnt_renewed_again(runner, broker, redis, fake, monkeypatch, caplog):  # noqa: PLR0913, PLR0917 -- the fixtures
    caplog.set_level("DEBUG")
    subscribe(redis, OTHER_DEVICE)
    broker.targets.append({"device_id": OTHER_DEVICE, "owner_id": OWNER, "pinned": []})
    broker.tokens[OWNER] = "stale-token"
    broker.renewed[OWNER] = "stale-token"
    refused = refuse(monkeypatch, fake)

    assert cycle(runner) == 0

    # Asked again once with the renewed token; its other device isn't asked for at all once it's refused again.
    assert refused == ["favourites", "favourites"]
    # One renewal for the owner in the cycle, however many of their devices or calls are refused.
    assert [call[2] for call in broker.posts()] == [{"renew": False}, {"renew": True}]
    for secret in SECRETS:
        assert secret not in caplog.text


def test_a_progress_refusal_renews_too(runner, broker, redis, fake, monkeypatch):
    broker.tokens[OWNER] = "progress-stale"
    broker.renewed[OWNER] = TOKEN
    real = fake.progresses

    def refusing(token, user_id, href, *, session=None):
        if token == "progress-stale":
            msg = "NRK refused the progresses (401)"
            raise client.SessionRefusedError(msg)
        return real(token, user_id, href, session=session)

    # The favourites take any token: only the progress refuses the first.
    monkeypatch.setattr(client, "progresses", refusing)

    assert cycle(runner) == 1
    assert stored(redis) == StoredPodcasts.model_validate(PODCASTS["value"])
    assert [call[2] for call in broker.posts()] == [{"renew": False}, {"renew": True}]


def test_an_owner_not_linked_is_skipped_and_the_others_still_read(runner, broker, redis, caplog):
    caplog.set_level("DEBUG")
    subscribe(redis, OTHER_DEVICE)
    broker.targets.append({"device_id": OTHER_DEVICE, "owner_id": OTHER_OWNER, "pinned": []})
    broker.tokens[OWNER] = not_linked()

    assert cycle(runner) == 1

    assert stored(redis) is None
    assert stored(redis, OTHER_DEVICE) is not None
    assert "isn't linked" in caplog.text
    assert OWNER not in caplog.text


def test_an_owner_whose_renewal_finds_it_unlinked_is_skipped(runner, broker, redis, fake, monkeypatch):
    broker.tokens[OWNER] = "stale-token"
    broker.renewed[OWNER] = not_linked()
    refuse(monkeypatch, fake)

    assert cycle(runner) == 0
    assert stored(redis) is None


@pytest.mark.parametrize(
    "error",
    [
        InternalApiError("Internal API: POST answered 502", status=502, error="nrk_unavailable"),
        InternalApiError("Internal API: POST failed (ReadTimeout)"),
        InternalApiError("Internal API: POST couldn't connect (ConnectionError)"),
        # A broker without the route yet, mid-deploy: not the owner unlinked.
        InternalApiError("Internal API: POST answered 404", status=404),
    ],
    ids=["502", "timeout", "unreachable", "404-without-not-linked"],
)
def test_a_token_the_broker_cant_give_keeps_what_was_stored(runner, broker, redis, clock, error, caplog):  # noqa: PLR0913, PLR0917 -- the fixtures
    cycle(runner)
    before = raw(redis)
    broker.tokens[OWNER] = error
    clock.now += INTERVAL_S

    assert cycle(runner) == 0

    assert raw(redis) == before
    assert len(broker.posts()) == 2  # once a cycle
    assert "couldn't get an owner's NRK token" in caplog.text
    # The error's status and method, never the path (which names the owner).
    assert str(error) in caplog.text
    assert OWNER not in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        InternalApiError("Internal API: GET answered 502", status=502),
        InternalApiError("Internal API: GET failed (ReadTimeout)"),
        InternalApiError("Internal API: no GET, as INTERNAL_API_TOKEN isn't set"),
    ],
    ids=["502", "timeout", "no-token"],
)
def test_targets_the_broker_cant_give_end_the_cycle_keeping_what_was_stored(  # noqa: PLR0913, PLR0917 -- the fixtures
    runner, broker, redis, fake, clock, error, caplog
):
    cycle(runner)
    before = raw(redis)
    asked = len(fake.calls)
    broker.fail_targets = error
    clock.now += INTERVAL_S

    assert cycle(runner) == 0

    assert raw(redis) == before
    assert len(fake.calls) == asked
    assert f"couldn't get the targets ({error})" in caplog.text
    # And the next cycle reads it again, as the tick's read was missed.
    broker.fail_targets = None
    clock.now += 60
    assert cycle(runner) == 1
    assert len(fake.calls) == 2 * asked


def test_targets_the_broker_cant_give_on_a_nudge_forget_nothing(runner, broker, fake, clock):
    cycle(runner)
    asked = len(fake.calls)
    broker.fail_targets = InternalApiError("Internal API: GET answered 502", status=502)
    clock.now += 60
    assert cycle(runner) == 0

    # The next nudge still knows what the device was read for.
    broker.fail_targets = None
    clock.now += 60
    assert cycle(runner) == 0
    assert len(fake.calls) == asked


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"targets": "x"},
        {"targets": [{"device_id": DEVICE}]},
        {"targets": [{"device_id": DEVICE, "owner_id": 1, "pinned": []}]},
        {"targets": ["x"]},
    ],
    ids=["no-targets", "not-a-list", "no-owner", "not-strings", "not-an-object"],
)
def test_targets_not_as_expected_end_the_cycle(runner, broker, monkeypatch, answer, fake):
    monkeypatch.setattr(broker, "get_json", lambda _path: answer)

    assert cycle(runner) == 0
    assert fake.calls == []


def test_a_token_answer_not_as_expected_skips_the_owner(runner, broker, redis, monkeypatch):
    monkeypatch.setattr(broker, "post_json", lambda _path, _body: {"access_token": 1})

    assert cycle(runner) == 0
    assert stored(redis) is None


def test_the_owner_is_escaped_in_the_token_path(runner, broker):
    broker.targets[0]["owner_id"] = "a/b c"
    broker.tokens["a%2Fb%20c"] = TOKEN

    assert cycle(runner) == 1
    assert broker.posts()[0][1] == "/internal/providers/nrk/owners/a%2Fb%20c/token"


def test_every_call_to_nrk_goes_through_the_providers_one_session(runner, provider, fake):
    cycle(runner)

    assert fake.sessions
    assert all(session is provider.session for session in fake.sessions)
    assert isinstance(provider.session, requests.Session)


def test_the_internal_paths_are_the_contracts():
    assert internal.LIST_NRK_TARGETS.path() == main.TARGETS_PATH
    assert main.token_path("a/b c") == internal.GET_NRK_TOKEN.path(owner_id="a/b c")


# --- main ---------------------------------------------------------------------------------------------------------


def test_main_serves_the_provider_with_the_brokers_client_and_one_redis(monkeypatch):
    served = []

    async def serve(provider, settings, *, redis=None):
        served.append((provider, settings, redis))

    monkeypatch.setattr(main, "serve", serve)
    monkeypatch.setattr(main, "configure_logging", lambda: None)
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    monkeypatch.setenv("BROKER_INTERNAL_URL", "http://127.0.0.1:5999")

    main.main()

    [(provider, settings, redis)] = served
    assert isinstance(provider, NrkProvider)
    assert provider.redis is redis
    assert provider.client.base_url == "http://127.0.0.1:5999"
    assert provider.client.has_token
    assert settings == Settings.from_env()


def test_main_without_a_token_warns_and_still_starts(monkeypatch, caplog):
    """The image's smoke test starts every provider with an empty INTERNAL_API_TOKEN."""
    served = []

    async def serve(provider, settings, *, redis=None):
        served.append(provider)

    monkeypatch.setattr(main, "serve", serve)
    monkeypatch.setattr(main, "configure_logging", lambda: None)
    monkeypatch.setenv("INTERNAL_API_TOKEN", "")

    main.main()

    assert len(served) == 1
    assert "INTERNAL_API_TOKEN" in caplog.text


def test_the_main_imports_without_pillow_or_the_renderer():
    code = "import sys, countdown_providers.nrk.main; print(sorted(set(sys.modules) & {'PIL', 'countdown_renderer'}))"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)  # noqa: S603
    assert result.stdout.strip() == "[]"


# --- NRK's psapi (countdown_providers.nrk.client), against `responses` ------------------------------------------------

PSAPI = "https://psapi.nrk.no"


@responses.activate
def test_the_favourites_are_asked_for_with_the_token():
    responses.get(f"{PSAPI}/radio/userdata/{NRK_USER}/favourites", json=FAVOURITES)

    assert client.favourites(TOKEN, NRK_USER) == FAVOURITES
    request = responses.calls[0].request
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.headers["Accept"] == client.PSAPI_ACCEPT


@responses.activate
@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_token_is_a_refused_session(status):
    responses.get(f"{PSAPI}/radio/userdata/{NRK_USER}/favourites", status=status)

    with pytest.raises(client.SessionRefusedError):
        client.favourites(TOKEN, NRK_USER)


@responses.activate
def test_the_progresses_link_is_read_for_the_person():
    href = "/radio/userdata/{userId}/progress/podcast/dagsnytt_atten?contentIds=abc"
    responses.get(f"{PSAPI}/radio/userdata/{NRK_USER}/progress/podcast/dagsnytt_atten", json=[])

    assert client.progresses(TOKEN, NRK_USER, href) == []
    assert responses.calls[0].request.url.endswith("?contentIds=abc")


def test_a_progresses_link_elsewhere_is_refused():
    with pytest.raises(client.NrkError):
        client.progresses(TOKEN, NRK_USER, "https://elsewhere.example/steal")


@responses.activate
def test_the_client_uses_the_session_its_given():
    responses.get(f"{PSAPI}/radio/catalog/podcast/abels_taarn", json=catalogue("abels_taarn"))
    session = requests.Session()
    session.headers["X-Test"] = "the session's"

    client.podcast("abels_taarn", session=session)

    assert responses.calls[0].request.headers["X-Test"] == "the session's"


@responses.activate
def test_a_missing_show_is_not_found():
    responses.get(f"{PSAPI}/radio/catalog/podcast/nope", status=404)

    with pytest.raises(client.NotFoundError):
        client.podcast("nope")


@responses.activate
def test_a_shows_catalogue_and_episodes_are_read():
    responses.get(f"{PSAPI}/radio/catalog/podcast/abels_taarn", json=catalogue("abels_taarn"))
    responses.get(f"{PSAPI}/radio/catalog/podcast/abels_taarn/episodes", json=episodes("abels_taarn"))

    assert client.podcast("abels_taarn") == catalogue("abels_taarn")
    assert client.episodes("abels_taarn", 20) == episodes("abels_taarn")
    assert responses.calls[1].request.url.endswith("?pageSize=20&sort=desc")


@responses.activate
def test_an_answer_that_isnt_a_show_is_none():
    responses.get(f"{PSAPI}/radio/catalog/podcast/abels_taarn", json=[])
    responses.get(f"{PSAPI}/radio/catalog/podcast/abels_taarn/episodes", json=[])

    assert client.podcast("abels_taarn") == {}
    assert client.episodes("abels_taarn", 20) == {}


@responses.activate
def test_nrk_down_or_not_json_is_an_error_that_names_nothing_personal():
    responses.get(f"{PSAPI}/radio/userdata/{NRK_USER}/favourites", status=503)
    responses.get(f"{PSAPI}/radio/catalog/podcast/abels_taarn", body="<html>")

    with pytest.raises(client.NrkError) as down:
        client.favourites(TOKEN, NRK_USER)
    with pytest.raises(client.NrkError, match="wasn't JSON"):
        client.podcast("abels_taarn")

    assert NRK_USER not in str(down.value)
    assert TOKEN not in str(down.value)


@responses.activate
def test_nrk_unreachable_is_an_error_without_the_url():
    # `responses` refuses a request it has nothing for, with a ConnectionError whose text has the URL.
    with pytest.raises(client.NrkError) as raised:
        client.favourites(TOKEN, NRK_USER)

    assert NRK_USER not in str(raised.value)
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__


# --- NRK's answers read into the contract's shapes (countdown_providers.nrk.podcasts) ---------------------------------

STARTED = PodcastProgress(position_s=1027, finished=False)


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("PT57M7S", 3427), ("PT58M59S", 3539), ("PT1H2S", 3602), ("PT5.5S", 5), ("P1DT1S", 86401), ("PT0S", 0), (30, 30)],
)
def test_reads_iso_8601_durations(value, seconds):
    assert podcasts.duration_s(value) == seconds


@pytest.mark.parametrize("value", ["P", "PT", "57:07", "", None, True])
def test_reads_nothing_else_as_a_duration(value):
    assert podcasts.duration_s(value) is None


@pytest.mark.parametrize(
    ("answer", "progress"),
    [
        ("finished", PodcastProgress(position_s=0, finished=True)),
        ({"progress": "finished"}, PodcastProgress(position_s=0, finished=True)),
        ({"finished": True, "position": "PT3M"}, PodcastProgress(position_s=0, finished=True)),
        ({"progress": "inProgress", "inProgress": {"time": "PT17M7S"}}, STARTED),
        ({"progress": {"time": "PT17M7S"}}, STARTED),
        ({"position": "PT17M7S"}, STARTED),
        ("PT17M7S", STARTED),
        ("17 minutes", None),
        ({"progress": "notStarted"}, None),
        (None, None),
    ],
)
def test_reads_nrks_progress(answer, progress):
    assert podcasts.progress_of(answer) == progress


def test_keeps_only_the_podcasts_among_the_favourites():
    assert podcasts.favourite_podcasts(FAVOURITES) == ["dagsnytt_atten"]


def test_reads_a_favourite_by_its_own_fields_too():
    answer = [
        {"type": "podcast", "podcastId": "abels_taarn"},
        {"type": "podcast", "seriesId": "dagsnytt_atten"},
        {"type": "podcast", "_links": {"podcasts": {"href": "/radio/catalog/podcast/urix"}}},
        {"type": "podcast", "podcastId": "urix"},
        "not a favourite",
    ]

    assert podcasts.favourite_podcasts(answer) == ["abels_taarn", "dagsnytt_atten", "urix"]


def test_a_favourites_own_id_is_never_taken_for_the_shows():
    answer = [{"favouriteContentType": "podcast", "id": "a7d81f683cac07298dac2d189409e15f"}]

    assert podcasts.favourite_podcasts(answer) == []


def test_logs_a_favourite_it_cant_read_by_its_fields_only(caplog):
    caplog.set_level("WARNING")

    assert podcasts.favourite_podcasts({"favourites": [{"name": "Someone's secret show"}]}) == []
    assert podcasts.favourite_podcasts("Someone's secret answer") == []

    assert "{name}" in caplog.text
    assert "secret" not in caplog.text


def test_makes_the_contracts_show_of_the_catalogue():
    show = podcasts.show_of("dagsnytt_atten", catalogue("dagsnytt_atten"), episodes("dagsnytt_atten"), pinned=False)
    progress = podcasts.progress_by_episode(
        progresses("dagsnytt_atten"), [episode["id"] for episode in show["episodes"]]
    )

    made = podcasts.with_progress(show, progress)

    assert made == PODCASTS["value"]["shows"][0]


def test_an_episode_without_what_the_contract_needs_is_left_out():
    answer = {
        "episodes": [
            "not an episode",
            {"episodeId": "l_1", "date": "2026-11-27T19:00:00"},  # no offset
            {"episodeId": "l_2", "date": "not a date"},
            {"episodeId": "not an id!", "date": "2026-11-27T19:00:00+01:00"},
            {"episodeId": "l_3", "date": "2026-11-27T19:00:00+01:00", "duration": "PT1M"},
        ]
    }

    show = podcasts.show_of("urix", {}, answer, pinned=True)

    assert show["title"] == "urix"
    assert [(episode["id"], episode["duration_s"], episode["title"]) for episode in show["episodes"]] == [
        ("l_3", 60, "")
    ]


def test_a_picture_is_the_one_about_600_wide():
    sizes = [{"url": f"https://gfx.nrk.no/x-{w}", "width": w} for w in (300, 600, 960)]

    assert podcasts.image_url(sizes) == "https://gfx.nrk.no/x-600"
    assert podcasts.image_url(sizes[:1]) == "https://gfx.nrk.no/x-300"
    assert podcasts.image_url(["x", {"uri": "http://gfx.nrk.no/x", "width": 600}]) is None
    assert podcasts.image_url([]) is None


def test_the_progresses_link_is_found_as_a_link_or_a_list():
    href = "/radio/userdata/{userId}/progress/podcast/x"

    assert podcasts.progresses_link({"_links": {"progresses": {"href": href}}}) == href
    assert podcasts.progresses_link({"_links": {"progresses": [{"href": href}]}}) == href
    assert podcasts.progresses_link({}) is None


def test_progress_is_matched_to_its_episode_by_any_of_its_ids(caplog):
    caplog.set_level("WARNING")
    answer = {
        "_embedded": {
            "progresses": [
                {"episodeId": "l_1", "progress": "finished"},
                {"_links": {"self": {"href": "/progress/podcast%7Cl_2"}}, "position": "PT1M"},
                {"contentId": "l_3", "progress": "notStarted"},
                {"contentId": "l_4", "secret": "x"},
                {"contentId": "elsewhere", "progress": "finished"},
                "not a progress",
            ]
        }
    }

    found = podcasts.progress_by_episode(answer, ["l_1", "l_2", "l_3", "l_4"])

    assert found == {
        "l_1": PodcastProgress(position_s=0, finished=True),
        "l_2": PodcastProgress(position_s=60, finished=False),
    }
    assert "{contentId,secret}" in caplog.text


def test_progress_that_isnt_a_list_is_none(caplog):
    caplog.set_level("WARNING")

    assert podcasts.progress_by_episode(None, ["l_1"]) == {}
    assert podcasts.progress_by_episode({"other": 1}, ["l_1"]) == {}
    assert "{other}" in caplog.text
