"""The music provider (countdown_providers.music), run by ProviderRunner against fakeredis, the services faked.

Ported from countdown-server's tests/providers/test_music_provider.py and tests/test_album_art.py, whose provider this
replaces. The store contract's music_player.json and music_top.json (countdown_api.fixtures) are the stored values, and
music_art.json the covers stored for music_player.json (each music_art.jpg's bytes here): the renderer's tests read the
same files. The broker's internal API is FakeBroker, standing in for the provider's InternalClient.

The runner reads `v1:sub:spotify` through an async client; the provider writes through a sync one of its own; both are
on one fakeredis server, which runs the render queue's Lua (fakeredis[lua]).
"""

import asyncio
import itertools
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from unittest.mock import Mock, patch

import fakeredis
import pytest
import redis
import requests
import responses

from countdown_api import fixtures
from countdown_api import keys as store_keys
from countdown_providers.broker import InternalApiError
from countdown_providers.config import Settings
from countdown_providers.music import album_art, apple_music_api, main, render_jobs, spotify_api
from countdown_providers.music.album_art import ART_TTL_S, MAX_ART_BYTES, AlbumArt, art_key, art_url, art_urls
from countdown_providers.music.main import (
    BURST_INTERVAL_S,
    INTERVAL_S,
    PACE_S,
    PACE_TTL_S,
    PLAYER_TTL_S,
    TOP_INTERVAL_S,
    TOP_TTL_S,
    MusicProvider,
    pace_key,
    player_key,
    top_key,
)
from countdown_providers.runner import ProviderRunner
from countdown_shared.store.keys import RENDER_JOBS, RENDER_SCREENS, render_queued

PLAYER = fixtures.load("music_player.json")
TOP = fixtures.load("music_top.json")
COVERS = fixtures.load("music_art.json")
ART = fixtures.read_bytes("music_art.jpg")
FETCHED_AT = datetime.fromisoformat(PLAYER["fetched_at"]).timestamp()
SPOTIFY_API = "https://api.spotify.com/v1"
API = "/internal/providers/music"
# What the broker hands over: distinct enough that a log carrying one would show.
ACCESS = "spotify-access-secret"
REFRESHED = f"refreshed-{ACCESS}"
USER_TOKEN = "apple-user-secret"
DEVELOPER_TOKEN = "apple-developer-secret"
EMPTY_TOP = {time_range: {"tracks": {"items": []}, "artists": {"items": []}} for time_range in TOP["apple_music"]}
SPOTIFY_URL = COVERS["spotify"]["url"]
APPLE_URL = COVERS["apple_music"]["url"]


def apple_song(song_id, name="Efecto", artist="Bad Bunny", album="Un Verano Sin Ti"):
    """Return an Apple Music song resource, as /me/recent/played/tracks hands it over."""
    return {
        "id": song_id,
        "type": "songs",
        "attributes": {
            "name": name,
            "artistName": artist,
            "albumName": album,
            "durationInMillis": 213061,
            "artwork": {"width": 3000, "height": 3000, "url": "https://is5-ssl.mzstatic.com/x/{w}x{h}bb.jpg"},
        },
    }


APPLE_SONGS = [apple_song("1", name="Efecto"), apple_song("2", name="Tití Me Preguntó")]


def _response(body=None, status_code=200, headers=None):
    response = Mock()
    response.status_code = status_code
    response.headers = headers or {}
    response.content = b"" if body is None else json.dumps(body).encode()
    response.json.return_value = body
    if status_code >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(f"{status_code}", response=response)
    return response


def playback_answer(*, progress_ms=None, is_playing=None, item=None):
    """Return Spotify's /me/player/currently-playing answer for the fixture's player: its track and its position."""
    position = PLAYER["spotify_playback"]
    return {
        "item": PLAYER["spotify"]["currently_playing"] if item is None else item,
        "progress_ms": position["progress_ms"] if progress_ms is None else progress_ms,
        "is_playing": position["is_playing"] if is_playing is None else is_playing,
        "currently_playing_type": "track",
    }


class FakeSpotify:
    """Spotify's Web API, as far as the provider calls it, answering from the fixture."""

    def __init__(self, queue=None, *, playback=None, top_429=None, refused=frozenset()):
        self.queue = PLAYER["spotify"] if queue is None else queue
        # What /me/player/currently-playing answers: Spotify's own shape, the fixture's track and position by default.
        # "204" for nothing playing, "fail" for a server error.
        self.playback = playback_answer() if playback is None else playback
        # A 429 for the top lists, with these headers (e.g. {"Retry-After": "120"}), while set.
        self.top_429 = top_429
        # Access tokens Spotify answers 401 for (expired or revoked).
        self.refused = refused
        self.gets: list[tuple[str, dict | None]] = []
        self.tokens: list[str] = []

    def get(self, url, headers=None, params=None, timeout=None):
        assert headers is not None
        token = headers["Authorization"].removeprefix("Bearer ")
        self.gets.append((url, params))
        self.tokens.append(token)
        if token in self.refused:
            return _response({"error": {"status": 401, "message": "The access token expired"}}, 401)
        if url == f"{SPOTIFY_API}/me/player/queue":
            return _response(None, 204) if self.queue == "204" else _response(self.queue)
        if url == f"{SPOTIFY_API}/me/player/currently-playing":
            if self.playback == "fail":
                return _response({"error": {"status": 500}}, 500)
            return _response(None, 204) if self.playback == "204" else _response(self.playback)
        if self.top_429 is not None:
            return _response({"error": {"status": 429}}, 429, self.top_429)
        type_ = url.removeprefix(f"{SPOTIFY_API}/me/top/")
        assert params is not None
        return _response(TOP["spotify"][params["time_range"]][type_])


def _error(status, error=None):
    return InternalApiError(f"Internal API: answered {status}", status=status, error=error)


class FakeBroker:
    """The broker's internal API (countdown-server's broker/routes/internal/music.py), as an InternalClient calls it.

    Its screens are `targets`; each linked one has a Spotify access token and an Apple Music user token. A route
    named in `failing` ("targets", "spotify-token", "apple-music-token", "apple-music-plays") raises its error.
    """

    def __init__(self):
        self.targets: list[dict] = []
        self.spotify_tokens: dict[str, str] = {}
        # Screens whose refresh Spotify refuses: a revoked link.
        self.spotify_refused: set[str] = set()
        self.apple_tokens: dict[str, str] = {}
        self.musickit = True
        self.failing: dict[str, InternalApiError] = {}
        self.calls: list[tuple[str, str, object]] = []
        # The plays posted: (device id, the songs' ids, whether the top lists were asked for).
        self.plays: list[tuple[str, list[str], bool]] = []

    def _route(self, method, path, body=None):
        self.calls.append((method, path, body))
        assert path.startswith(f"{API}/")
        route = path.rsplit("/", 1)[1]
        if route in self.failing:
            raise self.failing[route]
        device_id = path.removeprefix(f"{API}/devices/").rsplit("/", 1)[0]
        return device_id, route

    def get_json(self, path):
        _, route = self._route("GET", path)
        assert route == "targets"
        return {"targets": self.targets}

    def post_json(self, path, body):
        device_id, route = self._route("POST", path, body)
        if route == "spotify-token":
            if device_id not in self.spotify_tokens:
                raise _error(404, "not_linked")
            if device_id in self.spotify_refused:
                raise _error(502, "spotify_unavailable")
            if body["force_refresh"]:
                self.spotify_tokens[device_id] = f"refreshed-{self.spotify_tokens[device_id]}"
            return {"access_token": self.spotify_tokens[device_id]}
        if route == "apple-music-token":
            if not self.musickit:
                raise _error(404, "not_configured")
            if device_id not in self.apple_tokens:
                raise _error(404, "not_linked")
            return {"developer_token": DEVELOPER_TOKEN, "user_token": self.apple_tokens[device_id]}
        assert route == "apple-music-plays"
        if device_id not in self.apple_tokens:
            raise _error(404, "not_linked")
        self.plays.append((device_id, [song["id"] for song in body["songs"]], body["top"]))
        return {"top": TOP["apple_music"] if body["top"] else None}

    def delete(self, path):
        device_id, route = self._route("DELETE", path)
        assert route == "apple-music-token"
        if self.apple_tokens.pop(device_id, None) is None:
            raise _error(404, "not_linked")

    def posts(self, route, device_id=None):
        """Return the bodies POSTed to `route` (for `device_id`, if given)."""
        return [
            body
            for method, path, body in self.calls
            if method == "POST" and path.endswith(f"/{route}") and (device_id is None or f"/{device_id}/" in path)
        ]

    def want(self, device_id, *services):
        """List the screen with these services, or not at all with none, as the targets route would."""
        self.targets = [t for t in self.targets if t["device_id"] != device_id]
        if services:
            self.targets.append({"device_id": device_id, "services": list(services)})
            self.targets.sort(key=lambda t: t["device_id"])


