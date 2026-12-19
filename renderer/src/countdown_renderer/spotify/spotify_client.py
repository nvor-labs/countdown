"""The Spotify area's client: it rotates between what's playing and the listener's top tracks and artists.

They're read from the store, from what the music provider wrote there (countdown_shared.store.music) with the broker's
own tokens, so this renderer never calls Spotify or the broker for them. The playing track's cover too: the provider
stores the image (keys.album_art), so the renderer never calls Spotify's image hosts either.
"""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from redis.exceptions import RedisError

from countdown_renderer import rotation
from countdown_renderer.abstract_client import AbstractClient
from countdown_renderer.spotify.spotify_panel import SpotifyPanel
from countdown_renderer.spotify.spotify_top_panel import SpotifyTopPanel
from countdown_renderer.style import panel_style
from countdown_shared.i18n import N_
from countdown_shared.store import keys, reader
from countdown_shared.store.music import StoredPlayer, StoredTop, art_image

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from countdown_api.models import EpaperConfig
    from countdown_renderer.panel import Panel
    from countdown_renderer.style import Style
    from countdown_shared.spotify.models import Album

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MusicSettings:
    """What the Spotify area is built with: whether the config switches it on, and the style to draw it in."""

    spotify: bool
    style: Style = "hero"

    @classmethod
    def from_config(cls, config: EpaperConfig) -> MusicSettings:
        """Take the switch from the broker's config, and its style."""
        return cls(spotify=config.spotify.enabled, style=panel_style(config))

    @property
    def enabled(self) -> bool:
        """Whether Spotify is on, and so the area shown."""
        return self.spotify


@dataclass(frozen=True)
class TopPeriod:
    """One of the top pages the Spotify area visits: its lists over Spotify's time range, and the period it shows as.

    A page with nothing to show gives way to the next one.
    """

    time_range: str
    period: str


PERIODS = (("long_term", N_("12 months")), ("short_term", N_("4 weeks")))

# While a track is playing, the top lists are the less interesting page: they are shown for this long (the last of the
# 20 s the burst renders come at) once every TOP_EVERY_S, one list each time in turn, instead of for a minute at a
# time every other minute.
TOP_WHILE_PLAYING_S = 20
TOP_EVERY_S = 240
# While nothing is playing the area is folded away (see SpotifyClient.is_idle), and the top lists only visit: for this
# long once every TOP_WHEN_IDLE_EVERY_S, one page each time in turn. Each visit changes the screen's layout, and back.
TOP_WHEN_IDLE_S = 60
TOP_WHEN_IDLE_EVERY_S = 1800


# The top pages, in the turn they visit in.
TOP_PERIODS = tuple(TopPeriod(time_range, period) for time_range, period in PERIODS)


class NoStoredMusicError(reader.NoStoredDataError):
    """The store has nothing of the device's Spotify: the music provider is down, or hasn't got to it yet.

    Raised so the panel says it's not available, rather than show what was playing before the key expired.
    """


