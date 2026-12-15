"""The music provider: what each screen's Spotify is playing, written to the shared Redis store.

Moved here from countdown-server (its broker/providers/music.py), writing the same keys, values and TTLs, so a screen
can't tell which wrote them: the player (`v1:spotify:<device id>`, StoredPlayer), the top lists
(`v1:spotify-top:<device id>`, StoredTop), the playing tracks' covers (`v1:art:<sha1 of the URL>`, album_art.py) and,
while Spotify plays, the pace (`v1:pace:spotify:<device id>`) and a render of the screen (store.render_queue's
enqueue_pooled).

It reads nothing of the broker's database: the broker's internal API (countdown-server's routes/internal/music.py,
through broker.InternalClient) gives it the screens to fetch and a Spotify access token for each (the broker refreshes
it; the refresh token never leaves the broker). It calls Spotify with them itself.

The screens are those in `v1:sub:spotify` (Spotify switched on) that the broker lists as targets (Spotify linked). The
whole shard is one batch (batch_size), so the targets are asked for once a cycle and each device's Spotify token once
(and once more, forced, if Spotify refuses it). A device whose fetch fails is logged and skipped; its keys expire if it
keeps failing. So is one the internal API can't answer for, and a cycle it can't list the screens for: what's
published stays until it lapses.

It writes its keys itself, rather than returning them for the runner to write (fetch returns nothing): a device's are
several, with their own TTLs, its covers must be stored before the player key that shows them, and its render queued
after it. Its values are Spotify's own answers, stored as they came (json.dumps), not through a model that would drop
what it doesn't know.

While a device's Spotify is playing, its screen shows a progress bar, which needs the position every few seconds. So
the provider's interval_s is then BURST_INTERVAL_S, and a device that's playing is, in the cycles between its minutes:

- asked only for /me/player/currently-playing (its `progress_ms`), which is cheap; the queue and the top lists are
  the minute's, kept from its last full cycle;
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
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import requests
from redis.exceptions import RedisError

from countdown_api import keys as store_keys
from countdown_providers.broker import InternalApiError
from countdown_providers.config import Settings
from countdown_providers.music import spotify_api
from countdown_providers.music.album_art import AlbumArt, art_urls
from countdown_providers.runner import serve
from countdown_shared.core.log_format import configure_logging, error_reason, without_text
from countdown_shared.store import render_queue

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    import redis
    from pydantic import BaseModel

    from countdown_providers.broker import InternalClient

logger = logging.getLogger(__name__)

# What's playing: fetched every minute, as often as the screens are rendered. The queue and the top lists are fetched
# this often at most, however often the provider runs.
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

# The service the broker's targets name, and the part of the stored values that is Spotify's.
SPOTIFY = "spotify"

# A 429 (Too Many Requests) is Spotify's limit for the whole app, not one device's: none of its calls are made again
# until it says (Retry-After, in seconds), or until this long when it doesn't say.
DEFAULT_BACKOFF_S = 60


def player_key(device_id: str) -> str:
    """Return the key of what a device's Spotify is playing (the store contract's)."""
    return store_keys.spotify(device_id)


def pace_key(device_id: str) -> str:
    """Return the key of the pace the music provider asks for while Spotify plays (the store contract's)."""
    return store_keys.pace(store_keys.SPOTIFY, device_id)


def top_key(device_id: str) -> str:
    """Return the key of a device's top tracks and artists (the store contract's)."""
    return store_keys.spotify_top(device_id)


# The broker's internal API for this provider (countdown-server's broker/routes/internal/music.py).
API_PATH = "/internal/providers/music"
# What the broker answers for a screen whose owner hasn't linked Spotify (or when it isn't set up for it): fetched as
# "nothing playing". Any other failure skips the screen.
NOT_LINKED = frozenset({"not_linked", "not_configured"})
# The broker's answer when Spotify wouldn't refresh the token (a revoked link): Spotify's failure, not the broker's.
SPOTIFY_UNAVAILABLE = "spotify_unavailable"


def device_path(device_id: str, route: str) -> str:
    """Return the internal API's path of one of a device's routes."""
    return f"{API_PATH}/devices/{urllib.parse.quote(device_id, safe='')}/{route}"


def not_linked(error: InternalApiError) -> bool:
    """Return whether the broker answered that the service isn't linked, not that there's no such route (an old one)."""
    return error.status == HTTPStatus.NOT_FOUND and error.error in NOT_LINKED


def wanted_devices(client: InternalClient) -> list[str]:
    """Return the ids of the devices to fetch, as the broker lists them: Spotify switched on and linked.

    Spotify switched on but not linked to the device's owner's account has nothing to fetch. A target's `services` is
    always ["spotify"]; one without it (an older broker may list other services) is left out, and any other service
    listed is ignored. Raises InternalApiError if the broker can't say.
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
        if SPOTIFY in services:
            wanted.append(device_id)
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


def stored(fetched_at: datetime, part: dict) -> str:
    """Return the stored JSON: when it was fetched, and Spotify's part."""
    return json.dumps({"fetched_at": fetched_at.isoformat(), SPOTIFY: part})


def stored_player(fetched_at: datetime, queue: dict, playback: dict | None) -> str:
    """Return the player key's JSON: `stored`, and Spotify's position (null when it shows no track)."""
    return json.dumps({**json.loads(stored(fetched_at, queue)), "spotify_playback": playback})


def track_id(answer: dict) -> str | None:
    """Return the id of the track in Spotify's currently-playing `answer`, if it has one."""
    item = answer.get("item")
    return item.get("id") if isinstance(item, dict) else None


def current_track(queue: dict) -> str | None:
    """Return the id of the track Spotify's `queue` says is playing, if any."""
    playing = queue.get("currently_playing")
    return playing.get("id") if isinstance(playing, dict) else None


@dataclass
class FullCycle:
    """A device's last full cycle: when, and the queue it fetched (kept for the cycles in between)."""

    at: float
    queue: dict
    fetched_at: datetime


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
        # When each device's top lists were last fetched.
        self._top_fetched: dict[str, float] = {}
        self._full: dict[str, FullCycle] = {}
        # The devices whose last cycle found Spotify playing. A device whose fetch fails stays as it was, so one
        # hiccup doesn't slow the screen in the middle of a track.
        self._playing: set[str] = set()
        # When Spotify may be called again, after it answered 429.
        self._backoff_until = float("-inf")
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
        wanted = [device_id for device_id in targets if device_id in asked]
        # Forget the devices no longer wanted, so one switched back on gets its top lists at once.
        wanted_ids = set(wanted)
        self._top_fetched = {d: last for d, last in self._top_fetched.items() if d in wanted_ids}
        self._full = {d: last for d, last in self._full.items() if d in wanted_ids}
        self._playing &= wanted_ids
        written = 0
        for device_id in wanted:
            try:
                written += self._fetch_device(device_id)
            except InternalApiError as e:
                # Nothing of the device's is written or deleted: its keys stay until they lapse.
                logger.warning("Music: skipping device %s this cycle: %s", device_id, e)
        logger.debug("Music: wrote %d keys for %d devices, and %d new covers", written, len(wanted), self.art.fetched)
        return written

    def _top_due(self, device_id: str, now: float) -> bool:
        last = self._top_fetched.get(device_id)
        return last is None or now - last >= TOP_INTERVAL_S

    def _fetch_device(self, device_id: str) -> int:
        """Fetch one device's Spotify and write its keys; return how many were written.

        A full cycle fetches everything (the queue, the top lists when due) and is due every INTERVAL_S, or when the
        track changes. A cycle in between, while Spotify plays, fetches only its position. Raises InternalApiError,
        having written nothing, if the broker can't answer for the device.
        """
        now = self.clock()
        access = SpotifyAccess(self.client, device_id)
        answer = self._fetch(functools.partial(spotify_playback, access), device_id, "position", now)
        answered_at = datetime.fromtimestamp(self.clock(), UTC)
        last = self._full.get(device_id)
        if last is not None and now - last.at < FULL_AFTER_S:
            if answer is None:
                # No position to add (the fetch failed, logged): the last cycle's keys stay.
                return 0
            # The queue shows the track it was fetched at: a new one (or none) needs it again.
            if track_id(answer) == current_track(last.queue):
                return self._write_position(device_id, last, answer, answered_at)
        return self._fetch_full(device_id, access, now, answer, answered_at)

    def _write_position(self, device_id: str, last: FullCycle, answer: dict, answered_at: datetime) -> int:
        """Rewrite the player key with Spotify's new position and the last full cycle's data; return 1."""
        playback = playback_part(answer, answered_at)
        playing = bool(playback and playback["is_playing"])
        with self.store.pipeline(transaction=False) as pipe:
            pipe.set(player_key(device_id), stored_player(last.fetched_at, last.queue, playback), ex=PLAYER_TTL_S)
            self._write_pace(pipe, device_id, playing=playing)
            pipe.execute()
        self._queue_render_if_bursting(device_id, playing=playing)
        return 1

    def _fetch_full(
        self, device_id: str, access: SpotifyAccess, now: float, answer: dict | None, answered_at: datetime
    ) -> int:
        """Fetch the device's queue (and its top lists when due) and write its keys; return how many."""
        fetched_at = datetime.fromtimestamp(now, UTC)
        top_due = self._top_due(device_id, now)
        queue = self._fetch(functools.partial(spotify_queue, access), device_id, "player", now)
        # Without the queue, the top lists would fail the same way (each call asks for the token Spotify wouldn't
        # renew).
        top = None
        if queue is not None and top_due:
            top = self._fetch(functools.partial(spotify_top, access), device_id, "top", now)
        if queue is None:
            return 0
        playback = None if answer is None else playback_part(answer, answered_at)
        playing = bool(playback and playback["is_playing"])
        # Before the player key, so a renderer never reads a track whose cover isn't stored yet.
        self._keep_art(device_id, queue)
        with self.store.pipeline(transaction=False) as pipe:
            pipe.set(player_key(device_id), stored_player(fetched_at, queue, playback), ex=PLAYER_TTL_S)
            if answer is not None:
                self._write_pace(pipe, device_id, playing=playing)
            if top:
                pipe.set(top_key(device_id), stored(fetched_at, top), ex=TOP_TTL_S)
            pipe.execute()
        self._full[device_id] = FullCycle(now, queue, fetched_at)
        if top:
            self._top_fetched[device_id] = now
        if answer is not None:
            self._queue_render_if_bursting(device_id, playing=playing)
        return 1 + bool(top)

    def _queue_render_if_bursting(self, device_id: str, *, playing: bool) -> None:
        """Record whether the device is playing, and queue a render of its screen if it is or just stopped.

        After the write, so the render reads the new position. Never raises: the tick draws the screen anyway.
        """
        bursting = playing or device_id in self._playing
        (self._playing.add if playing else self._playing.discard)(device_id)
        if bursting:
            render_queue.enqueue_pooled(self.store, [device_id])

    @staticmethod
    def _write_pace(pipe: redis.client.Pipeline, device_id: str, *, playing: bool) -> None:
        """Queue the pace key: set while Spotify plays (the screen follows it), else deleted."""
        key = pace_key(device_id)
        if playing:
            pipe.set(key, PACE_S, ex=PACE_TTL_S)
        else:
            pipe.delete(key)

    def _keep_art(self, device_id: str, queue: dict) -> None:
        """Store (or keep) the cover the device's player shows; a cover that fails only goes without.

        Raises RedisError if Redis can't be written, as the player key couldn't be either.
        """
        try:
            self.art.keep(art_urls(queue))
        except RedisError:
            raise
        except Exception as e:
            # Never worth the player key: the renderer draws the page without a cover.
            logger.error(  # noqa: TRY400 -- the traceback is there, without the text (see the module docstring)
                "Music: couldn't store device %s's covers: %s", device_id, error_reason(e), exc_info=without_text(e)
            )

    def _fetch[T](self, fetcher: Callable[[], T], device_id: str, part: str, now: float) -> T | None:
        """Return what `fetcher` gets from Spotify for the device; None (logged) if it raises or Spotify is backing off.

        Raises InternalApiError, which ends the device's cycle: the broker failing isn't Spotify's failure.
        """
        if now < self._backoff_until:
            logger.debug("Music: skipping device %s's %s %s, rate-limited", device_id, SPOTIFY, part)
            return None
        try:
            return fetcher()
        except InternalApiError:
            raise
        except Exception as e:
            if (wait := retry_after(e)) is not None:
                self._backoff_until = now + wait
                logger.warning("Music: %s is rate-limiting the app (429); calling it again in %ds", SPOTIFY, wait)
            else:
                logger.error(  # noqa: TRY400 -- the traceback is there, without the text (see the module docstring)
                    "Music: couldn't fetch device %s's %s %s: %s",
                    device_id,
                    SPOTIFY,
                    part,
                    error_reason(e),
                    exc_info=without_text(e),
                )
            return None


def main() -> None:
    """Run the `countdown-provider-music` console script."""
    configure_logging()
    settings = Settings.from_env()
    client = settings.broker()
    if not client.has_token:
        # It still starts (the image's smoke test runs every provider without one); every cycle then says why it
        # wrote nothing.
        logger.warning("No INTERNAL_API_TOKEN: the broker can't be asked for the screens, so no music is written")
    store = settings.sync_redis()
    try:
        asyncio.run(serve(MusicProvider(client, store), settings))
    finally:
        store.close()


if __name__ == "__main__":
    main()