@pytest.fixture
def server():
    return fakeredis.FakeServer()


@pytest.fixture
def store(server):
    """Return the provider's own client: synchronous, decoding."""
    return fakeredis.FakeRedis(server=server, decode_responses=True)


@pytest.fixture
def binary(server):
    """Return the same store as the renderer reads the covers: values as bytes."""
    return fakeredis.FakeRedis(server=server)


@pytest.fixture(autouse=True)
def image_host():
    """Mock the covers' hosts: music_art.jpg for the fixture's covers; any other request fails.

    Their calls go through the provider's own session, which the patched requests.get doesn't reach.
    """
    with responses.RequestsMock(assert_all_requests_are_fired=False) as host:
        for cover in COVERS.values():
            host.add(responses.GET, cover["url"], body=ART, content_type="image/jpeg")
        yield host


class Clock:
    """The provider's clock, which only moves when a test says."""

    def __init__(self, now=FETCHED_AT):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def broker():
    return FakeBroker()


@pytest.fixture
def provider(store, clock, broker):
    return MusicProvider(broker, store, clock=clock)


@pytest.fixture
def runner(provider, server):
    """Return the runner, reading `v1:sub:spotify` through an async client of the same server."""
    return ProviderRunner(provider, fakeredis.FakeAsyncRedis(server=server, decode_responses=True))


@pytest.fixture
def device(broker, store):
    """Make a subscribed screen with the given services switched on (and its owner's linked); return its id."""
    count = itertools.count(1)

    def _make(*, spotify=True, apple_music=False, linked=True, subscribed=True):
        device_id = f"device-{next(count)}"
        broker.want(device_id, *(["spotify"] if spotify and linked else []), *(["apple_music"] if apple_music else []))
        if linked:
            broker.spotify_tokens[device_id] = ACCESS
            broker.apple_tokens[device_id] = USER_TOKEN
        if subscribed and (spotify or apple_music):
            store.sadd(store_keys.subscription(store_keys.SPOTIFY), device_id)
        return device_id

    return _make


def _cycle(runner):
    """Run one of the runner's cycles (read `v1:sub:spotify`, fetch, which writes); return what the provider wrote."""
    runner.provider.written = 0
    asyncio.run(runner.run_cycle())
    return runner.provider.written


def _run(runner, fake_spotify=None, apple_songs=APPLE_SONGS):
    fake_spotify = fake_spotify or FakeSpotify()
    with (
        patch.object(spotify_api.requests, "get", side_effect=fake_spotify.get),
        # The refresh token is the broker's: the provider never asks Spotify for a token.
        patch.object(spotify_api.requests, "post", side_effect=AssertionError("asked Spotify for a token")),
        patch.object(apple_music_api, "recently_played", return_value=apple_songs),
    ):
        return _cycle(runner)


def _stored(store, key):
    value = store.get(key)
    return None if value is None else json.loads(value)


def test_is_the_contracts_source_keys_and_ttls(provider):
    assert provider.name == store_keys.SPOTIFY == "spotify"
    assert provider.output_key("device-1") == player_key("device-1") == "v1:spotify:device-1"
    assert top_key("device-1") == "v1:spotify-top:device-1"
    assert pace_key("device-1") == "v1:pace:spotify:device-1"
    assert provider.ttl_s == PLAYER_TTL_S == store_keys.SPOTIFY_TTL_S
    assert TOP_TTL_S == store_keys.SPOTIFY_TOP_TTL_S
    assert PACE_TTL_S == store_keys.PACE_TTL_S
    assert provider.interval_s == INTERVAL_S


def test_writes_the_player_and_the_top_lists_in_the_stored_shape(runner, store, device):
    """Each service's queue and top lists in Spotify's shapes, wrapped with when they were fetched.

    Spotify's are its own answers, asked for as the renderer shows them (each of TIME_RANGES, five of each); Apple
    Music's are made to look like them, its top lists counted by the broker.
    """
    device_id = device(apple_music=True)
    fake = FakeSpotify()

    assert _run(runner, fake) == 2

    assert _stored(store, player_key(device_id)) == PLAYER
    assert _stored(store, top_key(device_id)) == TOP
    assert 0 < store.ttl(player_key(device_id)) <= PLAYER_TTL_S
    assert PLAYER_TTL_S < store.ttl(top_key(device_id)) <= TOP_TTL_S
    assert (f"{SPOTIFY_API}/me/top/tracks", {"time_range": "short_term", "limit": "5"}) in fake.gets


def test_the_stored_json_is_as_countdown_server_wrote_it(runner, store, device):
    """json.dumps of the services' own answers, so nothing a model doesn't know is dropped."""
    device_id = device(apple_music=True)

    _run(runner)

    assert store.get(player_key(device_id)) == json.dumps(PLAYER)
    assert store.get(top_key(device_id)) == json.dumps(TOP)


def test_only_the_subscribed_targets_are_fetched(runner, store, device, broker):
    """`v1:sub:spotify` says which screens show music; the broker's targets, which of those can be fetched."""
    subscribed = device()
    unsubscribed = device(subscribed=False)
    fake = FakeSpotify()

    assert _run(runner, fake) == 2

    assert store.exists(player_key(subscribed))
    assert not store.exists(player_key(unsubscribed))
    assert broker.posts("spotify-token", unsubscribed) == []


def test_a_subscribed_screen_the_broker_doesnt_list_is_not_fetched(runner, store, device):
    """Music off, or Spotify alone and not linked: the targets route leaves them out (its own tests have which)."""
    device(spotify=False, apple_music=False)
    device(linked=False)
    store.sadd(store_keys.subscription(store_keys.SPOTIFY), "device-3")
    fake = FakeSpotify()

    assert _run(runner, fake) == 0

    assert store.keys("v1:spotify*") == []
    assert fake.gets == []


def test_no_subscription_asks_nothing(runner, broker):
    assert _run(runner) == 0
    assert broker.calls == []


def test_the_targets_are_asked_for_once_a_cycle(runner, broker, device):
    """Every subscribed device is one batch."""
    for _ in range(25):
        device()

    assert _run(runner) == 50

    assert [call for call in broker.calls if call[0] == "GET"] == [("GET", f"{API}/targets", None)]