class SpotifyClient(AbstractClient[MusicSettings]):
    """Now playing and top tracks/artists from Spotify, read from the store.

    The music provider calls Spotify with the broker's tokens, so this renderer never holds a token; it reads the keys
    of the screen `device_id`.
    """

    panel_title = N_("Spotify")
    panel_logo = "spotify_logo.png"

    def __init__(self, device_id: str, config: MusicSettings) -> None:
        """`device_id`: this screen, whose keys it reads; `config`: the switch and the style.

        Raises without a store.
        """
        super().__init__(device_id, config)
        self.store = reader.require_store()
        # The covers are image files, which the store's own client can't hand back (it decodes values as text).
        self.art_store = reader.binary_store()
        # What each key held, read once a render: by is_idle first, then by the poll, which drops them as it ends.
        self._read: dict[str, StoredPlayer | StoredTop | None] = {}

    def _initialise(self) -> None:
        pass

    @property
    def style(self) -> Style:
        """The configured style."""
        return self.config.style

    def _update(self) -> Panel:
        """While Spotify is playing, the player, with a short visit from a top list now and then (see TOP_EVERY_S).

        Otherwise the area is folded away (is_idle), but for a visit now and then (TOP_WHEN_IDLE_EVERY_S): this
        visit's page, or the one after if it has nothing to show.
        """
        try:
            if self._is_playing():
                visit = self._top_visit(rotation.now())
                if visit and (panel := self.update_top(visit)):
                    return panel
                if panel := self.update_player():
                    return panel
            return self._idle_visit() or self.message_panel(N_("Nothing playing on:"))
        finally:
            self._read.clear()

    def is_idle(self) -> bool:
        """Whether the area is folded away now: nothing is playing, and no page is visiting with something to show.

        So the layout gives its room to the notices and the stops (ApiRegistry.available). With nothing in the store
        (the provider is down) it's folded too, rather than saying so. With a key it can't read, it isn't: the area
        stays, for its poll to fail and say it could not connect, and the rest of the screen is drawn as ever.
        """
        try:
            if self._is_playing():
                return False
            if rotation.now().timestamp() % TOP_WHEN_IDLE_EVERY_S >= TOP_WHEN_IDLE_S:
                return True
            return self._idle_visit() is None
        except NoStoredMusicError:
            return True
        except ValueError:  # pydantic's ValidationError: a value that isn't the model
            return False

    def _idle_visit(self) -> Panel | None:
        """Return the top page visiting while nothing plays, else the one after if it has nothing; None if neither has.

        The top pages visit in turn, a new one each TOP_WHEN_IDLE_EVERY_S.
        """
        first = int(rotation.now().timestamp() // TOP_WHEN_IDLE_EVERY_S) % len(TOP_PERIODS)
        for offset in range(2):
            if panel := self.update_top(TOP_PERIODS[(first + offset) % len(TOP_PERIODS)]):
                return panel
        return None

    def _is_playing(self) -> bool:
        """Whether Spotify is playing a track right now, by the position the provider last read (Playback)."""
        try:
            stored = self._read_store(StoredPlayer, keys.spotify)
        except NoStoredMusicError:
            return False
        track = stored.spotify.currently_playing if stored.spotify else None
        return (
            track is not None
            and stored.spotify_playback is not None
            and stored.spotify_playback.is_playing_now(track, rotation.now())
        )

    def _top_visit(self, at: datetime) -> TopPeriod | None:
        """Return the top page to visit at `at` while playing, or None to stay on the player.

        The last TOP_WHILE_PLAYING_S of every TOP_EVERY_S, each time the next of the top pages.
        """
        seconds = at.timestamp()
        if seconds % TOP_EVERY_S < TOP_EVERY_S - TOP_WHILE_PLAYING_S:
            return None
        return TOP_PERIODS[int(seconds // TOP_EVERY_S) % len(TOP_PERIODS)]

    def update_player(self) -> Panel | None:
        """What's playing on Spotify, with what's next; None if nothing is.

        With where the player was in the track (the panel draws a progress bar from it if it is the playing track's).
        Raises NoStoredMusicError if the store has no queue (the provider couldn't fetch it).
        """
        stored = self._read_store(StoredPlayer, keys.spotify)
        queue = stored.spotify
        if queue is None:
            msg = "No Spotify queue in the store"
            raise NoStoredMusicError(msg)
        if queue.currently_playing is None:
            return None
        return SpotifyPanel(
            queue,
            self.style,
            art=self._read_art(queue.currently_playing.album),
            playback=stored.spotify_playback,
        )

    def _read_art(self, album: Album) -> bytes | None:
        """Return the album's cover from the store, the image file's bytes; None if there's none to draw.

        None for a track with no cover (a local file), and for a cover the store hasn't got (the provider couldn't
        fetch it, or Redis evicted it) or couldn't hand over: the page is then drawn without one, not left undrawn.
        """
        image = art_image(album)
        if image is None or self.art_store is None:
            return None
        key = keys.album_art(image.url)
        try:
            art = self.art_store.get(key)
        except RedisError as e:
            logger.warning("Couldn't read the cover %s from the store (%s); drawing the player without it", key, e)
            return None
        if art is None:
            logger.info("No cover in the store under %s; drawing the player without it", key)
        # A binary store (decode_responses=False), so bytes.
        return cast("bytes | None", art)

    def update_top(self, page: TopPeriod) -> Panel | None:
        """Read the top five tracks and artists over the page's period; None if both are empty.

        Raises NoStoredMusicError if the store has no top lists over its time range.
        """
        stored = self._read_store(StoredTop, keys.spotify_top)
        lists = (stored.spotify or {}).get(page.time_range)
        if lists is None:
            msg = f"No {page.time_range} top lists for Spotify in the store"
            raise NoStoredMusicError(msg)
        tracks, artists = lists.tracks.items, lists.artists.items
        if not tracks and not artists:
            return None
        return SpotifyTopPanel(page.period, tracks, artists, self.style)

    def _read_store[S: (StoredPlayer, StoredTop)](self, model: type[S], key: Callable[[str], str]) -> S:
        """Read this device's `key` as `model`.

        Raises NoStoredMusicError if the key isn't there, RedisError if Redis can't be asked, and pydantic's
        ValidationError if what's there isn't a `model`.
        """
        name = key(self.device_id)
        if name not in self._read:
            self._read[name] = reader.read(self.store, name, model)
        stored = cast("S | None", self._read[name])
        if stored is None:
            msg = f"No music in the store under {key(self.device_id)}"
            raise NoStoredMusicError(msg)
        return stored
