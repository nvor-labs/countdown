"""The music provider: what each screen's Spotify and Apple Music are playing, written to the shared Redis store.

Moved here from countdown-server (its broker/providers/music.py), writing the same keys, values and TTLs, so a screen
can't tell which wrote them: the player (`v1:spotify:<device id>`, StoredPlayer), the top lists
(`v1:spotify-top:<device id>`, StoredTop), the playing tracks' covers (`v1:art:<sha1 of the URL>`, album_art.py) and,
while Spotify plays, the pace (`v1:pace:spotify:<device id>`) and a render of the screen (render_jobs.py).

It reads nothing of the broker's database: the broker's internal API (countdown-server's routes/internal/music.py,
through broker.InternalClient) gives it the screens to fetch, a Spotify access token for each (the broker refreshes it;
the refresh token never leaves the broker), and the Apple Music tokens (the broker signs the developer token; the
MusicKit key never leaves it either). It calls Spotify and Apple Music with them itself. Apple Music's recently played
list goes back to the broker, which logs the new plays the top lists are counted from and answers those lists.

The screens are those in `v1:sub:spotify` (Spotify or Apple Music switched on) that the broker lists as targets (Spotify
linked, or Apple Music on). The whole shard is one batch (batch_size), so the targets are asked for once a cycle and
each device's Spotify token once (and once more, forced, if Spotify refuses it). A device whose fetch fails is logged
and skipped; its keys expire if it keeps failing. So is one the internal API can't answer for, and a cycle it can't
list the screens for: what's published stays until it lapses.

It writes its keys itself, rather than returning them for the runner to write (fetch returns nothing): a device's are
several, with their own TTLs (the top lists only where there's nothing better), its covers must be stored before the
player key that shows them, and its render queued after it. Its Spotify and Apple Music values are their services' own
answers, stored as they came (json.dumps), not through a model that would drop what it doesn't know.

While a device's Spotify is playing, its screen shows a progress bar, which needs the position every few seconds. So
the provider's interval_s is then BURST_INTERVAL_S, and a device that's playing is, in the cycles between its minutes:

- asked only for /me/player/currently-playing (its `progress_ms`), which is cheap; the queue, Apple Music and the
  top lists are the minute's, kept from its last full cycle;
- written to the player key with that position (`spotify_playback`), with `v1:pace:spotify:<device id>` set to ask
  for the screen to refresh as fast, and a render of the screen queued, plus one more on the cycle that finds it paused
  or stopped.

A new track in between makes that cycle a full one, so the queue never shows the old track. Otherwise the pace key is
deleted and the minute's tick draws the screen.

The HTTP and Redis calls are synchronous (requests, and a redis.Redis of its own), so each cycle runs in a worker
thread (asyncio.to_thread). Nothing logged has a token, a listening (a track, an artist, a cover's URL), a path or
what a service answered: a failure is logged by its reason (log_format.error_reason), or, for the internal API, by
InternalApiError's own text, which has only the method and the status.
"""

import asyncio
import functools
import json
import logging
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import redis
import requests
from redis.exceptions import RedisError

from countdown_api import keys as store_keys
from countdown_providers.broker import InternalApiError
from countdown_providers.config import Settings
from countdown_providers.music import apple_music_api, render_jobs, spotify_api
from countdown_providers.music.album_art import AlbumArt, art_urls
from countdown_providers.runner import serve
from countdown_shared.core.log_format import configure_logging, error_reason, without_text

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from pydantic import BaseModel

    from countdown_providers.broker import InternalClient

logger = logging.getLogger(__name__)