# --- the covers ------------------------------------------------------------------------------------------------------


def test_the_covers_are_stored_under_the_keys_the_renderer_reads(runner, binary, device, image_host):
    """Each service's playing track's (Apple Music's last played), as the image's bytes, by its URL."""
    device(apple_music=True)

    _run(runner)

    for service in ("spotify", "apple_music"):
        assert binary.get(COVERS[service]["key"]) == ART
        assert PLAYER_TTL_S < binary.ttl(COVERS[service]["key"]) <= ART_TTL_S
    assert sorted(call.request.url for call in image_host.calls) == sorted(c["url"] for c in COVERS.values())


def test_the_covers_are_stored_before_the_player_key_that_shows_them(runner, provider, store, device):
    """So a renderer never reads a track whose cover isn't there yet."""
    device_id = device()
    keep = provider.art.keep
    player_there = []

    def spy(urls):
        player_there.append(store.exists(player_key(device_id)))
        keep(urls)

    provider.art.keep = spy
    _run(runner)

    assert player_there == [0]
    assert store.exists(COVERS["spotify"]["key"], player_key(device_id)) == 2


def test_screens_playing_the_same_album_share_one_cover(runner, binary, device, image_host):
    device()
    device()

    assert _run(runner) == 4

    assert len(image_host.calls) == 1
    assert binary.keys("v1:art:*") == [COVERS["spotify"]["key"].encode()]


def test_a_cover_still_playing_is_renewed_each_minute_not_fetched_again(runner, clock, binary, device, image_host):
    device()
    _run(runner)
    binary.expire(COVERS["spotify"]["key"], 30)

    clock.advance(60)
    _run(runner)

    assert len(image_host.calls) == 1
    assert binary.ttl(COVERS["spotify"]["key"]) > ART_TTL_S - 5


def test_a_cover_that_cant_be_fetched_doesnt_cost_the_player(runner, clock, store, binary, device, image_host):  # noqa: PLR0913, PLR0917 -- the fixtures
    """The renderer draws the page without it; it's tried again next cycle."""
    device_id = device()
    image_host.replace(responses.GET, COVERS["spotify"]["url"], status=500)

    assert _run(runner) == 2

    assert _stored(store, player_key(device_id))["spotify"] == PLAYER["spotify"]
    assert binary.get(COVERS["spotify"]["key"]) is None
    image_host.replace(responses.GET, COVERS["spotify"]["url"], body=ART, content_type="image/jpeg")
    clock.advance(INTERVAL_S)
    _run(runner)
    assert binary.get(COVERS["spotify"]["key"]) == ART


def test_a_failure_storing_the_covers_doesnt_cost_the_player(runner, provider, store, device):
    device_id = device()

    with (
        patch.object(provider.art, "keep", side_effect=ValueError("boom")),
        patch.object(main, "logger") as logger,
    ):
        assert _run(runner) == 2

    assert _stored(store, player_key(device_id))["spotify"] == PLAYER["spotify"]
    assert "covers" in logger.error.call_args.args[0]


def test_nothing_playing_has_no_cover(runner, store, device, image_host):
    device()

    _run(runner, FakeSpotify(queue="204"))

    assert len(image_host.calls) == 0
    assert store.keys("v1:art:*") == []


# --- what's stored ----------------------------------------------------------------------------------------------------


def test_nothing_playing_is_stored_as_such(runner, store, device):
    """Spotify's 204 (nothing playing) is a queue with nothing playing, not a missing key."""
    device_id = device()

    _run(runner, FakeSpotify(queue="204"))

    assert _stored(store, player_key(device_id))["spotify"] == {"currently_playing": None, "queue": []}


def test_only_the_services_switched_on_are_fetched(runner, store, device, broker):
    device_id = device()

    _run(runner)

    stored = _stored(store, player_key(device_id))
    assert stored["spotify"] == PLAYER["spotify"]
    assert stored["apple_music"] is None
    assert broker.posts("apple-music-token") == []


def test_apple_music_switched_on_but_not_connected_is_nothing_playing(runner, store, device, broker):
    """Its part is there, empty: null would mean its fetch failed. Apple isn't asked, and no plays are posted."""
    device_id = device(spotify=False, apple_music=True, linked=False)

    with patch.object(apple_music_api, "recently_played") as played:
        _cycle(runner)

    played.assert_not_called()
    assert broker.plays == []
    assert _stored(store, player_key(device_id))["apple_music"] == {"currently_playing": None, "queue": []}
    assert _stored(store, top_key(device_id))["apple_music"] == EMPTY_TOP


def test_apple_music_without_a_musickit_key_is_nothing_playing(runner, store, device, broker):
    device_id = device(spotify=False, apple_music=True)
    broker.musickit = False

    with patch.object(apple_music_api, "recently_played") as played:
        _cycle(runner)

    played.assert_not_called()
    assert _stored(store, player_key(device_id))["apple_music"] == {"currently_playing": None, "queue": []}
    assert _stored(store, top_key(device_id))["apple_music"] == EMPTY_TOP


def test_apple_music_is_read_with_the_tokens_the_broker_hands_over(runner, device):
    """The developer token is signed by the broker: the MusicKit key never leaves it."""
    device(spotify=False, apple_music=True)

    with patch.object(apple_music_api, "recently_played", return_value=APPLE_SONGS) as played:
        _cycle(runner)

    played.assert_called_once_with(USER_TOKEN, DEVELOPER_TOKEN)


@pytest.mark.parametrize("tokens", [{"user_token": "", "developer_token": "x"}, {"user_token": "x"}])
def test_apple_music_tokens_missing_from_the_answer_skip_the_screen(runner, device, broker, tokens):
    """Never a developer token of the provider's own: only the broker has the MusicKit key."""
    device(spotify=False, apple_music=True)
    answer = broker.post_json

    def post_json(path, body):
        return tokens if path.endswith("/apple-music-token") else answer(path, body)

    broker.post_json = post_json
    with (
        patch.object(apple_music_api, "recently_played") as played,
        patch.object(main, "logger") as logger,
    ):
        assert _cycle(runner) == 0

    played.assert_not_called()
    assert "skipping" in logger.warning.call_args.args[0]


def test_each_read_of_apple_music_is_posted_for_the_broker_to_log(runner, clock, device, broker):
    """The broker logs the new plays (the top lists are counted from them) and keeps where the reads got to.

    Each full cycle posts what it read, every song as Apple listed it; the top lists come back only when they're due.
    """
    device_id = device(spotify=False, apple_music=True)
    one, two, three = (apple_song(song_id, name=f"Song {song_id}") for song_id in ("1", "2", "3"))

    _run(runner, apple_songs=[one, two])
    clock.advance(INTERVAL_S)
    _run(runner, apple_songs=[three, three, one])
    clock.advance(TOP_INTERVAL_S)
    _run(runner, apple_songs=[])

    assert broker.plays == [
        (device_id, ["1", "2"], True),
        (device_id, ["3", "3", "1"], False),
        (device_id, [], True),
    ]
    assert broker.posts("apple-music-plays")[0]["songs"] == [one, two]


def test_apple_musics_queue_is_the_last_played_and_the_five_before(runner, store, device):
    device_id = device(spotify=False, apple_music=True)
    songs = [apple_song(str(n), name=f"Song {n}") for n in range(8)]

    _run(runner, apple_songs=songs)

    part = _stored(store, player_key(device_id))["apple_music"]
    assert part["currently_playing"]["name"] == "Song 0"
    assert [track["name"] for track in part["queue"]] == [f"Song {n}" for n in range(1, 6)]


def test_apple_music_switched_off_is_not_read_or_logged(runner, device, broker):
    """Even with a token: plays are only logged while the screen shows Apple Music."""
    device(apple_music=False)

    with (
        patch.object(spotify_api.requests, "get", side_effect=FakeSpotify().get),
        patch.object(apple_music_api, "recently_played") as played,
    ):
        _cycle(runner)

    played.assert_not_called()
    assert broker.plays == []


def test_a_token_apple_refuses_is_forgotten_and_shown_as_nothing_playing(runner, store, device, broker):
    """Apple's 401 or 403: the broker forgets it, so the settings page asks to connect again."""
    device_id = device(spotify=False, apple_music=True)

    with patch.object(apple_music_api, "recently_played", side_effect=apple_music_api.AppleMusicRefusedError):
        _cycle(runner)

    assert ("DELETE", f"{API}/devices/{device_id}/apple-music-token", None) in broker.calls
    assert device_id not in broker.apple_tokens
    assert broker.plays == []
    assert _stored(store, player_key(device_id))["apple_music"] == {"currently_playing": None, "queue": []}
    assert _stored(store, top_key(device_id))["apple_music"] == EMPTY_TOP


def test_a_token_already_forgotten_is_nothing_playing_too(runner, store, device, broker):
    device_id = device(spotify=False, apple_music=True)
    real = broker.delete

    def forgotten(path):
        real(path)
        raise _error(404, "not_linked")

    broker.delete = forgotten
    with patch.object(apple_music_api, "recently_played", side_effect=apple_music_api.AppleMusicRefusedError):
        assert _cycle(runner) == 2

    assert _stored(store, player_key(device_id))["apple_music"] == {"currently_playing": None, "queue": []}


def test_apple_music_disconnected_in_between_is_nothing_playing(runner, store, device, broker):
    device_id = device(spotify=False, apple_music=True)
    broker.failing["apple-music-plays"] = _error(404, "not_linked")

    _run(runner)

    assert _stored(store, player_key(device_id))["apple_music"] == {"currently_playing": None, "queue": []}


def test_top_lists_the_broker_doesnt_answer_skip_the_screen(runner, store, device, broker):
    device_id = device(spotify=False, apple_music=True)
    answer = broker.post_json
    broker.post_json = lambda path, body: {} if path.endswith("/apple-music-plays") else answer(path, body)

    assert _run(runner) == 0

    assert store.get(player_key(device_id)) is None


def test_one_devices_revoked_token_doesnt_stop_the_others(runner, store, device, broker):
    """Spotify won't refresh it (the broker's 502): logged, and tried again next cycle."""
    revoked = device()
    fine = device()
    broker.spotify_refused.add(revoked)

    assert _run(runner) == 2

    assert store.get(player_key(revoked)) is None
    assert store.get(top_key(revoked)) is None
    assert _stored(store, player_key(fine)) == {**PLAYER, "apple_music": None}
    # Only the player's token is asked for (the position's, then the queue's): the top lists would only fail the same.
    assert len(broker.posts("spotify-token", revoked)) == 2


def test_a_failing_service_leaves_the_other_ones_part(runner, store, device, broker):
    device_id = device(apple_music=True)
    broker.spotify_refused.add(device_id)

    _run(runner)

    stored = _stored(store, player_key(device_id))
    assert stored["spotify"] is None
    assert stored["apple_music"] == PLAYER["apple_music"]


def test_a_partial_top_fetch_doesnt_replace_a_full_one(runner, clock, store, device, broker):
    device_id = device(apple_music=True)
    _run(runner)
    assert _stored(store, top_key(device_id)) == TOP
    broker.spotify_refused.add(device_id)

    clock.advance(TOP_INTERVAL_S)
    _run(runner)

    assert _stored(store, top_key(device_id)) == TOP  # kept, not replaced by Apple Music's alone
    assert _stored(store, player_key(device_id))["spotify"] is None


def test_the_spotify_token_is_asked_for_once_a_cycle(runner, clock, device, broker):
    """And used for the position, the queue and the top lists; the broker refreshes it when it's due."""
    device_id = device()
    fake = FakeSpotify()

    _run(runner, fake)

    assert broker.posts("spotify-token", device_id) == [{"force_refresh": False}]
    assert len(fake.gets) == 6  # the position, the queue, and two time ranges of tracks and artists
    assert set(fake.tokens) == {ACCESS}
    clock.advance(BURST_INTERVAL_S)
    _run(runner, fake)
    assert broker.posts("spotify-token", device_id) == [{"force_refresh": False}] * 2


def test_a_token_spotify_refuses_is_refreshed_once_and_the_call_tried_again(runner, store, device, broker):
    """Spotify's 401: the broker refreshes it at once (force_refresh), and the rest of the cycle uses the new one."""
    device_id = device()
    fake = FakeSpotify(refused={ACCESS})

    assert _run(runner, fake) == 2

    assert broker.posts("spotify-token", device_id) == [{"force_refresh": False}, {"force_refresh": True}]
    assert fake.tokens == [ACCESS] + [REFRESHED] * 6
    assert _stored(store, player_key(device_id)) == {**PLAYER, "apple_music": None}


def test_a_refreshed_token_spotify_refuses_too_isnt_refreshed_again(runner, store, device, broker):
    """Once a cycle: a refused refresh is logged, and the next cycle tries again."""
    device_id = device()
    fake = FakeSpotify(refused={ACCESS, REFRESHED})

    with patch.object(main, "logger") as logger:
        assert _run(runner, fake) == 0

    assert broker.posts("spotify-token", device_id) == [{"force_refresh": False}, {"force_refresh": True}]
    assert logger.error.called
    assert store.get(player_key(device_id)) is None


@pytest.mark.parametrize("answer", [{}, {"access_token": ""}, {"access_token": 1}])
def test_a_spotify_token_answer_not_as_expected_skips_the_screen(runner, store, device, broker, answer):
    device_id = device()
    broker.post_json = lambda _path, _body: answer

    assert _run(runner) == 0

    assert store.get(player_key(device_id)) is None


def test_spotify_unlinked_in_between_is_nothing_playing(runner, store, device, broker):
    """The broker answers not_linked to the forced refresh: Spotify's part is nothing playing, as when it's unlinked."""
    device_id = device()
    fake = FakeSpotify(refused={ACCESS})
    real = broker.post_json

    def post_json(path, body):
        if body.get("force_refresh"):
            raise _error(404, "not_linked")
        return real(path, body)

    broker.post_json = post_json

    _run(runner, fake)

    assert _stored(store, player_key(device_id))["spotify"] == {"currently_playing": None, "queue": []}


def test_the_top_lists_are_fetched_every_half_hour(runner, clock, store, device):
    device_id = device()
    fake = FakeSpotify()

    def top_calls():
        return sum(1 for url, _ in fake.gets if "/me/top/" in url)

    _run(runner, fake)
    assert top_calls() == 4  # two time ranges, tracks and artists
    clock.advance(60)
    _run(runner, fake)
    assert top_calls() == 4
    assert sum(1 for url, _ in fake.gets if url.endswith("/queue")) == 2
    clock.advance(TOP_INTERVAL_S)
    _run(runner, fake)
    assert top_calls() == 8
    assert store.get(top_key(device_id)) is not None


def test_switching_a_service_on_fetches_its_top_lists_at_once(runner, store, device, broker):
    device_id = device()
    _run(runner)
    broker.want(device_id, "spotify", "apple_music")

    _run(runner)

    assert _stored(store, top_key(device_id))["apple_music"] == TOP["apple_music"]