# What's playing: fetched every minute, as often as the screens are rendered. The queue, Apple Music and the top lists
# are fetched this often at most, however often the provider runs.
INTERVAL_S = 60
# While a device is playing, a cycle runs this often, for the position of its player (see the module docstring). The
# fastest pace the broker allows (countdown-server's services/pace.py's HINT_FLOOR_S).
BURST_INTERVAL_S = 20
# The pace asked of the screen while something plays: as often as the cycles run.
PACE_S = BURST_INTERVAL_S
# The pace key lapses unless the next cycle renews it: three burst cycles, so one missed fetch doesn't slow the screen.
PACE_TTL_S = store_keys.PACE_TTL_S
# A full cycle is due when this much of INTERVAL_S has passed since the last: a little less, so the minute's cycle isn't
# put off for another 20 s because it ran a moment before the last one's tick.
FULL_AFTER_S = INTERVAL_S - 5
# Three missed cycles, then the player is gone and the panel says it's not available. The store contract's.
PLAYER_TTL_S = store_keys.SPOTIFY_TTL_S
# The top lists change slowly: fetched every half hour, and kept for four missed fetches (the store contract's TTL).
TOP_INTERVAL_S = 30 * 60
TOP_TTL_S = store_keys.SPOTIFY_TOP_TTL_S
# What the renderer's top pages show: Spotify's time ranges, and five of each.
TIME_RANGES = ("long_term", "short_term")
TOP_LIMIT = 5
TOP_TYPES = ("tracks", "artists")
# More than a shard ever has: every subscribed device is one batch, so a cycle asks for the targets once.
ONE_BATCH = 1_000_000
# The sync client's timeouts, in seconds, as countdown-server's providers had: a cycle never hangs on Redis.
REDIS_TIMEOUT_S = 5

SPOTIFY = "spotify"
APPLE_MUSIC = "apple_music"

# A 429 (Too Many Requests) is the service's limit for the whole app, not one device's: none of its calls are made
# again until it says (Retry-After, in seconds), or until this long when it doesn't say.
DEFAULT_BACKOFF_S = 60


def player_key(device_id: str) -> str:
    """Return the key of what a device's music services are playing (the store contract's)."""
    return store_keys.spotify(device_id)


def pace_key(device_id: str) -> str:
    """Return the key of the pace the music provider asks for while Spotify plays (the store contract's)."""
    return store_keys.pace(store_keys.SPOTIFY, device_id)


def top_key(device_id: str) -> str:
    """Return the key of a device's top tracks and artists (the store contract's)."""
    return store_keys.spotify_top(device_id)


# The broker's internal API for this provider (countdown-server's broker/routes/internal/music.py).
API_PATH = "/internal/providers/music"
# What the broker answers for a screen whose owner hasn't linked the service (or, for Apple Music, when it has no
# MusicKit key): fetched as "nothing playing". Any other failure skips the screen.
NOT_LINKED = frozenset({"not_linked", "not_configured"})
# The broker's answer when Spotify wouldn't refresh the token (a revoked link): Spotify's failure, not the broker's.
SPOTIFY_UNAVAILABLE = "spotify_unavailable"


@dataclass(frozen=True)
class Wanted:
    """A device whose music area is on, and which of its services can be fetched."""

    device_id: str
    services: tuple[str, ...]


def device_path(device_id: str, route: str) -> str:
    """Return the internal API's path of one of a device's routes."""
    return f"{API_PATH}/devices/{urllib.parse.quote(device_id, safe='')}/{route}"


def not_linked(error: InternalApiError) -> bool:
    """Return whether the broker answered that the service isn't linked, not that there's no such route (an old one)."""
    return error.status == HTTPStatus.NOT_FOUND and error.error in NOT_LINKED


def wanted_devices(client: InternalClient) -> list[Wanted]:
    """Return the devices to fetch, as the broker lists them: Spotify switched on and linked, or Apple Music on.

    Spotify switched on but not linked to the device's owner's account has nothing to fetch. Apple Music switched on
    but not connected is still fetched, as "nothing playing". Raises InternalApiError if the broker can't say.
    """
    targets = client.get_json(f"{API_PATH}/targets").get("targets")
    if not isinstance(targets, list):
        msg = "Internal API: GET answered no targets"
        raise InternalApiError(msg)
    wanted = []
    for target in targets:
        device_id = target.get("device_id") if isinstance(target, dict) else None
        services = target.get("services") if isinstance(target, dict) else None
        if not isinstance(device_id, str) or not isinstance(services, list):
            msg = "Internal API: GET answered a target without a device id or services"
            raise InternalApiError(msg)
        if known := tuple(service for service in services if service in (SPOTIFY, APPLE_MUSIC)):
            wanted.append(Wanted(device_id, known))
    return wanted


class SpotifyRefreshError(Exception):
    """Spotify wouldn't refresh the device's token (the broker's 502): a revoked link, say. Tried again next cycle."""