def test_a_failed_top_fetch_is_tried_again_next_cycle(runner, store, clock, device):
    """Any failure but a 429 (which waits for Retry-After, see below) is tried again on the next cycle."""
    device_id = device()
    failing = FakeSpotify()
    original = failing.get

    def get(url, **kwargs):
        if "/me/top/" in url:
            return _response({"error": "server error"}, 500)
        return original(url, **kwargs)

    failing.get = get  # ty: ignore[invalid-assignment] -- a plain function for the method, as monkeypatching does
    _run(runner, failing)
    assert store.get(top_key(device_id)) is None

    clock.advance(INTERVAL_S)
    _run(runner)

    assert _stored(store, top_key(device_id))["spotify"] == TOP["spotify"]


def test_redis_down_is_logged_by_the_runner_and_tried_next_tick(device, broker, store, server, caplog):
    """The provider's own client can't write: the runner logs the batch by its reason, and the next tick writes."""
    device_id = device()
    down = fakeredis.FakeServer()
    down.connected = False  # every command raises ConnectionError
    provider = MusicProvider(broker, fakeredis.FakeRedis(server=down, decode_responses=True), clock=lambda: FETCHED_AT)
    runner = ProviderRunner(provider, fakeredis.FakeAsyncRedis(server=server, decode_responses=True))

    with patch.object(spotify_api.requests, "get", side_effect=FakeSpotify().get):
        asyncio.run(runner.run_cycle())

    assert "couldn't fetch 1 ids: ConnectionError" in caplog.text
    provider.store = provider.art.store = store
    with patch.object(spotify_api.requests, "get", side_effect=FakeSpotify().get):
        asyncio.run(runner.run_cycle())
    # The top lists weren't counted as fetched while they couldn't be written.
    assert store.get(top_key(device_id)) is not None


@pytest.mark.parametrize(("headers", "wait"), [({"Retry-After": "120"}, 120), ({}, main.DEFAULT_BACKOFF_S)])
def test_a_429_stops_all_spotify_calls_until_retry_after(runner, clock, device, broker, headers, wait):  # noqa: PLR0913, PLR0917 -- the fixtures
    """Spotify's limit is the app's: once it says 429, no device's Spotify is asked again until it said to."""
    device_id = device()
    throttled = FakeSpotify(top_429=headers)

    with patch.object(main, "logger") as logger:
        _run(runner, throttled)
    logger.warning.assert_called_once_with(
        "Music: %s is rate-limiting the app (429); calling it again in %ds", "spotify", wait
    )
    logger.error.assert_not_called()  # a warning, not a stack trace each time
    assert sum("/me/top/" in url for url, _ in throttled.gets) == 1  # it stopped at the first 429

    clock.advance(wait - 1)
    waiting = FakeSpotify()
    asked = len(broker.posts("spotify-token", device_id))
    _run(runner, waiting)
    assert waiting.gets == []  # neither the player nor the top lists
    assert len(broker.posts("spotify-token", device_id)) == asked  # nor a token to call it with

    clock.advance(1)
    recovered = FakeSpotify()
    _run(runner, recovered)
    assert any("/me/top/" in url for url, _ in recovered.gets)


def test_other_errors_are_not_treated_as_rate_limits():
    retry_after = main.retry_after
    assert retry_after(requests.HTTPError("500", response=_response(None, 500))) is None
    assert retry_after(ValueError("boom")) is None
    unreadable = requests.HTTPError("429", response=_response(None, 429, {"Retry-After": "soon"}))
    assert retry_after(unreadable) == main.DEFAULT_BACKOFF_S


# --- when the broker's internal API fails ----------------------------------------------------------------------------


def _publish(runner, clock, device):
    """Run a full cycle with Spotify playing, then move to the next burst cycle; return (device id, its keys)."""
    device_id = device(apple_music=True)
    _run(runner)
    clock.advance(INTERVAL_S)
    store = runner.provider.store
    return device_id, {key: store.get(key) for key in (player_key(device_id), top_key(device_id))}


@pytest.mark.parametrize(
    "error",
    [_error(502), _error(503), InternalApiError("Internal API: GET failed (ReadTimeout)"), _error(401)],
)
def test_no_targets_skips_the_cycle_and_keeps_whats_published(runner, provider, clock, store, device, broker, error):  # noqa: PLR0913, PLR0917 -- the fixtures
    """The broker restarting behind a deploy, say: the keys stay (they lapse on their own), and so does the burst."""
    device_id, published = _publish(runner, clock, device)
    broker.failing["targets"] = error
    fake = FakeSpotify()

    with patch.object(main, "logger") as logger:
        assert _run(runner, fake) == 0

    assert fake.gets == []
    assert {key: store.get(key) for key in published} == published
    assert store.get(pace_key(device_id)) == str(PACE_S)
    assert provider.interval_s == BURST_INTERVAL_S
    assert "trying again next tick" in logger.warning.call_args.args[0]
    assert error in logger.warning.call_args.args
    logger.error.assert_not_called()
    # And the next cycle goes on from where it was: the minute's full fetch.
    del broker.failing["targets"]
    clock.advance(INTERVAL_S)
    _run(runner)
    assert _stored(store, player_key(device_id))["fetched_at"] == datetime.fromtimestamp(clock(), UTC).isoformat()


@pytest.mark.parametrize("route", ["spotify-token", "apple-music-token", "apple-music-plays"])
@pytest.mark.parametrize(
    "error",
    [
        _error(500),
        _error(503),
        InternalApiError("Internal API: POST failed (ReadTimeout)"),
        # No such route: a broker older than the provider, which isn't "not linked".
        _error(404),
    ],
)
def test_a_screen_the_broker_cant_answer_for_is_skipped_and_keeps_its_keys(  # noqa: PLR0913, PLR0917 -- the fixtures
    runner, clock, store, device, broker, route, error
):
    """Only that screen, and only this cycle: nothing of its is written or deleted, and the others carry on."""
    device_id, published = _publish(runner, clock, device)
    other = device()
    broker.failing[route] = error

    with patch.object(main, "logger") as logger:
        _run(runner)

    assert {key: store.get(key) for key in published} == published
    assert store.get(pace_key(device_id)) == str(PACE_S)
    assert "skipping" in logger.warning.call_args.args[0]
    if route != "spotify-token":
        assert _stored(store, player_key(other))["spotify"] == PLAYER["spotify"]
    del broker.failing[route]
    clock.advance(INTERVAL_S)
    _run(runner)
    assert _stored(store, player_key(device_id))["fetched_at"] == datetime.fromtimestamp(clock(), UTC).isoformat()


def test_the_logs_carry_no_tokens_listening_or_paths(runner, device, broker, image_host, caplog):
    """Not the tokens the broker hands over, nor what anyone played or its covers, nor a path or any answer."""
    caplog.set_level("DEBUG")
    refused = device()  # Spotify won't renew its token
    broker.spotify_refused.add(refused)
    retried = device()  # Spotify refuses its token once
    skipped = device(spotify=False, apple_music=True)  # the broker can't take its plays
    broker.failing["apple-music-plays"] = _error(500)
    image_host.replace(responses.GET, SPOTIFY_URL, status=500)

    _run(runner, FakeSpotify(refused={ACCESS}))
    del broker.failing["apple-music-plays"]
    with (
        patch.object(spotify_api.requests, "get", side_effect=FakeSpotify().get),
        patch.object(apple_music_api, "recently_played", side_effect=apple_music_api.AppleMusicRefusedError),
    ):
        _cycle(runner)

    assert f"couldn't fetch device {refused}'s spotify" in caplog.text
    assert "SpotifyRefreshError" in caplog.text
    assert f"skipping device {skipped}" in caplog.text
    assert "couldn't fetch a cover from i.scdn.co (HTTPError 500)" in caplog.text
    assert broker.posts("spotify-token", retried)[1] == {"force_refresh": True}
    assert ("DELETE", f"{API}/devices/{skipped}/apple-music-token", None) in broker.calls
    secrets = (ACCESS, REFRESHED, USER_TOKEN, DEVELOPER_TOKEN, "Efecto", "Tití", "Bad Bunny", "Espresso", API)
    for secret in (*secrets, SPOTIFY_URL, APPLE_URL, "/me/"):
        assert secret not in caplog.text


# --- while Spotify plays: the position, every BURST_INTERVAL_S --------------------------------------------------------


def _pool(store, *device_ids):
    """Put screens in the render pool, as the broker does."""
    store.hset(RENDER_SCREENS, mapping={device_id: f"screen-{device_id}" for device_id in device_ids})


def _jobs(store):
    """Return the render pool's queue, and take its jobs as the pool's worker would (pop, then claim: the flag goes)."""
    jobs = store.lrange(RENDER_JOBS, 0, -1)
    store.delete(RENDER_JOBS, *(render_queued(device_id) for device_id in jobs))
    return jobs


def _urls(fake):
    return [url.removeprefix(SPOTIFY_API) for url, _ in fake.gets]


def test_the_position_is_stored_with_the_time_it_was_fetched(runner, store, device):
    device_id = device()

    _run(runner)

    assert _stored(store, player_key(device_id))["spotify_playback"] == PLAYER["spotify_playback"]


def test_a_playing_track_asks_for_a_faster_refresh_and_queues_a_render(runner, provider, store, device):
    device_id = device()
    _pool(store, device_id)

    _run(runner)

    assert store.get(pace_key(device_id)) == str(PACE_S)
    assert 0 < store.ttl(pace_key(device_id)) <= PACE_TTL_S
    assert _jobs(store) == [device_id]
    assert provider.interval_s == BURST_INTERVAL_S


def test_a_screen_the_pool_doesnt_render_gets_no_job(runner, store, device):
    device()

    _run(runner)

    assert store.exists(RENDER_JOBS) == 0


def test_between_minutes_only_the_position_is_fetched_and_written(runner, clock, store, device):
    device_id = device()
    _pool(store, device_id)
    _run(runner)
    _jobs(store)
    clock.advance(BURST_INTERVAL_S)
    fake = FakeSpotify(playback=playback_answer(progress_ms=81234))

    assert _run(runner, fake) == 1

    assert _urls(fake) == ["/me/player/currently-playing"]
    stored = _stored(store, player_key(device_id))
    # The queue is the last full cycle's, with its time; the position is new.
    assert stored["fetched_at"] == PLAYER["fetched_at"]
    assert stored["spotify"] == PLAYER["spotify"]
    assert stored["spotify_playback"] == {
        "fetched_at": datetime.fromtimestamp(clock(), UTC).isoformat(),
        "is_playing": True,
        "progress_ms": 81234,
        "track_id": "tab01",
    }
    assert store.get(pace_key(device_id)) == str(PACE_S)
    assert _jobs(store) == [device_id]


def test_the_minute_fetches_everything_again(runner, clock, store, device):
    device_id = device()
    _run(runner)
    clock.advance(BURST_INTERVAL_S)
    _run(runner)
    clock.advance(BURST_INTERVAL_S)
    _run(runner)
    clock.advance(BURST_INTERVAL_S)
    fake = FakeSpotify()

    _run(runner, fake)

    assert _urls(fake)[:2] == ["/me/player/currently-playing", "/me/player/queue"]
    assert _stored(store, player_key(device_id))["fetched_at"] == datetime.fromtimestamp(clock(), UTC).isoformat()


def test_a_new_track_fetches_the_queue_at_once(runner, clock, store, device):
    device_id = device()
    _run(runner)
    clock.advance(BURST_INTERVAL_S)
    other = {**PLAYER["spotify"]["currently_playing"], "id": "tab02", "name": "Please Please Please"}
    fake = FakeSpotify(
        queue={"currently_playing": other, "queue": []}, playback=playback_answer(item=other, progress_ms=900)
    )

    _run(runner, fake)

    assert "/me/player/queue" in _urls(fake)
    stored = _stored(store, player_key(device_id))
    assert stored["spotify"]["currently_playing"]["id"] == "tab02"
    assert stored["spotify_playback"]["track_id"] == "tab02"


def test_paused_ends_the_burst_with_one_last_render(runner, provider, clock, store, device):
    device_id = device()
    _pool(store, device_id)
    _run(runner)
    _jobs(store)
    clock.advance(BURST_INTERVAL_S)

    _run(runner, FakeSpotify(playback=playback_answer(is_playing=False)))

    stored = _stored(store, player_key(device_id))
    assert stored["spotify_playback"]["is_playing"] is False
    assert store.get(pace_key(device_id)) is None
    assert _jobs(store) == [device_id]
    assert provider.interval_s == INTERVAL_S
    # And no more renders from this provider while it stays paused.
    clock.advance(INTERVAL_S)
    _run(runner, FakeSpotify(playback=playback_answer(is_playing=False)))
    assert _jobs(store) == []


def test_nothing_playing_has_no_position_and_no_pace(runner, provider, store, device):
    device_id = device()
    _pool(store, device_id)

    _run(runner, FakeSpotify(queue="204", playback="204"))

    assert _stored(store, player_key(device_id))["spotify_playback"] is None
    assert store.get(pace_key(device_id)) is None
    assert _jobs(store) == []
    assert provider.interval_s == INTERVAL_S


def test_stopping_between_minutes_fetches_the_queue_and_queues_a_last_render(runner, provider, clock, store, device):
    device_id = device()
    _pool(store, device_id)
    _run(runner)
    _jobs(store)
    clock.advance(BURST_INTERVAL_S)

    _run(runner, FakeSpotify(queue="204", playback="204"))

    stored = _stored(store, player_key(device_id))
    assert stored["spotify"] == {"currently_playing": None, "queue": []}
    assert stored["spotify_playback"] is None
    assert _jobs(store) == [device_id]
    assert provider.interval_s == INTERVAL_S


def test_a_position_that_cant_be_fetched_leaves_the_last_one_and_the_pace(runner, provider, clock, store, device):
    device_id = device()
    _run(runner)
    before = store.get(player_key(device_id))
    clock.advance(BURST_INTERVAL_S)

    assert _run(runner, FakeSpotify(playback="fail")) == 0

    assert store.get(player_key(device_id)) == before
    assert store.get(pace_key(device_id)) == str(PACE_S)
    assert provider.interval_s == BURST_INTERVAL_S


def test_an_episode_has_no_position_to_show(runner, store, device):
    device_id = device()

    _run(runner, FakeSpotify(playback={"item": None, "progress_ms": 5000, "is_playing": True}))

    assert _stored(store, player_key(device_id))["spotify_playback"] is None
    assert store.get(pace_key(device_id)) is None


def test_a_device_no_longer_wanted_stops_the_burst(runner, provider, clock, device, broker):
    device_id = device()
    _run(runner)
    assert provider.interval_s == BURST_INTERVAL_S
    broker.want(device_id)
    clock.advance(BURST_INTERVAL_S)

    _run(runner)

    assert provider.interval_s == INTERVAL_S