class SpotifyAccess:
    """A device's Spotify access token for one cycle: asked of the broker once, and again only if Spotify refuses it."""

    def __init__(self, client: InternalClient, device_id: str) -> None:
        """Ask for nothing yet: the first call() does, so a device rate-limited (429) asks for no token."""
        self._client = client
        self._path = device_path(device_id, "spotify-token")
        self._token: str | None = None
        self._asked = False
        self._refreshed = False

    def call[T](self, request: Callable[[str], T]) -> T | None:
        """Return what `request` gets with the token; None when the device's owner hasn't linked Spotify.

        On a 401 from Spotify the broker is asked to refresh the token, once a cycle, and the call is made again with
        the new one. Raises requests.HTTPError for Spotify's other refusals, SpotifyRefreshError if Spotify won't
        refresh the token, and InternalApiError if the broker can't answer.
        """
        if not self._asked:
            self._token = self._ask(force_refresh=False)
            self._asked = True
        if self._token is None:
            return None
        try:
            return request(self._token)
        except requests.HTTPError as error:
            refused = error.response is not None and error.response.status_code == HTTPStatus.UNAUTHORIZED
            if not refused or self._refreshed:
                raise
        self._refreshed = True
        self._token = self._ask(force_refresh=True)
        return None if self._token is None else request(self._token)

    def _ask(self, *, force_refresh: bool) -> str | None:
        try:
            body = self._client.post_json(self._path, {"force_refresh": force_refresh})
        except InternalApiError as error:
            if not_linked(error):
                return None
            if error.status == HTTPStatus.BAD_GATEWAY and error.error == SPOTIFY_UNAVAILABLE:
                msg = "Spotify wouldn't refresh the token"
                raise SpotifyRefreshError(msg) from None
            raise
        token = body.get("access_token")
        if not isinstance(token, str) or not token:
            msg = "Internal API: POST answered no access token"
            raise InternalApiError(msg)
        return token


def nothing_playing() -> dict[str, object]:
    """Return a queue with nothing playing and nothing up next, in the shape of Spotify's /me/player/queue."""
    return {"currently_playing": None, "queue": []}


# How many of the tracks before the last played the screen gets, in place of Spotify's queue.
EARLIER = 5


def spotify_queue(access: SpotifyAccess) -> dict[str, object]:
    """Return the device's Spotify queue, as Spotify's /me/player/queue answers it; nothing playing (204) as such."""
    # get_queue's empty response for a 204 isn't a queue the screen can read; nor is Spotify unlinked in between.
    return access.call(spotify_api.get_queue) or nothing_playing()


def spotify_top(access: SpotifyAccess) -> dict[str, dict[str, object]]:
    """Return the device's Spotify top tracks and artists over each of TIME_RANGES, as Spotify's /me/top answers them.

    Empty lists for a 204, rather than its empty response.
    """
    return {
        time_range: {
            type_: access.call(
                functools.partial(
                    spotify_api.get_users_top_items,
                    type_=type_,
                    params={"time_range": time_range, "limit": str(TOP_LIMIT)},
                )
            )
            or {"items": []}
            for type_ in TOP_TYPES
        }
        for time_range in TIME_RANGES
    }


def empty_top() -> dict[str, dict[str, object]]:
    """Return top lists with nothing in them, in Spotify's /me/top shape: Apple Music not connected."""
    return {time_range: {type_: {"items": []} for type_ in TOP_TYPES} for time_range in TIME_RANGES}


def apple_music_queue(songs: list[dict]) -> dict[str, object]:
    """Return the last played Apple Music track and the ones before it, in the shape of Spotify's queue."""
    if not songs:
        return nothing_playing()
    tracks = [apple_music_api.as_track(song) for song in songs[: 1 + EARLIER]]
    return {"currently_playing": tracks[0], "queue": tracks[1:]}


def apple_music_fetch(client: InternalClient, device_id: str, *, top: bool) -> tuple[dict, dict | None]:
    """Return the device's Apple Music queue, and its top lists if `top` (else None), in Spotify's shapes.

    Apple Music has no now playing or queue, so the queue is the recently played list: read with the tokens the
    broker hands over, and posted back for it to log the new plays, which it counts the top lists from. Nothing
    playing and no top lists when it isn't connected, or Apple refused the token (which the broker then forgets, so
    the settings page asks to connect again). Raises requests.RequestException if Apple can't be reached, and
    InternalApiError if the broker can't answer.
    """
    nothing = nothing_playing(), (empty_top() if top else None)
    token_path = device_path(device_id, "apple-music-token")
    try:
        tokens = client.post_json(token_path, {})
    except InternalApiError as error:
        if not_linked(error):
            return nothing
        raise
    user_token, developer = tokens.get("user_token"), tokens.get("developer_token")
    # Not empty either: only the broker can sign a developer token.
    if not isinstance(user_token, str) or not isinstance(developer, str) or not user_token or not developer:
        msg = "Internal API: POST answered no Apple Music tokens"
        raise InternalApiError(msg)
    try:
        songs = apple_music_api.recently_played(user_token, developer)
    except apple_music_api.AppleMusicRefusedError:
        _forget_apple_music_token(client, token_path)
        return nothing
    try:
        answer = client.post_json(device_path(device_id, "apple-music-plays"), {"songs": songs, "top": top})
    except InternalApiError as error:
        if not_linked(error):  # disconnected in between
            return nothing
        raise
    top_lists = answer.get("top")
    if top and not isinstance(top_lists, dict):
        msg = "Internal API: POST answered no top lists"
        raise InternalApiError(msg)
    return apple_music_queue(songs), (top_lists if top else None)


def _forget_apple_music_token(client: InternalClient, token_path: str) -> None:
    try:
        client.delete(token_path)
    except InternalApiError as error:
        if not not_linked(error):  # already forgotten
            raise


def spotify_playback(access: SpotifyAccess) -> dict[str, Any]:
    """Return the device's Spotify player as /me/player/currently-playing answers; {} for nothing playing (204)."""
    return access.call(spotify_api.get_currently_playing) or {}


def playback_part(answer: dict, fetched_at: datetime) -> dict | None:
    """Return the stored `spotify_playback` for Spotify's currently-playing `answer`; None unless it shows a track.

    An episode (the answer has no `item` without asking for them) or an ad has no position worth a bar.
    """
    item = answer.get("item")
    progress = answer.get("progress_ms")
    if not isinstance(item, dict) or not isinstance(progress, int):
        return None
    return {
        "fetched_at": fetched_at.isoformat(),
        "is_playing": bool(answer.get("is_playing")),
        "progress_ms": max(progress, 0),
        "track_id": item.get("id"),
    }


def stored(fetched_at: datetime, parts: dict[str, dict]) -> str:
    """Return the stored JSON: when it was fetched, and each service's part (null if not fetched)."""
    return json.dumps({"fetched_at": fetched_at.isoformat(), **{s: parts.get(s) for s in (SPOTIFY, APPLE_MUSIC)}})


def stored_player(fetched_at: datetime, parts: dict[str, dict], playback: dict | None) -> str:
    """Return the player key's JSON: `stored`, and Spotify's position (null when it shows no track)."""
    return json.dumps({**json.loads(stored(fetched_at, parts)), "spotify_playback": playback})


def track_id(answer: dict) -> str | None:
    """Return the id of the track in Spotify's currently-playing `answer`, if it has one."""
    item = answer.get("item")
    return item.get("id") if isinstance(item, dict) else None


def current_track(parts: dict[str, dict]) -> str | None:
    """Return the id of the track Spotify's queue in `parts` says is playing, if any."""
    playing = (parts.get(SPOTIFY) or {}).get("currently_playing")
    return playing.get("id") if isinstance(playing, dict) else None


@dataclass
class FullCycle:
    """A device's last full cycle: when, for which services, and what it fetched (kept for the cycles in between)."""

    at: float
    services: tuple[str, ...]
    parts: dict[str, dict]
    fetched_at: datetime


@dataclass
class TopFetched:
    """When a device's top lists were last fetched in full, and for which services."""

    at: float
    services: tuple[str, ...] = field(default=())