def test_a_burst_ends_when_nothing_is_subscribed_any_more(runner, provider, clock, store, device):
    """With `v1:sub:spotify` empty the runner calls no fetch, so the burst can't end by a cycle finding it stopped."""
    device()
    _run(runner)
    assert provider.interval_s == BURST_INTERVAL_S
    store.delete(store_keys.subscription(store_keys.SPOTIFY))

    clock.advance(BURST_INTERVAL_S)
    _run(runner)
    clock.advance(INTERVAL_S - BURST_INTERVAL_S)

    assert provider.interval_s == INTERVAL_S


def test_the_runner_waits_the_burst_interval_while_spotify_plays(runner, provider, device):
    """The runner asks the provider's interval_s each time it waits, so the burst is the runner's pace too."""
    device()
    _run(runner)

    waits = []

    async def wait(waiters, timeout, return_when):  # noqa: ASYNC109 -- asyncio.wait's signature
        waits.append(timeout)
        runner.stop()
        return set(), set(waiters)

    with patch.object(asyncio, "wait", wait):
        asyncio.run(runner._wait_for_next_cycle())

    assert 0 < waits[0] <= BURST_INTERVAL_S


def test_apple_music_alone_never_bursts_and_is_fetched_once_a_minute(runner, provider, clock, store, device):
    device_id = device(spotify=False, apple_music=True)
    _run(runner)
    clock.advance(BURST_INTERVAL_S)
    fake = FakeSpotify()

    assert _run(runner, fake) == 0

    assert fake.gets == []
    assert provider.interval_s == INTERVAL_S
    assert _stored(store, player_key(device_id))["spotify_playback"] is None
    assert store.get(pace_key(device_id)) is None


def test_a_render_job_that_cant_be_queued_doesnt_cost_the_position(runner, store, device):
    device_id = device()
    _pool(store, device_id)
    with patch.object(render_jobs, "enqueue", side_effect=lambda *_: 0):
        _run(runner)

    assert _stored(store, player_key(device_id))["spotify_playback"] is not None


def test_a_redis_that_cant_queue_a_job_is_logged_not_raised(caplog):
    down = fakeredis.FakeServer()
    down.connected = False

    assert render_jobs.enqueue(fakeredis.FakeRedis(server=down), ["device-1"]) == 0
    assert render_jobs.enqueue(fakeredis.FakeRedis(server=down), []) == 0

    assert "Couldn't queue 1 render jobs (ConnectionError)" in caplog.text


# --- main -------------------------------------------------------------------------------------------------------------


def test_main_serves_the_provider_with_the_brokers_client_and_its_own_redis(monkeypatch):
    served = []

    async def serve(provider, settings):
        served.append((provider, settings))

    monkeypatch.setattr(main, "serve", serve)
    monkeypatch.setattr(main, "configure_logging", lambda: None)
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    monkeypatch.setenv("BROKER_INTERNAL_URL", "http://127.0.0.1:5999")
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6390/2")
    monkeypatch.setenv("REDIS_PASSWORD", "redis-secret")

    main.main()

    [(provider, settings)] = served
    assert isinstance(provider, MusicProvider)
    assert provider.client.base_url == "http://127.0.0.1:5999"
    assert provider.client.has_token
    assert settings == Settings.from_env()
    options = provider.store.connection_pool.connection_kwargs
    assert (options["port"], options["db"], options["password"]) == (6390, 2, "redis-secret")
    assert options["socket_timeout"] == main.REDIS_TIMEOUT_S


def test_main_without_a_token_or_password_warns_and_still_starts(monkeypatch, caplog):
    """The image's smoke test starts every provider with an empty INTERNAL_API_TOKEN."""
    served = []

    async def serve(provider, settings):
        served.append(provider)

    monkeypatch.setattr(main, "serve", serve)
    monkeypatch.setattr(main, "configure_logging", lambda: None)
    monkeypatch.setenv("INTERNAL_API_TOKEN", "")
    monkeypatch.setenv("REDIS_URL", "redis://:in-the-url@127.0.0.1:6379/0")
    monkeypatch.delenv("REDIS_PASSWORD", raising=False)

    main.main()

    [provider] = served
    assert "INTERNAL_API_TOKEN" in caplog.text
    # The URL's own password, not overridden by none.
    assert provider.store.connection_pool.connection_kwargs["password"] == "in-the-url"


def test_the_main_imports_without_pillow_or_the_renderer():
    code = "import sys, countdown_providers.music.main; print(sorted(set(sys.modules) & {'PIL', 'countdown_renderer'}))"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)  # noqa: S603
    assert result.stdout.strip() == "[]"


# --- Spotify's and Apple Music's web APIs -----------------------------------------------------------------------------


def test_spotify_is_asked_with_the_token_and_answers_as_it_came():
    payload = {"currently_playing": {"name": "Now"}, "queue": [], "extra": {"kept": True}}
    with patch.object(spotify_api.requests, "get", return_value=_response(payload)) as get:
        assert spotify_api.get_queue("token") == payload
        assert spotify_api.get_currently_playing("token") == payload
        assert spotify_api.get_users_top_items("token", "artists", {"time_range": "short_term"}) == payload

    urls = [call.args[0] for call in get.call_args_list]
    assert urls == [
        f"{SPOTIFY_API}/me/player/queue",
        f"{SPOTIFY_API}/me/player/currently-playing",
        f"{SPOTIFY_API}/me/top/artists",
    ]
    assert get.call_args.kwargs["headers"] == {"Authorization": "Bearer token"}
    assert get.call_args.kwargs["params"] == {"time_range": "short_term"}


def test_spotify_nothing_playing_is_empty():
    with patch.object(spotify_api.requests, "get", return_value=_response(None, 204)):
        assert spotify_api.get_queue("token") == {}


def test_a_token_spotify_refuses_raises_with_its_status():
    with (
        patch.object(spotify_api.requests, "get", return_value=_response({"error": {}}, 401)),
        pytest.raises(requests.HTTPError) as raised,
    ):
        spotify_api.get_queue("token")

    assert raised.value.response.status_code == 401


def test_as_track_is_in_spotifys_shape():
    assert apple_music_api.as_track(apple_song("1")) == {
        "name": "Efecto",
        "duration_ms": 213061,
        "artists": [{"name": "Bad Bunny"}],
        "album": {
            "name": "Un Verano Sin Ti",
            "images": [{"width": 300, "height": 300, "url": "https://is5-ssl.mzstatic.com/x/300x300bb.jpg"}],
        },
    }
    assert apple_music_api.as_track({"attributes": {"name": "Bare"}})["album"]["images"] == []


def _apple(status, body=None):
    return Mock(status_code=status, json=Mock(return_value=body), raise_for_status=Mock())


def test_recently_played_reads_two_pages_with_both_tokens():
    pages = [
        _apple(200, {"data": [apple_song("1")], "next": "/v1/me/recent/played/tracks?offset=10"}),
        _apple(200, {"data": [apple_song("2"), {"id": "ra.1", "type": "stations"}], "next": "/v1/more"}),
    ]
    with patch.object(apple_music_api.requests, "get", side_effect=pages) as get:
        songs = apple_music_api.recently_played("user-token", "developer-token")

    assert [s["id"] for s in songs] == ["1", "2"]
    assert get.call_count == 2
    assert get.call_args_list[1].args[0] == f"{apple_music_api.API_URL}/me/recent/played/tracks?offset=10"
    assert get.call_args.kwargs["headers"] == {
        "Authorization": "Bearer developer-token",
        "Music-User-Token": "user-token",
    }