def retry_after(error: Exception) -> int | None:
    """Return how many seconds to wait if `error` is a 429 (its Retry-After, else DEFAULT_BACKOFF_S); None otherwise."""
    response = getattr(error, "response", None) if isinstance(error, requests.HTTPError) else None
    if response is None or response.status_code != HTTPStatus.TOO_MANY_REQUESTS:
        return None
    header = (response.headers or {}).get("Retry-After", "")
    return max(int(header), 1) if str(header).isdigit() else DEFAULT_BACKOFF_S


class MusicProvider:
    """Fetches every wanted device's music each cycle, faster while one of them is playing Spotify."""

    name = store_keys.SPOTIFY
    ttl_s = PLAYER_TTL_S
    batch_size = ONE_BATCH

    def __init__(
        self,
        client: InternalClient,
        store: redis.Redis,
        *,
        clock: Callable[[], float] = time.time,
        images: requests.Session | None = None,
    ) -> None:
        """Ask the broker through `client` (this provider's own) and write to `store`, a synchronous client.

        `clock` gives the time in epoch seconds (for the tests); `images` fetches the covers.
        """
        self.client = client
        self.store = store
        self.clock = clock
        self.art = AlbumArt(store, images)
        # How many keys the last cycle wrote (not counting the covers), for its log line and the tests.
        self.written = 0
        self._top_fetched: dict[str, TopFetched] = {}
        self._full: dict[str, FullCycle] = {}
        # The devices whose last cycle found Spotify playing. A device whose fetch fails stays as it was, so one
        # hiccup doesn't slow the screen in the middle of a track.
        self._playing: set[str] = set()
        # Service -> when it may be called again, after it answered 429.
        self._backoff_until: dict[str, float] = {}
        # When the last cycle ran: the runner doesn't run one while nothing is subscribed, so a burst left from before
        # then would never end.
        self._cycled_at = float("-inf")

    @property
    def interval_s(self) -> float:
        """Return BURST_INTERVAL_S while any device's Spotify is playing, else INTERVAL_S. The runner asks each wait."""
        bursting = self._playing and self.clock() - self._cycled_at < INTERVAL_S
        return BURST_INTERVAL_S if bursting else INTERVAL_S

    def output_key(self, item_id: str) -> str:
        """Return the player key: what the provider writes for each device (itself; see the module docstring)."""
        return player_key(item_id)

    async def fetch(self, ids: list[str]) -> Mapping[str, BaseModel]:
        """Fetch and write the devices among `ids` that the broker lists; return nothing for the runner to write.

        Raises RedisError if Redis can't be written, which ends the cycle (the runner logs it); a failing device only
        loses its own keys.
        """
        self.written = await asyncio.to_thread(self.run_cycle, ids)
        return {}

    def run_cycle(self, ids: list[str]) -> int:
        """Fetch every wanted device among `ids` and write what came back; return how many of their keys were written.

        Not counting the covers. When the broker can't list the devices, the cycle writes nothing, and what's
        published stays (as does what this provider remembers of each device) until the next tick.
        """
        self._cycled_at = self.clock()
        self.art.new_cycle()
        try:
            targets = wanted_devices(self.client)
        except InternalApiError as e:
            # Its message has only the method and the status.
            logger.warning("Music: couldn't list the devices (%s); trying again next tick", e)
            return 0
        # Only the subscribed ones (this shard's of `v1:sub:spotify`).
        asked = set(ids)
        wanted = [want for want in targets if want.device_id in asked]
        # Forget the devices no longer wanted, so one switched back on gets its top lists at once.
        wanted_ids = {w.device_id for w in wanted}
        self._top_fetched = {d: last for d, last in self._top_fetched.items() if d in wanted_ids}
        self._full = {d: last for d, last in self._full.items() if d in wanted_ids}
        self._playing &= wanted_ids
        written = 0
        for want in wanted:
            try:
                written += self._fetch_device(want)
            except InternalApiError as e:
                # Nothing of the device's is written or deleted: its keys stay until they lapse.
                logger.warning("Music: skipping device %s this cycle: %s", want.device_id, e)
        logger.debug("Music: wrote %d keys for %d devices, and %d new covers", written, len(wanted), self.art.fetched)
        return written

    def _top_due(self, want: Wanted, now: float) -> bool:
        last = self._top_fetched.get(want.device_id)
        return last is None or last.services != want.services or now - last.at >= TOP_INTERVAL_S

    def _fetch_device(self, want: Wanted) -> int:
        """Fetch one device's services and write its keys; return how many were written.

        A full cycle fetches everything (the queue, Apple Music, the top lists when due) and is due every INTERVAL_S,
        or when the track changes. A cycle in between, while Spotify plays, fetches only its position. Raises
        InternalApiError, having written nothing, if the broker can't answer for the device.
        """
        now = self.clock()
        access = SpotifyAccess(self.client, want.device_id)
        answer: dict | None = None
        if SPOTIFY in want.services:
            answer = self._fetch(functools.partial(spotify_playback, access), want.device_id, SPOTIFY, "position", now)
        answered_at = datetime.fromtimestamp(self.clock(), UTC)
        last = self._full.get(want.device_id)
        if last is not None and last.services == want.services and now - last.at < FULL_AFTER_S:
            if answer is None:
                # No position to add (not asked for, or the fetch failed, logged): the last cycle's keys stay.
                return 0
            # The queue shows the track it was fetched at: a new one (or none) needs it again.
            if track_id(answer) == current_track(last.parts):
                return self._write_position(want, last, answer, answered_at)
        return self._fetch_full(want, access, now, answer, answered_at)

    def _write_position(self, want: Wanted, last: FullCycle, answer: dict, answered_at: datetime) -> int:
        """Rewrite the player key with Spotify's new position and the last full cycle's data; return 1."""
        playback = playback_part(answer, answered_at)
        playing = bool(playback and playback["is_playing"])
        with self.store.pipeline(transaction=False) as pipe:
            pipe.set(player_key(want.device_id), stored_player(last.fetched_at, last.parts, playback), ex=PLAYER_TTL_S)
            self._write_pace(pipe, want.device_id, playing=playing)
            pipe.execute()
        self._queue_render_if_bursting(want.device_id, playing=playing)
        return 1

    def _fetch_full(
        self, want: Wanted, access: SpotifyAccess, now: float, answer: dict | None, answered_at: datetime
    ) -> int:
        """Fetch all of one device's services (and the top lists when due) and write its keys; return how many."""
        fetched_at = datetime.fromtimestamp(now, UTC)
        top_due = self._top_due(want, now)
        player, top = self._fetch_services(want, access, now, top_due=top_due)
        top_complete = set(top) == set(want.services)
        if not player and not top:
            return 0
        playback = None if answer is None else playback_part(answer, answered_at)
        playing = bool(playback and playback["is_playing"])
        if player:
            # Before the player key, so a renderer never reads a track whose cover isn't stored yet.
            self._keep_art(want.device_id, player)
        with self.store.pipeline(transaction=False) as pipe:
            if player:
                pipe.set(player_key(want.device_id), stored_player(fetched_at, player, playback), ex=PLAYER_TTL_S)
                if answer is not None:
                    self._write_pace(pipe, want.device_id, playing=playing)
            if top:
                # Missing a service: written only if there's nothing there, as an older full copy is better. The
                # next cycle tries again.
                pipe.set(top_key(want.device_id), stored(fetched_at, top), ex=TOP_TTL_S, nx=not top_complete)
            pipe.execute()
        if player:
            self._full[want.device_id] = FullCycle(now, want.services, player, fetched_at)
        if top_due and top_complete:
            self._top_fetched[want.device_id] = TopFetched(now, want.services)
        if player and answer is not None:
            self._queue_render_if_bursting(want.device_id, playing=playing)
        return bool(player) + bool(top)

    def _fetch_services(
        self, want: Wanted, access: SpotifyAccess, now: float, *, top_due: bool
    ) -> tuple[dict[str, dict], dict[str, dict]]:
        """Return the device's player parts, and its top lists if `top_due`, of the services that could be fetched."""
        player: dict[str, dict] = {}
        top: dict[str, dict] = {}
        if SPOTIFY in want.services:
            spotify_part = self._fetch(functools.partial(spotify_queue, access), want.device_id, SPOTIFY, "player", now)
            # Without it, its top lists would fail the same way (each call asks for the token Spotify wouldn't renew).
            if spotify_part is not None:
                player[SPOTIFY] = spotify_part
                fetch_top = functools.partial(spotify_top, access)
                if top_due and (top_part := self._fetch(fetch_top, want.device_id, SPOTIFY, "top", now)):
                    top[SPOTIFY] = top_part
        if APPLE_MUSIC in want.services:
            # One fetch for both: the top lists come back with the plays the broker logs.
            fetch_apple = functools.partial(apple_music_fetch, self.client, want.device_id, top=top_due)
            if (apple := self._fetch(fetch_apple, want.device_id, APPLE_MUSIC, "player", now)) is not None:
                player[APPLE_MUSIC], apple_top = apple
                if apple_top is not None:
                    top[APPLE_MUSIC] = apple_top
        return player, top

    def _queue_render_if_bursting(self, device_id: str, *, playing: bool) -> None:
        """Record whether the device is playing, and queue a render of its screen if it is or just stopped.

        After the write, so the render reads the new position. Never raises: the tick draws the screen anyway.
        """
        bursting = playing or device_id in self._playing
        (self._playing.add if playing else self._playing.discard)(device_id)
        if bursting:
            render_jobs.enqueue(self.store, [device_id])

    @staticmethod
    def _write_pace(pipe: redis.client.Pipeline, device_id: str, *, playing: bool) -> None:
        """Queue the pace key: set while Spotify plays (the screen follows it), else deleted."""
        key = pace_key(device_id)
        if playing:
            pipe.set(key, PACE_S, ex=PACE_TTL_S)
        else:
            pipe.delete(key)

    def _keep_art(self, device_id: str, player: dict[str, dict]) -> None:
        """Store (or keep) the covers the device's player shows; a cover that fails only goes without.

        Raises RedisError if Redis can't be written, as the player key couldn't be either.
        """
        try:
            self.art.keep(art_urls(player))
        except RedisError:
            raise
        except Exception as e:
            # Never worth the player key: the renderer draws the page without a cover.
            logger.error(  # noqa: TRY400 -- the traceback is there, without the text (see the module docstring)
                "Music: couldn't store device %s's covers: %s", device_id, error_reason(e), exc_info=without_text(e)
            )

    def _fetch[T](self, fetcher: Callable[[], T], device_id: str, service: str, part: str, now: float) -> T | None:
        """Return what `fetcher` gets for the device, or None (logged) if it raises or `service` is backing off.

        Raises InternalApiError, which ends the device's cycle: the broker failing isn't the service's failure.
        """
        if now < self._backoff_until.get(service, 0):
            logger.debug("Music: skipping device %s's %s %s, rate-limited", device_id, service, part)
            return None
        try:
            return fetcher()
        except InternalApiError:
            raise
        except Exception as e:
            if (wait := retry_after(e)) is not None:
                self._backoff_until[service] = now + wait
                logger.warning("Music: %s is rate-limiting the app (429); calling it again in %ds", service, wait)
            else:
                logger.error(  # noqa: TRY400 -- the traceback is there, without the text (see the module docstring)
                    "Music: couldn't fetch device %s's %s %s: %s",
                    device_id,
                    service,
                    part,
                    error_reason(e),
                    exc_info=without_text(e),
                )
            return None


def sync_redis(settings: Settings) -> redis.Redis:
    """Return a synchronous client for the store, from the same settings as the runner's (REDIS_URL, REDIS_PASSWORD).

    It connects on first use, so this never fails for an unreachable Redis.
    """
    options: dict[str, Any] = {
        "decode_responses": True,
        "socket_timeout": REDIS_TIMEOUT_S,
        "socket_connect_timeout": REDIS_TIMEOUT_S,
    }
    # Only pass the password if there is one: password=None would override one in the URL.
    if settings.redis_password:
        options["password"] = settings.redis_password
    return redis.Redis.from_url(settings.redis_url, **options)


def main() -> None:
    """Run the `countdown-provider-music` console script."""
    configure_logging()
    settings = Settings.from_env()
    client = settings.broker()
    if not client.has_token:
        # It still starts (the image's smoke test runs every provider without one); every cycle then says why it
        # wrote nothing.
        logger.warning("No INTERNAL_API_TOKEN: the broker can't be asked for the screens, so no music is written")
    store = sync_redis(settings)
    try:
        asyncio.run(serve(MusicProvider(client, store), settings))
    finally:
        store.close()


if __name__ == "__main__":
    main()