def test_recently_played_stops_at_the_last_page():
    with patch.object(apple_music_api.requests, "get", return_value=_apple(200, {"data": []})) as get:
        assert apple_music_api.recently_played("user-token", "developer-token") == []

    assert get.call_count == 1


@pytest.mark.parametrize("status", [401, 403])
def test_recently_played_raises_refused_when_apple_refuses_the_user_token(status):
    with (
        patch.object(apple_music_api.requests, "get", return_value=_apple(status)),
        pytest.raises(apple_music_api.AppleMusicRefusedError),
    ):
        apple_music_api.recently_played("expired", "developer-token")


# --- the covers (music.album_art) -------------------------------------------------------------------------------------


def track(*sizes, url="https://i.scdn.co/image/{}"):
    return {"name": "A Song", "album": {"name": "An Album", "images": [image(size, url) for size in sizes]}}


def image(size, url="https://i.scdn.co/image/{}"):
    return {"width": size, "height": size, "url": url.format(size)}


@pytest.fixture
def art(store):
    return AlbumArt(store)


@pytest.fixture
def art_logger():
    with patch.object(album_art, "logger") as mock:
        yield mock


@pytest.mark.parametrize("service", ["spotify", "apple_music"])
def test_the_stored_cover_is_the_one_the_renderer_reads(service):
    """The size countdown_shared's store.music.art_image picks, under the key store.keys.album_art makes."""
    url = art_url(PLAYER[service]["currently_playing"])

    assert url == COVERS[service]["url"]
    assert url is not None
    assert art_key(url) == COVERS[service]["key"]


def test_the_key_is_the_sha1_of_the_url_exactly_as_given():
    assert art_key("https://i.scdn.co/image/ab01300") == "v1:art:f0c75b31e316838c7115ebf3205ef753eb4a0353"
    assert re.fullmatch(r"v1:art:[0-9a-f]{40}", art_key(SPOTIFY_URL))


def test_a_cycle_stores_each_playing_tracks_cover_as_raw_bytes(art, binary, image_host):
    art.keep(art_urls(PLAYER))

    for service in ("spotify", "apple_music"):
        key = COVERS[service]["key"]
        assert binary.get(key) == ART  # the file itself: not base64, not JSON
        assert 0 < binary.ttl(key) <= ART_TTL_S
    assert art.fetched == 2


@pytest.mark.parametrize(
    ("sizes", "stored"),
    [((640, 300, 64), 300), ((64, 640, 300), 300), ((300,), 300), ((120, 300), 120), ((64, 32), 64)],
)
def test_the_smallest_image_at_least_120_px_tall_is_stored(sizes, stored):
    assert art_url(track(*sizes)) == f"https://i.scdn.co/image/{stored}"


@pytest.mark.parametrize(
    "playing",
    [
        None,
        PLAYER["spotify"]["queue"][1],  # a local file: no images
        {"name": "An Episode", "type": "episode", "images": [image(640)]},  # a podcast: no album
        {"album": {"images": [{"url": "https://i.scdn.co/image/x"}]}},  # no size
        {"album": None},
        "not a track",
    ],
)
def test_a_track_without_a_cover_has_none_to_store(playing):
    assert art_url(playing) is None


def test_the_covers_shown_are_each_services_playing_tracks_once():
    both_the_same = {"spotify": PLAYER["apple_music"], "apple_music": PLAYER["apple_music"]}

    assert art_urls(PLAYER) == [SPOTIFY_URL, APPLE_URL]
    assert art_urls(both_the_same) == [APPLE_URL]
    assert art_urls({"spotify": {"currently_playing": None, "queue": [track(300)]}}) == []  # not what's next


def test_a_cover_that_lapsed_or_was_evicted_is_fetched_again(art, binary, image_host):
    art.keep([SPOTIFY_URL])
    binary.delete(COVERS["spotify"]["key"])

    art.new_cycle()
    art.keep([SPOTIFY_URL])

    assert len(image_host.calls) == 2
    assert binary.get(COVERS["spotify"]["key"]) == ART


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        ({"status": 404}, "couldn't fetch"),
        ({"body": b"<html>", "content_type": "text/html"}, "isn't an image"),
        ({"body": b"x" * (MAX_ART_BYTES + 1), "content_type": "image/jpeg"}, "is over"),
    ],
)
def test_a_cover_that_cant_be_stored_is_left_out_and_tried_again_next_cycle(  # noqa: PLR0913, PLR0917 -- the fixtures
    art, binary, image_host, art_logger, answer, says
):
    image_host.replace(responses.GET, SPOTIFY_URL, **answer)

    art.keep([SPOTIFY_URL, APPLE_URL])

    assert binary.get(COVERS["spotify"]["key"]) is None
    assert binary.get(COVERS["apple_music"]["key"]) == ART  # the other one's unaffected
    assert says in art_logger.warning.call_args.args[0]
    assert SPOTIFY_URL not in art_logger.warning.call_args.args
    image_host.replace(responses.GET, SPOTIFY_URL, body=ART, content_type="image/jpeg")
    art.new_cycle()
    art.keep([SPOTIFY_URL])
    assert binary.get(COVERS["spotify"]["key"]) == ART


def test_a_host_that_doesnt_answer_is_tried_once_a_cycle(art, binary, image_host, art_logger):
    """So a host that's down costs one timeout a cycle, not one per cover."""
    other = "https://i.scdn.co/image/other300"
    image_host.replace(responses.GET, SPOTIFY_URL, body=requests.ConnectTimeout("timed out"))
    image_host.add(responses.GET, other, body=ART, content_type="image/jpeg")

    art.keep([SPOTIFY_URL, other, APPLE_URL])

    assert [call.request.url for call in image_host.calls] == [SPOTIFY_URL, APPLE_URL]  # not i.scdn.co again
    assert binary.get(art_key(other)) is None
    assert binary.get(COVERS["apple_music"]["key"]) == ART  # another host
    message, unreachable, reason = art_logger.warning.call_args.args
    assert "couldn't reach" in message
    assert unreachable == "i.scdn.co"
    assert reason == "ConnectTimeout"

    art.new_cycle()
    art.keep([other])
    assert binary.get(art_key(other)) == ART


@pytest.mark.parametrize(
    "url",
    [
        "http://i.scdn.co/image/ab01300",
        "file:///etc/hosts",
        "https:///no-host",
        "nonsense",
        "https://[i.scdn.co/image/ab01300",  # urlsplit can't parse it (an unclosed IPv6 bracket)
    ],
)
def test_only_an_https_url_is_fetched(art, binary, image_host, art_logger, url):
    art.keep([url])

    assert len(image_host.calls) == 0
    assert binary.keys("v1:art:*") == []
    art_logger.warning.assert_called_once()
    assert url not in art_logger.warning.call_args.args


def test_a_slow_host_is_given_up_on(art):
    """The timeout is short: a cycle has every device's player to fetch in its minute."""
    with patch.object(art.session, "get", side_effect=requests.ReadTimeout("slow")) as get:
        art.keep([SPOTIFY_URL])

    assert get.call_args.kwargs["timeout"] == album_art.TIMEOUT_S <= 10


def test_redis_down_raises():
    server = fakeredis.FakeServer()
    server.connected = False

    with pytest.raises(redis.exceptions.ConnectionError):
        AlbumArt(fakeredis.FakeRedis(server=server, decode_responses=True)).keep([SPOTIFY_URL])


def test_the_provider_writes_bytes_through_its_decoding_client(store, binary):
    """decode_responses only decodes replies: bytes written through the provider's client are stored as they are."""
    store.set("v1:art:x", ART)

    assert binary.get("v1:art:x") == ART
